#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""snn_clock_phase_experiment.py — persist 时钟的相位调制离线最小实验（2026-12-31）。

只读实验：不改任何仓库文件/配置，不写 /app/config_data，不碰线上服务。

三问
----
Q1 相位门控输入（小网，SNNVectorized）：
   persist 3 节点环 0→1→2→0（w=1.2, step=1, 阈值 1.0）当钟，ahp_u=0；
   主网 INPUT(4)→EXC(5)→OUTPUT(6)（rest_mode=relax / ahp 0.15 / quench 0.2 /
   leak 0.8 / max_rest_ticks 60）。用"环节点 k 在某拍放电"作为相位标记，
   同一份主网输入（INPUT 4，强度 2.0）分别只在相位 0 / 1 / 2 的那一拍投递
   （每窗一次 → 总次数相同），比较 OUTPUT 放电次数 / window_fires / 输出相位。
   Q1b 变体：窗口 = 1 个时钟周期（tick_budget=3），看窗口截断造成的计数差异。

Q2 相位调制边延迟（小网）：EXC(5)→OUTPUT(6) 的 step 扫描 1..6（固定 step × 三相位），
   以及"按相位选 step"的编码（step 2 恒定 / 相位补偿 / step=p+1），
   报告 相位 p ↔ 输出 tick ↔ 输出相位。

Q3 真实 SCC（prod_copy.json 内存副本）：[22234,22235] 裁掉 6 条入边 →
   set_subnet(persist, ahp 0.0)；主网 relax 0.15/0.8/0.2/60；学习开关全关。
   量每窗 settle_ticks/fallback_reset、clock 放电间隔是否恒 5；
   相位 0 与相位 1 各投递 16 个 INPUT（0..15，强度 2.0，每窗一次），
   比较主网 window_fires / 窗内放电集合是否不同。

相位投递的实现（重要）
----------------------
persist 子网不能有指向子网的出边（set_subnet 硬约束），所以时钟无法用边直接驱动
主网——相位只能由"实验控制器"读时钟、再门控主网输入/延迟。
窗口 tick 的绝对编号 = net.time 在 _prepare_rest() 之后的递增；本脚本先显式调用
net._prepare_rest()（沉降在此完成），再用 step_with_learning(..., temporal_weights=...)
在第 i 个窗口步（绝对 tick T0+i+1）按"该 tick 的时钟相位 == 目标相位"注入。
第二次 _prepare_rest() 因网络已静默而是空操作（settle_ticks=0，逐窗核对）。

用法（容器内；绝不要 restart/stop 容器）：
    docker cp services/interface/tools/snn_clock_phase_experiment.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_clock_phase_experiment.py'
    可选：--no-prod（跳过 Q3）；--q3-windows N；--small-windows N；--runtime view|objects
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

DEFAULT_OUT = "/tmp/snn_clock_phase_experiment.json"
DEFAULT_SNAPSHOT = "/tmp/prod_copy.json"

# ── 小网布局 ─────────────────────────────────────────────────
RING = (0, 1, 2)          # persist 时钟环 0→1→2→0
SEED = 3                  # 种子 INPUT（→0），只在 W1 注入
INP = 4                   # 主网 INPUT（相位门控注入的对象）
EXC = 5                   # 主网 EXC
OUT = 6                   # 主网 OUTPUT
N_SMALL = 7
W_RING = 1.2
W_IN_EXC = 1.0
W_EXC_OUT = 1.5           # 1.5 而非 1.0：主网 ahp_u=0.15 把阈值抬到 ~1.15（见报告坑）
N_STEPS = 10

# 主网设置（显式写死，不依赖容器 env）
MAIN = {"rest_mode": "relax", "rest_eps": 0.01, "rest_leak": 0.8,
        "rest_quench": 0.2, "max_rest_ticks": 60,
        "ahp_u": 0.15, "ahp_tau": 15, "ahp_max": 0.9}

# ── 真实 SCC ────────────────────────────────────────────────
SCC = [22234, 22235]      # 环序 22234→22235→22234（w=1.0, step=5）
SCC_GAP = 5               # 相邻两次时钟放电的 tick 间隔
SCC_SEED = 22234
INPUTS16 = list(range(16))
STRENGTH = 2.0


# ── 时钟相位追踪 ─────────────────────────────────────────────

