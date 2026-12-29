#!/usr/bin/env python3
"""架构级改造：打破中继→隐藏层枢纽共享。

诊断：中继→隐藏层目标大量重叠——100,101,119,147,151,159,184 几乎
出现在所有中继目标里。所有概念信号汇聚到这些"枢纽隐藏层"，然后扩散。
→ 饱和的真正原因。

改造：让不同中继连**不重叠**的隐藏层（每个中继专属一组隐藏层），
打破枢纽共享。

对比：
- baseline（当前重叠连接）
- 不重叠（每个中继连专属隐藏层组，互不重叠）
- 半重叠（每个中继连专属 + 共享少量枢纽）

指标：跨数字余弦（概念区/隐藏层/输出层）。
"""
import sys, os
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
os.chdir("/Users/mac/ZZCC/services/interface")

import numpy as np
from collections import defaultdict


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


def _cut(region, src, tgt):
    """断开 src→tgt（同时删 out_edges 与 in_edges，避免 step 遍历残留）。"""
    outs = region.snn.out_edges.get(src)
    if outs and tgt in outs:
        del outs[tgt]
    ins = region.snn.in_edges.get(tgt)
    if ins and src in ins:
        del ins[src]


def apply_relay_targets(region, mode):
    """改造中继→隐藏层连接。

    mode:
      'nonoverlap': 每个中继连专属隐藏层组（互不重叠）
      'halfoverlap': 每个中继连专属 + 共享 2 枢纽
    """
    # 动态区 exc（42-199）
    dyn_exc = [n.id for n in region.snn.neurons if 42 <= n.id <= 199 and n.neuron_type.value == "exc"]
    if mode == 'nonoverlap':
        # 10 个中继，每组专属 5 个（不重叠）
        n_relays = 10
        group_size = 5
        _relays = sorted(region._concept_relay_ids)[:n_relays]   # 2026-12-29 A：真实中继集合
        for i, rid in enumerate(_relays):
            start = (i * group_size) % len(dyn_exc)
            targets = []
            for j in range(group_size):
                t = dyn_exc[(start + j * 7) % len(dyn_exc)]
                if t not in targets:
                    targets.append(t)
            # 断开该中继现有所有隐藏层目标，重建专属组
            for tgt in list(region.snn.out_edges.get(rid, {}).keys()):
                if 40 <= tgt <= 199:
                    _cut(region, rid, tgt)
            for t in targets:
                region.snn.connect(rid, t, weight=0.25, step=1)
    elif mode == 'halfoverlap':
        shared = [147, 159]  # 2 枢纽共享
        for i, rid in enumerate(sorted(region._concept_relay_ids)[:10]):
            for tgt in list(region.snn.out_edges.get(rid, {}).keys()):
                if 40 <= tgt <= 199 and tgt not in shared:
                    _cut(region, rid, tgt)
            # 保留共享枢纽 + 加 3 个专属
            start = (i * 3) % len(dyn_exc)
            for j in range(3):
                t = dyn_exc[(start + j * 7) % len(dyn_exc)]
                if t not in shared and 40 <= t <= 199:
                    region.snn.connect(rid, t, weight=0.25, step=1)


def main():
    from services.brain.snn_region import SNNRegion

    imgs, labs = load_mnist()
    zones = {"概念区 220-499": (220, 500), "隐藏层 40-199": (40, 200), "输出层 32-2957": (32, 2958)}

    print(f"{'配置':<20}{'层':<18}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'激活数':<10}")
    for mode in ['baseline', 'nonoverlap', 'halfoverlap']:
        r = SNNRegion()
        r.auto_save = False
        r._has_phoneme(); r._has_etymology()
        if mode != 'baseline':
            apply_relay_targets(r, mode)
        for zname, zone in zones.items():
            acts = {}
            for digit in range(10):
                idx = np.where(labs == digit)[0][0]
                active = inject(r, centroid_seq(imgs[idx]))
                acts[digit] = {n for n in active if zone[0] <= n < zone[1]}
            jac, cs = score_acts(acts)
            counts = [len(s) for s in acts.values()]
            print(f"{mode:<20}{zname:<18}{jac:<18.3f}{cs:<15.3f}{min(counts)}-{max(counts)}")


if __name__ == "__main__":
    main()