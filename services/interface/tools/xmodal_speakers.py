#!/usr/bin/env python3
"""三说话人语音 + adaptive 音色标定 → 跨模态 Jaccard 验证。

对比：
- 原标定（tanh(c1/4) 固定）vs adaptive（帧级 min-max 归一化）
- 三说话人（Tingting/Sinji/Meijia）真实语音
- 视觉=MNIST 数字图扫视

目标：adaptive 是否提升声学区分度 → 跨模态 Jaccard。
"""
import sys, os, math
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np
from services.brain.snn_region import SNNRegion
from services.brain.acoustic import load_pcm, extract_mfcc

CONCEPT_ZONE = (220, 500)
SPEAKERS = ["Tingting", "Sinji", "Meijia"]


def jaccard(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def load_mnist():
    mnist_dir = "data/datasets/mnist_raw"
    with open(os.path.join(mnist_dir, "t10k-images-idx3-ubyte"), "rb") as f:
        f.read(16)
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(-1, 28, 28) / 255.0
    with open(os.path.join(mnist_dir, "t10k-labels-idx1-ubyte"), "rb") as f:
        f.read(8)
        labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def visual_temporal_from_mnist(img, n_frames=16):
    """MNIST 图 → 扫视时序（完整 8×8 空间直方图，非单点 centroid）。

    粒度提升：每帧非空分箱都注册为 spatial_bin_{idx}（最多 64 档），
    而非单点 centroid（只有 1 个分箱）。空间分布以连续强度进入概念通道。
    """
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            # 完整 8×8 直方图：该行激活列的 gx 分布（gy = 扫视行）
            gy = min(7, max(0, int(row * 8 / 28)))
            gxs = np.clip((active_cols * 8 // 28).astype(int), 0, 7)
            counts = np.bincount(gxs, minlength=8).astype(float)
            total = counts.sum() + 1e-9
            c = {}
            for gx_i, cnt in enumerate(counts):
                if cnt / total > 0.02:  # 非空分箱（>2% 密度）
                    idx = gy * 8 + gx_i
                    c[f"spatial_bin_{idx}"] = min(1.0, float(cnt) / total * 1.5)
            if c:
                concepts.append(c)
            else:
                concepts.append({})
        else:
            concepts.append({})
    return concepts


def run_modal(region, payload):
    from models.brain import NeuralSignal
    region._last_visual_temporal = None
    region._last_acoustic_temporal = None
    sig = NeuralSignal(type="query", payload=payload)
    nids = region._encode_signal(sig)
    merged = region._merged_temporal()
    _, _, _, act = region.snn.step_with_learning(nids, 2.0, temporal_weights=merged)
    active = set()
    for frame in (act or []):
        if isinstance(frame, dict) and "active" in frame:
            active.update(frame["active"])
    return {n for n in active if CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]}


def main():
    imgs, labs = load_mnist()
    pinyin = ('ling', 'yi', 'er', 'san', 'si', 'wu', 'liu', 'qi', 'ba', 'jiu')

    # 每说话人一个 region（避免跨说话人网络污染）
    regions = {}
    results = {}
    for sp in SPEAKERS:
        region = SNNRegion()
        region.auto_save = False
        region._has_phoneme()
        region._has_etymology()
        regions[sp] = region
        results[sp] = []

    for sp in SPEAKERS:
        region = regions[sp]
        print(f"\n=== {sp} ===")
        print(f"{'数字':<4}{'视觉':<6}{'声学':<6}{'Jaccard':<8}")
        for digit in range(10):
            idx = np.where(labs == digit)[0][0]
            img = imgs[idx]
            vt = visual_temporal_from_mnist(img)
            wav_path = f"/tmp/xmod_speakers/{sp}_{digit}.wav"
            if not os.path.exists(wav_path):
                continue
            mfcc_frames = extract_mfcc(*load_pcm(wav_path))
            if not mfcc_frames:
                continue
            c_vis = run_modal(region, {"_visual_scan_temporal": vt})
            c_aud = run_modal(region, {"audio_mfcc": mfcc_frames, "text": pinyin[digit]})
            jac = jaccard(c_vis, c_aud)
            results[sp].append(jac)
            print(f"{digit:<4}{len(c_vis):<6}{len(c_aud):<6}{jac:<8.3f}")
        if results[sp]:
            print(f"  平均 Jaccard: {np.mean(results[sp]):.3f}")

    print("\n=== 三说话人汇总 ===")
    all_jac = []
    for sp in SPEAKERS:
        if results[sp]:
            avg = np.mean(results[sp])
            all_jac.extend(results[sp])
            print(f"  {sp}: 平均 {avg:.3f}（n={len(results[sp])}）")
    if all_jac:
        print(f"  全局平均: {np.mean(all_jac):.3f}")


if __name__ == "__main__":
    main()
