#!/usr/bin/env python3
"""真实音频跨模态整合验证（第1项）。

用 say 生成的数字 0-9 TTS 语音（真实共振峰/音色），提取 MFCC 喂 SNN
声学管线（含声学→概念通道映射），与视觉（MNIST 数字图扫视时序）
对比概念区激活 Jaccard。

验证目标：
1. 真实音频（非合成 MFCC）能否经声学→概念映射到达概念区
2. 真实语音数字 vs 视觉数字 概念区是否汇聚（Jaccard 高）
"""
import sys, os, math
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np
from services.brain.snn_region import SNNRegion
from services.brain.acoustic import load_pcm, extract_mfcc

CONCEPT_ZONE = (220, 500)


def jaccard(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def visual_temporal_from_mnist(img, n_frames=16):
    """MNIST 28x28 图 → 扫视时序（视觉概念通道）。"""
    # 把 28x28 缩放/映射到概念名（模拟扫视逐窗口概念序列）
    # 简单：按行/列区域生成空间概念
    concepts = []
    for fr in range(n_frames):
        # 逐帧扫视不同区域，生成 spatial_bin 概念
        row = (fr * 28) // n_frames
        # 该行有非零像素的区域
        active_cols = np.where(img[row] > 0.5)[0]
        if len(active_cols) > 0:
            # 取该行像素质心对应的空间 bin
            centroid = int(active_cols.mean() * 8 / 28)
            concepts.append({f"spatial_bin_{centroid}": 0.8})
        else:
            concepts.append({})
    return concepts


def acoustic_temporal_from_wav(wav_path):
    """真实 wav → MFCC 帧序列（声学管线输入格式）。"""
    samples, sr = load_pcm(wav_path)
    mfcc_frames = extract_mfcc(samples, sr)
    return mfcc_frames


def main():
    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme()
    region._has_etymology()

    # 加载 MNIST 测试集（视觉载体）
    mnist_dir = "data/datasets/mnist_raw"
    imgs_path = os.path.join(mnist_dir, "t10k-images-idx3-ubyte")
    labs_path = os.path.join(mnist_dir, "t10k-labels-idx1-ubyte")
    if not os.path.exists(imgs_path):
        print("MNIST 不可用，跳过视觉载体")
        return
    with open(imgs_path, "rb") as f:
        f.read(16)
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(-1, 28, 28) / 255.0
    with open(labs_path, "rb") as f:
        f.read(8)
        labs = np.frombuffer(f.read(), dtype=np.uint8)

    # 每个数字 1 个样本（视觉）+ 1 个 wav（声学）
    pinyin = ('ling', 'yi', 'er', 'san', 'si', 'wu', 'liu', 'qi', 'ba', 'jiu')
    results = []
    for digit in range(10):
        # 视觉
        idx = np.where(labs == digit)[0][0]
        img = imgs[idx]
        vt = visual_temporal_from_mnist(img)

        # 声学（真实 TTS wav）
        wav_path = f"/tmp/xmod_audio/digit_{digit}.wav"
        if not os.path.exists(wav_path):
            print(f"  digit_{digit}.wav 缺失，跳过")
            continue
        mfcc_frames = acoustic_temporal_from_wav(wav_path)
        if not mfcc_frames:
            print(f"  digit_{digit}: MFCC 提取失败")
            continue

        # 注入：视觉路
        from models.brain import NeuralSignal
        region._last_visual_temporal = None
        region._last_acoustic_temporal = None
        sig_vis = NeuralSignal(type='query', payload={'_visual_scan_temporal': vt})
        nids_vis = region._encode_signal(sig_vis)
        merged_vis = region._merged_temporal()
        out_vis, _, _, act_vis = region.snn.step_with_learning(nids_vis, 2.0, temporal_weights=merged_vis)
        c_vis = set()
        for frame in (act_vis or []):
            if isinstance(frame, dict) and 'active' in frame:
                c_vis.update(frame['active'])
        c_vis = {n for n in c_vis if CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]}

        # 注入：声学路（真实 MFCC + 拼音 text 触发管线）
        region._last_visual_temporal = None
        region._last_acoustic_temporal = None
        sig_aud = NeuralSignal(type='query', payload={'audio_mfcc': mfcc_frames, 'text': pinyin[digit]})
        nids_aud = region._encode_signal(sig_aud)
        merged_aud = region._merged_temporal()
        out_aud, _, _, act_aud = region.snn.step_with_learning(nids_aud, 2.0, temporal_weights=merged_aud)
        c_aud = set()
        for frame in (act_aud or []):
            if isinstance(frame, dict) and 'active' in frame:
                c_aud.update(frame['active'])
        c_aud = {n for n in c_aud if CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]}

        jac = jaccard(c_vis, c_aud)
        results.append((digit, len(c_vis), len(c_aud), jac))
        print(f"  数字 {digit}: 视觉概念 {len(c_vis)} 声学概念 {len(c_aud)} Jaccard={jac:.3f}")

    if results:
        avg = sum(r[3] for r in results) / len(results)
        print(f"\n=== 真实音频跨模态 ===")
        print(f"平均 Jaccard: {avg:.3f}")
        print(f"声学概念区平均激活: {sum(r[2] for r in results)/len(results):.1f}")
        print(f"Jaccard > 0.5 的比例: {sum(1 for r in results if r[3]>0.5)/len(results)*100:.0f}%")


if __name__ == "__main__":
    main()
