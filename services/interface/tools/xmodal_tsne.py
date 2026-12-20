#!/usr/bin/env python3
"""跨模态概念区激活 t-SNE 可视化（第2项）。

视觉/声学/双模态三路注入 MNIST 数字 → 概念区激活向量 → t-SNE 降维
→ 散点图。若跨模态无感映射成立，同数字的视觉/声学点应聚类接近。

输出：/tmp/xmod_tsne/tsne_crossmodal.png
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np

CONCEPT_ZONE = (220, 500)


def jaccard(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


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
    # 检查 sklearn tsne
    try:
        from sklearn.manifold import TSNE
    except ImportError:
        print("sklearn 不可用，用随机投影替代")
        TSNE = None

    from services.brain.snn_region import SNNRegion
    from models.brain import NeuralSignal

    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme()
    region._has_etymology()

    imgs, labs = load_mnist()
    pinyin = ('ling', 'yi', 'er', 'san', 'si', 'wu', 'liu', 'qi', 'ba', 'jiu')

    # 收集三路激活向量
    all_vecs = []       # 概念区激活向量（固定维度）
    all_labels = []     # (digit, modality)
    concept_union = set()

    # 先收集所有概念通道（保证向量维度一致）
    from services.brain.snn_region import _CONCEPT_NEURON_BASE, _CONCEPT_RELAY_BASE
    # 概念通道 nid 范围 220-499
    concept_ids = list(range(220, 500))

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

        # 三路注入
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
            vec = np.array([1.0 if (n in active and CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]) else 0.0
                           for n in concept_ids])
            all_vecs.append(vec)
            all_labels.append((digit, modality))

    all_vecs = np.array(all_vecs)
    n = len(all_vecs)
    print(f"样本数: {n}（{n//3} 数字 × 3 模态）")

    # 降维
    if TSNE is not None and n >= 5:
        tsne = TSNE(n_components=2, random_state=42, perplexity=min(30, max(5, n // 4)))
        coords = tsne.fit_transform(all_vecs)
    else:
        # 随机投影兜底
        rng = np.random.default_rng(42)
        proj = rng.normal(size=(all_vecs.shape[1], 2))
        coords = all_vecs @ proj

    # 画图
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    # 中文字体：STHeiti（macOS 系统字体）
    from matplotlib import font_manager
    _font_candidates = [
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
    ]
    for _fp in _font_candidates:
        if os.path.exists(_fp):
            font_manager.fontManager.addfont(_fp)
            _fname = font_manager.FontProperties(fname=_fp).get_name()
            plt.rcParams["font.sans-serif"] = [_fname]
            plt.rcParams["font.family"] = "sans-serif"
            break
    plt.rcParams["axes.unicode_minus"] = False

    colors = {"vis": "blue", "aud": "red", "both": "green"}
    markers = {"vis": "o", "aud": "s", "both": "^"}

    fig, ax = plt.subplots(figsize=(10, 8))
    for i, (digit, modality) in enumerate(all_labels):
        x, y = coords[i]
        ax.scatter(x, y, c=colors[modality], marker=markers[modality],
                   s=80, alpha=0.7, edgecolors="black", linewidth=0.5)
        # 标注数字（双模态最明显）
        if modality == "both":
            ax.annotate(str(digit), (x, y), fontsize=8, alpha=0.8)

    # 图例
    from matplotlib.lines import Line2D
    legend = [Line2D([0], [0], color="blue", marker="o", ls="", label="视觉"),
              Line2D([0], [0], color="red", marker="s", ls="", label="声学"),
              Line2D([0], [0], color="green", marker="^", ls="", label="双模态")]
    ax.legend(handles=legend, loc="best")
    ax.set_title("跨模态概念区激活 t-SNE（同数字聚近=无感映射）")
    ax.set_xlabel("t-SNE 1")
    ax.set_ylabel("t-SNE 2")
    ax.grid(alpha=0.3)

    os.makedirs("/tmp/xmod_tsne", exist_ok=True)
    out = "/tmp/xmod_tsne/tsne_crossmodal.png"
    plt.tight_layout()
    plt.savefig(out, dpi=150)
    print(f"图已保存: {out}")

    # 统计：同数字三模态的平均成对距离 vs 异数字
    same_dist = []
    diff_dist = []
    for i in range(n):
        for j in range(i + 1, n):
            d = np.linalg.norm(coords[i] - coords[j])
            if all_labels[i][0] == all_labels[j][0]:
                same_dist.append(d)
            else:
                diff_dist.append(d)
    print(f"同数字平均距离: {np.mean(same_dist):.3f} (n={len(same_dist)})")
    print(f"异数字平均距离: {np.mean(diff_dist):.3f} (n={len(diff_dist)})")
    print(f"同/异比: {np.mean(same_dist)/np.mean(diff_dist):.3f}（<1 表示同数字更近）")


if __name__ == "__main__":
    main()
