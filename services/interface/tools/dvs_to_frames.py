#!/usr/bin/env python3
"""DVS-Gesture 事件流 → 帧图像重建 adapter。

把 TONIC 预处理版 DVS-Gesture 事件数组 (N,4) x/y/p/t 按时间窗重建成
128×128 灰度 PNG 帧序列，供 ZZCC SNN 视觉链路（MultimodalExtractor.image /
SaccadePerceiver.scan_image）消费。

核心价值：事件流是真实运动数据，重建帧之间的差分能驱动 _visual_motion
的 lum_change/edge_change/color_shift，首次让 SNN 拿到「真运动」而非静止图
的扫视几何属性（flow 恒 0.353）。

用法:
  python3 dvs_to_frames.py <events.npy> <out_dir> [--n_frames 16]
"""
import argparse
import os
import sys
import numpy as np

# 用 PIL 生成 PNG（依赖 Pillow；无则退化为 numpy 存 raw，但链路需要 PNG 路径）
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def events_to_frames(events: np.ndarray, n_frames: int = 16,
                     sensor: int = 128) -> list:
    """事件数组 → n_frames 张 128×128 灰度帧（float 0-255）。"""
    if events is None or len(events) == 0:
        return []
    # 归一化时间到 [0,1]
    t = events[:, 3]
    t_min, t_max = float(t.min()), float(t.max())
    if t_max - t_min < 1e-9:
        t_norm = np.zeros(len(t))
    else:
        t_norm = (t - t_min) / (t_max - t_min)
    # 按时间窗分桶
    frame_idx = np.clip((t_norm * n_frames).astype(int), 0, n_frames - 1)
    frames = []
    for i in range(n_frames):
        mask = frame_idx == i
        if not mask.any():
            # 空帧：纯黑
            frames.append(np.zeros((sensor, sensor), dtype=np.float32))
            continue
        sel = events[mask]
        x = sel[:, 0].astype(int)
        y = sel[:, 1].astype(int)
        p = sel[:, 2]
        # 累加事件：极性 + 表示 on，- 表示 off；归一化到 0-255
        acc = np.zeros((sensor, sensor), dtype=np.float32)
        for xi, yi, pi in zip(x, y, p):
            acc[yi, xi] += 1.0 if pi >= 0.5 else -1.0
        # 归一化到 0-255（按最大值绝对值）
        mx = np.abs(acc).max()
        if mx > 0:
            acc = (acc / mx * 127.5 + 127.5).astype(np.float32)
        frames.append(acc)
    return frames


def save_frames(frames: list, out_dir: str) -> list:
    """帧序列 → PNG 文件，返回路径列表。"""
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, f in enumerate(frames):
        img = (np.clip(f, 0, 255)).astype(np.uint8)
        p = os.path.join(out_dir, f"frame_{i:03d}.png")
        if HAS_PIL:
            Image.fromarray(img, mode="L").save(p)
        else:
            # 无 PIL：存 raw（链路 image() 需要 PIL，实际必须 PIL）
            img.tofile(p + ".raw")
            p = p + ".raw"
        paths.append(p)
    return paths


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("events_npy")
    ap.add_argument("out_dir")
    ap.add_argument("--n_frames", type=int, default=16)
    ap.add_argument("--sensor", type=int, default=128)
    args = ap.parse_args()

    events = np.load(args.events_npy)
    print(f"事件: {events.shape} dtype={events.dtype} 帧数={args.n_frames}")
    frames = events_to_frames(events, args.n_frames, args.sensor)
    paths = save_frames(frames, args.out_dir)
    print(f"重建 {len(paths)} 帧 → {args.out_dir}")
    print("首帧路径:", paths[0] if paths else "（无帧）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
