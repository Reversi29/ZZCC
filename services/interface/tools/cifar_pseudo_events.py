#!/usr/bin/env python3
"""CIFAR-10 静态图 → 伪事件流（色彩通道时序化）→ 扫视时序 → SNN 区分度

扩展 MNIST 的"静态图=视频"到彩色：
  一张彩色图 = 三个色彩通道各放 n_ch 帧的视频序列。
  R 通道 (n_ch 帧) → G 通道 (n_ch 帧) → B 通道 (n_ch 帧)

这样 SNN 看到的时间序列是：红色区域的模式 → 绿色区域 → 蓝色区域。
"哪些帧有事件、哪些帧空白"直接编码颜色（红物体只在 R 帧有事件，
绿物体只在 G 帧，蓝物体只在 B 帧，白色物体三组都有，黑色全无）。

每帧的事件 = 该通道值 > 阈值(128) 的像素位置（仿 MNIST 只发非零像素），
坐标从 32×32 缩放到 128×128 传感器空间。空间分箱 8×8 保留完整空间分辨率，
色彩信息走时间轴（哪一段帧有事件），不占用空间维度。

与 DVS 真事件流的对比：
  - DVS：时间轴编码运动（事件相机天然带时间戳）
  - 伪事件流：时间轴编码色彩通道（静态图的彩色被展开成时序）
  两者在 SNN 侧走同一 scan_dvs_events 空间分箱直连路径。

用法：
  cd /Users/mac/ZZCC/services/interface
  export PYTHONPATH=/Users/mac/ZZCC/services/interface BRAIN_CONFIG_DIR=/tmp/cifar_e2e
  python3 tools/cifar_pseudo_events.py [N_PER_CLASS]
"""
import os
import pickle
import sys
from collections import defaultdict

import numpy as np

CIFAR_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), '..', 'data', 'datasets', 'cifar10',
    'cifar-10-batches-py'))  # 目录，含 data_batch_1..5 + test_batch

CLASSES = ['airplane', 'automobile', 'bird', 'cat', 'deer',
           'dog', 'frog', 'horse', 'ship', 'truck']

CHANNELS = 3
CH_THRESH = 128  # 通道值 > 128 才发事件（"亮的"才算该通道激活）
SENSOR = 128


def load_cifar_train():
    """加载 CIFAR-10 验证集 test_batch（10000 张，每类 1000）。

    test_batch 是 pickle dict {'data': bytes[10000*3072], 'labels': [int*10000]}
    data 是 3072 = 3*32*32，RGB 行主序。
    """
    with open(os.path.join(CIFAR_DIR, 'test_batch'), 'rb') as f:
        obj = pickle.load(f, encoding='latin1')
    data = np.frombuffer(obj['data'], dtype=np.uint8).reshape(-1, 3, 32, 32)
    labels = np.array(obj['labels'])
    return data, labels


def image_to_pseudo_events(img, n_ch=4, sensor=SENSOR):
    """把一张 CIFAR 3×32×32 图转成色彩通道时序化的伪事件流。

    时间轴：R 通道占帧 [0, n_ch)，G 占 [n_ch, 2n_ch)，B 占 [2n_ch, 3n_ch)。
    每帧的事件 = 该通道值 > CH_THRESH 的像素位置。

    Args:
        img: (3, 32, 32) uint8，RGB
        n_ch: 每个通道的帧数
        sensor: 传感器尺寸

    Returns:
        (N, 4) [x, y, p, t]
    """
    all_events = []
    for ch in range(CHANNELS):
        plane = img[ch]  # (32, 32)
        ys, xs = np.nonzero(plane > CH_THRESH)  # 该通道"亮"的像素
        if len(xs) == 0:
            continue
        scale = sensor / 32.0
        x = xs.astype(float) * scale
        y = ys.astype(float) * scale
        # 帧索引：通道 ch 的第 j 帧 = ch*n_ch + j，按空间扫描顺序分散
        order = np.lexsort((xs, ys))
        xs_s, ys_s = xs[order], ys[order]
        n = len(xs)
        fr_ids = (ch * n_ch +
                  np.repeat(np.arange(n_ch), np.ceil(n / n_ch))[:n])
        ev = np.stack([xs_s, ys_s, np.ones(n), fr_ids.astype(float)], axis=1)
        all_events.append(ev)
    if not all_events:
        return np.zeros((1, 4), dtype=float)
    events = np.concatenate(all_events, axis=0)
    # t 单调非递减（按帧排序，帧内顺序无关）
    events = events[np.argsort(events[:, 3], kind='stable')]
    return events


