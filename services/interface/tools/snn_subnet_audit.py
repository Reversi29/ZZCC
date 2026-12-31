#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""snn_subnet_audit.py — 「把一种结构内化为 SNN 子网」的离线审计工具（只读网络）。

用途：S0–S3 的通过标准自动判定（见 docs/SNN_SUBNET_INTERNALIZATION.md）。
在**内存副本**上建子网 / 裁边 / 设参数，绝不写回存档；所有运行参数显式设置
（学习开关全关、rest_mode=relax / leak 0.8 / quench 0.2 / max_rest_ticks 60），
不依赖容器 env 默认值。

审计项（每项 status: PASS / WARN / FAIL / SKIP + detail）：
  1 存在性      候选 id 是否都在 net.neurons
  2 结构        候选是否构成强连通环；环序；周期=环长×步长；P→外出边清单（=allow_out_to 或裁剪）
  3 AHP 存活    副本上 ahp_u ∈ {0, 0.05, 0.10, 0.20} 各建一次 persist 子网，播种 1 个 P 节点，
                跑 --scan-ticks 拍：环最后放电拍 / 是否自熄 / 轮转是否保持
  4 静息(relax) rest_mode=relax 建子网后跑 --windows 窗：settle_ticks / fallback_reset / quiescent
  5 读出相位    需 --readout：P→readout 边上的读出放电 tick 相对「最近一次 P 放电 tick」的滞后
                是否单值、是否沉降期放电；并估算读出边 STP 余量
  6 兼容性      全局 AHP / 读出 ahp_u / decay+refractory / STP 开关 / 外部入边

用法（容器内；绝不要 restart/stop 容器）：
    docker cp services/interface/tools/snn_subnet_audit.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py --demo --readout 4'
    # 真实网（先只读复制一份到 /tmp；绝不写 /app/config_data）：
    docker exec nebula-interface sh -c 'cp /app/config_data/snn_network.bin /tmp/prod_copy.bin'
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py \
        --net /tmp/prod_copy.bin --neurons 22234,22235 --name clock --windows 6 --out /tmp/audit.json'
