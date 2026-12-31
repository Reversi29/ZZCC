# -*- coding: utf-8 -*-
"""snn_rest_experiment.py — 静息契约（relax）与放电适应（AHP）最小实验（2026-12-31）。

三件事：
 ① 一个推理窗口之后，零输入沉降多少 tick 回到静默；AHP 开/关对比。
    （沉降阶段可叠加静息漏电 rest_leak，默认 0.8，测"更快漏电"能否把沉降压到几十 tick）
 ② 静默后同一输入的结果是否与 reset 基线一致（可复现）。
 ③ 3 节点环振荡器在 AHP 下是否自熄。

用法（容器内）：
    cd /app && PYTHONPATH=/app python tools/snn_rest_experiment.py \
        --net /tmp/prod_copy.json [--max-settle 200]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized, load_snn  # noqa: E402


def _inputs(net, k=16):
    return [n.id for n in net.neurons if n.neuron_type == NeuronType.INPUT][:k]


def _prep(net, ahp_u=0.0, ahp_tau=15, rest_mode="reset", eps=0.01,
          max_rest=120, rest_leak=0.8):
    net.enable_hebbian = False
    net.set_ahp(ahp_u, ahp_tau)
    net.rest_mode = rest_mode
    net.rest_eps = eps
    net.max_rest_ticks = max_rest
    net.rest_leak = rest_leak
    return net


def exp_quiescence(path, ahp_u, ahp_tau=15, eps=0.01, max_settle=300,
                   strength=2.0, rest_leak=0.8):
    """① 窗口结束 → 零输入沉降到静默的 tick 数。"""
    net = _prep(load_snn(path), ahp_u=ahp_u, ahp_tau=ahp_tau, rest_mode="reset")
    ins = _inputs(net)
    net.step_with_learning(ins, strength)
    fc = [n.fire_count for n in net.neurons]
    ok0, info0 = net.is_quiescent(eps)
    per_tick = []
    quiescent_at = 0 if ok0 else None
    adapt_settled_at = 0 if info0.get("adapt_settled") else None
    first_zero = None
    zero_run = 0
    for k in range(1, max_settle + 1):
        net.step()
        if rest_leak < 1.0:
            net._scale_membranes(rest_leak)
        cur = [n.fire_count for n in net.neurons]
        fired = sum(1 for a, b in zip(cur, fc) if b > a)
        fc = cur
        per_tick.append(fired)
        if fired == 0:
            zero_run += 1
            if first_zero is None and zero_run >= 3:
                first_zero = k - 2
        else:
            zero_run = 0
        ok, info = net.is_quiescent(eps)
        if ok and quiescent_at is None:
            quiescent_at = k
        if info.get("adapt_settled") and adapt_settled_at is None:
            adapt_settled_at = k
        if quiescent_at is not None and adapt_settled_at is not None:
            break
    ok_end, info_end = net.is_quiescent(eps)
    return {
        "ahp_u": ahp_u,
        "rest_leak": rest_leak,
        "window_end": info0,
        "fired_per_tick": per_tick[:60],
        "first_silent_tick": first_zero,
        "quiescent_tick": quiescent_at,
        "adapt_settled_tick": adapt_settled_at,
        "end": info_end,
        "total_fires_after_window": sum(per_tick),
    }


def exp_repro(path, eps=0.01, max_rest=120, strength=2.0, rest_leak=0.8,
              ahp_u=0.0):
    """② reset 基线与 relax（沉降后再开窗）结果是否一致。"""
    base = _prep(load_snn(path), ahp_u=ahp_u, rest_mode="reset")
    ins_b = _inputs(base)
    out_b, _, wf_b, _ = base.step_with_learning(ins_b, strength)

    rel = _prep(load_snn(path), ahp_u=ahp_u, rest_mode="relax", eps=eps,
                max_rest=max_rest, rest_leak=rest_leak)
    ins_r = _inputs(rel)
    out1, _, wf1, _ = rel.step_with_learning(ins_r, strength)
    r1 = dict(rel._last_rest_info)
    out2, _, wf2, _ = rel.step_with_learning(ins_r, strength)
    r2 = dict(rel._last_rest_info)
    rel3 = _prep(load_snn(path), ahp_u=ahp_u, rest_mode="relax", eps=eps,
                 max_rest=max_rest, rest_leak=rest_leak)
    ins_r3 = _inputs(rel3)
    rel3.step_with_learning(ins_r3, strength)
    out3, _, wf3, _ = rel3.step_with_learning(ins_r3, strength)

    def _cmp(a, b):
        ka, kb = set(a), set(b)
        return {
            "same_keys": ka == kb,
            "same_values": all(a[k] == b[k] for k in ka & kb),
            "diff": [(k, a.get(k), b.get(k)) for k in sorted(ka | kb) if a.get(k) != b.get(k)][:10],
        }

    return {
        "ahp_u": ahp_u,
        "rest_info_window1": r1,
        "rest_info_window2": r2,
        "baseline_vs_relax_w2": _cmp(wf_b, wf2),
        "relax_w1_vs_w2": _cmp(wf1, wf2),
        "relax_w2_repeat": _cmp(wf2, wf3),
        "baseline_top": sorted(wf_b.items(), key=lambda kv: -kv[1])[:6],
        "relax_w2_top": sorted(wf2.items(), key=lambda kv: -kv[1])[:6],
        "out_same": out_b == out2,
    }


def exp_ring(ahp_u, ahp_tau=15, L=3, w=1.2, T=40, vectorized=True):
    """③ 环振荡器在 AHP 下是否自熄（向量化实例，与生产同路径）。"""
    net = SNNVectorized(8) if vectorized else SNN(8)
    net.enable_hebbian = False
    net.set_ahp(ahp_u, ahp_tau)
    for i in range(L):
        net.neurons[i].threshold = 1.0
        net.connect(i, (i + 1) % L, weight=w, step=1)
    net.reset_stp()
    net.inject_input(0, 2.0)
    net._needs_sync = True
    fc = [x.fire_count for x in net.neurons]
    seq = []
    for _ in range(T):
        net.step()
        cur = [x.fire_count for x in net.neurons]
        seq.append([i for i in range(L) if cur[i] > fc[i]])
        fc = cur
    # 连续 3 拍全空 → 视为熄火
    extinct = None
    run = 0
    for i, s in enumerate(seq):
        if not s:
            run += 1
            if run >= 3 and extinct is None:
                extinct = i - 2
        else:
            run = 0
    fires = sum(1 for s in seq if s)
    return {"ahp_u": ahp_u, "ahp_tau": ahp_tau, "L": L, "w": w,
            "seq": ["".join(str(x) for x in s) or "." for s in seq],
            "firing_ticks": fires, "extinct_at": extinct}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--net", default="/tmp/prod_copy.json")
    ap.add_argument("--max-settle", type=int, default=300)
    ap.add_argument("--skip-repro", action="store_true")
    ap.add_argument("--out", default="/tmp/snn_rest_experiment.json")
    args = ap.parse_args()

    t0 = time.time()
    res = {"net": args.net, "vectorized_env": os.environ.get("BRAIN_SNN_MODE", "")}

    print("== ③ 环振荡器 × AHP（向量化） ==")
    res["ring"] = []
    for u in (0.0, 0.05, 0.1, 0.2, 0.4):
        r = exp_ring(u)
        res["ring"].append(r)
        print("  ahp_u=%.2f firing_ticks=%d extinct_at=%s seq=%s"
              % (u, r["firing_ticks"], r["extinct_at"], "".join(r["seq"])))

    if os.path.exists(args.net):
        print("== ① 窗口后零输入沉降（%s） ==" % args.net)
        res["quiescence"] = []
        for u, leak in ((0.0, 1.0), (0.0, 0.8), (0.3, 1.0), (0.3, 0.8)):
            r = exp_quiescence(args.net, u, max_settle=args.max_settle, rest_leak=leak)
            res["quiescence"].append(r)
            print("  ahp_u=%.1f leak=%.2f window_end=%s first_silent=%s quiescent=%s adapt_settled=%s fires_after=%d"
                  % (u, leak, r["window_end"], r["first_silent_tick"], r["quiescent_tick"],
                     r["adapt_settled_tick"], r["total_fires_after_window"]))
        if not args.skip_repro:
            print("== ② reset 基线 vs relax 结果一致性 ==")
            res["repro"] = []
            for u in (0.0, 0.1):
                r = exp_repro(args.net, ahp_u=u)
                res["repro"].append(r)
                print("  [ahp_u=%.1f] window1 rest=%s" % (u, r["rest_info_window1"]))
                print("  [ahp_u=%.1f] window2 rest=%s" % (u, r["rest_info_window2"]))
                print("  [ahp_u=%.1f] baseline vs relax_w2:" % u, r["baseline_vs_relax_w2"])
                print("  [ahp_u=%.1f] relax w1 vs w2:" % u, r["relax_w1_vs_w2"])
                print("  [ahp_u=%.1f] relax w2 repeat:" % u, r["relax_w2_repeat"])
                print("  [ahp_u=%.1f] out_same=%s baseline_top=%s relax_top=%s"
                      % (u, r["out_same"], r["baseline_top"], r["relax_w2_top"]))
    else:
        print("（无离线网络副本 %s，跳过 ①②）" % args.net)

    res["elapsed_s"] = round(time.time() - t0, 1)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print("[done] elapsed=%.1fs out=%s" % (res["elapsed_s"], args.out))


if __name__ == "__main__":
    main()
