#!/usr/bin/env python3
"""输入侧选择性增益实验（视觉显著性加权）。

诊断链：
- 隐藏层差异化阈值无效（放电由输入信号强度主导）
- 膜电位 mean=0.031 但少数达 1.049——强输入神经元放电
→ 注意力应作用于输入侧增益（视觉显著性加权）

设计：质心/运动焦点处的概念增益高、边缘概念增益低。
- 扫视窗口中心=质心（自底向上空间注意力已存在）
- 概念注入时按"距质心距离"加权：近质心概念强度×gain_high，远×gain_low

对比：
- baseline（等增益 1.0）
- 中心增益（近质心概念×1.5，远×0.5）
- 强中心增益（近质心×2.0，远×0.3）

指标：跨数字余弦（概念区/隐藏层/输出层）。
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np


def load_mnist():
    d = "data/datasets/mnist_raw"
    with open(os.path.join(d, "t10k-images-idx3-ubyte"), "rb") as f:
        f.read(16); imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(-1, 28, 28) / 255.0
    with open(os.path.join(d, "t10k-labels-idx1-ubyte"), "rb") as f:
        f.read(8); labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def centroid_seq_gain(img, n_frames=16, gain_near=1.0, gain_far=1.0):
    """质心轨迹，带距离加权。near=近质心概念增益，far=远质心概念增益。"""
    # 先算整图质心（注意力焦点）
    ys, xs = np.where(img > 0.5)
    if len(xs) == 0:
        return [{} for _ in range(n_frames)]
    cx, cy = xs.mean() * 8 / 28, ys.mean() * 8 / 28
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            gx = int(np.clip(active_cols.mean() * 8 / 28, 0, 7))
            gy = min(7, max(0, int(row * 8 / 28)))
            idx = gy * 8 + gx
            # 距整图质心距离（0-7 内）
            dist = abs(gx - cx) + abs(gy - cy)
            gain = gain_near if dist <= 1 else gain_far
            concepts.append({f"centroid_bin_{idx}": 0.9 * gain})
        else:
            concepts.append({})
    return concepts


def inject(region, temporal):
    from models.brain import NeuralSignal
    region._last_visual_temporal = None
    region._last_acoustic_temporal = None
    sig = NeuralSignal(type='query', payload={'_visual_scan_temporal': temporal})
    nids = region._encode_signal(sig)
    merged = region._merged_temporal()
    _, _, _, act = region.snn.step_with_learning(nids, 2.0, temporal_weights=merged)
    active = set()
    for frame in (act or []):
        if isinstance(frame, dict) and 'active' in frame:
            active.update(frame['active'])
    return active


def jaccard(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def cos(a, b):
    ka, kb = set(a), set(b)
    inter = ka & kb
    if not ka or not kb:
        return 1.0
    num = sum(a[k] * b[k] for k in inter)
    da = sum(x * x for x in a.values())
    db = sum(x * x for x in b.values())
    return num / ((da ** 0.5) * (db ** 0.5) + 1e-9)


def score_acts(acts):
    fps = {d: {n: 1 for n in s} for d, s in acts.items()}
    js = [jaccard(acts[i], acts[j]) for i in range(10) for j in range(i)]
    cs = [cos(fps[i], fps[j]) for i in range(10) for j in range(i)]
    return float(np.mean(js)), float(np.mean(cs))


def main():
    from services.brain.snn_region import SNNRegion

    imgs, labs = load_mnist()
    zones = {"概念区 220-499": (220, 500), "隐藏层 40-199": (40, 200), "输出层 32-2957": (32, 2958)}

    print(f"{'配置':<24}{'层':<18}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'激活数':<10}")
    configs = [
        ("baseline 等增益 1.0", 1.0, 1.0),
        ("中心增益 1.5/0.5", 1.5, 0.5),
        ("中心增益 2.0/0.3", 2.0, 0.3),
        ("中心增益 2.5/0.2", 2.5, 0.2),
    ]

    for cname, gn, gf in configs:
        r = SNNRegion()
        r.auto_save = False
        r._has_phoneme(); r._has_etymology()
        for zname, zone in zones.items():
            acts = {}
            for digit in range(10):
                idx = np.where(labs == digit)[0][0]
                temporal = centroid_seq_gain(imgs[idx], gain_near=gn, gain_far=gf)
                active = inject(r, temporal)
                acts[digit] = {n for n in active if zone[0] <= n < zone[1]}
            jac, cs = score_acts(acts)
            counts = [len(s) for s in acts.values()]
            print(f"{cname:<24}{zname:<18}{jac:<18.3f}{cs:<15.3f}{min(counts)}-{max(counts)}")


if __name__ == "__main__":
    main()