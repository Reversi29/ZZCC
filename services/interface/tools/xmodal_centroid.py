#!/usr/bin/env python3
"""质心轨迹时变特征 vs 空间直方图：跨数字区分度对比。

假设：空间直方图（聚合）把时空模式压平，质心轨迹（每帧质心位置）
保留时序信息，区分度应更高。

对比三种视觉特征注入：
- hist_8x8:  当前空间直方图（8×8 分箱，每帧非空分箱注册）
- centroid:  每帧质心位置 → centroid_x_{gx}/centroid_y_{gy} 概念
- centroid_seq: 每帧质心位置编码为 8×8 位置 bin（质心轨迹）

指标：跨数字 Jaccard / 余弦（越低越能区分）。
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


def hist_8x8(img, n_frames=16):
    """空间直方图：每帧非空分箱注册 spatial_bin_{idx}。"""
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            gy = min(7, max(0, int(row * 8 / 28)))
            gxs = np.clip((active_cols * 8 // 28).astype(int), 0, 7)
            counts = np.bincount(gxs, minlength=8).astype(float)
            total = counts.sum() + 1e-9
            c = {}
            for gx_i, cnt in enumerate(counts):
                if cnt / total > 0.02:
                    idx = gy * 8 + gx_i
                    c[f"spatial_bin_{idx}"] = min(1.0, float(cnt) / total * 1.5)
            concepts.append(c if c else {})
        else:
            concepts.append({})
    return concepts


def centroid_temporal(img, n_frames=16):
    """质心轨迹：每帧质心位置 → centroid_x_{gx}/centroid_y_{gy} 概念。"""
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            gx = int(np.clip(active_cols.mean() * 8 / 28, 0, 7))
            gy = min(7, max(0, int(row * 8 / 28)))
            concepts.append({f"centroid_x_{gx}": 0.8, f"centroid_y_{gy}": 0.8})
        else:
            concepts.append({})
    return concepts


def centroid_seq(img, n_frames=16):
    """质心轨迹编码为 8×8 位置 bin（质心轨迹序列）。"""
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            gx = int(np.clip(active_cols.mean() * 8 / 28, 0, 7))
            gy = min(7, max(0, int(row * 8 / 28)))
            idx = gy * 8 + gx
            concepts.append({f"centroid_bin_{idx}": 0.9})
        else:
            concepts.append({})
    return concepts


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


def score_zone(active, zone):
    lo, hi = zone
    return {n for n in active if lo <= n < hi}


def cross_digit_score(acts):
    fps = {d: {n: 1 for n in s} for d, s in acts.items()}
    js = [jaccard(acts[i], acts[j]) for i in range(10) for j in range(i)]
    cs = [cos(fps[i], fps[j]) for i in range(10) for j in range(i)]
    return float(np.mean(js)), float(np.mean(cs)), [len(s) for s in acts.values()]


def main():
    from services.brain.snn_region import SNNRegion

    imgs, labs = load_mnist()

    features = {
        "hist_8x8": hist_8x8,
        "centroid": centroid_temporal,
        "centroid_seq": centroid_seq,
    }

    zones = {
        "概念区 220-499": (220, 500),
        "隐藏层 40-199": (40, 200),
    }

    print(f"{'特征':<14}{'层':<18}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'激活数':<10}")
    for fname, fn in features.items():
        for zname, zone in zones.items():
            region = SNNRegion()
            region.auto_save = False
            region._has_phoneme(); region._has_etymology()
            acts = {}
            for digit in range(10):
                idx = np.where(labs == digit)[0][0]
                temporal = fn(imgs[idx])
                active = inject(region, temporal)
                acts[digit] = score_zone(active, zone)
            jac, cs, counts = cross_digit_score(acts)
            print(f"{fname:<14}{zname:<18}{jac:<18.3f}{cs:<15.3f}{min(counts)}-{max(counts)}")


if __name__ == "__main__":
    main()