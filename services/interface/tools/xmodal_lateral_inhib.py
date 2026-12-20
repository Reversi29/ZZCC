#!/usr/bin/env python3
"""输出侧侧抑制实验（Winner-Take-All）。

现状诊断：
- 输出层 output 类型 906 个（32-2957）
- 负权重边仅 36 个（0.23%）——几乎没有侧抑制
- 已有稀疏侧抑制模式：29/30/31→输出层 w=-0.3、257→268-275 w=-1.5
- 输出层放电 167-257（广泛），无竞争压制

实验：对高频放电输出组加局部 WTA 侧抑制（每神经元抑制相邻 k 个竞争者）
，看输出层余弦是否下降（区分度改善）。

对比三强度：w=-0.3/-0.5/-0.7。特征用 centroid_seq（最佳）+ hist_8x8（基线）。
不改生产代码，推理前注入侧抑制边。
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np
from collections import Counter


def load_mnist():
    d = "data/datasets/mnist_raw"
    with open(os.path.join(d, "t10k-images-idx3-ubyte"), "rb") as f:
        f.read(16); imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(-1, 28, 28) / 255.0
    with open(os.path.join(d, "t10k-labels-idx1-ubyte"), "rb") as f:
        f.read(8); labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def hist_8x8(img, n_frames=16):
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


def centroid_seq(img, n_frames=16):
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


def score_acts(acts):
    fps = {d: {n: 1 for n in s} for d, s in acts.items()}
    js = [jaccard(acts[i], acts[j]) for i in range(10) for j in range(i)]
    cs = [cos(fps[i], fps[j]) for i in range(10) for j in range(i)]
    return float(np.mean(js)), float(np.mean(cs))


def main():
    from services.brain.snn_region import SNNRegion

    imgs, labs = load_mnist()

    # ── 步骤1：诊断放电集中在哪些输出 nid ──
    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme(); region._has_etymology()

    outs = [n.id for n in region.snn.neurons if n.neuron_type.value == "output"]
    out_set = set(outs)
    fire_counter = Counter()
    for digit in range(10):
        idx = np.where(labs == digit)[0][0]
        active = inject(region, centroid_seq(imgs[idx]))
        for n in active:
            if n in out_set:
                fire_counter[n] += 1
    top = fire_counter.most_common(20)
    print("=== 步骤1：输出层放电 nid 分布 top20 ===")
    print(f"  {top}")
    print(f"  放电总输出数: {len(fire_counter)} 个（共 {len(outs)} 输出）")

    # 选高频放电组（nid < 200 的决策核心输出）
    hot = sorted([n for n in fire_counter if n < 200])
    print(f"  高频放电组 (nid<200): {len(hot)} 个 → {hot[:20]}")

    # ── 步骤2：baseline vs 侧抑制 ──
    def run_config(inhib_weight, k):
        """k=每个神经元抑制相邻几个竞争者。"""
        r = SNNRegion()
        r.auto_save = False
        r._has_phoneme(); r._has_etymology()
        if inhib_weight < 0:
            # 对 hot 组内加局部 WTA 侧抑制
            n_add = 0
            for i, src in enumerate(hot):
                for j in range(1, min(k + 1, len(hot))):
                    tgt = hot[(i + j) % len(hot)]
                    if tgt != src and tgt in out_set:
                        if src not in r.snn.out_edges or tgt not in r.snn.out_edges.get(src, {}):
                            r.snn.connect(src, tgt, weight=inhib_weight, step=1)
                            n_add += 1
            # 注意：侧抑制应双向，但 WTA 单向已足够（相互抑制靠多对）
        acts = {}
        for digit in range(10):
            idx = np.where(labs == digit)[0][0]
            active = inject(r, centroid_seq(imgs[idx]))
            acts[digit] = {n for n in active if n in out_set}
        jac, cs = score_acts(acts)
        counts = [len(s) for s in acts.values()]
        return jac, cs, (min(counts), max(counts)), n_add if inhib_weight < 0 else 0

    print("\n=== 步骤2：baseline vs 侧抑制（centroid_seq 特征，输出层余弦）===")
    print(f"{'配置':<22}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'输出激活数':<12}{'新增负边':<10}")
    for iw, k in [(0, 0), (-0.3, 3), (-0.5, 3), (-0.7, 3), (-0.5, 5)]:
        label = "baseline" if iw == 0 else f"侧抑制 w={iw} k={k}"
        jac, cs, rng, n_add = run_config(iw, k)
        print(f"{label:<22}{jac:<18.3f}{cs:<15.3f}{rng[0]}-{rng[1]:<8}{n_add:<10}")

    # ── 步骤3：hist_8x8 基线对比（确认 centroid_seq 优势保留）──
    print("\n=== 步骤3：hist_8x8 基线 vs centroid_seq 基线（确认特征优势）===")
    for fname, fn in [("hist_8x8", hist_8x8), ("centroid_seq", centroid_seq)]:
        r = SNNRegion()
        r.auto_save = False
        r._has_phoneme(); r._has_etymology()
        acts = {}
        for digit in range(10):
            idx = np.where(labs == digit)[0][0]
            active = inject(r, fn(imgs[idx]))
            acts[digit] = {n for n in active if n in out_set}
        jac, cs = score_acts(acts)
        counts = [len(s) for s in acts.values()]
        print(f"  {fname:<14} 输出层余弦={cs:.3f} Jaccard={jac:.3f} 激活数={min(counts)}-{max(counts)}")


if __name__ == "__main__":
    main()