class ClockTracker:
    """记录 persist 时钟的实际放电事件；预测/事后读取任意 tick 的相位（环内节点）。"""

    def __init__(self, nodes, gap):
        self.nodes = [int(n) for n in nodes]   # 环序
        self.gap = int(gap)                    # 相邻两次时钟放电的 tick 间隔
        self.idx = {n: i for i, n in enumerate(self.nodes)}
        self.events = []                       # [(tick, node)] 实际记录（跨窗累积）

    def observe(self, tick, active):
        for n in active:
            if n in self.idx:
                self.events.append((int(tick), int(n)))

    def predict(self, tick):
        """用最近一次实际放电 + 恒定间隔 + 环序轮转，预测 tick 处的相位节点。"""
        if not self.events or tick < self.events[-1][0]:
            return None
        te, ne = self.events[-1]
        k = (tick - te) // self.gap
        return self.nodes[(self.idx[ne] + k) % len(self.nodes)]

    def actual(self, tick):
        """事后读取：tick 时刻"最近一次时钟放电"的节点（=该 tick 所处相位）。"""
        best = None
        for t, n in self.events:
            if t <= tick:
                best = n
            else:
                break
        return best

    def summary(self):
        ev = self.events
        gaps = sorted({b[0] - a[0] for a, b in zip(ev, ev[1:])})
        order_ok = all(self.idx[b[1]] == (self.idx[a[1]] + 1) % len(self.nodes)
                       for a, b in zip(ev, ev[1:]))
        periods = {}
        for n in self.nodes:
            ts = [t for t, x in ev if x == n]
            periods[str(n)] = sorted({b - a for a, b in zip(ts, ts[1:])})
        return {"events": len(ev), "gaps_ticks": gaps, "gap_constant": len(gaps) == 1,
                "cycle_order_ok": bool(order_ok), "per_node_periods": periods,
                "first": list(ev[0]) if ev else None,
                "last": list(ev[-1]) if ev else None}


def _hook(net, tracker, rec, t):
    """post_step_hook：每 tick（含沉降 tick）记录放电集合，并喂给时钟追踪器。"""
    act = [n.id for n in net.neurons if n.is_firing]
    rec["ticks"].append((int(t), act))
    tracker.observe(int(t), act)


# ── 小网 ─────────────────────────────────────────────────────

