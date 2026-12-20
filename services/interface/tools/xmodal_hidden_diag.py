#!/usr/bin/env python3
"""饱和重新诊断：概念区 vs 隐藏层 vs 输出层的跨数字区分度对比。

饱和根因定位：扩展实验被推翻（已有差异化连接）。真正待解是「跨数字余弦 0.955」。
本脚本对比三层激活的跨数字区分度：
- 概念区 220-499（280 个）：_ensure_concept_channel 注册的概念输入
- 隐藏层 40-199（160 个）：动态区 EXCITATORY，中继的目标
- 输出层（output 类型）：最终决策

判定：若隐藏层余弦远低于概念区 → 饱和在概念区，隐藏层有区分度但未被读出；
若隐藏层同样饱和 → 饱和在网络收敛层，需改结构。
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


def cos(a, b):
    ka, kb = set(a), set(b)
    inter = ka & kb
    if not ka or not kb:
        return 1.0
    num = sum(a[k] * b[k] for k in inter)
    da = sum(x * x for x in a.values())
    db = sum(x * x for x in b.values())
    return num / ((da ** 0.5) * (db ** 0.5) + 1e-9)


def jaccard(a, b):
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def inject(region, imgs, labs, zone):
    """视觉注入，返回各数字在指定 nid 区间的激活集合。"""
    from models.brain import NeuralSignal
    lo, hi = zone
    acts = {}
    for digit in range(10):
        idx = np.where(labs == digit)[0][0]
        vt = visual_temporal_from_mnist(imgs[idx])
        region._last_visual_temporal = None
        region._last_acoustic_temporal = None
        sig = NeuralSignal(type='query', payload={'_visual_scan_temporal': vt})
        nids = region._encode_signal(sig)
        merged = region._merged_temporal()
        _, _, _, act = region.snn.step_with_learning(nids, 2.0, temporal_weights=merged)
        active = set()
        for frame in (act or []):
            if isinstance(frame, dict) and 'active' in frame:
                active.update(frame['active'])
        acts[digit] = {n for n in active if lo <= n < hi}
    return acts


def score(acts):
    fps = {d: {n: 1 for n in s} for d, s in acts.items()}
    js = [jaccard(acts[i], acts[j]) for i in range(10) for j in range(i)]
    cs = [cos(fps[i], fps[j]) for i in range(10) for j in range(i)]
    return float(np.mean(js)), float(np.mean(cs)), [len(s) for s in acts.values()]


def main():
    from services.brain.snn_region import SNNRegion

    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme(); region._has_etymology()

    # 输出层 nid
    out_nids = [n.id for n in region.snn.neurons if n.neuron_type.value == "output"]
    out_lo, out_hi = (min(out_nids), max(out_nids) + 1) if out_nids else (100, 200)

    zones = {
        "概念区 220-499": (220, 500),
        "隐藏层 40-199": (40, 200),
        f"输出层 {out_lo}-{out_hi}": (out_lo, out_hi),
        "输入层 0-39": (0, 40),
    }

    imgs, labs = load_mnist()
    print(f"{'层':<24}{'跨数字Jaccard':<18}{'跨数字余弦':<15}{'激活数范围':<12}")
    for name, zone in zones.items():
        acts = inject(region, imgs, labs, zone)
        jac, cs, counts = score(acts)
        print(f"{name:<24}{jac:<18.3f}{cs:<15.3f}{min(counts)}-{max(counts)}")


if __name__ == "__main__":
    main()