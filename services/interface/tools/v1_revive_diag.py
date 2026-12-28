#!/usr/bin/env python3
"""V1 感知层复活诊断（诊断脚本，不改代码、不写盘）。

目的：回答「V1（5000-5999）为什么在生产推理里几乎不放电」的四问：
  1. V1 入边来源/权重分布（离线 JSON 统计）
  2. V1 阈值/衰减 vs body/output 对比（离线 JSON 统计）
  3. V1 注入点代码路径（grep 结果，见报告）
  4. 运行时：正确 API（step_with_learning weights=/sustain_weights=）注入
     V1 后，V1 能否放电、能否传到 v2_concept（6000-6051）

用法：
  cd /Users/mac/ZZCC/services/interface
  BRAIN_CONFIG_DIR=/tmp/v1diag BRAIN_PROBE_READONLY=1 \
    python3 tools/v1_revive_diag.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..')))

import services.brain.snn_region as _sr  # noqa: E402

V1_LO, V1_HI = 5000, 5999
V2C_LO, V2C_HI = 6000, 6051

ZONES = {
    "core": (0, 199),
    "body": (200, 4999),
    "v1": (5000, 5999),
    "v2_concept": (6000, 6051),
    "v2_free": (6052, 6999),
    "output": (7000, 10 ** 9),
}


def zone_of(nid: int) -> str:
    for z, (lo, hi) in ZONES.items():
        if lo <= nid <= hi:
            return z
    return "other"


def fire_diff(region, inputs):
    """跑一次 10 步推理，返回各区新放电神经元集合（fire_count 差分）。"""
    snn = region.snn
    before = {n.id: n.fire_count for n in snn.neurons}
    snn.step_with_learning([], 0.0, **inputs)
    after = {n.id: n.fire_count for n in snn.neurons}
    fired = {nid for nid in after if after[nid] > before.get(nid, 0)}
    return fired


def report(label, fired):
    print(f"\n=== {label} ===")
    tot = {}
    for z, (lo, hi) in ZONES.items():
        tot[z] = hi - lo + 1 if z != "output" else 0
    for z, (lo, hi) in ZONES.items():
        f = sum(1 for n in fired if lo <= n <= hi)
        print(f"  {z:12s} fired={f}")
    v1 = sorted(n for n in fired if V1_LO <= n <= V1_HI)
    v2c = sorted(n for n in fired if V2C_LO <= n <= V2C_HI)
    print(f"  V1 fired ids ({len(v1)}): {v1[:20]}")
    print(f"  v2_concept fired ids ({len(v2c)}): {v2c[:20]}")
    return v1, v2c


def main():
    region = _sr.snn_region
    snn = region.snn
    print("num_neurons:", snn.num_neurons)
    print("V1 neurons:", sum(1 for n in snn.neurons if V1_LO <= n.id <= V1_HI))

    # V1 阈值分布
    import collections
    thr = collections.Counter(n.threshold for n in snn.neurons
                              if V1_LO <= n.id <= V1_HI)
    print("V1 threshold dist:", dict(thr))

    # ── A. 基线：空注入（对照）──
    fired = fire_diff(region, {})
    report("A baseline (no input)", fired)

    # ── B. V1 稀疏注入（top-2% 风格：任意 8 个 V1，strength=0.6）──
    v1_ids = [V1_LO + i for i in (0, 50, 100, 200, 400, 600, 700, 783)]
    fired = fire_diff(region, {"weights": {i: 0.6 for i in v1_ids}})
    report("B V1 sparse inject w=0.6 (single-shot)", fired)

    # ── C. V1 持续注入（sustain_weights，模拟速率编码）──
    fired = fire_diff(region, {"sustain_weights": {i: 0.6 for i in v1_ids}})
    report("C V1 sustain inject w=0.6 (rate code)", fired)

    # ── D. V1 强注入（1.5，越过阈值 1.0 的那批 + 0.5 那批）──
    fired = fire_diff(region, {"weights": {i: 1.5 for i in v1_ids}})
    report("D V1 inject w=1.5", fired)

    # ── E. V1 全 784 铺满（模拟 spatial_bin 全覆盖）──
    all_v1 = {V1_LO + i: 0.6 for i in range(784)}
    fired = fire_diff(region, {"weights": all_v1})
    report("E V1 full 784 inject w=0.6", fired)

    # ── F. V2 直注（对照：V2 自己能不能放电）──
    fired = fire_diff(region, {"weights": {V2C_LO + i: 1.0 for i in range(0, 52, 4)}})
    report("F v2_concept direct inject w=1.0", fired)

    # ── G. 走真实 reason 路径（text 信号 → _encode_signal → 看 V1 有没有被注入）──
    print("\n=== G real reason() path: text signal with _visual_scan_temporal ===")
    try:
        from models.brain import NeuralSignal
        import asyncio
        frames = [{V1_LO + 100: 0.6, V1_LO + 300: 0.6, V1_LO + 500: 0.6}]
        sig = NeuralSignal(
            type="text", urgency=20,
            payload={"text": "看看这张图", "_visual_scan_temporal": frames},
        )
        before = {n.id: n.fire_count for n in snn.neurons}
        res = asyncio.run(region.reason(sig, {}))
        after = {n.id: n.fire_count for n in snn.neurons}
        fired = {nid for nid in after if after[nid] > before.get(nid, 0)}
        print("  input_neurons:", res.context.get("input_neurons"))
        report("G reason() with _visual_scan_temporal", fired)
        # 直接检查 _last_visual_temporal 是否被填充
        region2 = _sr.snn_region
        enc = region2._encode_signal(sig)
        print("  _encode_signal ->", enc)
        print("  _last_visual_temporal:", region2._last_visual_temporal)
        print("  _merged_temporal():", region2._merged_temporal())
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("  reason() path failed:", e)


if __name__ == "__main__":
    main()
