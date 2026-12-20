#!/usr/bin/env python3
"""跨模态一致/不一致实验。

核心问题：当视觉与声学指向不同概念时，SNN 的跨模态表征由谁主导？

对每对数字 (a, b)：
  - 一致对：A_cons = vis_a + aud_a，B_cons = vis_b + aud_b
  - 不一致对：AB_mis = vis_a + aud_b，BA_mis = vis_b + aud_a

若 SNN 有真正的跨模态整合，不一致对的激活应"分裂"在两个一致对之间。
通过 Jaccard 比较判断：
  - Jaccard(AB_mis, A_cons) > Jaccard(AB_mis, B_cons) → 视觉主导
  - 反之 → 声学主导
  - 两者接近 → 均衡整合
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np
from services.brain.snn_region import SNNRegion
from services.brain.acoustic import load_pcm, extract_mfcc
from models.brain import NeuralSignal

CONCEPT_ZONE = (220, 500)
SPEAKER = "Sinji"  # 区分度最高（0.756）
PINYIN = ('ling', 'yi', 'er', 'san', 'si', 'wu', 'liu', 'qi', 'ba', 'jiu')
PAIRS = [(7, 3), (9, 1), (8, 6), (4, 2)]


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
    """MNIST 图 → 扫视时序（空间 centroid 绕开规则教师）。"""
    concepts = []
    for fr in range(n_frames):
        row = (fr * 28) // n_frames
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            centroid = int(active_cols.mean() * 8 / 28)
            concepts.append({f"spatial_bin_{centroid}": 0.8})
        else:
            concepts.append({})
    return concepts


def audio_mfcc_of(digit):
    """返回 (mfcc_frames, f0_frames)，用于声学多通道映射。"""
    wav_path = f"/tmp/xmod_speakers/{SPEAKER}_{digit}.wav"
    if not os.path.exists(wav_path):
        return None, None
    from services.brain.acoustic import extract_f0
    samples, sr = load_pcm(wav_path)
    return extract_mfcc(samples, sr), extract_f0(samples, sr)


def run_modal(region, vt, mfcc, f0, with_vis, with_aud, digit=None):
    """注入指定模态，返回概念区激活集合。"""
    region._last_visual_temporal = None
    region._last_acoustic_temporal = None
    payload = {}
    if with_vis:
        payload["_visual_scan_temporal"] = vt
    if with_aud and mfcc:
        payload["audio_mfcc"] = mfcc
        if f0:
            payload["audio_f0"] = f0
        payload["text"] = PINYIN[digit]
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
    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme()
    region._has_etymology()

    print(f"{'数字对':<10}{'视觉单':<8}{'声学单':<8}{'A_cons':<7}{'B_cons':<7}"
          f"{'J(A,B)':<8}{'J(AB,A)':<9}{'J(AB,B)':<9}{'主导'}")
    vis_dominant = 0
    aud_dominant = 0
    balanced = 0
    n_pairs = 0

    for a, b in PAIRS:
        ia = np.where(labs == a)[0][0]
        ib = np.where(labs == b)[0][0]
        vt_a = visual_temporal_from_mnist(imgs[ia])
        vt_b = visual_temporal_from_mnist(imgs[ib])
        mf_a, f0_a = audio_mfcc_of(a)
        mf_b, f0_b = audio_mfcc_of(b)
        if mf_a is None or mf_b is None:
            continue

        # 单模态（基线）
        v_a = run_modal(region, vt_a, None, None, True, False, a)
        v_b = run_modal(region, vt_b, None, None, True, False, b)
        au_a = run_modal(region, None, mf_a, f0_a, False, True, a)
        au_b = run_modal(region, None, mf_b, f0_b, False, True, b)

        # 双模态：一致 vs 不一致
        ab_cons_a = run_modal(region, vt_a, mf_a, f0_a, True, True, a)
        ab_cons_b = run_modal(region, vt_b, mf_b, f0_b, True, True, b)
        ab_mis = run_modal(region, vt_a, mf_b, f0_b, True, True, b)  # 视觉 a + 声学 b

        j_ab = jaccard(ab_cons_a, ab_cons_b)       # 两个一致对相似度
        j_mis_a = jaccard(ab_mis, ab_cons_a)       # 与共享视觉的对
        j_mis_b = jaccard(ab_mis, ab_cons_b)       # 与共享声学的对

        # 主导判断：不一致对与谁更近？
        diff = j_mis_a - j_mis_b
        if diff > 0.10:
            dom = "视觉"
            vis_dominant += 1
        elif diff < -0.10:
            dom = "声学"
            aud_dominant += 1
        else:
            dom = "均衡"
            balanced += 1
        n_pairs += 1

        print(f"{f'({a},{b})':<10}"
              f"{jaccard(v_a, v_b):<8.3f}"
              f"{jaccard(au_a, au_b):<8.3f}"
              f"{len(ab_cons_a):<7}"
              f"{len(ab_cons_b):<7}"
              f"{j_ab:<8.3f}"
              f"{j_mis_a:<9.3f}"
              f"{j_mis_b:<9.3f}"
              f"{dom}")

    print(f"\n=== 跨模态冲突处理汇总（{n_pairs} 对）===")
    print(f"  视觉主导: {vis_dominant}/{n_pairs}")
    print(f"  声学主导: {aud_dominant}/{n_pairs}")
    print(f"  均衡整合: {balanced}/{n_pairs}")
    if n_pairs:
        print(f"  → 不一致对与共享视觉的一致对更近 = 视觉主导（预期：视觉区分度高）")


if __name__ == "__main__":
    main()
