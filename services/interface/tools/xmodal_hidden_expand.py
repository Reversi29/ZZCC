#!/usr/bin/env python3
"""概念中继隐藏层目标扩展对比实验。

目的：验证「概念区激活饱和」是否因 _RELAY_HIDDEN_TARGETS 仅 5 个（17,18,20,21,26）
导致。扩展后不同概念在隐藏层应有更多样激活模式，表征区分度（视觉余弦）应下降。

护栏：snn_health 静态健康度 + 推理漂移。健康退化即拒绝扩展。

对比配置：
- baseline: (17, 18, 20, 21, 26)           当前精调 5 个
- extended: baseline + 动态区 EXCITATORY 子集（按 nid 哈希选，差异化连接）

输出：各配置的 健康度 + 视觉跨数字余弦（越低越能区分）。
"""
import sys, os, json
sys.path.insert(0, "/Users/mac/ZZCC/services/interface")
sys.path.insert(0, "/Users/mac/ZZCC/services")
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


def concept_acts(region, imgs, labs, n_digits=10):
    """视觉注入，返回每个数字的概念区激活集合。"""
    from models.brain import NeuralSignal
    acts = {}
    for digit in range(n_digits):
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
        acts[digit] = {n for n in active if 220 <= n < 500}
    return acts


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


def visual_cross_digit_score(acts):
    """视觉跨数字区分度：平均 Jaccard（越低越能区分）+ 平均余弦。"""
    # 用激活计数向量算余弦
    fps = {}
    for d, s in acts.items():
        fps[d] = {n: 1 for n in s}
    js, cs = [], []
    for i in range(10):
        for j in range(i):
            js.append(jaccard(acts[i], acts[j]))
            cs.append(cos(fps[i], fps[j]))
    return float(np.mean(js)), float(np.mean(cs))


def main():
    from services.brain.snn_region import SNNRegion, _RELAY_HIDDEN_TARGETS, _CONCEPT_RELAY_BASE
    import services.brain.snn_region as sr
    from tools.snn_health import static_health, is_static_healthy
    imgs, labs = load_mnist()

    print(f"基线 _RELAY_HIDDEN_TARGETS = {tuple(_RELAY_HIDDEN_TARGETS)}")

    # 动态区 40-199 EXCITATORY 作为扩展候选
    region0 = SNNRegion()
    region0.auto_save = False
    region0._has_phoneme()
    region0._has_etymology()
    dyn_exc = []
    for n in region0.snn.neurons:
        if 40 <= n.id <= 199 and n.neuron_type.value == "exc":
            dyn_exc.append(n.id)
    print(f"动态区 EXCITATORY 候选: {len(dyn_exc)} 个（{dyn_exc[0]}-{dyn_exc[-1]}）")

    results = {}

    # ── baseline ──
    region = SNNRegion()
    region.auto_save = False
    region._has_phoneme(); region._has_etymology()
    acts = concept_acts(region, imgs, labs)
    jac_avg, cos_avg = visual_cross_digit_score(acts)
    results["baseline"] = {"jaccard": jac_avg, "cos": cos_avg,
                           "targets": len(_RELAY_HIDDEN_TARGETS)}
    print(f"\n[baseline] 隐藏层目标 {len(_RELAY_HIDDEN_TARGETS)} 个")
    print(f"  视觉跨数字 Jaccard={jac_avg:.3f} 余弦={cos_avg:.3f}")
    print(f"  激活数 {[len(acts[d]) for d in range(10)]}")

    # ── extended：按 nid 哈希差异化选隐藏层目标 ──
    # 概念 nid 220-499 → 中继 230+。按 (nid-220) 选动态区子集，差异化连接。
    # 不改模块常量 _RELAY_HIDDEN_TARGETS（避免污染），而是 patch
    # _ensure_concept_channel 用差异化目标。
    n_extra = 3  # 每个概念额外连 3 个动态区目标

    def extended_targets_for(concept_nid):
        base = list(_RELAY_HIDDEN_TARGETS)
        key = concept_nid - 220
        extra = [dyn_exc[(key * 7 + k * 11) % len(dyn_exc)] for k in range(n_extra)]
        return tuple(base + extra)

    orig_ensure = SNNRegion._ensure_concept_channel

    def patched_ensure(self, concept):
        r = orig_ensure(self, concept)
        if r is not None:
            # 重连中继→差异化隐藏层
            relay_nid = self._concept_relay_nid(r)   # 2026-12-29 A：尾部动态中继
            targets = extended_targets_for(r)
            # 清掉已有中继出边（避免重复），重连
            self.snn.out_edges[relay_nid] = {}
            self.snn.in_edges[relay_nid] = {}
            for hid in targets:
                if hid < self.snn.num_neurons:
                    self.snn.connect(relay_nid, hid, weight=0.25, step=1)
        return r

    SNNRegion._ensure_concept_channel = patched_ensure
    region2 = SNNRegion()
    region2.auto_save = False
    region2._has_phoneme(); region2._has_etymology()
    acts2 = concept_acts(region2, imgs, labs)
    jac_avg2, cos_avg2 = visual_cross_digit_score(acts2)
    results["extended"] = {"jaccard": jac_avg2, "cos": cos_avg2,
                           "targets": len(_RELAY_HIDDEN_TARGETS) + n_extra}
    print(f"\n[extended] 隐藏层目标 {len(_RELAY_HIDDEN_TARGETS) + n_extra} 个/概念（差异化）")
    print(f"  视觉跨数字 Jaccard={jac_avg2:.3f} 余弦={cos_avg2:.3f}")
    print(f"  激活数 {[len(acts2[d]) for d in range(10)]}")

    # ── 健康度对比 ──
    print(f"\n=== 健康度护栏 ===")
    for name, reg in [("baseline", region), ("extended", region2)]:
        net = reg.snn.to_dict()
        h = static_health(net)
        print(f"  [{name}] neurons={h['neurons']} edges={h['edges']} "
              f"sat={h['saturated_ratio']} dead={h['dead_ratio']} "
              f"wmean={h['weight_mean']} healthy={is_static_healthy(h)}")

    print(f"\n=== 对比汇总 ===")
    print(f"{'配置':<10}{'隐藏层目标':<12}{'跨数字Jaccard':<18}{'跨数字余弦':<15}")
    for name, r in results.items():
        print(f"{name:<10}{r['targets']:<12}{r['jaccard']:<18.3f}{r['cos']:<15.3f}")


if __name__ == "__main__":
    main()