"""
from __future__ import annotations

import argparse
import bisect
import gc
import json
import os
import resource
import sys
import time
from collections import deque

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# ── 审计显式写死的运行参数（不依赖容器 env）──────────────────
REST = {"mode": "relax", "eps": 0.01, "leak": 0.8, "quench": 0.2, "max_ticks": 60}
AHP_SCAN = (0.0, 0.05, 0.10, 0.20)
SCAN_TICKS = 60                 # AHP 扫描每档拍数
SURVIVE_MIN_TICKS = 30          # ahp_u=0 至少要活到的拍数（PASS 门槛）
SEED_STRENGTH = 2.0
INPUT_STRENGTH = 2.0
MAX_AUTO_INPUTS = 16
STP_FACTOR_REF = 0.71           # 单窗第 3 次传播因子的经验值（默认 STP 参数、间隔 1–3 拍）

# 小网（与 services/brain/test_snn_clock_readout.py 的 _build 同口径）
DEMO_N = 24
DEMO_RING = (0, 1, 2)
DEMO_SEED = 3
DEMO_READOUT = 4
DEMO_PHASE_OUT = 5
DEMO_INP, DEMO_MID, DEMO_SINK, DEMO_OUTP = 16, 17, 19, 20

STATUS_ORDER = {"FAIL": 0, "WARN": 1, "PASS": 2, "SKIP": 3}


# ── 基础构件 ────────────────────────────────────────────────

def _tune(net) -> None:
    """显式设运行参数（不依赖 env 默认值）。"""
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick
    net._exploration_rate = 0.0
    net.rest_mode = REST["mode"]
    net.rest_eps = REST["eps"]
    net.rest_leak = REST["leak"]
    net.rest_quench = REST["quench"]
    net.max_rest_ticks = REST["max_ticks"]


def build_demo_net():
    """自检用小网：24 神经元；时钟环 0→1→2→0；读出 4/5；主网 16→17→{19,20}。

    不含任何子网声明（由审计流程自己划），STP 关（stp_u_dep=stp_u_fac=0）。
    """
    from services.brain.snn import NeuronType
    from services.brain.snn_vectorized import SNNVectorized

    net = SNNVectorized(DEMO_N)
    _tune(net)
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    net.add_neuron(DEMO_INP, NeuronType.INPUT)
    net.add_neuron(DEMO_MID, NeuronType.EXCITATORY)
    net.add_neuron(DEMO_SINK, NeuronType.EXCITATORY, threshold=10.0)   # 只收不放，留残余迫使沉降
    net.add_neuron(DEMO_OUTP, NeuronType.OUTPUT)
    net.connect(DEMO_INP, DEMO_MID, weight=2.0, step=1)
    net.connect(DEMO_MID, DEMO_SINK, weight=2.0, step=1)
    net.connect(DEMO_MID, DEMO_OUTP, weight=2.0, step=2)
    for i in DEMO_RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(DEMO_SEED, NeuronType.INPUT)
    net.connect(DEMO_SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)
    net.add_neuron(DEMO_READOUT, NeuronType.EXCITATORY)
    net.connect(0, DEMO_READOUT, weight=1.2, step=1)
    net.add_neuron(DEMO_PHASE_OUT, NeuronType.EXCITATORY, threshold=1.5, decay=0.2)
    net.neurons[DEMO_PHASE_OUT].refractory = 0
    net.connect(0, DEMO_PHASE_OUT, weight=1.2, step=2)
    net.connect(1, DEMO_PHASE_OUT, weight=1.2, step=1)
    net.set_ahp(0.15, 15)
    net._sync_stp_params_to_edges()
    net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def load_net_data(path: str):
    """只读加载存档 → 顶层 dict（.bin 走 netbin.read_bin，.json 走 json.load）。"""
    if path.lower().endswith(".bin"):
        from services.brain import netbin
        data = netbin.read_bin(path, verify=True)
        data.pop("_bin_bad_records", None)
        return data, "bin"
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data, "json"


def _new_net(data):
    """从顶层 dict 建一份新的向量化网络（副本；不改 data）。"""
    from services.brain.snn_vectorized import SNNVectorized
    net = SNNVectorized.from_dict(data)
    _tune(net)
    return net


def _parse_ids(text: str):
    out = []
    for tok in str(text).replace("，", ",").split(","):
        tok = tok.strip()
        if tok:
            out.append(int(tok))
    return out


def _auto_inputs(net):
    """缺省输入：INPUT 型神经元按 id 升序取前 16 个（真实网 = 0..15）。"""
    from services.brain.snn import NeuronType
    ids = sorted(int(n.id) for n in net.neurons
                 if n.neuron_type == NeuronType.INPUT)
    return ids[:MAX_AUTO_INPUTS]


def _valid_ids(net):
    return {int(n.id) for n in net.neurons}


# ── 结构分析 ────────────────────────────────────────────────

def _structure(net, P):
    """子图分析：内部出边、外部出边、外部入边、环序、SCC 判定。"""
    Pset = set(P)
    out_edges = net.out_edges
    in_edges = getattr(net, "in_edges", {}) or {}
    internal = {}          # src -> [(tgt, weight, step)]
    ext_out = {}           # src -> [(tgt, weight, step)]
    for s in P:
        for tgt, c in (out_edges.get(s) or {}).items():
            row = (int(tgt), round(float(c.weight), 4), int(c.step))
            if tgt in Pset:
                internal.setdefault(s, []).append(row)
            else:
                ext_out.setdefault(s, []).append(row)
    ext_in = {}            # tgt -> [(src, weight, step)]
    for t in P:
        for src, c in (in_edges.get(t) or {}).items():
            if src not in Pset:
                ext_in.setdefault(t, []).append((int(src), round(float(c.weight), 4), int(c.step)))
    succ = {s: sorted({t for t, _w, _st in internal.get(s, [])}) for s in P}
    # 强连通：从任意节点出发可达全部（子图内）
    def _reach(start, graph):
        seen = {start}
        dq = deque([start])
        while dq:
            u = dq.popleft()
            for v in graph.get(u, []):
                if v not in seen:
                    seen.add(v)
                    dq.append(v)
        return seen
    rev = {}
    for u, vs in succ.items():
        for v in vs:
            rev.setdefault(v, []).append(u)
    reach_ok = (len(_reach(P[0], succ)) == len(P)
                and len(_reach(P[0], rev)) == len(P))
    # 环序：每个节点恰有 1 条内部出边且构成覆盖全部节点的单环
    cycle = None
    if all(len(succ[s]) == 1 for s in P):
        order, cur, seen = [], P[0], set()
        while cur not in seen:
            seen.add(cur)
            order.append(cur)
            cur = succ[cur][0]
        if cur == P[0] and len(order) == len(P):
            cycle = order
    steps = sorted({st for s in P for _t, _w, st in internal.get(s, [])})
    weights = sorted({w for s in P for _t, w, _st in internal.get(s, [])})
    ext_targets = sorted({t for s in P for t, _w, _st in ext_out.get(s, [])})
    in_edges_total = sum(len(v) for v in ext_in.values())
    period = None
    event_gap = None
    if cycle and len(steps) == 1:
        event_gap = int(steps[0])            # 相邻两次 P 放电（任意节点）的间隔
        period = len(cycle) * event_gap      # 同一节点两次放电的间隔（环周期）
    return {
        "internal": {str(s): [[t, w, st] for t, w, st in v] for s, v in sorted(internal.items())},
        "ext_out": {str(s): [[t, w, st] for t, w, st in v] for s, v in sorted(ext_out.items())},
        "ext_in": {str(t): [[s, w, st] for s, w, st in v] for t, v in sorted(ext_in.items())},
        "allow_out_to": ext_targets,
        "ext_out_edges": sum(len(v) for v in ext_out.values()),
        "ext_in_edges": in_edges_total,
        "succ": succ,
        "strongly_connected": bool(reach_ok),
        "cycle": cycle,
        "cycle_len": len(cycle) if cycle else None,
        "internal_steps": steps,
        "internal_weights": weights,
        "period": period,
        "event_gap": event_gap,
        "each_has_internal_out": bool(all(succ[s] for s in P)),
    }


def _cadence(events, succ, P):
    """放电事件 [(tick, nid)] 的轮转/间隔统计。"""
    Pset = set(P)
    gaps = sorted({b[0] - a[0] for a, b in zip(events, events[1:])})
    order_ok = None
    if succ is not None and all(len(succ.get(s, [])) == 1 for s in P) and len(P) > 1:
        order_ok = all(b[1] in succ.get(a[1], []) for a, b in zip(events, events[1:]))
    elif len(P) == 1:
        order_ok = all(a[1] == b[1] for a, b in zip(events, events[1:]))
    return {"gaps": gaps, "order_ok": order_ok,
            "gap_constant": bool(len(gaps) == 1)}


# ── 各审计项 ────────────────────────────────────────────────

def _chk(cid, title, status, detail, data=None):
    row = {"id": cid, "title": title, "status": status, "detail": detail}
    if data is not None:
        row["data"] = data
    return row


def check_existence(net, P, readout):
    ids = _valid_ids(net)
    missing = [nid for nid in P if nid not in ids]
    detail = "%d/%d 个候选神经元存在" % (len(P) - len(missing), len(P))
    if readout is not None:
        detail += "；readout=%s %s" % (readout, "存在" if readout in ids else "不存在")
    if missing:
        return _chk("existence", "存在性", "FAIL",
                    detail + "；缺失: %s" % missing, {"missing": missing})
    return _chk("existence", "存在性", "PASS", detail, {"missing": []})


def check_structure(net, P, st):
    ok = st["strongly_connected"] and st["each_has_internal_out"] and len(P) >= 2
    parts = ["候选 %d 个；内部边 %d 条；强连通=%s；每点有内部出边=%s"
             % (len(P), sum(len(v) for v in st["internal"].values()),
                st["strongly_connected"], st["each_has_internal_out"])]
    if st["cycle"]:
        parts.append("环序 %s；内部步长 %s；权重 %s；期望周期=%s 拍（相邻事件间隔 %s 拍）"
                     % ("→".join(str(x) for x in st["cycle"]) + "→" + str(st["cycle"][0]),
                        st["internal_steps"], st["internal_weights"], st["period"],
                        st["event_gap"]))
    elif not (st["strongly_connected"] and st["each_has_internal_out"]):
        parts.append("候选子图不是强连通环（无法内化为振荡器）")
    else:
        parts.append("子图是强连通分量但不是「单出边单环」（一般 SCC：%d 节点，无唯一环序）"
                     % len(P))
    parts.append("P→外出边 %d 条 → 落点(allow_out_to 或裁剪): %s"
                 % (st["ext_out_edges"], st["allow_out_to"]))
    parts.append("外→P 入边 %d 条" % st["ext_in_edges"])
    status = "PASS" if ok else "FAIL"
    if ok and not st["cycle"]:
        status = "WARN"
    if ok and st["cycle"] and st["period"] is None:
        parts.append("注意：内部边步长不一致，周期不唯一")
    return _chk("structure", "结构(环/SCC/出边)", status, "；".join(parts),
                {k: st[k] for k in ("internal", "ext_out", "ext_in", "allow_out_to",
                                    "ext_out_edges", "ext_in_edges", "strongly_connected",
                                    "cycle", "cycle_len", "internal_steps",
                                    "internal_weights", "period", "event_gap")})


def _cut_external_in(net, P, st):
    """裁掉「外→P」入边（副本上），返回裁掉条数。"""
    n = 0
    for tgt, rows in st["ext_in"].items():
        for src, _w, _st in rows:
            if net.disconnect(src, int(tgt)):
                n += 1
    return n


def check_ahp_scan(data, P, name, st, seed, ticks):
    """AHP 扫描：各 ahp_u 下环存活/自熄/轮转。"""
    rows = []
    for u in AHP_SCAN:
        net = _new_net(data)
        _cut_external_in(net, P, st)
        net.set_subnet(list(P), name, rest_mode="persist", ahp_u=u,
                       allow_out_to=st["allow_out_to"] or None)
        if hasattr(net, "invalidate_cache"):
            net.invalidate_cache(rebuild=True)
        net.reset_stp()
        Pset = set(P)
        events = []

        def _hook(t, _net=net, _P=Pset, _ev=events):
            for nid in _P:
                if _net.neurons[nid].is_firing:
                    _ev.append((int(t), int(nid)))

        net.post_step_hook = _hook
        t_start = int(net.time)
        net.inject_input(int(seed), SEED_STRENGTH)
        for _ in range(int(ticks)):
            net.step()
        cad = _cadence(events, st["succ"], P)
        last_tick = events[-1][0] if events else None
        rel_last = (last_tick - t_start) if last_tick is not None else None
        row = {
            "ahp_u": u,
            "events": len(events),
            "first_tick": events[0][0] if events else None,
            "last_tick": last_tick,
            "rel_first_tick": (events[0][0] - t_start) if events else None,
            "rel_last_tick": rel_last,
            "alive": bool(rel_last is not None and rel_last >= SURVIVE_MIN_TICKS),
            "full_run": bool(rel_last is not None and rel_last >= int(ticks) - 1),
            "gaps": cad["gaps"],
            "gap_constant": cad["gap_constant"],
            "order_ok": cad["order_ok"],
            "per_node_fires": {str(n): sum(1 for _t, x in events if x == n) for n in P},
            "seq_head": "".join(str(x) for _t, x in events[:12]),
        }
        rows.append(row)
        del net
        gc.collect()
    u0 = rows[0]
    # 判定：ahp_u=0 活过 30+ 拍、轮转保持、间隔恒定（若已知期望间隔则必须等于它）
    ok = bool(u0["alive"] and u0["order_ok"] is not False and u0["gap_constant"])
    if st.get("event_gap") is not None and u0["gaps"] and u0["gaps"] != [st["event_gap"]]:
        ok = False
    died = [r for r in rows[1:] if not r["alive"]]
    parts = ["ahp_u=0: 事件%d 首拍+%s 末拍+%s 间隔%s 轮转=%s → %s"
             % (u0["events"], u0["rel_first_tick"], u0["rel_last_tick"], u0["gaps"],
                u0["order_ok"], "存活" if u0["alive"] else "自熄")]
    for r in rows[1:]:
        _st = "跑满 %d 拍仍存活" % int(ticks) if r["full_run"] else (
            "活过 %d 拍后衰减（末拍+%s，事件 %d）" % (SURVIVE_MIN_TICKS, r["rel_last_tick"], r["events"])
            if r["alive"] else "自熄（末拍+%s，事件 %d）" % (r["rel_last_tick"], r["events"]))
        parts.append("ahp_u=%.2f: %s" % (r["ahp_u"], _st))
    if died:
        parts.append("提示：ahp_u>0 下自熄 → 该子网必须 ahp_u=0.0（全局 AHP 会熄环）")
    else:
        parts.append("提示：ahp_u>0 下仍存活（权重余量大），但子网仍应显式 ahp_u=0.0")
    return _chk("ahp_survival", "时钟存活(AHP 扫描)", "PASS" if ok else "FAIL",
                "；".join(parts),
                {"ticks": int(ticks), "rows": rows})


def _run_windows(data, P, name, st, readout, inputs, seed, windows, synth=False,
                 synth_weight=None):
    """按建议配置建副本并跑 windows 个推理窗，返回逐窗读数与观测记录。"""
    net = _new_net(data)
    net.set_subnet(list(P), name, rest_mode="persist", ahp_u=0.0,
                   allow_out_to=st["allow_out_to"] or None)
    if readout is not None:
        net.set_subnet([int(readout)], "readout", rest_mode="relax", ahp_u=0.0)
    synth_info = None
    if readout is not None and synth:
        Pset = set(P)
        srcs = [s for s in P if readout in (net.out_edges.get(s) or {})]
        if not srcs:
            src = int(P[0])
            thr = float(net.neurons[readout].threshold)
            w = float(synth_weight) if synth_weight is not None else round(thr * 1.2, 3)
            net.connect(src, readout, weight=w, step=1)
            synth_info = {"src": src, "tgt": int(readout), "weight": w, "step": 1}
            st = dict(st)
            st["allow_out_to"] = sorted(set(st["allow_out_to"]) | {int(readout)})
            net.set_subnet(list(P), name, rest_mode="persist", ahp_u=0.0,
                           allow_out_to=st["allow_out_to"] or None)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    watch = set(P) | ({int(readout)} if readout is not None else set())
    rec = []                     # [(tick, [watch ids that fired])]

    def _hook(t, _net=net, _w=watch, _rec=rec):
        _rec.append((int(t), [nid for nid in _w if _net.neurons[nid].is_firing]))

    net.post_step_hook = _hook
    rows = []
    for k in range(int(windows)):
        ins = list(inputs)
        if k == 0 and seed is not None and int(seed) not in ins:
            ins.append(int(seed))
        t0 = int(net.time)
        n0 = len(rec)
        net.step_with_learning(ins, INPUT_STRENGTH)
        t1 = int(net.time)
        r = dict(net._last_rest_info)
        rows.append({"window": k + 1, "t0": t0, "t1": t1,
                     "ticks": len(rec) - n0,
                     "settle_ticks": int(r.get("settle_ticks", 0)),
                     "fallback_reset": bool(r.get("fallback_reset")),
                     "quiescent": r.get("quiescent"),
                     "max_membrane": r.get("max_membrane"),
                     "persist_neurons": r.get("persist_neurons"),
                     "mode": r.get("mode")})
    return net, rows, rec, synth_info, st


def check_relax(rows, st, windows):
    """静息契约：全部 fallback=False 且 settle_ticks>0（首窗允许 0）。"""
    n = len(rows)
    bad_fb = [r["window"] for r in rows if r["fallback_reset"]]
    zero = [r["window"] for r in rows if r["settle_ticks"] <= 0 and r["window"] != 1]
    parts = ["窗数=%d；settle_ticks=%s；fallback_reset=%s；quiescent=%s"
             % (n, [r["settle_ticks"] for r in rows],
                [r["fallback_reset"] for r in rows],
                [r["quiescent"] for r in rows])]
    status = "PASS"
    if bad_fb:
        status = "FAIL"
        parts.append("兜底强清发生在窗 %s（沉降超过 max_rest_ticks=%d）→ 加大 max_rest_ticks 或查主网残余"
                     % (bad_fb, REST["max_ticks"]))
    if zero:
        status = "FAIL"
        parts.append("窗 %s 没有走沉降（settle_ticks=0）→ 主网本已静默或 rest_mode 未生效" % zero)
    if n < 2:
        status = "WARN" if status == "PASS" else status
        parts.append("只跑了 1 窗，无法判断跨窗静息 → 建议 --windows 6")
    return _chk("relax", "静息(relax)", status, "；".join(parts), {"windows": rows})


def _edge_stp_on(conn) -> bool:
    return (float(getattr(conn, "_stp_u_dep", 0.0) or 0.0) > 0.0
            or float(getattr(conn, "_stp_u_fac", 0.0) or 0.0) > 0.0)


def _stp_factors(conn, gap, n=3):
    """按 Connection.stp_factor 同式模拟 n 次传播的传递因子（相邻间隔 gap 拍）。"""
    u_dep = float(getattr(conn, "_stp_u_dep", 0.0) or 0.0)
    u_fac = float(getattr(conn, "_stp_u_fac", 0.0) or 0.0)
    if u_dep <= 0.0 and u_fac <= 0.0:
        return [1.0] * n
    max_dep = float(getattr(conn, "_stp_max_dep", 0.70))
    max_fac = float(getattr(conn, "_stp_max_fac", 0.60))
    tau_dep = max(1, int(getattr(conn, "_stp_tau_dep", 12)))
    tau_fac = max(1, int(getattr(conn, "_stp_tau_fac", 90)))
    dep = fac = 0.0
    last = None
    out = []
    for _ in range(n):
        if last is not None and gap > 0:
            dep *= (1.0 - 1.0 / tau_dep) ** gap
            fac *= (1.0 - 1.0 / tau_fac) ** gap
        out.append((1.0 - dep) * (1.0 + fac))
        last = 0
        dep = min(max_dep, dep + u_dep)
        fac = min(max_fac, fac + u_fac * (1.0 - fac))
    return out


def check_readout(net, P, st, readout, rec, rows, synth_info):
    """读出相位：滞后是否单值 + 沉降期是否放电 + STP 余量。"""
    if readout is None:
        return _chk("readout_phase", "读出相位", "SKIP",
                    "未指定 --readout（只做结构/时钟/静息审计）")
    ids = _valid_ids(net)
    if int(readout) not in ids:
        return _chk("readout_phase", "读出相位", "FAIL",
                    "readout=%s 不在 net.neurons" % readout)
    ro = int(readout)
    Pset = set(P)
    if ro in Pset:
        return _chk("readout_phase", "读出相位", "FAIL", "readout 不能与候选子网同一批神经元")
    edges = [(s, c) for s in P for c in [(net.out_edges.get(s) or {}).get(ro)] if c is not None]
    if not edges:
        return _chk("readout_phase", "读出相位", "WARN",
                    "无读出边（P 没有任何一条出边指向 %d）→ 先补 P→readout 专用读出边，或加 --synth-readout 试算"
                    % ro, {"edges": 0})
    # 事件
    p_ticks = sorted(t for t, ids_ in rec if any(n in Pset for n in ids_))
    ro_ticks = sorted(t for t, ids_ in rec if ro in ids_)
    settle_ranges = [(r["t0"], r["t0"] + r["settle_ticks"]) for r in rows]
    in_settle = [t for t in ro_ticks
                 if any(a < t <= b for a, b in settle_ranges)]
    if not p_ticks:
        return _chk("readout_phase", "读出相位", "FAIL", "候选子网在窗口内从未放电（时钟没跑）")
    # 相位签名：对每条读出边的源节点 s，滞后 = tick - 最近一次 s 放电的 tick
    # （同一读出若收多条边 → 签名是元组，例如同拍重合解码 (1, 2)）
    srcs = sorted({int(s) for s, _c in edges})
    per_src = {s: sorted(t for t, ids_ in rec if s in ids_) for s in srcs}
    sigs = []
    for t in ro_ticks:
        sig = []
        for s in srcs:
            ts = per_src[s]
            i = bisect.bisect_right(ts, t) - 1
            sig.append(-1 if i < 0 else int(t - ts[i]))
        sigs.append(tuple(sig))
    sig_set = sorted(set(sigs))
    # 参考：相对「最近一次任意 P 放电」的滞后（lead 的原始口径）
    lag_last_p = sorted({int(t - p_ticks[bisect.bisect_right(p_ticks, t) - 1])
                         for t in ro_ticks if bisect.bisect_right(p_ticks, t) > 0})
    period = st["period"]
    parts = ["P 放电 %d 次；readout 放电 %d 次；相位签名(按边源 %s 的滞后)=%s；"
             "参考滞后(相对最近 P 放电)=%s"
             % (len(p_ticks), len(ro_ticks), srcs, [list(x) for x in sig_set], lag_last_p)]
    if not ro_ticks:
        parts.append("readout 从未放电 → 检查读出边权重/阈值（AHP 抬阈、STP 抑制、decay 过低）")
        return _chk("readout_phase", "读出相位", "FAIL", "；".join(parts),
                    {"lag_set": [], "ro_ticks": [], "edges": 0})
    status = "PASS"
    if len(sig_set) != 1:
        status = "WARN"
        parts.append("相位签名不是单值（%d 种）→ 读出会被多相位触发；相位解码读出建议 decay≈0.2 / refractory=0"
                     % len(sig_set))
    if in_settle:
        status = "FAIL"
        parts.append("沉降期放电 %d 次（tick=%s）→ 读出边静音未生效或 readout 有残余膜电位"
                     % (len(in_settle), in_settle[:8]))
    # STP 余量：边每次被源放电触达；间隔取「同一 P 节点两次放电」的周期
    ro_gap = sorted({b - a for a, b in zip(ro_ticks, ro_ticks[1:])})
    gap = int(period) if period else (int(ro_gap[0]) if ro_gap else 1)
    thr = float(net.neurons[ro].threshold)
    stp_rows = []
    for s, c in edges:
        fac = _stp_factors(c, gap, 3)
        eff = float(c.weight) * fac[-1]
        stp_on = _edge_stp_on(c)
        stp_rows.append({"src": int(s), "weight": round(float(c.weight), 4),
                         "step": int(c.step), "factors": [round(x, 4) for x in fac],
                         "eff_weight_3rd": round(eff, 4), "threshold": thr,
                         "stp_on": bool(stp_on)})
        if stp_on and eff <= thr:
            status = "WARN" if status == "PASS" else status
            parts.append("边 %d→%d 第 3 次传播有效权重 %.3f ≤ 阈值 %.3f（STP 抑制）→ 建议 stp:\"off\" 或留余量"
                         % (int(s), ro, eff, thr))
        elif stp_on:
            parts.append("边 %d→%d STP 开：第 3 次传播因子 %.3f（有效权重 %.3f vs 阈值 %.3f，余量 %.3f）"
                         % (int(s), ro, fac[-1], eff, thr, eff - thr))
        else:
            parts.append("边 %d→%d STP 关（因子 1.0，权重 %.3f vs 阈值 %.3f）"
                         % (int(s), ro, float(c.weight), thr))
    if synth_info:
        parts.append("（副本上补了一条 P→readout 边：%s）" % synth_info)
    return _chk("readout_phase", "读出相位", status, "；".join(parts),
                {"sig_set": [list(x) for x in sig_set], "srcs": srcs,
                 "lag_last_p": lag_last_p, "period": period, "stp_gap": gap,
                 "ro_ticks": ro_ticks, "p_ticks": p_ticks,
                 "ro_fired_in_settle": in_settle, "edges": stp_rows,
                 "synth": synth_info})


def check_compat(net, P, st, readout, phase_data):
    """兼容性提示（对「应用建议配置之后」的状态评估）。"""
    issues = []
    warns = []
    g_ahp = float(getattr(net, "ahp_u", 0.0) or 0.0)
    if g_ahp > 0.0:
        issues.append("全局 ahp_u=%.3f > 0 → 候选子网必须显式 ahp_u=0.0（建议配置已含）" % g_ahp)
        if readout is None:
            warns.append("全局 AHP %.3f 会抬阈：若有读出神经元，需与候选子网一样划入 ahp_u=0 的子网" % g_ahp)
        else:
            cur = net.neurons[int(readout)].subnet
            cur_u = (getattr(net, "subnet_ahp", None) or {}).get(cur, None) if cur else None
            if cur_u is not None and float(cur_u) > 0.0:
                warns.append("readout 当前所在子网 %r 的 ahp_u=%s > 0（会被抬阈）" % (cur, cur_u))
    stp_dep = float(getattr(net, "stp_u_dep", 0.0) or 0.0)
    stp_fac = float(getattr(net, "stp_u_fac", 0.0) or 0.0)
    if stp_dep > 0.0 or stp_fac > 0.0:
        warns.append("STP 开启（u_dep=%s, u_fac=%s）→ 读出边每窗重置但窗内会累积：建议 stp:\"off\" 或留权重余量"
                     % (stp_dep, stp_fac))
    else:
        issues.append("STP 关闭（u_dep=0, u_fac=0）")
    if readout is not None and int(readout) < len(net.neurons):
        n = net.neurons[int(readout)]
        p_in = sum(1 for s in P if int(readout) in (net.out_edges.get(s) or {}))
        if p_in >= 2 and (float(n.decay) > 0.3 or int(n.refractory) > 0):
            warns.append("readout 收 %d 条 P 入边（同拍重合解码），但 decay=%.2f / refractory=%d："
                         "相位读出需 decay≈0.2、refractory=0（默认 0.95/3 会累出假放电或丢边）"
                         % (p_in, float(n.decay), int(n.refractory)))
        elif phase_data and len(phase_data.get("sig_set") or []) > 1:
            warns.append("读出滞后非单值，建议 readout decay≈0.2 / refractory=0（当前 %.2f/%d）"
                         % (float(n.decay), int(n.refractory)))
        elif p_in >= 2:
            issues.append("readout 收 %d 条 P 入边（同拍重合解码），decay=%.2f refractory=%d（建议值 0.2/0）"
                          % (p_in, float(n.decay), int(n.refractory)))
        else:
            issues.append("readout decay=%.2f refractory=%d（单边读出，默认值可用）"
                          % (float(n.decay), int(n.refractory)))
    # 外部入边：非 INPUT 源的入边会扰动时钟相位
    from services.brain.snn import NeuronType
    non_input = []
    for tgt, rows in st["ext_in"].items():
        for src, w, step in rows:
            if int(src) < len(net.neurons) and net.neurons[int(src)].neuron_type != NeuronType.INPUT:
                non_input.append((int(src), int(tgt)))
    if non_input:
        warns.append("候选有 %d 条非 INPUT 源的外部入边（例 %s）→ 主网活动会扰动时钟相位；"
                     "建议在配置里裁剪（或确认可接受）" % (len(non_input), non_input[:4]))
    elif st["ext_in_edges"]:
        issues.append("外部入边 %d 条均来自 INPUT 型神经元（可当播种边，不必裁）" % st["ext_in_edges"])
    status = "WARN" if warns else "PASS"
    parts = warns + issues
    return _chk("compat", "兼容性", status, "；".join(parts) if parts else "无提示",
                {"warns": warns, "notes": issues})


# ── 建议配置 ────────────────────────────────────────────────

def build_suggested_config(P, name, st, readout, net, phase_data):
    stp_on = float(getattr(net, "stp_u_dep", 0.0) or 0.0) > 0.0 or \
        float(getattr(net, "stp_u_fac", 0.0) or 0.0) > 0.0
    subs = [{
        "name": str(name),
        "neurons": [int(x) for x in P],
        "rest_mode": "persist",
        "ahp_u": 0.0,
        "allow_out_to": [int(x) for x in st["allow_out_to"]],
        "stp": "off" if stp_on else "reset",
        "mode": "shadow",
    }]
    if readout is not None and int(readout) not in set(P):
        subs.append({
            "name": "readout",
            "neurons": [int(readout)],
            "rest_mode": "relax",
            "ahp_u": 0.0,
            "allow_out_to": [],
            "stp": "off" if stp_on else "reset",
            "mode": "shadow",
        })
    return {"version": 1, "subnets": subs}


# ── 主流程 ──────────────────────────────────────────────────

def _print_table(checks):
    w1, w2 = 26, 6
    print("")
    print("%-*s %-*s %s" % (w1, "项目", w2, "状态", "说明"))
    print("-" * (w1 + w2 + 2) + "-" * 60)
    for c in checks:
        print("%-*s %-*s %s" % (w1, "%s %s" % (c["id"], c["title"]), w2, c["status"], c["detail"]))
    print("")


def run(args):
    t_all = time.perf_counter()
    timing = {}
    # 运行路径 / 模式显式写死（不读 env 默认）
    os.environ["BRAIN_SNN_RUNTIME"] = args.runtime
    os.environ["BRAIN_SNN_MODE"] = "vectorized"
    os.environ["BRAIN_SNN_BIN"] = ""

    if args.demo:
        if args.net:
            raise SystemExit("--demo 与 --net 不能同时使用")
        net0 = build_demo_net()
        data = net0.to_dict()
        net_kind = "demo"
        net_label = "<demo>"
        P = _parse_ids(args.neurons) if args.neurons else list(DEMO_RING)
        timing["load_s"] = 0.0
    else:
        if not args.net:
            raise SystemExit("需要 --net <path> 或 --demo")
        if not args.neurons:
            raise SystemExit("--net 模式下必须用 --neurons 指定候选（逗号分隔）")
        t0 = time.perf_counter()
        data, net_kind = load_net_data(args.net)
        timing["load_s"] = round(time.perf_counter() - t0, 3)
        net0 = _new_net(data)
        net_label = args.net
        P = _parse_ids(args.neurons)
    t0 = time.perf_counter()
    ids = _valid_ids(net0)
    if any(nid not in ids for nid in P):
        missing = [nid for nid in P if nid not in ids]
        chk = _chk("existence", "存在性", "FAIL", "缺失: %s" % missing, {"missing": missing})
        checks = [chk] + [
            _chk("structure", "结构(环/SCC/出边)", "SKIP", "候选缺失，无法继续"),
            _chk("ahp_survival", "时钟存活(AHP 扫描)", "SKIP", "候选缺失，无法继续"),
            _chk("relax", "静息(relax)", "SKIP", "候选缺失，无法继续"),
            _chk("readout_phase", "读出相位", "SKIP", "候选缺失，无法继续"),
            _chk("compat", "兼容性", "SKIP", "候选缺失，无法继续"),
        ]
        out = {"net": net_label, "net_kind": net_kind, "neurons": [int(x) for x in P],
               "name": args.name, "readout": args.readout, "windows": int(args.windows),
               "checks": checks, "suggested_config": None, "verdict": "FAIL",
               "elapsed_s": round(time.perf_counter() - t_all, 3), "timing": timing,
               "runtime": args.runtime, "params": {"rest": REST, "ahp_scan": list(AHP_SCAN),
                                                   "scan_ticks": int(args.scan_ticks)},
               "max_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)}
        return out

    st = _structure(net0, P)
    timing["structure_s"] = round(time.perf_counter() - t0, 3)
    checks = [check_existence(net0, P, args.readout), check_structure(net0, P, st)]

    # 播种节点：缺省取环序首节点（或 P[0]）
    seed = args.seed
    if seed is None:
        seed = st["cycle"][0] if st["cycle"] else P[0]
    seed = int(seed)
    if seed not in set(P):
        seed = P[0]

    t0 = time.perf_counter()
    if st["strongly_connected"] and st["each_has_internal_out"]:
        checks.append(check_ahp_scan(data, P, args.name, st, seed, args.scan_ticks))
    else:
        checks.append(_chk("ahp_survival", "时钟存活(AHP 扫描)", "SKIP",
                           "候选不是强连通环，跳过存活扫描"))
    timing["ahp_scan_s"] = round(time.perf_counter() - t0, 3)

    # 输入：显式或 auto（INPUT 型前 16 个）
    if str(args.inputs).strip().lower() == "auto":
        inputs = _auto_inputs(net0)
    else:
        inputs = _parse_ids(args.inputs)

    t0 = time.perf_counter()
    net_run, rows, rec, synth_info, st2 = _run_windows(
        data, P, args.name, st, args.readout, inputs, seed, args.windows,
        synth=bool(args.synth_readout), synth_weight=args.synth_readout_weight)
    timing["windows_s"] = round(time.perf_counter() - t0, 3)
    checks.append(check_relax(rows, st, args.windows))
    chk_ro = check_readout(net_run, P, st2, args.readout, rec, rows, synth_info)
    checks.append(chk_ro)
    checks.append(check_compat(net0, P, st2, args.readout, chk_ro.get("data") or {}))

    verdict = "PASS"
    if any(c["status"] == "FAIL" for c in checks):
        verdict = "FAIL"
    elif any(c["status"] == "WARN" for c in checks):
        verdict = "WARN"

    sug = build_suggested_config(P, args.name, st2, args.readout, net0, chk_ro.get("data") or {})
    del net_run
    gc.collect()
    out = {
        "net": net_label, "net_kind": net_kind, "neurons": [int(x) for x in P],
        "name": args.name, "readout": args.readout, "seed": seed,
        "inputs": inputs, "windows": int(args.windows), "runtime": args.runtime,
        "checks": checks, "suggested_config": sug, "verdict": verdict,
        "elapsed_s": round(time.perf_counter() - t_all, 3), "timing": timing,
        "params": {"rest": REST, "ahp_scan": list(AHP_SCAN),
                   "scan_ticks": int(args.scan_ticks),
                   "seed_strength": SEED_STRENGTH, "input_strength": INPUT_STRENGTH,
                   "survive_min_ticks": SURVIVE_MIN_TICKS},
        "graph": {"num_neurons": len(net0.neurons),
                  "num_edges": sum(len(v) for v in net0.out_edges.values())},
        "max_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1),
    }
    return out


def print_report(out):
    print("=" * 78)
    print("SNN 子网内化审计  net=%s (%s)  候选=%s  子网名=%s  readout=%s  runtime=%s"
          % (out["net"], out["net_kind"], out["neurons"], out["name"],
             out["readout"], out["runtime"]))
    print("=" * 78)
    _print_table(out["checks"])
    print("verdict: %s   耗时 %ss（%s）  峰值内存 %s MB"
          % (out["verdict"], out["elapsed_s"], out["timing"], out.get("max_rss_mb")))
    if out.get("suggested_config"):
        print("\n建议配置（subnet-config schema；mode 起步 shadow，灰度通过后改 live）：")
        print(json.dumps(out["suggested_config"], ensure_ascii=False, indent=2))
    else:
        print("\n（候选缺失，无建议配置）")


def main(argv=None):
    ap = argparse.ArgumentParser(description="SNN 子网内化离线审计（只读网络，输出 JSON + 表格）")
    ap.add_argument("--net", default="", help="网络存档路径（.bin / .json，只读）")
    ap.add_argument("--neurons", default="", help="候选神经元 id，逗号分隔（--demo 缺省 0,1,2）")
    ap.add_argument("--name", default="clock", help="子网名（缺省 clock）")
    ap.add_argument("--readout", type=int, default=None, help="读出神经元 id（缺省=不做相位项）")
    ap.add_argument("--demo", action="store_true", help="不读文件，用内置 24 神经元小网自检")
    ap.add_argument("--out", default="", help="JSON 输出路径（缺省只打印）")
    ap.add_argument("--windows", type=int, default=6, help="relax/读出 观测窗数（缺省 6）")
    ap.add_argument("--runtime", default="objects", choices=("objects", "view"),
                    help="SNN 传播实现（缺省 objects；线上为 view）")
    ap.add_argument("--seed", type=int, default=None, help="播种节点（缺省=环序首节点）")
    ap.add_argument("--inputs", default="auto", help='逗号分隔的输入 id；auto=INPUT 型前 16 个')
    ap.add_argument("--scan-ticks", type=int, default=SCAN_TICKS, help="AHP 扫描每档拍数（缺省 60）")
    ap.add_argument("--synth-readout", action="store_true",
                    help="无 P→readout 边时在副本上补一条（仅审计试算，不改存档）")
    ap.add_argument("--synth-readout-weight", type=float, default=None,
                    help="补边权重（缺省=readout 阈值×1.2）")
    args = ap.parse_args(argv)

    out = run(args)
    print_report(out)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("json → %s" % args.out)
    return 0 if out["verdict"] != "FAIL" else 1


if __name__ == "__main__":
    sys.exit(main())
