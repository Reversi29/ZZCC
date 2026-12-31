# -*- coding: utf-8 -*-
"""snn_clock_readout_experiment.py — 时钟子网 → 专用读出边（静息期豁免）离线实验（2026-12-31）。

场景（小网，SNNVectorized，不依赖 prod_copy）：
  - 时钟：persist 3 节点环 0→1→2→0（w=1.2 step=1，ahp_u=0），划为子网 "clock"
  - 读出 A（READOUT=4，EXC 阈值 1.0）：只收一条 0→4（w=1.2 step=1）
      → 期望：只在「环 0 上一拍放电」的 tick 放电（恒定相位）
  - 读出 B（PHASE_OUT=5，EXC 阈值 1.5 / decay 0.2 / refr 0）：收 0→5(step=2)
    与 1→5(step=1) 两条边（同拍重合才过阈值）
      → 期望：只在某一相位放电（相位解码）
  - 主网：16(INPUT)→17→{19(阈值 10 只收不放，留残余迫使沉降), 20(OUTPUT)}
  - relax 沉降：每窗开头 _prepare_rest → quench 0.2 + rest_leak 0.8；
    沉降期 P→外 的在途事件被丢弃（_suppress_clock_out），时钟照走但不污染主网

输出：每窗 settle_ticks / fallback_reset、clock 每窗放电序列与周期、两个读出的
放电 tick 与对应环相位（应为恒定相位）；以及「不播种」基线（readout 应静默）。

用法（容器内，绝不要 restart/stop 容器）：
    docker cp services/interface/tools/snn_clock_readout_experiment.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_clock_readout_experiment.py'
    # 可选：--runtime view|objects|both；--out /tmp/xxx.json；--windows 6
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

RING = (0, 1, 2)
SEED = 3
READOUT = 4
PHASE_OUT = 5
INP, MID, SINK, OUTP = 16, 17, 19, 20
N_NEURONS = 24
DEFAULT_OUT = "/tmp/snn_clock_readout_experiment.json"


def build_net(runtime=None, stp=False, rest_mode="relax"):
    """建网（参数与 test_snn_clock_readout._build 同口径，全部显式设置）。"""
    if runtime:
        os.environ["BRAIN_SNN_RUNTIME"] = runtime
    net = SNNVectorized(N_NEURONS)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick
    net._exploration_rate = 0.0
    net.rest_mode = rest_mode
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.rest_quench = 0.2
    net.max_rest_ticks = 60
    if not stp:
        net.stp_u_dep = 0.0
        net.stp_u_fac = 0.0
    net.add_neuron(INP, NeuronType.INPUT)
    net.add_neuron(MID, NeuronType.EXCITATORY)
    net.add_neuron(SINK, NeuronType.EXCITATORY, threshold=10.0)
    net.add_neuron(OUTP, NeuronType.OUTPUT)
    net.connect(INP, MID, weight=2.0, step=1)
    net.connect(MID, SINK, weight=2.0, step=1)
    net.connect(MID, OUTP, weight=2.0, step=2)
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(SEED, NeuronType.INPUT)
    net.connect(SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)
    net.add_neuron(READOUT, NeuronType.EXCITATORY)
    net.connect(0, READOUT, weight=1.2, step=1)
    net.add_neuron(PHASE_OUT, NeuronType.EXCITATORY, threshold=1.5, decay=0.2)
    net.neurons[PHASE_OUT].refractory = 0
    net.connect(0, PHASE_OUT, weight=1.2, step=2)
    net.connect(1, PHASE_OUT, weight=1.2, step=1)
    net.set_ahp(0.15, 15)
    net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[READOUT, PHASE_OUT])
    net.set_subnet([READOUT, PHASE_OUT], "readout", ahp_u=0.0)
    net._sync_stp_params_to_edges()
    net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def run_window(net, inputs=(), strength=2.0):
    t0 = int(net.time)
    log0 = len(net._sustained_fire_log)
    net.step_with_learning(list(inputs), strength)
    t1 = int(net.time)
    fires = {}
    for t, nid in net._sustained_fire_log[log0:]:
        fires.setdefault(int(t), []).append(int(nid))
    return {"t0": t0, "t1": t1, "fires": fires, "rest": dict(net._last_rest_info)}


def _ticks(wins, ids):
    ids = set(ids)
    return [t for w in wins for t in sorted(w["fires"])
            if ids & set(w["fires"][t])]


def _phase_rows(wins, ids, lag, ring_id=0):
    """每个读出放电 tick 的相位：tick、t-lag 是否有环 ring_id 放电、tick 相对首个环拍 mod 3。"""
    r0 = _ticks(wins, (ring_id,))
    base = r0[0] if r0 else 0
    rows = []
    for t in _ticks(wins, ids):
        rows.append({"tick": int(t),
                     "ring0_at_t_minus_lag": bool((t - lag) in r0),
                     "mod3_from_first_ring0": int((t - base) % 3) if r0 else None})
    return rows


def ring_report(wins):
    ev = [(t, nid) for w in wins for t in sorted(w["fires"])
          for nid in w["fires"][t] if nid in RING]
    order_ok = all(b[0] - a[0] == 1 and b[1] == (a[1] + 1) % 3
                   for a, b in zip(ev, ev[1:]))
    periods = set()
    for k in RING:
        ts = [t for t, x in ev if x == k]
        periods.update(b - a for a, b in zip(ts, ts[1:]))
    sym = {0: "0", 1: "1", 2: "2"}
    per_window = []
    for w in wins:
        seq = "".join(sym[x] for t in sorted(w["fires"]) for x in sorted(w["fires"][t])
                      if x in RING)
        per_window.append(seq)
    return {"total": len(ev), "order_ok": bool(order_ok), "periods": sorted(periods),
            "per_window_seq": per_window,
            "per_window_count": [len(s) for s in per_window],
            "first": list(ev[0]) if ev else None, "last": list(ev[-1]) if ev else None}


def scenario(runtime=None, n_windows=6, seed=True, stp=False):
    """跑 n_windows 个窗口；seed=False 为「不播种」基线。"""
    net = build_net(runtime=runtime, stp=stp)
    wins = []
    for k in range(n_windows):
        if k == 0 and seed:
            wins.append(run_window(net, [INP, SEED]))
        else:
            wins.append(run_window(net, [INP]))
    rows = []
    for k, w in enumerate(wins):
        r = w["rest"]
        st = int(r.get("settle_ticks", 0))
        settle = range(w["t0"] + 1, w["t0"] + 1 + st)
        rows.append({
            "window": k + 1, "t0": w["t0"], "t1": w["t1"],
            "settle_ticks": st,
            "fallback_reset": bool(r.get("fallback_reset")),
            "quench_applied": bool(r.get("quench_applied")),
            "mode": r.get("mode"),
            "persist_neurons": r.get("persist_neurons"),
            "ring_seq": "".join(str(x) for t in sorted(w["fires"])
                                for x in sorted(w["fires"][t]) if x in RING),
            "readout_ticks": [t for t in sorted(w["fires"]) if READOUT in w["fires"][t]],
            "phase_out_ticks": [t for t in sorted(w["fires"])
                                if PHASE_OUT in w["fires"][t]],
            "readout_fired_in_settle": [t for t in settle if READOUT in w["fires"].get(t, ())],
            "phase_out_fired_in_settle": [t for t in settle
                                          if PHASE_OUT in w["fires"].get(t, ())],
        })
    out = {
        "windows": rows,
        "ring": ring_report(wins),
        "readout_ticks": _ticks(wins, (READOUT,)),
        "readout_phase": _phase_rows(wins, (READOUT,), 1, 0),
        "phase_out_ticks": _ticks(wins, (PHASE_OUT,)),
        "phase_out_phase": _phase_rows(wins, (PHASE_OUT,), 2, 0),
        "phase_out_ring1_at_t_minus_1": [
            bool((t - 1) in _ticks(wins, (1,))) for t in _ticks(wins, (PHASE_OUT,))],
    }
    # 相位一致性：读出 A 的 mod3 恒为 1（环 0 后一拍）；读出 B 恒为 2（0 后两拍 = 1 后一拍）
    out["readout_mod3_set"] = sorted({r["mod3_from_first_ring0"] for r in out["readout_phase"]})
    out["phase_out_mod3_set"] = sorted({r["mod3_from_first_ring0"] for r in out["phase_out_phase"]})
    out["readout_all_ring0_prev"] = all(r["ring0_at_t_minus_lag"] for r in out["readout_phase"])
    out["phase_out_all_ring0_t_minus_2"] = all(r["ring0_at_t_minus_lag"]
                                               for r in out["phase_out_phase"])
    out["phase_out_all_ring1_prev"] = all(out["phase_out_ring1_at_t_minus_1"])
    return out


def run_all(runtime=None, n_windows=6):
    t0 = time.time()
    res = {}
    res["env"] = {k: os.environ.get(k) for k in
                  ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_REST_MODE",
                   "BRAIN_SNN_AHP_U", "BRAIN_SNN_REST_LEAK", "BRAIN_SNN_MAX_REST_TICKS",
                   "BRAIN_SNN_REST_QUENCH")}
    res["params"] = {"ring": list(RING), "readout": READOUT, "phase_out": PHASE_OUT,
                     "w": 1.2, "readout_thr": 1.0, "phase_out_thr": 1.5,
                     "phase_out_decay": 0.2, "phase_out_refr": 0,
                     "stp": "off", "n_windows": n_windows}
    res["clock"] = scenario(runtime, n_windows, seed=True)
    res["baseline_no_seed"] = scenario(runtime, n_windows, seed=False)
    res["elapsed_s"] = round(time.time() - t0, 3)
    return res


def print_report(res, label=""):
    p = print
    p("=" * 78)
    p("SNN 时钟子网 → 专用读出边 离线实验  runtime=%s  env=%s" % (label, res["env"]))
    p("=" * 78)
    c = res["clock"]
    p("\n── 有钟（窗口 1 播种 [INP, SEED]，窗口 2-%d 只给 [INP]）──" % len(c["windows"]))
    p("   时钟环：逐拍轮转=%s 周期=%s 每窗放电数=%s 合计=%d"
      % (c["ring"]["order_ok"], c["ring"]["periods"], c["ring"]["per_window_count"],
         c["ring"]["total"]))
    for w in c["windows"]:
        p("   W%d ticks=%d..%d settle_ticks=%2d fallback_reset=%s 环序列=%s"
          % (w["window"], w["t0"] + 1, w["t1"], w["settle_ticks"], w["fallback_reset"],
             w["ring_seq"]))
        p("       readout A ticks=%s  相位读出 B ticks=%s  沉降期读出放电 A/B=%s/%s"
          % (w["readout_ticks"], w["phase_out_ticks"],
             w["readout_fired_in_settle"], w["phase_out_fired_in_settle"]))
    p("   [readout A] 放电 tick=%s" % c["readout_ticks"])
    p("       相位(tick-1 有环0)=%s  全为真=%s  mod3=%s"
      % ([r["ring0_at_t_minus_lag"] for r in c["readout_phase"]],
         c["readout_all_ring0_prev"], c["readout_mod3_set"]))
    p("   [相位读出 B] 放电 tick=%s" % c["phase_out_ticks"])
    p("       相位(0@t-2)=%s (1@t-1)=%s  mod3=%s"
      % ([r["ring0_at_t_minus_lag"] for r in c["phase_out_phase"]],
         c["phase_out_ring1_at_t_minus_1"], c["phase_out_mod3_set"]))
    b = res["baseline_no_seed"]
    p("\n── 基线：去掉时钟（不播种 SEED）──")
    p("   时钟环放电数=%d  环序列=%s" % (b["ring"]["total"], b["ring"]["per_window_seq"]))
    p("   各窗 settle_ticks=%s fallback=%s"
      % ([w["settle_ticks"] for w in b["windows"]],
         [w["fallback_reset"] for w in b["windows"]]))
    p("   readout A 放电=%s   相位读出 B 放电=%s   （应为空）"
      % (b["readout_ticks"], b["phase_out_ticks"]))
    p("\nelapsed = %.3fs" % res["elapsed_s"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="时钟子网 → 专用读出边（静息期豁免）离线实验")
    ap.add_argument("--out", default=DEFAULT_OUT, help="JSON 输出路径")
    ap.add_argument("--runtime", default="", choices=("", "view", "objects", "both"))
    ap.add_argument("--windows", type=int, default=6)
    args = ap.parse_args(argv)

    if args.runtime == "both":
        r_view = run_all("view", args.windows)
        r_obj = run_all("objects", args.windows)
        print_report(r_view, "view")
        print_report(r_obj, "objects")
        par = {
            "clock_ring_equal": r_view["clock"]["ring"]["per_window_seq"]
            == r_obj["clock"]["ring"]["per_window_seq"],
            "clock_readout_equal": r_view["clock"]["readout_ticks"]
            == r_obj["clock"]["readout_ticks"],
            "clock_phase_out_equal": r_view["clock"]["phase_out_ticks"]
            == r_obj["clock"]["phase_out_ticks"],
            "baseline_equal": r_view["baseline_no_seed"]["readout_ticks"]
            == r_obj["baseline_no_seed"]["readout_ticks"],
        }
        print("\n[对拍 view vs objects] %s" % par)
        payload = {"view": r_view, "objects": r_obj, "parity": par}
        elapsed = round(r_view["elapsed_s"] + r_obj["elapsed_s"], 3)
    else:
        res = run_all(args.runtime or None, args.windows)
        print_report(res, args.runtime or os.environ.get("BRAIN_SNN_RUNTIME", "objects"))
        payload = res
        elapsed = res["elapsed_s"]

    payload["elapsed_s"] = elapsed
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print("json → %s (%.3fs)" % (args.out, elapsed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
