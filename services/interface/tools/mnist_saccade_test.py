#!/usr/bin/env python3
"""MNIST IDX 解析 + 扫视时序区分度验证

核心问题：静态图走 scan_image 自动获得扫视时序后，
不同数字的输出放电模式是否可区分？（10 类干净标签，零转换成本）

用法：
  cd /Users/mac/ZZCC/services/interface
  export PYTHONPATH=/Users/mac/ZZCC/services/interface BRAIN_CONFIG_DIR=/tmp/mnist_test
  python3 tools/mnist_saccade_test.py [N_SAMPLES]
"""
import os
import struct
import sys
from collections import Counter

import numpy as np
from PIL import Image

MNIST_DIR = os.path.join(os.path.dirname(__file__),
                         '..', 'data', 'datasets', 'mnist_raw')


def load_idx_images(path):
    """解析 IDX3 图像文件（magic 2051, N, rows, cols, data）。"""
    with open(path, 'rb') as f:
        magic, n, rows, cols = struct.unpack('>IIII', f.read(16))
        if magic != 2051:
            raise ValueError(f'magic {magic} != 2051')
        data = np.frombuffer(f.read(), dtype=np.uint8)
        data = data.reshape(n, rows, cols)
    return magic, n, rows, cols, data


def load_idx_labels(path):
    """解析 IDX1 标签文件（magic 2049, N, labels）。"""
    with open(path, 'rb') as f:
        magic, n = struct.unpack('>II', f.read(8))
        if magic != 2049:
            raise ValueError(f'magic {magic} != 2049')
        labels = np.frombuffer(f.read(), dtype=np.uint8)
    return magic, n, labels


def load_mnist(split='t10k'):
    """加载 MNIST 子集（默认 t10k，含标签，用作测试集）。"""
    d = os.path.abspath(MNIST_DIR)
    img_path = os.path.join(d, f'{split}-images-idx3-ubyte')
    lab_path = os.path.join(d, f'{split}-labels-idx1-ubyte')
    magic, n, rows, cols, images = load_idx_images(img_path)
    _, n_lab, labels = load_idx_labels(lab_path)
    if n != n_lab:
        raise ValueError(f'图像数 {n} != 标签数 {n_lab}')
    return images, labels, rows, cols


def to_png(idx, out_dir):
    """把单张 IDX 图（0-255 灰度）存为 PNG，返回路径。

    MNIST 是白字黑底（0=黑背景、255=白笔画），scan_image 期望正常图像，
    这里反转成黑字白底，更符合"看图"的自然形态。
    """
    os.makedirs(out_dir, exist_ok=True)
    img = Image.fromarray(255 - idx).convert('L')
    p = os.path.join(out_dir, f'digit_{idx.tobytes().hex()[:8]}.png')
    img.save(p)
    return p


def main():
    n_samples = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    sys.path.insert(0, os.path.abspath(os.path.join(MNIST_DIR, '..', '..', '..')))

    images, labels, rows, cols = load_mnist('t10k')
    print(f'MNIST t10k: {len(images)} 张, {rows}x{cols}, 标签 {np.unique(labels).tolist()[:12]}')

    from services.brain.cognitive_coder import SaccadePerceiver
    from services.brain.reasoning_v2 import _scan_temporal_from_path
    from services.brain.snn_region import SNNRegion
    from models.brain import NeuralSignal

    perc = SaccadePerceiver(visual_encoder=None)
    region = SNNRegion()
    region.auto_save = False

    out_dir = '/tmp/mnist_pngs'
    pngs = [to_png(images[i], out_dir) for i in range(n_samples)]

    # 扫视时序帧数（验证"静态图 = 视频"）
    n_windows_list = []
    n_frames_list = []
    motion_strengths = []
    for p in pngs:
        res = perc.scan_image(p, n_windows=4)
        path = res.get('path') or []
        temporal = _scan_temporal_from_path(path)
        n_windows_list.append(len(path))
        n_frames_list.append(len(temporal))
        motion_strengths.append(sum(temporal[f].get('motion', {}).get('strength', 0)
                                    if isinstance(temporal[f], dict) else 0
                                    for f in range(len(temporal))))

    # 端到端：逐样本放电模式
    from services.brain.motion_features import motion_from_scan_path

    print(f'\n{"样本":<6}{"类别":<6}{"扫视窗":<8}{"时序帧":<8}{"输出放电数":<12}')
    output_modes = []
    labels_hit = {}
    for i, p in enumerate(pngs):
        res = perc.scan_image(p, n_windows=4)
        path = res.get('path') or []
        temporal = _scan_temporal_from_path(path)
        motion = motion_from_scan_path(path)

        sig = NeuralSignal(type='query',
                            payload={'_visual_scan_temporal': temporal,
                                     '_visual_motion': motion})
        nids = region._encode_signal(sig)
        merged = region._merged_temporal()
        outputs, _, _, _ = region.snn.step_with_learning(
            nids, 2.0, temporal_weights=merged)
        firing = sorted([k for k, v in outputs.items() if v])
        output_modes.append(tuple(firing))
        labels_hit[labels[i]] = labels_hit.get(labels[i], 0) + 1
        if i < 8 or i % 10 == 0:
            print(f'{i:<6}{labels[i]:<6}{len(path):<8}{len(temporal):<8}{len(firing):<12}')

    # 区分度统计
    n_unique = len(set(output_modes))
    n_total = len(output_modes)
    print(f'\n=== 区分度 ===')
    print(f'样本数: {n_total}')
    print(f'唯一输出模式: {n_unique} ({n_unique / n_total * 100:.1f}%)')

    # 按类别分组，看同类是否聚集
    from collections import defaultdict
    by_label = defaultdict(list)
    for i, p in enumerate(pngs):
        by_label[labels[i]].append(output_modes[i])
    print(f'\n{"类别":<6}{"样本数":<8}{"唯一模式":<10}{"模式示例前50字符"}')
    for lab in sorted(by_label):
        modes = by_label[lab]
        uniq = len(set(modes))
        sample = str(modes[0])[:50]
        print(f'{lab:<6}{len(modes):<8}{uniq:<10}{sample}')

    # 类别间可分性（KNN 口径，与 DVS-Gesture 63% 对比）
    from sklearn.neighbors import KNeighborsClassifier
    from sklearn.preprocessing import normalize
    X = np.array([np.array([list(m)]) for m in output_modes])
    y = np.array([labels[i] for i in range(len(pngs))])
    print(f'\n=== KNN 精度（输出放电模式 → 类别，与 DVS-Gesture 63% 同口径）===')
    # 5 折交叉验证
    from sklearn.model_selection import cross_val_score
    try:
        knn = KNeighborsClassifier(n_neighbors=3)
        scores = cross_val_score(knn, X, y, cv=5)
        print(f'KNN(k=3) 5折CV 精度: {scores.mean() * 100:.1f}% '
              f'(±{scores.std() * 100:.1f}%)')
        print(f'随机基线: 10%')
    except Exception as e:
        print(f'KNN 跳过: {e}')

    print(f'\n=== 扫视时序验证（静态图 = 视频）===')
    print(f'扫视窗口数分布: {Counter(n_windows_list)}')
    print(f'时序帧数分布: {Counter(n_frames_list)}')
    print(f'静态图样本标签覆盖: {sorted(labels_hit.keys())}')
    print(f'标签分布: {dict(sorted(labels_hit.items()))}')


if __name__ == '__main__':
    main()
