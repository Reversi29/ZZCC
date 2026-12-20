#!/usr/bin/env python3
"""跨模态增强验证（第3项）。

双模态 vs 单模态感知增益：
- 双模态（视觉+声学）概念区激活是否 > 单视觉 / 单声学
- 增益 = 双模态新增概念 / 单模态基线
- 互补性：双模态激活 = 视觉 ∪ 声学 的并集占比（越接近并集越好）

若跨模态整合有效，双模态应激活更丰富的概念表征（感知增益），
且双模态激活 ≈ 视觉 ∪ 声学（互补整合，非单模态主导）。
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np

CONCEPT_ZONE = (220, 500)


def load_mnist():
    mnist_dir = "data/datasets/mnist_raw"
    imgs_path = os.path.join(mnist_dir, "t10k-images-idx3-ubyte")
    labs_path = os.path.join(mnist_dir, "t10k-labels-idx1-ubyte")
    with open(imgs_path, "rb") as f:
        f.read(16)
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(-1, 28, 28) / 255.0
    with open(labs_path, "rb") as f:
        f.read(8)
        labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def visual_temporal_from_mnist(img, n_frames=16):
    """MNIST 图 → 扫视时序（完整 8×8 空间直方图）。"""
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


def main():
    from services.brain.snn_region import SNNRegion
    from models.brain import NeuralSignal

    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme()
    region._has_etymology()

    imgs, labs = load_mnist()
    pinyin = ('ling', 'yi', 'er', 'san', 'si', 'wu', 'liu', 'qi', 'ba', 'jiu')

    print(f"{'数字':<4}{'视觉':<6}{'声学':<6}{'双模态':<6}{'并集':<6}{'交集':<6}{'增益%':<8}{'互补%':<8}")
    gains = []
    complements = []
    for digit in range(10):
        idx = np.where(labs == digit)[0][0]
        img = imgs[idx]
        vt = visual_temporal_from_mnist(img)
        wav_path = f"/tmp/xmod_speakers/Sinji_{digit}.wav"
        if not os.path.exists(wav_path):
            continue
        from services.brain.acoustic import load_pcm, extract_mfcc, extract_f0
        samples, sr = load_pcm(wav_path)
        mfcc_frames = extract_mfcc(samples, sr)
        f0_frames = extract_f0(samples, sr)
        if not mfcc_frames:
            continue

        results = {}
        for modality, payload in [
            ("vis", {'_visual_scan_temporal': vt}),
            ("aud", {'audio_mfcc': mfcc_frames, 'audio_f0': f0_frames, 'text': pinyin[digit]}),
            ("both", {'_visual_scan_temporal': vt, 'audio_mfcc': mfcc_frames, 'audio_f0': f0_frames, 'text': pinyin[digit]}),
        ]:
            region._last_visual_temporal = None
            region._last_acoustic_temporal = None
            sig = NeuralSignal(type='query', payload=payload)
            nids = region._encode_signal(sig)
            merged = region._merged_temporal()
            _, _, _, act = region.snn.step_with_learning(nids, 2.0, temporal_weights=merged)
            active = set()
            for frame in (act or []):
                if isinstance(frame, dict) and 'active' in frame:
                    active.update(frame['active'])
            results[modality] = {n for n in active if CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]}

        c_vis, c_aud, c_both = results['vis'], results['aud'], results['both']
        union = c_vis | c_aud
        inter = c_vis & c_aud
        # 增益：双模态比单模态基线（max(vis,aud)）新增的概念
        base = max(len(c_vis), len(c_aud))
        gain = (len(c_both) - base) / base * 100 if base > 0 else 0
        # 互补：双模态占视觉∪声学的比例（1=完全整合并集）
        complement = len(c_both & union) / len(union) if union else 0
        gains.append(gain)
        complements.append(complement)
        print(f"{digit:<4}{len(c_vis):<6}{len(c_aud):<6}{len(c_both):<6}"
              f"{len(union):<6}{len(inter):<6}{gain:<8.1f}{complement:<8.2f}")

    print(f"\n=== 跨模态增强汇总 ===")
    print(f"平均增益: {np.mean(gains):.1f}%")
    print(f"平均互补度: {np.mean(complements):.2f}（1=双模态=视觉∪声学完整整合）")
    print(f"互补度 > 0.9 的数字占比: {sum(1 for c in complements if c > 0.9)/len(complements)*100:.0f}%")
    print(f"正向增益的数字占比: {sum(1 for g in gains if g > 0)/len(gains)*100:.0f}%")


if __name__ == "__main__":
    main()
