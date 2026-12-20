#!/usr/bin/env python3
"""隐藏层选择性阈值实验（攻破 0.968 扩散饱和）。

诊断：隐藏层 exc（40-199）阈值几乎统一（1.0:87, 1.2:14），gain 全 1.0。
→ 隐藏层无选择性，对概念输入广泛放电。

实验：给隐藏层差异化阈值（按概念输入连接加权），看跨数字区分度。
假设：差异化阈值 → 只有"匹配"概念组合才触发放电 → 区分度提升。

方法：
1. 对每个隐藏层神经元，计算其概念区输入连接权重和 → 设定差异化阈值
2. 对比：baseline（统一 1.0）vs 差异化阈值（按连接权重缩放）
3. 特征用 centroid_seq（最佳），看概念区/隐藏层/输出层余弦

注意：不改生产代码，运行时 monkeypatch 阈值。健康度后续用 snn_health 验证。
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

    zones = {"概念区 220-499": (220, 500), "隐藏层 40-199": (40, 200), "输出层 32-2957": (32, 2958)}

    # ── 计算差异化阈值：每个隐藏层神经元的输入连接权重和 ──
    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme(); region._has_etymology()

    hids = [n.id for n in region.snn.neurons if 40 <= n.id <= 199 and n.neuron_type.value == "exc"]
    # 概念区输入权重和（隐藏层从概念区收到的连接）
    concept_in_sum = {}
    for hid in hids:
        total = 0.0
        for src, o2 in region.snn.in_edges.get(hid, {}).items():
            total += abs(o2.weight)
        concept_in_sum[hid] = total

    ws = list(concept_in_sum.values())
    print(f"隐藏层 {len(hids)} 个，概念区输入权重和: min={min(ws):.3f} max={max(ws):.3f} mean={np.mean(ws):.3f}")
    # 归一化差异化阈值：阈值 = 1.0 + 0.5 * (norm - mean_norm) 之类
    w_arr = np.array(ws)
    w_norm = (w_arr - w_arr.mean()) / (w_arr.std() + 1e-9)

    def apply_thresholds(r, scale):
        """差异化阈值：threshold = 1.0 * (1 + scale * w_norm_clipped)。"""
        saved = {}
        for i, hid in enumerate(hids):
            saved[hid] = r.snn.neurons[hid].threshold
            # 阈值围绕 1.0，按输入权重和差异缩放
            delta = scale * np.clip(w_norm[i], -2, 2)
            r.snn.neurons[hid].threshold = max(0.3, 1.0 + delta)
        return saved

    def restore(r, saved):
        for hid, t in saved.items():
            r.snn.neurons[hid].threshold = t

    # ── 对比实验 ──
    print(f"\n{'配置':<20}{'层':<18}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'激活数':<10}")
    configs = [("baseline 统一1.0", 0.0), ("差异化 s=0.3", 0.3), ("差异化 s=0.5", 0.5), ("差异化 s=0.8", 0.8)]

    for cname, scale in configs:
        r = SNNRegion()
        r.auto_save = False
        r._has_phoneme(); r._has_etymology()
        saved = apply_thresholds(r, scale)
        for zname, zone in zones.items():
            acts = {}
            for digit in range(10):
                idx = np.where(labs == digit)[0][0]
                active = inject(r, centroid_seq(imgs[idx]))
                acts[digit] = {n for n in active if zone[0] <= n < zone[1]}
            jac, cs = score_acts(acts)
            counts = [len(s) for s in acts.values()]
            print(f"{cname:<20}{zname:<18}{jac:<18.3f}{cs:<15.3f}{min(counts)}-{max(counts)}")
        restore(r, saved)


if __name__ == "__main__":
    main()