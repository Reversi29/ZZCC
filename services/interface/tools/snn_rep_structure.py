#!/usr/bin/env python3
"""SNN 无监督视觉表征结构验证（MNIST + DVS-Gesture）。

测的不是"区分度"（虚高，恒等映射也 100%），而是"表征空间结构"：
同类样本的隐藏层激活是否聚集、异类是否分离。

指标：
  - 类内均距 / 类间均距（内间比 < 0.6 强聚类，≈1.0 无结构）
  - 隐藏层激活向量（非输出层）——测感知表征，非决策路径

方法：冻结网络（patch _micro_learn 为 no-op），每个样本独立跑
推理，取隐藏层激活向量。避免权重漂移污染表征。

用法：
  cd /Users/mac/ZZCC/services/interface
  export PYTHONPATH=/Users/mac/ZZCC/services/interface BRAIN_CONFIG_DIR=/tmp/rep_e2e
  python3 tools/snn_rep_structure.py
"""
import os
import sys
import struct
from collections import defaultdict

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..')))


def load_mnist(root):
    with open(os.path.join(root, 't10k-images-idx3-ubyte'), 'rb') as f:
        magic, n, rows, cols = struct.unpack('>IIII', f.read(16))
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(n, rows, cols)
    with open(os.path.join(root, 't10k-labels-idx1-ubyte'), 'rb') as f:
        magic, n = struct.unpack('>II', f.read(8))
        labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def pixel_events(img, n_frames=16, sensor=128):
    ys, xs = np.nonzero(img)
    if len(xs) == 0:
        return np.zeros((1, 4))
    scale = sensor / 28.0
    xs = xs.astype(float) * scale
    ys = ys.astype(float) * scale
    n = len(xs)
    fid = np.repeat(np.arange(n_frames), np.ceil(n / n_frames))[:n]
    order = np.lexsort((xs, ys))
    return np.stack([xs[order], ys[order], np.ones(n), fid.astype(float)], axis=1)


def load_dvs_gesture(root, limit_per_class=8):
    """加载 DVS-Gesture 训练集（文件名为类别索引）。"""
    import glob
    files = []
    for d in sorted(os.listdir(root)):
        if not d.startswith('user'):
            continue
        sub = os.path.join(root, d)
        for f in sorted(os.listdir(sub)):
            if f.endswith('.npy'):
                files.append(os.path.join(sub, f))
    # 按文件名索引分类（0-10）
    labeled = []
    for f in files:
        try:
            lab = int(os.path.splitext(os.path.basename(f))[0])
            labeled.append((f, lab))
        except ValueError:
            continue
    return labeled


def freeze_network(region):
    """patch _micro_learn 为 no-op（冻结权重，纯推理）。"""
    region.snn._micro_learn = lambda *a, **k: None


def hidden_activation(region, events, perc):
    """跑一个样本推理，取隐藏层激活向量（排除输入/输出/概念区）。"""
    from services.brain.reasoning_v2 import _scan_temporal_from_path
    from models.brain import NeuralSignal
    res = perc.scan_dvs_events(events, n_frames=16)
    temporal = _scan_temporal_from_path(res.get('path') or [])
    sig = NeuralSignal(type='query',
                       payload={'_visual_scan_temporal': temporal})
    nids = region._encode_signal(sig)
    merged = region._merged_temporal()
    outputs, _, _, activity = region.snn.step_with_learning(
        nids, 2.0, temporal_weights=merged)
    # 表征向量：隐藏层 40-219（非输入区 0-39、非概念区 220+）的放电状态
    # activity = activity_trace，每帧 {'active': [nids], ...}
    hidden = set()
    for frame in (activity or []):
        if isinstance(frame, dict) and 'active' in frame:
            hidden.update(frame['active'])
        elif isinstance(frame, dict):
            hidden.update(frame.keys())
        elif isinstance(frame, (list, tuple, set)):
            hidden.update(frame)
    return {nid: 1 for nid in hidden}, outputs


def main():
    # 脚本在 interface/tools/，数据在 interface/data/
    interface_root = os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..'))
    root = os.path.join(interface_root, 'data', 'datasets')
    from services.brain.cognitive_coder import SaccadePerceiver
    from services.brain.snn_region import SNNRegion

    perc = SaccadePerceiver(visual_encoder=None)

    # ---- MNIST ----
    print('=' * 60)
    print('MNIST 表征结构（隐藏层 40-219）')
    mnist_root = os.path.join(root, 'mnist_raw')
    imgs, labs = load_mnist(mnist_root)
    region = SNNRegion()
    region.auto_save = False
    freeze_network(region)

    per_class = 8
    vectors = []
    labels = []
    for lab in range(10):
        idxs = np.where(labs == lab)[0][:per_class]
        for gi in idxs:
            ev = pixel_events(imgs[gi])
            hidden, outputs = hidden_activation(region, ev, perc)
            vec = np.array([hidden.get(k, 0) for k in range(40, 220)],
                           dtype=float)
            vectors.append(vec)
            labels.append(lab)
    vectors = np.array(vectors)
    labels = np.array(labels)
    # 计算内间比
    intra, inter = [], []
    for lab in range(10):
        same = vectors[labels == lab]
        diff = vectors[labels != lab]
        if len(same) == 0:
            continue
        for i in range(len(same)):
            d = np.linalg.norm(same - same[i], axis=1)
            intra.append(d[d > 0].mean())
            inter.append(np.linalg.norm(diff - same[i], axis=1).mean())
    ii, io = np.mean(intra), np.mean(inter)
    print(f'  样本 {len(vectors)}, 类内均距 {ii:.4f}, 类间均距 {io:.4f}, '
          f'内间比 {ii/io:.3f}')
    print(f'  (内间比 <0.6 强聚类, 0.6-0.8 中等, >0.9 无结构)')

    # ---- DVS-Gesture ----
    print('=' * 60)
    print('DVS-Gesture 表征结构')
    dvs_root = os.path.join(root, 'ibmGestureTrain')
    labeled = load_dvs_gesture(dvs_root)
    print(f'  样本总数 {len(labeled)}')
    region2 = SNNRegion()
    region2.auto_save = False
    freeze_network(region2)
    # 每类取 8
    by_class = defaultdict(list)
    for f, lab in labeled:
        if len(by_class[lab]) < 8:
            by_class[lab].append(f)
    dvs_vectors = []
    dvs_labels = []
    for lab in sorted(by_class):
        for f in by_class[lab]:
            events = np.load(f)
            hidden, outputs = hidden_activation(region2, events, perc)
            vec = np.array([hidden.get(k, 0) for k in range(40, 220)],
                           dtype=float)
            dvs_vectors.append(vec)
            dvs_labels.append(lab)
    dvs_vectors = np.array(dvs_vectors)
    dvs_labels = np.array(dvs_labels)
    intra, inter = [], []
    for lab in sorted(set(dvs_labels)):
        same = dvs_vectors[dvs_labels == lab]
        diff = dvs_vectors[dvs_labels != lab]
        for i in range(len(same)):
            d = np.linalg.norm(same - same[i], axis=1)
            intra.append(d[d > 0].mean())
            inter.append(np.linalg.norm(diff - same[i], axis=1).mean())
    ii, io = np.mean(intra), np.mean(inter)
    print(f'  样本 {len(dvs_vectors)}, 类内均距 {ii:.4f}, 类间均距 {io:.4f}, '
          f'内间比 {ii/io:.3f}')


if __name__ == '__main__':
    main()
