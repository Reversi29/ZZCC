# -*- coding: utf-8 -*-
"""snn_persist_experiment.py — persist 子网当"内部时钟/工作记忆"的离线最小实验（2026-12-31）。

三个问题（只用 SNNVectorized 小网络，不依赖 prod_copy）：
  Q1 相位能否跨窗口保持：3 节点兴奋环 + INPUT 种子，persist vs relax
  Q2 抑制能否起停节律：INH 神经元 tonic 否决 / 单拍否决 / 释放与重启
  Q3 相位能否调制边延迟：读出神经元 + 阈值 1.5 的同拍重合检测（相位选择性读出）

约定（与线上一致的部分显式固定，避免被容器 env 带偏）：
  - 学习/结构可塑/丰度调控开关全关；早停默认关（early_stop_stable_n=0），每窗固定 10 tick
  - 膜电位 decay=0.95、refractory=3、阈值 1.0（除非单独说明）；AHP 默认 0
  - rest_mode 显式设置；每个推理窗口 = 一次 step_with_learning 调用（开头 _prepare_rest）

用法（容器内，绝不要 restart/stop 容器）：
    docker cp services/tools/snn_persist_experiment.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_persist_experiment.py'
    # 可选：--runtime view|objects|both（对拍边视图 / 对象路径）；--out /tmp/xxx.json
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
DEFAULT_OUT = "/tmp/snn_persist_experiment.json"


# ── 基础构件 ────────────────────────────────────────────────

def new_net(n, rest_mode="persist", ahp_u=0.0, early_stop=0, runtime=None,
            stp=True):
    """建小网：关学习类开关、显式 rest_mode / AHP / 早停。stp=False 关 STP。"""
    if runtime:
        os.environ["BRAIN_SNN_RUNTIME"] = runtime
    net = SNNVectorized(n)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = int(early_stop)   # 0 = 关早停，每窗跑满 10 tick
    net.rest_mode = rest_mode
    if not stp:
        net.stp_u_dep = 0.0
        net.stp_u_fac = 0.0
    net.set_ahp(ahp_u)
    return net


def add(net, nid, ntype, thr=1.0, decay=0.95, refractory=None):
    n = net.add_neuron(nid, ntype, threshold=thr, decay=decay)
    if refractory is not None:
        n.refractory = int(refractory)
    return n


def build_ring(n=4, w=1.2, step=1, rest_mode="persist", ahp_u=0.0, runtime=None,
               early_stop=0, stp=True):
    """0→1→2→0 兴奋环（w=1.2，step=1）+ 3=INPUT（→0，窗口 1 种子）。"""
    net = new_net(n, rest_mode=rest_mode, ahp_u=ahp_u, runtime=runtime,
                  early_stop=early_stop, stp=stp)
    for i in RING:
        add(net, i, NeuronType.EXCITATORY)
    add(net, 3, NeuronType.INPUT)
    for i in RING:
        net.connect(i, (i + 1) % 3, weight=w, step=step)
    net.connect(3, 0, weight=w, step=1)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    return net


def run_window(net, inputs=(), strength=2.0, weights=None, sustain=None,
               temporal=None, sym=None, track=None, tick_budget=None):
    """跑一个推理窗口（一次 step_with_learning），返回逐 tick 放电序列。"""
    sym = sym or {}
    t0 = net.time
    f0 = {int(i): net.neurons[int(i)].fire_count for i in (track or [])}
    out, boundary, wf, trace = net.step_with_learning(
        list(inputs), strength, weights=weights, sustain_weights=sustain,
        temporal_weights=temporal, tick_budget=tick_budget)
    span = net.time - t0            # 本窗实际推进的 tick 数（含 relax 沉降的 tick）
    # 窗口内执行步数：早停/预算触发时 _last_early_stop_info["step"] 会写实际步数
    ticks = int(getattr(net, "_last_early_stop_info", {}).get("step", span) or span)
    ticks = max(0, min(ticks, span))
    act = [() for _ in range(ticks)]
    t_abs = [int(t0) + i + 1 for i in range(ticks)]
    for fr in trace:
        i = int(fr["step"])
        if 0 <= i < ticks:
            act[i] = tuple(int(x) for x in fr["active"])
            t_abs[i] = int(fr["t"])
    # 逐 tick 一个 token（空格分隔，避免多字符 token 粘连），另给环的紧凑串
    tokens = ["".join(sym.get(x, "?") for x in sorted(a)) or "." for a in act]
    ring_seq = "".join(sym.get(x, "") for a in act for x in sorted(a) if x in RING)
    return {
        "t0": int(t0), "t1": int(net.time), "ticks": int(ticks), "span": int(span),
        "seq": " ".join(tokens), "ring_seq": ring_seq,
        "active": [list(a) for a in act], "tick_t": t_abs,
        "fires": {i: int(net.neurons[i].fire_count - f0[i]) for i in f0},
        "rest": dict(net._last_rest_info),
        "outputs": {int(k): bool(v) for k, v in (out or {}).items() if v},
        "window_fires": {int(k): int(v) for k, v in wf.items()},
        "boundary": bool(boundary),
    }


def fire_events(wins, ids):
    """跨窗口的 (全局 tick, 神经元) 放电事件表。"""
    ids = set(ids)
    ev = []
    for w in wins:
        for i, a in enumerate(w["active"]):
            for x in a:
                if x in ids:
                    ev.append((w["tick_t"][i], int(x)))
    return ev


def ring_stats(wins):
    """环的节律统计：是否逐拍轮转、周期、每窗放电数。"""
    ev = fire_events(wins, RING)
    order_ok = all(b[1] == (a[1] + 1) % 3 and b[0] - a[0] == 1
                   for a, b in zip(ev, ev[1:]))
    periods = set()
    for k in RING:
        ts = [t for t, x in ev if x == k]
        periods.update(b - a for a, b in zip(ts, ts[1:]))
    return {
        "total": len(ev), "order_ok": bool(order_ok),
        "periods": sorted(periods),
        "first": list(ev[0]) if ev else None, "last": list(ev[-1]) if ev else None,
        "per_window": [sum(1 for t, _ in ev if w["t0"] < t <= w["t1"]) for w in wins],
    }


def seq_line(wins):
    return " | ".join(w["seq"] for w in wins)


def ring_line(wins):
    """环的紧凑放电串（只含环 0/1/2，形如 012012...）。"""
    return "".join(w["ring_seq"] for w in wins)


# ── Q1 相位跨窗口保持 ───────────────────────────────────────

def exp_q1(runtime=None):
    """persist vs relax：窗口 1 注入种子，窗口 2-5 零输入。"""
    out = {}
    for mode in ("persist", "relax"):
        net = build_ring(n=4, w=1.2, rest_mode=mode, runtime=runtime)
        sym = {0: "0", 1: "1", 2: "2", 3: "I"}
        track = [0, 1, 2, 3]
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track)]
        for _ in range(4):
            wins.append(run_window(net, inputs=[], strength=2.0, sym=sym, track=track))
        out[mode] = {
            "windows": wins,
            "seq_joined": seq_line(wins),
            "ring_seq": ring_line(wins),
            "ring": ring_stats(wins),
            "rests": [{k: w["rest"].get(k) for k in
                       ("mode", "settle_ticks", "fallback_reset", "pending", "max_membrane")}
                      for w in wins],
        }
    return out


def exp_q1b(runtime=None):
    """环权重 w 扫描：STP 逐窗重置会不会把环压灭。"""
    rows = []
    for w in (1.0, 1.05, 1.1, 1.15, 1.2):
        net = build_ring(n=4, w=w, rest_mode="persist", runtime=runtime)
        sym = {0: "0", 1: "1", 2: "2", 3: "I"}
        track = [0, 1, 2]
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track)]
        for _ in range(4):
            wins.append(run_window(net, inputs=[], strength=2.0, sym=sym, track=track))
        rs = ring_stats(wins)
        rows.append({"w": w, "per_window": rs["per_window"], "total": rs["total"],
                     "order_ok": rs["order_ok"], "ring_seq": ring_line(wins)})
    return rows


def exp_q1c(runtime=None):
    """AHP（放电适应）扫描：线上容器 AHP_U=0.15 时环能否自持。"""
    rows = []
    for u in (0.0, 0.05, 0.15):
        net = build_ring(n=4, w=1.2, rest_mode="persist", ahp_u=u, runtime=runtime)
        sym = {0: "0", 1: "1", 2: "2", 3: "I"}
        track = [0, 1, 2]
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track)]
        for _ in range(4):
            wins.append(run_window(net, inputs=[], strength=2.0, sym=sym, track=track))
        rows.append({"ahp_u": u, "per_window": ring_stats(wins)["per_window"],
                     "ring_seq": ring_line(wins)})
    return rows


def exp_q1d(runtime=None):
    """强 STP（u_dep=0.25, u_fac=0.12，类级默认值）下环是否被 STP 压灭。"""
    rows = []
    for w in (1.0, 1.2):
        net = build_ring(n=4, w=w, rest_mode="persist", runtime=runtime)
        net.stp_u_dep, net.stp_u_fac = 0.25, 0.12
        net._sync_stp_params_to_edges()
        sym = {0: "0", 1: "1", 2: "2", 3: "I"}
        track = [0, 1, 2]
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track)]
        for _ in range(4):
            wins.append(run_window(net, sym=sym, track=track))
        rows.append({"w": w, "per_window": ring_stats(wins)["per_window"],
                     "ring_seq": ring_line(wins)})
    return rows


def exp_stp_probe(runtime=None):
    """STP 实测：环边第 1/2/3/4 次传播的传递因子（每窗 reset_stp 后从 1.0 重新累积）。"""
    net = build_ring(n=4, w=1.2, rest_mode="persist", runtime=runtime)
    conn = net.out_edges[0][1]
    fs = [round(float(conn.stp_factor(t)), 4) for t in (2, 5, 8, 11)]
    return {"stp_u_dep": net.stp_u_dep, "stp_u_fac": net.stp_u_fac,
            "stp_tau_dep": net.stp_tau_dep, "stp_tau_fac": net.stp_tau_fac,
            "factor_at_1st_2nd_3rd_4th_fire": fs,
            "effective_w": [round(1.2 * f, 4) for f in fs]}


def exp_q1e(runtime=None):
    """变长窗口（tick_budget=3/4/10）下节律是否仍然连续。"""
    net = build_ring(n=4, w=1.2, rest_mode="persist", runtime=runtime)
    sym = {0: "0", 1: "1", 2: "2", 3: "I"}
    track = [0, 1, 2]
    wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track)]
    for tb in (3, 4, 10):
        wins.append(run_window(net, sym=sym, track=track, tick_budget=tb))
    wins.append(run_window(net, sym=sym, track=track))
    rs = ring_stats(wins)
    return {"per_window_ticks": [w["ticks"] for w in wins],
            "per_window_ring": rs["per_window"], "ring_seq": ring_line(wins),
            "order_ok": rs["order_ok"], "periods": rs["periods"]}


# ── Q2 抑制起停 ─────────────────────────────────────────────

def build_q2(w_inh=0.6, inh_refr=0, rest_mode="persist", runtime=None, n=5):
    """环 + 4=INHIBITORY（→0/1/2 各一条负权边，step=1）。"""
    net = build_ring(n=n, w=1.2, rest_mode=rest_mode, runtime=runtime)
    add(net, 4, NeuronType.INHIBITORY, thr=1.0, refractory=inh_refr)
    for i in RING:
        net.connect(4, i, weight=-float(w_inh), step=1)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    return net


def exp_q2a(runtime=None, w_inh=0.6, drive=2.0):
    """tonic 抑制：窗口 2-3 每 tick 注入 INH，窗口 4-5 释放，窗口 6 重新播种。"""
    net = build_q2(w_inh=w_inh, runtime=runtime)
    sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "X"}
    track = [0, 1, 2, 4]
    drv = {"weights": {4: drive}, "sustain": {4: drive}}
    wins = [
        run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),   # W1 种子
        run_window(net, sym=sym, track=track, **drv),                      # W2 tonic
        run_window(net, sym=sym, track=track, **drv),                      # W3 tonic
        run_window(net, sym=sym, track=track),                             # W4 释放
        run_window(net, sym=sym, track=track),                             # W5 释放
        run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),   # W6 重播种
    ]
    # 实测 inject_weighted 给连续通道加的传播增益（抑制边同样被它乘）
    probe = SNNVectorized(2)
    probe.inject_weighted({0: drive})
    gain_measured = float(probe.neurons[0].gain)
    return {
        "w_inh_nominal": w_inh, "drive": drive,
        "gain_measured": gain_measured,
        "w_inh_effective": round(abs(w_inh) * gain_measured, 4),
        "windows": wins, "seq_joined": seq_line(wins),
        "ring": ring_stats(wins),
    }


def exp_q2b(runtime=None, drive=2.0):
    """抑制强度扫描：tonic 否决需要多大有效抑制。"""
    gain = 1.0 + 0.55 * drive
    rows = []
    for w_nom in (0.05, 0.08, 0.09, 0.095, 0.1, 0.15, 0.3, 0.6):
        net = build_q2(w_inh=w_nom, runtime=runtime)
        sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "X"}
        track = [0, 1, 2, 4]
        drv = {"weights": {4: drive}, "sustain": {4: drive}}
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),
                run_window(net, sym=sym, track=track, **drv),
                run_window(net, sym=sym, track=track, **drv)]
        rs = ring_stats(wins)
        rows.append({"w_nom": w_nom, "w_eff": round(w_nom * gain, 4),
                     "ring_per_window": rs["per_window"], "seq": seq_line(wins)})
    return rows


def exp_q2c(runtime=None, w_inh=0.6):
    """单拍否决（INH 只在窗口开头被注入一次，增益中性 gain=1）。"""
    net = build_q2(w_inh=w_inh, runtime=runtime)
    sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "X"}
    track = [0, 1, 2, 4]
    wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),
            run_window(net, inputs=[4], strength=2.0, sym=sym, track=track),
            run_window(net, sym=sym, track=track)]
    return {"w_inh": w_inh, "windows": wins, "seq_joined": seq_line(wins),
            "ring": ring_stats(wins)}


# ── Q3 相位选择性读出 ───────────────────────────────────────

# 读出输出参数：阈值 1.5 要求"同拍重合"（两条 1.2 的边单独都过不了阈值）。
# 两个必须显式改掉的默认值（否则重合不选择性，见 Q3a 默认参数对照）：
#   decay=0.2：默认 0.95 时单边残值 1.2×0.95=1.14，下一拍 1.14+1.2=2.34 就顶过 1.5；
#   refractory=0：默认 3 会把隔拍到达的另一条边在 add_input 里直接丢掉。
OUT_THR, OUT_DECAY, OUT_REFR = 1.5, 0.2, 0


def build_q3(n=8, w=1.2, rest_mode="persist", runtime=None, early_stop=0):
    """环 + 读出 4/5/6（各只收对应环节点一条边 w=1.2, step=1）。

    STP 关掉（u_dep=u_fac=0）：否则 fac 累积把 1.2 的边抬到 ~1.77，
    单边也能顶过阈值 1.5，"重合"就不选择性了（见 Q3a 对照）。
    """
    net = build_ring(n=n, w=w, rest_mode=rest_mode, runtime=runtime,
                     early_stop=early_stop, stp=False)
    for i, rid in zip(RING, (4, 5, 6)):
        add(net, rid, NeuronType.EXCITATORY)
        net.connect(i, rid, weight=w, step=1)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    return net


def _mk_out(net, oid, thr=OUT_THR, decay=OUT_DECAY, refractory=OUT_REFR):
    add(net, oid, NeuronType.OUTPUT, thr=thr, decay=decay, refractory=refractory)


def _phase_of_outputs(wins, outs):
    """输出放电 tick 上与它同拍的环节点（相位标签；None=该拍无环节点放电）。"""
    ph = {o: [] for o in outs}
    for w in wins:
        for a in w["active"]:
            ring_on = [x for x in a if x in RING]
            for o in outs:
                if o in a:
                    ph[o].append(ring_on[0] if ring_on else None)
    return {str(k): v for k, v in ph.items()}


def exp_q3a(runtime=None, steps=(1, 2, 3, 4), out_thr=OUT_THR,
            out_decay=OUT_DECAY, out_refr=OUT_REFR):
    """单个输出 O=7：r0→O 延迟 step=s，r1→O 延迟固定 1。只有 s=2 同拍重合。"""
    rows = []
    for s in steps:
        net = build_q3(n=8, runtime=runtime)
        _mk_out(net, 7, out_thr, out_decay, out_refr)
        net.connect(4, 7, weight=1.2, step=int(s))   # r0 → O：step = s
        net.connect(5, 7, weight=1.2, step=1)        # r1 → O：step = 1
        net.reset_stp()
        net.invalidate_cache(rebuild=True)
        sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "a", 5: "b", 6: "c", 7: "O"}
        track = [4, 5, 6, 7]
        wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),
                run_window(net, sym=sym, track=track)]
        o_ticks = [t for t, _ in fire_events(wins, (7,))]
        rows.append({"step_r0": int(s), "O_fires": len(o_ticks), "O_ticks": o_ticks,
                     "phase": _phase_of_outputs(wins, (7,))["7"],
                     "seq": seq_line(wins)})
    return rows


def exp_q3b(runtime=None, out_thr=OUT_THR, out_decay=OUT_DECAY,
            out_refr=OUT_REFR):
    """三个输出 O0/O1/O2（各阈值 1.5，两条边 step 不同）→ 每拍恰有一个放电。"""
    net = build_q3(n=10, runtime=runtime)
    for oid in (7, 8, 9):
        _mk_out(net, oid, out_thr, out_decay, out_refr)
    net.connect(4, 7, weight=1.2, step=2)   # r0 + r1 同拍 → a+3
    net.connect(5, 7, weight=1.2, step=1)
    net.connect(5, 8, weight=1.2, step=2)   # r1 + r2 同拍 → a+4
    net.connect(6, 8, weight=1.2, step=1)
    net.connect(6, 9, weight=1.2, step=2)   # r2 + r0 同拍 → a+5
    net.connect(4, 9, weight=1.2, step=1)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "a", 5: "b", 6: "c",
           7: "A", 8: "B", 9: "C"}
    track = [4, 5, 6, 7, 8, 9]
    wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),
            run_window(net, sym=sym, track=track)]
    out = {
        "windows": wins, "seq_joined": seq_line(wins),
        "per_output_ticks": {str(o): [t for t, _ in fire_events(wins, (o,))]
                             for o in (7, 8, 9)},
        "phase_of_outputs": _phase_of_outputs(wins, (7, 8, 9)),
        "window_fires": [w["window_fires"] for w in wins],
    }
    # 去边对照：断开 r1→O0 后 O0 应完全沉默（单边 1.2 < 阈值 1.5，decay=0.2 不累加）
    net.disconnect(5, 7)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    w2 = [run_window(net, sym=sym, track=track), run_window(net, sym=sym, track=track)]
    out["ablation_no_r1_to_O0"] = {
        "per_output_ticks": {str(o): [t for t, _ in fire_events(w2, (o,))]
                             for o in (7, 8, 9)},
        "seq": seq_line(w2),
    }
    return out


def exp_q3c(runtime=None, out_id=32, early_stop=2):
    """坑：输出若落在决策槽 32-37 且早停 N=2（默认），窗口会被提前截断。"""
    net = build_q3(n=out_id + 1, runtime=runtime, early_stop=early_stop)
    _mk_out(net, out_id)
    net.connect(4, out_id, weight=1.2, step=2)
    net.connect(5, out_id, weight=1.2, step=1)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    sym = {0: "0", 1: "1", 2: "2", 3: "I", 4: "a", 5: "b", 6: "c", out_id: "O"}
    track = [4, 5, 6, out_id]
    wins = [run_window(net, inputs=[3], strength=2.0, sym=sym, track=track),
            run_window(net, sym=sym, track=track)]
    return {"out_id": out_id, "early_stop_stable_n": early_stop,
            "ticks": [w["ticks"] for w in wins], "seq_joined": seq_line(wins),
            "early_stop_info": dict(getattr(net, "_last_early_stop_info", {}))}


# ── 汇总与输出 ──────────────────────────────────────────────

def run_all(runtime=None):
    t0 = time.time()
    res = {}
    res["env"] = {k: os.environ.get(k) for k in
                  ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_REST_MODE",
                   "BRAIN_SNN_AHP_U")}
    res["q1"] = exp_q1(runtime)
    res["q1b"] = exp_q1b(runtime)
    res["q1c"] = exp_q1c(runtime)
    res["q1d"] = exp_q1d(runtime)
    res["q1e"] = exp_q1e(runtime)
    res["stp_probe"] = exp_stp_probe(runtime)
    res["q2a"] = exp_q2a(runtime)
    res["q2b"] = exp_q2b(runtime)
    res["q2c"] = exp_q2c(runtime)
    res["q3a"] = exp_q3a(runtime)
    # 对照：读出用默认 decay=0.95 / refractory=3（残值累加 + 隔拍到达被吞）
    res["q3a_ctrl"] = exp_q3a(runtime, steps=(1, 2), out_decay=0.95, out_refr=3)
    res["q3b"] = exp_q3b(runtime)
    res["q3c"] = exp_q3c(runtime)
    res["elapsed_s"] = round(time.time() - t0, 3)
    return res


def print_report(res, runtime_label=""):
    p = print
    p("=" * 78)
    p("SNN persist 子网离线最小实验  runtime=%s  env=%s" % (runtime_label, res["env"]))
    p("=" * 78)
    p("\n── Q1 相位跨窗口保持（W1 注入种子，W2-W5 零输入）──")
    p("   [序列] 每窗 10 个 token（空格分隔，token 内为该拍放电神经元；. = 空拍）")
    for mode in ("persist", "relax"):
        q = res["q1"][mode]
        p("[%s] 环串=%s" % (mode, q["ring_seq"]))
        p("   逐拍=%s" % q["seq_joined"])
        r = q["ring"]
        p("   环放电=%d 逐拍轮转=%s 周期=%s 每窗=%s 首=%s 末=%s"
          % (r["total"], r["order_ok"], r["periods"], r["per_window"], r["first"], r["last"]))
        p("   各窗 (窗内步数, 实际推进tick)=%s" % [(w["ticks"], w["span"]) for w in q["windows"]])
        p("   各窗 _prepare_rest: %s" % q["rests"])
    p("\n[Q1b] 环权重 w 扫描（persist，STP 逐窗重置）：")
    for row in res["q1b"]:
        p("   w=%-5s 每窗=%s 合计=%d 轮转=%s 环串=%s"
          % (row["w"], row["per_window"], row["total"], row["order_ok"], row["ring_seq"]))
    p("\n[Q1c] AHP 扫描（persist, w=1.2）：")
    for row in res["q1c"]:
        p("   ahp_u=%-5s 每窗=%s 环串=%s" % (row["ahp_u"], row["per_window"], row["ring_seq"]))
    p("\n[Q1d] 强 STP（u_dep=0.25, u_fac=0.12）：")
    for row in res["q1d"]:
        p("   w=%-5s 每窗=%s 环串=%s" % (row["w"], row["per_window"], row["ring_seq"]))
    q = res["q1e"]
    p("\n[Q1e] 变长窗口（tick_budget=3/4/10）：每窗 tick=%s 环每窗=%s 轮转=%s 周期=%s 环串=%s"
      % (q["per_window_ticks"], q["per_window_ring"], q["order_ok"], q["periods"],
         q["ring_seq"]))
    q = res["stp_probe"]
    p("\n[STP 探针] u_dep=%s u_fac=%s tau_dep=%s tau_fac=%s 第1-4次传播因子=%s 有效权重=%s"
      % (q["stp_u_dep"], q["stp_u_fac"], q["stp_tau_dep"], q["stp_tau_fac"],
         q["factor_at_1st_2nd_3rd_4th_fire"], q["effective_w"]))

    p("\n── Q2 抑制起停（W1 种子 / W2-W3 tonic 抑制 / W4-W5 释放 / W6 重播种）──")
    q = res["q2a"]
    p("[tonic] w_nom=%.2f drive=%.1f → 实测 gain=%.2f 有效抑制=%.3f"
      % (q["w_inh_nominal"], q["drive"], q["gain_measured"], q["w_inh_effective"]))
    p("   %s" % q["seq_joined"])
    p("   环每窗放电=%s 合计=%d" % (q["ring"]["per_window"], q["ring"]["total"]))
    p("\n[Q2b] 抑制强度扫描（drive=%.1f，gain=%.2f）：" % (q["drive"], q["gain_measured"]))
    for row in res["q2b"]:
        p("   w_nom=%-5s w_eff=%-6s 环每窗=%s  %s"
          % (row["w_nom"], row["w_eff"], row["ring_per_window"], row["seq"]))
    p("\n[Q2c] 单拍否决（INH 只注入一次，gain=1）：")
    q = res["q2c"]
    p("   %s" % q["seq_joined"])
    p("   环每窗放电=%s 周期=%s" % (q["ring"]["per_window"], q["ring"]["periods"]))

    p("\n── Q3 相位选择性读出（r0/r1/r2 各自只在对应环节点放电后 1 拍放电；STP 已关）──")
    p("[Q3a] 单输出 O（阈值 1.5, decay=0.2, refr=0）：r0→O step=s，r1→O step=1")
    for row in res["q3a"]:
        p("   step_r0=%d O放电=%d ticks=%s 同拍环节点=%s  %s"
          % (row["step_r0"], row["O_fires"], row["O_ticks"], row["phase"], row["seq"]))
    p("   [对照] 读出用默认 decay=0.95 / refractory=3：")
    for row in res["q3a_ctrl"]:
        p("   step_r0=%d O放电=%d ticks=%s  %s"
          % (row["step_r0"], row["O_fires"], row["O_ticks"], row["seq"]))
    q = res["q3b"]
    p("[Q3b] 三输出 O0/O1/O2（各阈值 1.5，两条边 step 不同）：")
    p("   %s" % q["seq_joined"])
    p("   各输出放电 tick: %s" % q["per_output_ticks"])
    p("   相位标签(同拍环节点): %s" % q["phase_of_outputs"])
    p("   各窗 window_fires: %s" % q["window_fires"])
    p("   去边对照(断开 r1→O0): %s" % q["ablation_no_r1_to_O0"]["per_output_ticks"])
    p("   去边对照序列: %s" % q["ablation_no_r1_to_O0"]["seq"])
    q = res["q3c"]
    p("[Q3c] 早停坑（输出落在决策槽 %d，早停 N=%d）：每窗 tick=%s info=%s"
      % (q["out_id"], q["early_stop_stable_n"], q["ticks"], q["early_stop_info"]))
    p("   %s" % q["seq_joined"])
    p("\nelapsed = %.3fs" % res["elapsed_s"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="persist 子网（内部时钟/工作记忆）离线最小实验")
    ap.add_argument("--out", default=DEFAULT_OUT, help="JSON 输出路径")
    ap.add_argument("--runtime", default="", choices=("", "view", "objects", "both"),
                    help="边视图/对象路径；both=两边各跑一遍并对拍")
    args = ap.parse_args(argv)

    if args.runtime == "both":
        r_view = run_all("view")
        r_obj = run_all("objects")
        print_report(r_view, "view")
        print_report(r_obj, "objects")
        par = {
            "q1_seq_equal": {m: r_view["q1"][m]["seq_joined"] == r_obj["q1"][m]["seq_joined"]
                             for m in ("persist", "relax")},
            "q1e_equal": r_view["q1e"]["ring_seq"] == r_obj["q1e"]["ring_seq"],
            "q2a_seq_equal": r_view["q2a"]["seq_joined"] == r_obj["q2a"]["seq_joined"],
            "q2c_seq_equal": r_view["q2c"]["seq_joined"] == r_obj["q2c"]["seq_joined"],
            "q3a_equal": [x["O_ticks"] for x in r_view["q3a"]] == [x["O_ticks"] for x in r_obj["q3a"]],
            "q3b_seq_equal": r_view["q3b"]["seq_joined"] == r_obj["q3b"]["seq_joined"],
        }
        print("\n[对拍 view vs objects] %s" % par)
        payload = {"view": r_view, "objects": r_obj, "parity": par}
        elapsed = round(r_view["elapsed_s"] + r_obj["elapsed_s"], 3)
    else:
        rt = args.runtime or None
        res = run_all(rt)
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
