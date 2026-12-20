#!/usr/bin/env python3
"""MNIST 静态图 → 伪事件流（"所有帧都是这张图的视频"）→ 扫视时序 → SNN 区分度

核心洞察（用户观点 2026-12-20 13:01）：
  生物脑看一张静态图 = 一个所有帧都是这张图的视频。
  静态图不需要转成视频文件——直接构造事件流（每帧重采样同一张图的
  非零像素），喂 scan_dvs_events 的空间分箱直连机制。

  每帧的空间分箱 = 数字的 8×8 密度直方图（"数字形状"），窗口中心跟随
  事件质心。输出放电模式应反映空间分箱 → 不同数字可区分。

用法：
  cd /Users/mac/ZZCC/services/interface
  export PYTHONPATH=/Users/mac/ZZCC/services/interface BRAIN_CONFIG_DIR=/tmp/mnist_e2e
  python3 tools/mnist_pseudo_events.py [N_SAMPLES]
"""
import os
import struct
import sys
from collections import Counter, defaultdict

import numpy as np

MNIST_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), '..', 'data', 'datasets', 'mnist_raw'))


def load_t10k():
    with open(f'{MNIST_DIR}/t10k-images-idx3-ubyte', 'rb') as f:
        magic, n, rows, cols = struct.unpack('>IIII', f.read(16))
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(n, rows, cols)
    with open(f'{MNIST_DIR}/t10k-labels-idx1-ubyte', 'rb') as f:
        magic, n = struct.unpack('>II', f.read(8))
        labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs, rows, cols


def image_to_pseudo_events(img, rows, cols, n_frames=16, sensor=128):
    """把一张 MNIST 图转成伪事件流。

    "所有帧都是这张图的视频"：把非零像素（数字笔画）当作事件，
    均匀分配到 n_frames 帧——每帧都是完整数字的空间分布，但时间戳
    不同。窗口中心=每帧事件质心（恒定=数字质心），空间分箱=数字形状。

    坐标缩放：MNIST 是 28×28，scan_dvs_events 按 128 传感器解释坐标。
    若直接用 28×28 坐标，数字会被压进左上角 1/16 区域，8×8 分箱只有
    左上几格激活（2026-12-20 诊断：这是 46.7% 区分度的关键根因）。
    因此把坐标缩放到传感器空间，数字占中央区域。

    返回 (N,4) [x, y, p, t]。
    """
    ys, xs = np.nonzero(img)  # 非零像素（数字笔画）
    if len(xs) == 0:
        return np.zeros((1, 4), dtype=np.float64)
    # 缩放到传感器空间（保持数字在传感器中央，占合适比例）
    scale = sensor / max(rows, cols)
    xs = xs.astype(float) * scale
    ys = ys.astype(float) * scale
    # 帧分配按空间扫描顺序（左上→右下）——时间戳反映真实的"眼睛移动"，
    # 而非随机排列。若用固定种子的 rng.shuffle，打乱顺序只编码事件在数组
    # 中的排列（与数字类别无关），会导致 SNN 区分度 100% 但 KNN 仅 20%
    # （网络未学类别结构，只透传输入差异）。扫描顺序保证帧间内容一致、
    # 差异仅来自眼睛位置。
    order = np.lexsort((xs, ys))
    xs_sorted = xs[order]
    ys_sorted = ys[order]
    n_events = len(xs)
    frame_ids = np.repeat(np.arange(n_frames), np.ceil(n_events / n_frames))[:n_events]
    events = np.stack([
        xs,
        ys,
        np.ones(n_events, dtype=float),
        frame_ids.astype(float),
    ], axis=1)
    return events


def main():
    n_samples = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    sys.path.insert(0, os.path.abspath(os.path.join(MNIST_DIR, '..', '..', '..')))
    imgs, labs, rows, cols = load_t10k()
    print(f'MNIST t10k: {len(imgs)} 张, {rows}x{cols}')

    from services.brain.cognitive_coder import SaccadePerceiver
    from services.brain.reasoning_v2 import _scan_temporal_from_path
    from services.brain.snn_region import SNNRegion
    from models.brain import NeuralSignal

    perc = SaccadePerceiver(visual_encoder=None)
    region = SNNRegion()
    region.auto_save = False

    # 采样：每类固定取 n 个（保证类别均衡）
    per_class = max(1, n_samples // 10)
    sample_idx = []
    for lab in range(10):
        idxs = np.where(labs == lab)[0]
        sample_idx.extend(idxs[:per_class])

    print(f'\n{"idx":<5}{"类别":<5}{"帧":<5}{"扫视窗":<7}{"spatial_bin数":<12}{"输出放电":<30}')
    output_modes = []
    label_of = []
    for i, gi in enumerate(sample_idx):
        img = imgs[gi]
        events = image_to_pseudo_events(img, rows, cols)
        res = perc.scan_dvs_events(events, n_frames=16)
        path = res.get('path') or []
        temporal = _scan_temporal_from_path(path)

        # 统计 spatial_bin 概念数
        n_bins = 0
        for pr in path:
            c = pr.get('concepts') or {}
            n_bins += sum(1 for k in c if k.startswith('spatial_bin_'))

        sig = NeuralSignal(type='query',
                            payload={'_visual_scan_temporal': temporal})
        nids = region._encode_signal(sig)
        merged = region._merged_temporal()
        outputs, _, _, _ = region.snn.step_with_learning(
            nids, 2.0, temporal_weights=merged)
        firing = sorted([k for k, v in outputs.items() if v])
        output_modes.append(tuple(firing))
        label_of.append(labs[gi])
        if i < 20 or i % 10 == 0:
            print(f'{i:<5}{labs[gi]:<5}{len(temporal):<5}{len(path):<7}{n_bins:<12}{str(firing[:8]):<30}')

    # 区分度
    n_total = len(output_modes)
    n_unique = len(set(output_modes))
    print(f'\n=== 区分度（伪事件流空间分箱直连）===')
    print(f'样本: {n_total}  唯一模式: {n_unique} ({n_unique/n_total*100:.1f}%)')

    # 按类别
    by_label = defaultdict(list)
    for m, lab in zip(output_modes, label_of):
        by_label[lab].append(m)
    print(f'\n{"类别":<5}{"样本":<6}{"唯一":<6}')
    for lab in sorted(by_label):
        modes = by_label[lab]
        print(f'{lab:<5}{len(modes):<6}{len(set(modes)):<6}')

    # 类别间可分性（简单：每类代表模式是否唯一）
    from collections import Counter
    label_mode = {}
    for m, lab in zip(output_modes, label_of):
        label_mode.setdefault(lab, Counter())
        label_mode[lab][m] += 1
    print(f'\n=== 每类主导模式（是否类别可分）===')
    mode_to_labels = defaultdict(set)
    for m, lab in zip(output_modes, label_of):
        mode_to_labels[m].add(lab)
    for m, labs_ in sorted(mode_to_labels.items(), key=lambda x: -len(x[1]))[:10]:
        print(f'模式{str(m[:6])}... → 类别 {sorted(labs_)}')


if __name__ == '__main__':
    main()