def spatial_hist_of_channel(img, sensor=SENSOR):
    """单通道的 8×8 空间直方图（用于特征层面 KNN 对照）。"""
    ch_planes = img  # (3, 32, 32)
    hist = np.zeros(3 * 64)  # 每通道 64 格
    for ch in range(3):
        ys, xs = np.nonzero(ch_planes[ch] > CH_THRESH)
        if len(xs) == 0:
            continue
        gx = np.clip((xs.astype(float) / 32.0 * 8).astype(int), 0, 7)
        gy = np.clip((ys.astype(float) / 32.0 * 8).astype(int), 0, 7)
        h = np.bincount(gy * 8 + gx, minlength=64).astype(float)
        hist[ch * 64:(ch + 1) * 64] = h
    s = hist.sum()
    return hist / (s + 1e-9)


def knn(X, y, k=3, cv=5):
    idx = np.arange(len(y))
    np.random.seed(0)
    np.random.shuffle(idx)
    accs = []
    for fold in range(cv):
        test = idx[fold::cv]
        train = np.setdiff1d(idx, test)
        c = 0
        for ti in test:
            d = np.linalg.norm(X[train] - X[ti], axis=1)
            kk = np.argsort(d)[:k]
            votes = np.bincount(y[train][kk])
            if np.argmax(votes) == y[ti]:
                c += 1
        accs.append(c / len(test))
    return np.mean(accs)


def main():
    per_class = int(sys.argv[1]) if len(sys.argv) > 1 else 8
    sys.path.insert(0, os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', '..')))

    data, labels = load_cifar_train()
    print(f'CIFAR-10 train: {len(data)} 张, {data.shape[1:]}')

    from services.brain.cognitive_coder import SaccadePerceiver
    from services.brain.reasoning_v2 import _scan_temporal_from_path
    from services.brain.snn_region import SNNRegion
    from models.brain import NeuralSignal

    n_ch = 4  # 每通道 4 帧 → 共 12 帧
    perc = SaccadePerceiver(visual_encoder=None)
    region = SNNRegion()
    region.auto_save = False

    print(f'\n{"idx":<5}{"类别":<11}{"帧":<5}{"扫视窗":<7}{"spatial_bin数":<13}{"输出放电"}')
    output_modes = []
    label_of = []
    feats = []
    for lab in range(10):
        idxs = np.where(labels == lab)[0][:per_class]
        for gi in idxs:
            img = data[gi]
            events = image_to_pseudo_events(img, n_ch=n_ch)
            res = perc.scan_dvs_events(events, n_frames=n_ch * CHANNELS)
            path = res.get('path') or []
            temporal = _scan_temporal_from_path(path)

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
            label_of.append(lab)
            feats.append(spatial_hist_of_channel(img))

            if len(output_modes) <= 10:
                print(f'{len(output_modes)-1:<5}{CLASSES[lab]:<11}'
                      f'{len(temporal):<5}{len(path):<7}{n_bins:<13}{str(firing[:6])}')

    n_total = len(output_modes)
    n_unique = len(set(output_modes))
    print(f'\n=== 区分度（CIFAR 色彩通道时序化）===')
    print(f'样本: {n_total}  唯一模式: {n_unique} ({n_unique/n_total*100:.1f}%)')

    by_label = defaultdict(list)
    for m, lab in zip(output_modes, label_of):
        by_label[lab].append(m)
    print(f'\n{"类别":<11}{"样本":<6}{"唯一":<6}')
    for lab in sorted(by_label):
        modes = by_label[lab]
        print(f'{CLASSES[lab]:<11}{len(modes):<6}{len(set(modes)):<6}')

    # 特征层面 KNN（3 通道 × 64 格 = 192 维）
    feats = np.array(feats)
    labs_arr = np.array(label_of)
    print(f'\n=== 特征层面：3 通道空间直方图（192 维）KNN ===')
    print(f'5折CV 精度: {knn(feats, labs_arr)*100:.1f}%  (随机基线 10%)')

    # SNN 输出强度向量（含颜色时序信息）
    vecs = []
    for lab in range(10):
        idxs = np.where(labels == lab)[0][:per_class]
        for gi in idxs:
            img = data[gi]
            events = image_to_pseudo_events(img, n_ch=n_ch)
            res = perc.scan_dvs_events(events, n_frames=n_ch * CHANNELS)
            temporal = _scan_temporal_from_path(res.get('path') or [])
            sig = NeuralSignal(type='query',
                                payload={'_visual_scan_temporal': temporal})
            nids = region._encode_signal(sig)
            merged = region._merged_temporal()
            outputs, _, _, _ = region.snn.step_with_learning(
                nids, 2.0, temporal_weights=merged)
            vec = np.array([outputs.get(k, 0.0) for k in sorted(outputs)],
                           dtype=float)
            vecs.append(vec)
    vecs = np.array(vecs)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    vecs = vecs / (norms + 1e-9)
    print(f'SNN 输出强度向量 KNN 5折CV: {knn(vecs, labs_arr)*100:.1f}%')
    print(f'SNN 输出二元模式唯一: '
          f'{len(set(tuple(np.where(v>0)[0].tolist()) for v in vecs))}/{len(vecs)}')


if __name__ == '__main__':
    main()