def build_small_net(runtime="view", w_ring=W_RING):
    """小网：persist 时钟环 + 主网 INPUT→EXC→OUTPUT。STP 关闭（u_dep=u_fac=0）。"""
    os.environ["BRAIN_SNN_RUNTIME"] = runtime
    net = SNNVectorized(N_SMALL)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net._exploration_rate = 0.0          # 关探索（否则随机改权重）
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick
    net.rest_mode = MAIN["rest_mode"]
    net.rest_eps = MAIN["rest_eps"]
    net.rest_leak = MAIN["rest_leak"]
    net.rest_quench = MAIN["rest_quench"]
    net.max_rest_ticks = MAIN["max_rest_ticks"]
    net.set_ahp(MAIN["ahp_u"], MAIN["ahp_tau"], MAIN["ahp_max"])
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY, threshold=1.0, decay=0.95)
        net.neurons[i].refractory = 3
    net.add_neuron(SEED, NeuronType.INPUT, threshold=1.0)
    net.add_neuron(INP, NeuronType.INPUT, threshold=1.0)
    net.add_neuron(EXC, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(OUT, NeuronType.OUTPUT, threshold=1.0)
    net.neurons[OUT].refractory = 3
    for i in RING:
        net.connect(i, (i + 1) % 3, weight=w_ring, step=1)
    net.connect(SEED, 0, weight=w_ring, step=1)
    net.connect(INP, EXC, weight=W_IN_EXC, step=1)
    net.connect(EXC, OUT, weight=W_EXC_OUT, step=1)
    net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    net.reset_stp()
    net.invalidate_cache(rebuild=True)
    return net


# ── 窗口执行 ─────────────────────────────────────────────────

def _rest_brief(r):
    if not isinstance(r, dict):
        return {}
    return {k: r.get(k) for k in ("mode", "settle_ticks", "fallback_reset", "quench",
                                  "quench_applied", "quiescent", "max_membrane",
                                  "pending", "persist_pending", "max_adapt")}


def run_window(net, tracker, rec, input_ids, strength, phase_node=None,
               n_steps=N_STEPS, tick_budget=None, once=True, kind="phase",
               track_ids=(), deliver_step=None):
    """跑一个窗口。

    phase_node is None  → 普通窗口：inputs 在窗口开头一次性注入（inject 路径，gain=1.0）。
    phase_node 给定     → 相位门控窗口：只在"该 tick 时钟相位 == phase_node"的窗口步
                          用 temporal_weights 注入（inject_weighted 路径，gain=1+0.55*s）。
    once=True           → 每窗只投递第一次命中（保证各相位总投递次数相同）。
    deliver_step 给定   → 对照：不看相位，固定在窗口第 deliver_step 步注入（inject_weighted）。
    """
    rec["ticks"].clear()
    rest = net._prepare_rest()               # 显式沉降（之后 step_with_learning 内的调用为空操作）
    T0 = int(net.time)
    f0 = {int(i): net.neurons[int(i)].fire_count for i in track_ids}
    tw, steps = None, []
    if deliver_step is not None:
        tw = [{} for _ in range(n_steps)]
        tw[int(deliver_step)] = {int(nid): float(strength) for nid in input_ids}
        steps = [int(deliver_step)]
        out, boundary, wf, trace = net.step_with_learning(
            [], strength, temporal_weights=tw, tick_budget=tick_budget)
    elif phase_node is not None:
        tw = [{} for _ in range(n_steps)]
        for i in range(n_steps):
            t = T0 + i + 1
            if tracker.predict(t) == phase_node:
                tw[i] = {int(nid): float(strength) for nid in input_ids}
                steps.append(i)
                if once:
                    break
        out, boundary, wf, trace = net.step_with_learning(
            [], strength, temporal_weights=tw, tick_budget=tick_budget)
    else:
        out, boundary, wf, trace = net.step_with_learning(
            list(input_ids), strength, tick_budget=tick_budget)
    T1 = int(net.time)
    ticks = [(t, a) for (t, a) in rec["ticks"] if T0 < t <= T1]
    deliver = []
    for i in steps:
        t = T0 + i + 1
        deliver.append({"step": i, "tick": t,
                        "pred": phase_node if phase_node is not None else tracker.predict(t),
                        "actual": tracker.actual(t)})
    out_fires = []
    for idx, (t, act) in enumerate(ticks):
        if OUT in act:
            out_fires.append({"tick": t, "step": idx, "phase": tracker.actual(t)})
    return {
        "kind": kind,
        "rest": _rest_brief(rest),
        "rest_second_call": _rest_brief(net._last_rest_info),
        "t0": T0, "t1": T1, "ticks": T1 - T0,
        "deliver": deliver,
        "deliver_ok": all(d["actual"] == d["pred"] for d in deliver),
        "out_fires": out_fires,
        "active": [list(a) for (_, a) in ticks],
        "tick_t": [t for (t, _) in ticks],
        "window_fires": {str(k): int(v) for k, v in (wf or {}).items()},
        "outputs": {str(k): bool(v) for k, v in (out or {}).items() if v},
        "fires": {str(i): int(net.neurons[i].fire_count - f0[i]) for i in f0},
        "early_stop": dict(getattr(net, "_last_early_stop_info", {}) or {}),
        "elapsed_s": None,
    }


def _seq(tracker, ticks, nodes):
    """窗口内逐 tick 的时钟符号串（. = 该拍无时钟放电）。"""
    out = []
    for t, act in ticks:
        tok = "".join(str(tracker.idx[x]) for x in sorted(act) if x in tracker.idx)
        out.append(tok or ".")
    return "".join(out)


# ── Q1 相位门控输入 ──────────────────────────────────────────

def run_small_phase_case(runtime, deliver_phase, n_windows, exc_out_step=None,
                         tick_budget=None, kind="phase", extra=None):
    """一个小网实例：W1 播种环，W2.. 相位门控窗口。"""
    net = build_small_net(runtime)
    if exc_out_step is not None:
        net.set_step(EXC, OUT, int(exc_out_step))
    tracker = ClockTracker(RING, gap=1)
    rec = {"ticks": []}
    net.post_step_hook = lambda t: _hook(net, tracker, rec, t)
    wins = []
    w = run_window(net, tracker, rec, [SEED], STRENGTH, phase_node=None,
                   kind="seed", track_ids=(OUT, EXC))
    w["seq"] = _seq(tracker, [(t, a) for t, a in rec["ticks"] if w["t0"] < t <= w["t1"]], RING)
    wins.append(w)
    for _ in range(n_windows):
        w = run_window(net, tracker, rec, [INP], STRENGTH, phase_node=deliver_phase,
                       tick_budget=tick_budget, kind=kind, track_ids=(OUT, EXC))
        w["seq"] = _seq(tracker, [(t, a) for t, a in rec["ticks"] if w["t0"] < t <= w["t1"]], RING)
        wins.append(w)
    res = {
        "deliver_phase": deliver_phase,
        "exc_out_step": exc_out_step,
        "tick_budget": tick_budget,
        "windows": wins,
        "clock": tracker.summary(),
        "deliveries": sum(len(x["deliver"]) for x in wins),
        "deliver_all_ok": all(x["deliver_ok"] for x in wins),
        "out_fires_total": sum(len(x["out_fires"]) for x in wins),
        "out_fires": [f for x in wins for f in x["out_fires"]],
        "window_fires_out": [x["window_fires"].get(str(OUT), 0) for x in wins],
        "settle_ticks": [x["rest"].get("settle_ticks") for x in wins],
        "fallback_reset": [x["rest"].get("fallback_reset") for x in wins],
        "second_call_settle": [x["rest_second_call"].get("settle_ticks") for x in wins],
        "seq_joined": "".join(x["seq"] for x in wins),
        "ring_seq": "".join(ch for x in wins for ch in x["seq"] if ch != "."),
    }
    if extra:
        res.update(extra)
    return res


def exp_q1(runtime, n_windows):
    out = {}
    for p in (0, 1, 2):
        out["phase%d" % p] = run_small_phase_case(runtime, p, n_windows)
    return out


def exp_q1b(runtime, n_windows):
    """窗口 = 1 个时钟周期（tick_budget=3）：只有落在窗口内的输出才计入 window_fires。"""
    out = {}
    for p in (0, 1, 2):
        out["phase%d" % p] = run_small_phase_case(runtime, p, n_windows, tick_budget=3)
    return out


# ── Q2 相位调制边延迟 ────────────────────────────────────────

def _expected_out_phase(p, s, ring_len=3, in_step=1):
    """输入在相位 p 投递 → INPUT 当拍放电 → EXC 晚 in_step → OUT 再晚 s：相位 = (p+1+s) % L。"""
    return (p + in_step + s) % ring_len


def exp_q2(runtime, n_windows):
    fixed, codes = [], []
    for s in (1, 2, 3, 4, 5, 6):
        for p in (0, 1, 2):
            r = run_small_phase_case(runtime, p, n_windows, exc_out_step=s)
            phases = [f["phase"] for f in r["out_fires"]]
            fixed.append({
                "step": s, "phase": p,
                "out_fires": r["out_fires_total"],
                "out_ticks": [f["tick"] for f in r["out_fires"]],
                "out_steps": [f["step"] for f in r["out_fires"]],
                "out_phases": phases,
                "expected_phase": _expected_out_phase(p, s),
                "phase_match": all(x == _expected_out_phase(p, s) for x in phases) if phases else None,
                "window_fires_out": r["window_fires_out"],
                "seq": r["seq_joined"],
            })
    code_sets = (("step2_const", {0: 2, 1: 2, 2: 2}),
                 ("phase_compensate", {0: 2, 1: 1, 2: 3}),
                 ("step_equals_p_plus_1", {0: 1, 1: 2, 2: 3}))
    for name, code in code_sets:
        for p in (0, 1, 2):
            s = code[p]
            r = run_small_phase_case(runtime, p, n_windows, exc_out_step=s)
            phases = [f["phase"] for f in r["out_fires"]]
            codes.append({
                "code": name, "phase": p, "step": s,
                "out_fires": r["out_fires_total"],
                "out_ticks": [f["tick"] for f in r["out_fires"]],
                "out_steps": [f["step"] for f in r["out_fires"]],
                "out_phases": phases,
                "expected_phase": _expected_out_phase(p, s),
                "phase_match": all(x == _expected_out_phase(p, s) for x in phases) if phases else None,
                "window_fires_out": r["window_fires_out"],
                "seq": r["seq_joined"],
            })
    return {"fixed_step": fixed, "codes": codes}


# ── Q3 真实 SCC ──────────────────────────────────────────────

def build_prod_net(data, runtime="view"):
    """prod_copy 内存副本：裁 clock 入边 → persist 子网 → 主网 relax。"""
    os.environ["BRAIN_SNN_RUNTIME"] = runtime
    net = SNNVectorized.from_dict(data)
    net._ensure_inhibitory_connected()
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net._exploration_rate = 0.0
    net.early_stop_stable_n = 0
    net.rest_mode = MAIN["rest_mode"]
    net.rest_eps = MAIN["rest_eps"]
    net.rest_leak = MAIN["rest_leak"]
    net.rest_quench = MAIN["rest_quench"]
    net.max_rest_ticks = MAIN["max_rest_ticks"]
    net.set_ahp(MAIN["ahp_u"], MAIN["ahp_tau"], MAIN["ahp_max"])
    cut = []
    for nid in SCC:
        for src in sorted(net.in_edges.get(nid, {}).keys()):
            if src in SCC:
                continue
            if net.disconnect(src, nid):
                cut.append([int(src), int(nid)])
    info = {
        "clock_nodes": list(SCC),
        "cut_in_edges": cut,
        "cut_done": len(cut),
        "out_edges_of_clock": {str(n): sorted(int(x) for x in net.out_edges.get(n, {}).keys())
                               for n in SCC},
        "clock_internal": [[int(s), int(t), float(c.weight), int(c.step)]
                           for s in SCC for t, c in net.out_edges.get(s, {}).items() if t in SCC],
        "stp": {"u_dep": net.stp_u_dep, "u_fac": net.stp_u_fac,
                "tau_dep": net.stp_tau_dep, "tau_fac": net.stp_tau_fac},
    }
    net.set_subnet(list(SCC), "clock", rest_mode="persist", ahp_u=0.0)
    info["clock_neurons"] = {str(n): {"threshold": float(net.neurons[n].threshold),
                                      "decay": float(net.neurons[n].decay),
                                      "refractory": int(net.neurons[n].refractory),
                                      "ahp_u": float(net.neurons[n].ahp_u),
                                      "subnet": net.neurons[n].subnet} for n in SCC}
    info["persist_ids"] = len(net._persist_ids())
    info["subnet_rest"] = dict(net.subnet_rest)
    info["subnet_ahp"] = dict(net.subnet_ahp)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net, info


def run_q3(data, runtime, n_windows):
    t_build = time.perf_counter()
    net, info = build_prod_net(data, runtime)
    info["build_s"] = round(time.perf_counter() - t_build, 3)
    tracker = ClockTracker(SCC, SCC_GAP)
    rec = {"ticks": []}
    net.post_step_hook = lambda t: _hook(net, tracker, rec, t)

    def one(kind, inputs, phase_node):
        t0 = time.perf_counter()
        w = run_window(net, tracker, rec, inputs, STRENGTH, phase_node=phase_node,
                       kind=kind, track_ids=())
        w["elapsed_s"] = round(time.perf_counter() - t0, 3)
        w["seq"] = _seq(tracker, [(t, a) for t, a in rec["ticks"] if w["t0"] < t <= w["t1"]], SCC)
        w["fired_set"] = sorted({int(x) for a in w["active"] for x in a
                                 if x not in tracker.idx})
        w["clock_fired"] = sorted({int(x) for a in w["active"] for x in a
                                   if x in tracker.idx})
        w["active"] = [a for a in w["active"]]
        return w

    # W1：播种时钟（主网零输入）
    seed_w = one("seed", [SCC_SEED], None)

    rows = {}
    for name, inputs, phase_node in (("phase0", INPUTS16, SCC[0]),
                                     ("phase1", INPUTS16, SCC[1]),
                                     ("zero", [], None)):
        net.reset_learning_state()           # 主网清到静息（clock 保留）；每个条件同一初始态
        rows[name] = [one(name if phase_node is not None else "zero", inputs, phase_node)
                      for _ in range(n_windows)]
        gc.collect()

    # 对照：条件间 reset 是否动了 clock
    def per_window_clock(ws):
        return [sum(1 for ch in w["seq"] if ch != ".") for w in ws]

    cmp_rows = []
    for i in range(n_windows):
        a, b = rows["phase0"][i], rows["phase1"][i]
        cmp_rows.append({
            "window": i + 1,
            "wf_equal": a["window_fires"] == b["window_fires"],
            "fired_equal": a["fired_set"] == b["fired_set"],
            "phase0_wf": a["window_fires"], "phase1_wf": b["window_fires"],
            "phase0_fired_n": len(a["fired_set"]), "phase1_fired_n": len(b["fired_set"]),
            "only_phase0": sorted(set(a["fired_set"]) - set(b["fired_set"]))[:20],
            "only_phase1": sorted(set(b["fired_set"]) - set(a["fired_set"]))[:20],
            "phase0_deliver_step": [d["step"] for d in a["deliver"]],
            "phase1_deliver_step": [d["step"] for d in b["deliver"]],
            "phase0_settle": a["rest"].get("settle_ticks"),
            "phase1_settle": b["rest"].get("settle_ticks"),
        })
    # 主网对零输入的基线
    zero_rows = [{"window": i + 1, "settle": w["rest"].get("settle_ticks"),
                  "fallback": w["rest"].get("fallback_reset"),
                  "wf": w["window_fires"], "fired_n": len(w["fired_set"])}
                 for i, w in enumerate(rows["zero"])]
    # 对照：不看相位，固定投递步 0..9（同强度、同一批 INPUT），得到「投递步 → 主网响应」映射
    sweep = []
    for s in range(N_STEPS):
        net.reset_learning_state()
        t0 = time.perf_counter()
        w = run_window(net, tracker, rec, INPUTS16, STRENGTH, phase_node=None,
                       deliver_step=s, kind="step%d" % s)
        w["elapsed_s"] = round(time.perf_counter() - t0, 3)
        w["seq"] = _seq(tracker, [(t, a) for t, a in rec["ticks"] if w["t0"] < t <= w["t1"]], SCC)
        w["fired_set"] = sorted({int(x) for a in w["active"] for x in a
                                 if x not in tracker.idx})
        sweep.append({"step": s, "window_fires": w["window_fires"],
                      "fired_n": len(w["fired_set"]),
                      "settle": w["rest"].get("settle_ticks"),
                      "fallback": w["rest"].get("fallback_reset"),
                      "deliver_ok": w["deliver_ok"], "clock": w["seq"],
                      "deliver_tick": w["deliver"][0]["tick"] if w["deliver"] else None,
                      "actual_phase": w["deliver"][0]["actual"] if w["deliver"] else None})
    # 「同一投递步 → window_fires 唯一」检验（相位0/相位1/零输入 全部窗口合并）
    step_map = {}
    for name in ("phase0", "phase1", "zero"):
        for w in rows[name]:
            for d in w["deliver"]:
                step_map.setdefault(str(d["step"]), set()).add(
                    json.dumps(w["window_fires"], sort_keys=True))
    step_conflicts = {k: len(v) for k, v in step_map.items() if len(v) > 1}
    same_step_pairs = []
    for i in range(n_windows):
        a, b = rows["phase0"][i], rows["phase1"][i]
        sa = a["deliver"][0]["step"] if a["deliver"] else None
        sb = b["deliver"][0]["step"] if b["deliver"] else None
        same_step_pairs.append({"window": i + 1, "step0": sa, "step1": sb,
                                "same_step": sa == sb,
                                "wf_equal": a["window_fires"] == b["window_fires"]})
    return {
        "info": info,
        "seed_window": seed_w,
        "rows": rows,
        "compare": cmp_rows,
        "same_step_pairs": same_step_pairs,
        "step_sweep": sweep,
        "step_map_conflicts": step_conflicts,
        "zero_baseline": zero_rows,
        "clock": tracker.summary(),
        "per_window_clock_fires": {k: per_window_clock(v) for k, v in rows.items()},
        "clock_fire_ticks": [t for t, _ in tracker.events],
    }


# ── 报告 ─────────────────────────────────────────────────────

def _fmt_phases(ph):
    return ",".join(str(x) for x in ph) if ph else "-"


def print_report(p):
    pr = print
    pr("=" * 78)
    pr("persist 时钟相位调制实验  runtime=%s" % p["runtime"])
    pr("=" * 78)
    pr("env=%s" % p["env"])
    q1 = p.get("q1")
    if q1:
        pr("\n── Q1 相位门控输入（小网：persist 3 环当钟 + 主网 INPUT→EXC→OUTPUT）──")
        pr("   环 w=%.1f step=1 阈值 1.0；主网 %s；EXC→OUT w=%.1f；STP 关" %
           (W_RING, MAIN, W_EXC_OUT))
        for k in ("phase0", "phase1", "phase2"):
            r = q1[k]
            pr("[%s] 投递 %d 次（全部相位命中=%s） OUTPUT 放电=%d 次  window_fires(OUT)=%s"
               % (k, r["deliveries"], r["deliver_all_ok"], r["out_fires_total"],
                  r["window_fires_out"]))
            pr("      输出 tick=%s  输出相位=%s  投递步=%s"
               % ([f["tick"] for f in r["out_fires"]],
                  _fmt_phases([f["phase"] for f in r["out_fires"]]),
                  [d["step"] for w in r["windows"] for d in w["deliver"]]))
            pr("      沉降 tick=%s fallback=%s 二次_prepare_rest沉降=%s  环串=%s"
               % (r["settle_ticks"], r["fallback_reset"], r["second_call_settle"], r["ring_seq"]))
            c = r["clock"]
            pr("      clock: 事件=%d 间隔=%s 恒间隔=%s 环序=%s 各节点周期=%s"
               % (c["events"], c["gaps_ticks"], c["gap_constant"], c["cycle_order_ok"],
                  c["per_node_periods"]))
        ks = ("phase0", "phase1", "phase2")
        pr("   小结: OUTPUT 放电次数=%s（三相位相同=%s）；window_fires(OUT) 逐窗相同=%s；"
           "输出相位=%s（= (p+2) mod 3）"
           % ([q1[k]["out_fires_total"] for k in ks],
              len({q1[k]["out_fires_total"] for k in ks}) == 1,
              len({tuple(q1[k]["window_fires_out"]) for k in ks}) == 1,
              [_fmt_phases(sorted({f["phase"] for f in q1[k]["out_fires"]})) for k in ks]))
    q1b = p.get("q1b")
    if q1b:
        pr("\n── Q1b 窗口 = 1 个时钟周期（tick_budget=3；窗口截断效应）──")
        for k in ("phase0", "phase1", "phase2"):
            r = q1b[k]
            pr("[%s] 投递=%d OUTPUT 放电=%d 窗内输出=%s  投递步=%s  输出步=%s"
               % (k, r["deliveries"], r["out_fires_total"], r["window_fires_out"],
                  [d["step"] for w in r["windows"] for d in w["deliver"]],
                  [f["step"] for f in r["out_fires"]]))
    q2 = p.get("q2")
    if q2:
        pr("\n── Q2 相位调制边延迟（EXC→OUTPUT 的 step）──")
        pr("   [固定 step 扫描] step 相位 输出次数 输出tick 输出步 输出相位 期望相位 命中 窗内输出")
        for row in q2["fixed_step"]:
            pr("   step=%d p=%d n=%d ticks=%s steps=%s phases=%s exp=%d match=%s wf=%s"
               % (row["step"], row["phase"], row["out_fires"], row["out_ticks"],
                  row["out_steps"], _fmt_phases(row["out_phases"]), row["expected_phase"],
                  row["phase_match"], row["window_fires_out"]))
        pr("   [按相位选 step 的编码] code p step 输出次数 输出tick 输出相位 期望相位 命中")
        for row in q2["codes"]:
            pr("   %-22s p=%d step=%d n=%d ticks=%s phases=%s exp=%d match=%s"
               % (row["code"], row["phase"], row["step"], row["out_fires"],
                  row["out_ticks"], _fmt_phases(row["out_phases"]), row["expected_phase"],
                  row["phase_match"]))
    q3 = p.get("q3")
    if q3:
        inf = q3["info"]
        pr("\n── Q3 真实 SCC %s（prod_copy 内存副本）──" % SCC)
        pr("   裁入边 %d 条（%s）；clock 出边=%s；内部边=%s；build=%.1fs"
           % (inf["cut_done"], inf["cut_in_edges"], inf["out_edges_of_clock"],
              inf["clock_internal"], inf["build_s"]))
        pr("   clock 神经元=%s；STP=%s；persist 神经元=%d"
           % (inf["clock_neurons"], inf["stp"], inf["persist_ids"]))
        w = q3["seed_window"]
        pr("   W1 播种：t0=%d t1=%d ticks=%d settle=%s fallback=%s clock=%s"
           % (w["t0"], w["t1"], w["ticks"], w["rest"].get("settle_ticks"),
              w["rest"].get("fallback_reset"), w["seq"]))
        for name in ("phase0", "phase1", "zero"):
            pr("   [%s]" % name)
            for i, w in enumerate(q3["rows"][name]):
                r = w["rest"]
                pr("     W%d t0=%d ticks=%d settle=%s fallback=%s 投递步=%s 投递tick=%s 相位命中=%s"
                   % (i + 1, w["t0"], w["ticks"], r.get("settle_ticks"),
                      r.get("fallback_reset"), [d["step"] for d in w["deliver"]],
                      [d["tick"] for d in w["deliver"]], w["deliver_ok"]))
                pr("         clock=%s 主网放电 n=%d window_fires=%s %.2fs"
                   % (w["seq"], len(w["fired_set"]),
                      json.dumps(w["window_fires"], separators=(",", ":")),
                      w["elapsed_s"]))
        pr("   [相位0 vs 相位1]")
        for c in q3["compare"]:
            pr("     W%d window_fires 相同=%s 放电集合相同=%s n0=%d n1=%d 步0=%s 步1=%s settle0=%s settle1=%s"
               % (c["window"], c["wf_equal"], c["fired_equal"], c["phase0_fired_n"],
                  c["phase1_fired_n"], c["phase0_deliver_step"], c["phase1_deliver_step"],
                  c["phase0_settle"], c["phase1_settle"]))
        pr("   [投递步对照] 同一投递步 → window_fires 冲突: %s（空=唯一）"
           % (q3["step_map_conflicts"] or "无"))
        pr("   [同投递步的两相位窗口] %s"
           % [(c["window"], c["step0"], c["step1"], c["same_step"], c["wf_equal"])
              for c in q3["same_step_pairs"]])
        pr("   [固定投递步扫描 0..9（不看相位）]")
        for s in q3["step_sweep"]:
            pr("     步=%d 投递tick=%s 实际相位=%s 主网放电 n=%d settle=%s fallback=%s wf=%s"
               % (s["step"], s["deliver_tick"], s["actual_phase"], s["fired_n"],
                  s["settle"], s["fallback"],
                  json.dumps(s["window_fires"], separators=(",", ":"))))
        pr("   [零输入基线] %s" % q3["zero_baseline"])
        c = q3["clock"]
        pr("   clock 汇总: 事件=%d 间隔=%s 恒间隔=%s 环序=%s 各节点周期=%s"
           % (c["events"], c["gaps_ticks"], c["gap_constant"], c["cycle_order_ok"],
              c["per_node_periods"]))
        pr("   各条件每窗时钟放电数: %s" % q3["per_window_clock_fires"])
        pr("   时钟放电 tick（全部）: %s" % q3["clock_fire_ticks"])
    pr("\nelapsed = %.3fs" % p["elapsed_s"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="persist 时钟相位调制离线最小实验")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--snapshot", default=DEFAULT_SNAPSHOT)
    ap.add_argument("--runtime", default="view", choices=("view", "objects"))
    ap.add_argument("--small-windows", type=int, default=6)
    ap.add_argument("--q3-windows", type=int, default=6)
    ap.add_argument("--no-prod", action="store_true")
    args = ap.parse_args(argv)

    t_all = time.perf_counter()
    payload = {
        "env": {k: os.environ.get(k) for k in
                ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_REST_MODE",
                 "BRAIN_SNN_AHP_U", "BRAIN_SNN_REST_LEAK", "BRAIN_SNN_REST_QUENCH",
                 "BRAIN_SNN_MAX_REST_TICKS")},
        "runtime": args.runtime,
        "settings": MAIN,
        "small_net": {"ring": list(RING), "seed": SEED, "inp": INP, "exc": EXC,
                      "out": OUT, "w_ring": W_RING, "w_in_exc": W_IN_EXC,
                      "w_exc_out": W_EXC_OUT, "n_steps": N_STEPS,
                      "small_windows": args.small_windows},
    }
    payload["q1"] = exp_q1(args.runtime, args.small_windows)
    payload["q1b"] = exp_q1b(args.runtime, args.small_windows)
    payload["q2"] = exp_q2(args.runtime, args.small_windows)
    if not args.no_prod and os.path.exists(args.snapshot):
        t0 = time.perf_counter()
        with open(args.snapshot, "r", encoding="utf-8") as f:
            data = json.load(f)
        payload["q3_load_s"] = round(time.perf_counter() - t0, 3)
        payload["q3"] = run_q3(data, args.runtime, args.q3_windows)
        del data
        gc.collect()
    else:
        payload["q3"] = None
        payload["q3_note"] = "跳过（--no-prod 或快照不存在）"
    payload["elapsed_s"] = round(time.perf_counter() - t_all, 3)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print_report(payload)
    print("json → %s (%.3fs)" % (args.out, payload["elapsed_s"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
