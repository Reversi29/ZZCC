#!/usr/bin/env python3
"""对照实验：空白/纯噪声视觉 vs MNIST 数字——输出层是否广泛放电。

区分「视觉响应」vs「默认放电」：
- 若空白/噪声也广泛放电（167-257）→ 网络默认广泛放电，视觉注入未驱动差异化响应
- 若空白/噪声放电少、MNIST 放电多 → 视觉注入真实驱动，但 MNIST 数字间区分度有限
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


def visual_temporal_from_mnist(img, n_frames=16):
    """完整 8×8 空间直方图。"""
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


def blank_temporal(n_frames=16):
    """空白视觉：每帧空（无概念）。"""
    return [{} for _ in range(n_frames)]


def noise_temporal(n_frames=16, seed=42):
    """纯噪声视觉：每帧随机 1-3 个 spatial_bin 概念。"""
    rng = np.random.default_rng(seed)
    concepts = []
    for _ in range(n_frames):
        n = rng.integers(1, 4)
        bins = rng.choice(64, size=n, replace=False)
        concepts.append({f"spatial_bin_{int(b)}": 0.5 + 0.3 * rng.random() for b in bins})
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


def count_by_zone(active, zone):
    lo, hi = zone
    return {n for n in active if lo <= n < hi}


def main():
    from services.brain.snn_region import SNNRegion

    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme(); region._has_etymology()

    out_nids = [n.id for n in region.snn.neurons if n.neuron_type.value == "output"]
    out_lo, out_hi = (min(out_nids), max(out_nids) + 1) if out_nids else (100, 200)

    imgs, labs = load_mnist()

    print("=== 对照：视觉响应 vs 默认放电 ===")
    print(f"输出层 {out_lo}-{out_hi}，概念区 220-499，隐藏层 40-199")

    cases = [
        ("空白视觉", blank_temporal()),
        ("纯噪声视觉", noise_temporal()),
        ("MNIST 数字 0", visual_temporal_from_mnist(imgs[np.where(labs == 0)[0][0]])),
        ("MNIST 数字 1", visual_temporal_from_mnist(imgs[np.where(labs == 1)[0][0]])),
        ("MNIST 数字 5", visual_temporal_from_mnist(imgs[np.where(labs == 5)[0][0]])),
    ]

    print(f"\n{'输入':<18}{'概念区':<8}{'隐藏层':<8}{'输出层':<8}{'总激活':<8}")
    for name, temporal in cases:
        active = inject(region, temporal)
        c = count_by_zone(active, (220, 500))
        h = count_by_zone(active, (40, 200))
        o = count_by_zone(active, (out_lo, out_hi))
        print(f"{name:<18}{len(c):<8}{len(h):<8}{len(o):<8}{len(active):<8}")


if __name__ == "__main__":
    main()