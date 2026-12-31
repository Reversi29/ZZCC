#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""snn_clock_seed_experiment.py — 时钟子网「种子边 + 专用读出神经元」离线实验（2026-12-31）。

只读实验：只在**内存副本**上改（加载的是 /tmp 下的副本 .bin，绝不写 data/、
不写 /app/config_data、不 restart 容器）。

问题
----
线上影子模式挂的时钟子网 [22234,22235]（persist, ahp_u=0）从没放过电
（fire_count=0，无种子）→ 时钟不响、影子统计 subnets 为空。本实验在真实网的
只读副本上补三样东西并给数字：

  1. 种子边   INPUT(15) → 22234   （每窗被踢一次；w=1.2, step=1）
  2. 读出边   22234 → READOUT(208)（w=1.2, step=1；208 是孤立 EXC，无入出边）
  3. 读出子网 readout = [208]，ahp_u=0（全局 AHP 0.15 会把阈值抬到 1.15 熄读出）

场景（每个场景各自重新加载一份副本，~10s/次；互不影响）
--------------------------------------------------------
  live       读出边在（影子关）→ 读出应按恒定相位放电
  shadow     读出边在（影子开）→ 读出边全时刻静音、只记账（shadow_stats）
  baseline   无读出边（时钟照走）→ 主网参照输出
  noseed     无种子边（时钟不响）→ 证明「不播种=静默」且主网不受影响
  seed_once  只在 W1 踢一次（之后输入为空）→ 时钟跨窗自由连续（不靠每窗踢）

输出（中文报告 + JSON）
----------------------
  每窗 settle_ticks / fallback_reset / 时钟事件（沉降期 vs 窗内）/ 读出放电 tick
  与相位（滞后 mod 周期、相对窗口起点）；时钟间隔/环序/周期；影子开/关/基线
  的 outputs / window_fires / 主网放电集合逐位对照；shadow_stats 全量；
  读出边 STP 因子（实测参数 + 类默认强 STP 两种）；「建议配置 JSON」（扩展 schema：
  neurons / edges / subnets）。

用法（容器内；绝不要 restart/stop 容器）
----------------------------------------
  docker cp services/interface/tools/snn_clock_seed_experiment.py nebula-interface:/app/tools/
  docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app BRAIN_SNN_BIN=read \\
      BRAIN_SNN_RUNTIME=view python tools/snn_clock_seed_experiment.py \\
      --net /tmp/prod_copy3.json --windows 6 --runtime view --seed-input 15 \\
      --readout 208 --out /tmp/snn_clock_seed_experiment.json'

  --net 给 .json 路径即可：BRAIN_SNN_BIN=read 时 load_snn 用 netbin.bin_path_for
  推导同主名 .bin（/tmp/prod_copy3.json → /tmp/prod_copy3.bin）。
  --scenarios live,shadow,baseline,noseed,seed_once （默认全部；也可只跑 live）
  --stress-stp  把 STP 换成类默认强参数(0.25/0.12/12/90) 试读出边余量
  --runtime objects  对拍 view（objects 下可验证「按边关 STP」是否生效）
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

DEFAULT_NET = "/tmp/prod_copy3.json"
DEFAULT_OUT = "/tmp/snn_clock_seed_experiment.json"
DEFAULT_CLOCK = "22234,22235"
DEFAULT_SEED_INPUT = 15
DEFAULT_READOUT = 208
DECISION_SLOTS = (32, 33, 34, 35, 36, 37)      # 决策输出槽（与 SNN.DECISION_SLOTS 同口径）

# 线上参数（显式写死，不依赖容器 env；容器 env 与 .env 一致）
ONLINE = {"rest_mode": "relax", "rest_eps": 0.01, "rest_leak": 0.8,
          "rest_quench": 0.2, "max_rest_ticks": 60,
          "ahp_u": 0.15, "ahp_tau": 15, "ahp_max": 0.9}

# 类默认强 STP（--stress-stp 用；真实网存档里是 0.02/0.05/2/8）
STRONG_STP = {"u_dep": 0.25, "u_fac": 0.12, "tau_dep": 12, "tau_fac": 90,
              "max_dep": 0.70, "max_fac": 0.60}

SCENARIOS = {
    # name: with_readout, shadow, seed_edge, kick(every|first|none)
    "live":      {"readout": True,  "shadow": False, "seed_edge": True,  "kick": "every"},
    "shadow":    {"readout": True,  "shadow": True,  "seed_edge": True,  "kick": "every"},
    "baseline":  {"readout": False, "shadow": False, "seed_edge": True,  "kick": "every"},
    "noseed":    {"readout": False, "shadow": False, "seed_edge": False, "kick": "every"},
    "seed_once": {"readout": True,  "shadow": False, "seed_edge": True,  "kick": "first"},
}


# ── 小工具 ────────────────────────────────────────────────────

def _parse_ids(text: str):
    return [int(tok.strip()) for tok in str(text).replace("，", ",").split(",") if tok.strip()]


def _sha(obj) -> str:
    s = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def _edge_info(conn) -> dict:
    if conn is None:
        return {}
    return {"weight": round(float(conn.weight), 4), "step": int(conn.step),
            "stp_u_dep": float(getattr(conn, "_stp_u_dep", 0.0) or 0.0),
            "stp_u_fac": float(getattr(conn, "_stp_u_fac", 0.0) or 0.0),
            "stp_max_dep": float(getattr(conn, "_stp_max_dep", 0.70)),
            "stp_max_fac": float(getattr(conn, "_stp_max_fac", 0.60)),
            "stp_tau_dep": int(getattr(conn, "_stp_tau_dep", 12)),
            "stp_tau_fac": int(getattr(conn, "_stp_tau_fac", 90))}


def _stp_factors(info: dict, gap: int, n: int = 4):
    """按 Connection.stp_factor 同式模拟 n 次传播的传递因子（相邻间隔 gap 拍）。

    info 是 _edge_info() 的读数（边级 STP 参数）。"""
    u_dep = float(info.get("stp_u_dep", 0.0) or 0.0)
    u_fac = float(info.get("stp_u_fac", 0.0) or 0.0)
    if u_dep <= 0.0 and u_fac <= 0.0:
        return [1.0] * n
    max_dep = float(info.get("stp_max_dep", 0.70))
    max_fac = float(info.get("stp_max_fac", 0.60))
    tau_dep = max(1, int(info.get("stp_tau_dep", 12)))
    tau_fac = max(1, int(info.get("stp_tau_fac", 90)))
    dep = fac = 0.0
    last = None
    out = []
    for _ in range(n):
        if last is not None and gap > 0:
            dep *= (1.0 - 1.0 / tau_dep) ** gap
            fac *= (1.0 - 1.0 / tau_fac) ** gap
        out.append(round((1.0 - dep) * (1.0 + fac), 4))
        last = 0
        dep = min(max_dep, dep + u_dep)
        fac = min(max_fac, fac + u_fac * (1.0 - fac))
    return out


# ── 加载 / 建副本 ─────────────────────────────────────────────

def _load_net(net_path: str, runtime: str):
    """加载一份只读副本（load_snn：BRAIN_SNN_BIN=read 时走 netbin 读 .bin）。"""
    os.environ["BRAIN_SNN_MODE"] = "vectorized"
    os.environ.setdefault("BRAIN_SNN_BIN", "read")
    os.environ["BRAIN_SNN_RUNTIME"] = runtime
    from services.brain.snn_vectorized import load_snn
    t0 = time.perf_counter()
    net = load_snn(net_path)
    if net is None:
        raise SystemExit("加载失败: %s（需要 BRAIN_SNN_BIN=read 且同名 .bin 存在）" % net_path)
    return net, round(time.perf_counter() - t0, 3)


def _tune(net, stress_stp: bool = False):
    """线上推理口径（与 snn_region.reason() 推理期一致：学习开关全关、每窗 10 tick）。"""
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick（线上是 2，窗会提前结束）
    net._exploration_rate = 0.0          # 关探索（否则随机改权重）
    net.rest_mode = ONLINE["rest_mode"]
    net.rest_eps = ONLINE["rest_eps"]
    net.rest_leak = ONLINE["rest_leak"]
    net.rest_quench = ONLINE["rest_quench"]
    net.max_rest_ticks = ONLINE["max_rest_ticks"]
    net.set_ahp(ONLINE["ahp_u"], ONLINE["ahp_tau"], ONLINE["ahp_max"])
    if stress_stp:
        net.stp_u_dep = STRONG_STP["u_dep"]
        net.stp_u_fac = STRONG_STP["u_fac"]
        net.stp_tau_dep = STRONG_STP["tau_dep"]
        net.stp_tau_fac = STRONG_STP["tau_fac"]
        net.stp_max_dep = STRONG_STP["max_dep"]
        net.stp_max_fac = STRONG_STP["max_fac"]
        net._sync_stp_params_to_edges()


def _build(net, clock, seed_input, readout, scen, seed_edge, ro_edge, stress_stp=False,
           ro_stp_off=False):
    """在副本上补边 + 划子网 + 影子开关；返回配置读数。"""
    info = {}
    allow = []
    if scen["seed_edge"] and seed_edge is not None:
        sw, ss = seed_edge
        net.connect(int(seed_input), int(clock[0]), weight=float(sw), step=int(ss))
        info["seed_edge"] = {"src": int(seed_input), "tgt": int(clock[0]),
                             "weight": float(sw), "step": int(ss)}
    if scen["readout"]:
        rw, rs = ro_edge
        net.connect(int(clock[0]), int(readout), weight=float(rw), step=int(rs))
        allow = [int(readout)]
        info["readout_edge"] = {"src": int(clock[0]), "tgt": int(readout),
                                "weight": float(rw), "step": int(rs)}
        if ro_stp_off:
            # 只关读出边的 STP（对象层字段；view 运行时 EdgeView 是否认，由实测读数回答）
            conn_ro = (net.out_edges.get(int(clock[0])) or {}).get(int(readout))
            if conn_ro is not None:
                conn_ro._stp_u_dep = 0.0
                conn_ro._stp_u_fac = 0.0
                info["readout_stp_off"] = True
    info["set_subnet_clock"] = net.set_subnet(
        list(clock), "clock", rest_mode="persist", ahp_u=0.0, allow_out_to=allow or None)
    if scen["readout"]:
        info["set_subnet_readout"] = net.set_subnet([int(readout)], "readout", ahp_u=0.0)
    # 再断言一次全局 AHP：_apply_ahp 尊重 subnet_ahp（clock/readout 保持 0）
    net.set_ahp(ONLINE["ahp_u"], ONLINE["ahp_tau"], ONLINE["ahp_max"])
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    net.set_shadow_mode(bool(scen["shadow"]))
    # 读数：子网 AHP / 阈值
    info["ahp"] = {str(nid): float(net.neurons[nid].ahp_u) for nid in
                   list(clock) + ([int(readout)] if scen["readout"] else [])}
    info["threshold"] = {str(nid): float(net.neurons[nid].threshold) for nid in
                         list(clock) + ([int(readout)] if scen["readout"] else [])}
    info["persist_ids"] = sorted(int(x) for x in net._persist_ids())
    info["subnet_rest"] = dict(net.subnet_rest)
    info["subnet_ahp"] = dict(net.subnet_ahp)
    info["subnet_out_allow"] = {k: sorted(v) for k, v in (net.subnet_out_allow or {}).items()}
    info["net_stp"] = {"u_dep": net.stp_u_dep, "u_fac": net.stp_u_fac,
                       "tau_dep": net.stp_tau_dep, "tau_fac": net.stp_tau_fac,
                       "max_dep": net.stp_max_dep, "max_fac": net.stp_max_fac,
                       "stress": bool(stress_stp), "ro_stp_off": bool(ro_stp_off)}
    conn = (net.out_edges.get(int(clock[0])) or {}).get(int(readout)) if scen["readout"] else None
    info["readout_edge_obj"] = _edge_info(conn)
    conn_s = (net.out_edges.get(int(seed_input)) or {}).get(int(clock[0]))
    info["seed_edge_obj"] = _edge_info(conn_s)
    return info


# ── 跑窗口 ────────────────────────────────────────────────────

def _run_scenario(net_path, runtime, clock, seed_input, readout, name, scen,
                  seed_edge, ro_edge, windows, base_inputs, strength=2.0, stress_stp=False,
                  ro_stp_off=False):
    net, load_s = _load_net(net_path, runtime)
    t_build0 = time.perf_counter()
    _tune(net, stress_stp=stress_stp)
    info = _build(net, clock, seed_input, readout, scen, seed_edge, ro_edge, stress_stp,
                  ro_stp_off=ro_stp_off)
    info["load_s"] = load_s
    info["build_s"] = round(time.perf_counter() - t_build0, 3)

    P = frozenset(int(x) for x in net._persist_ids())
    watch = sorted(set(int(x) for x in clock) | {int(seed_input)} | set(DECISION_SLOTS) |
                   ({int(readout)} if scen["readout"] else set()))
    rec = []                     # [(tick, [watch ids firing])]

    def _hook(t, _net=net, _watch=watch, _rec=rec):
        _rec.append((int(t), [int(nid) for nid in _watch if _net.neurons[nid].is_firing]))

    net.post_step_hook = _hook
    rows = []
    t_run0 = time.perf_counter()
    for k in range(int(windows)):
        if scen["kick"] == "first" and k > 0:
            ins = [int(x) for x in base_inputs if int(x) != int(seed_input)]
        else:
            ins = [int(x) for x in base_inputs]
        t0 = int(net.time)
        r0 = len(rec)
        res = net.step_with_learning(ins, float(strength))
        out, _boundary, wf, trace = (res[0], res[1], res[2], res[3]) if len(res) >= 4 else (
            res[0], res[1], res[2], None)
        t1 = int(net.time)
        rest = dict(getattr(net, "_last_rest_info", {}) or {})
        st = int(rest.get("settle_ticks", 0) or 0)
        settle_end = t0 + st
        ticks = rec[r0:]                      # [(tick, watch firing)] for t0 < tick <= t1
        ev = {"clock": [], "readout": [], "seed": []}
        per_tick = {}
        for t, fired in ticks:
            for nid in fired:
                if nid in clock:
                    ev["clock"].append((int(t), int(nid)))
                elif scen["readout"] and nid == int(readout):
                    ev["readout"].append(int(t))
                elif nid == int(seed_input):
                    ev["seed"].append(int(t))
            if fired:
                per_tick[int(t)] = sorted(int(x) for x in fired)
        # 主网放电集合（activity_trace 的 active，去掉 P 与 readout）
        main_fired = set()
        if trace:
            for fr in trace:
                for nid in (fr.get("active") or ()):
                    nid = int(nid)
                    if nid in P or (scen["readout"] and nid == int(readout)):
                        continue
                    main_fired.add(nid)
        outputs_sig = sorted(int(nid) for nid, v in (out or {}).items() if v)
        wf_nz = {str(int(nid)): int(v) for nid, v in (wf or {}).items() if v}
        row = {
            "window": k + 1, "inputs": [int(x) for x in ins],
            "t0": t0, "t1": t1, "ticks": t1 - t0,
            "settle_ticks": st, "fallback_reset": bool(rest.get("fallback_reset", False)),
            "quiescent": rest.get("quiescent"), "max_membrane": rest.get("max_membrane"),
            "pending": rest.get("pending"), "persist_pending": rest.get("persist_pending"),
            "persist_neurons": rest.get("persist_neurons"), "mode": rest.get("mode"),
            "quench_applied": rest.get("quench_applied"),
            "steps": int((getattr(net, "_last_early_stop_info", {}) or {}).get("step", t1 - t0 - st)),
            "clock_events": [[int(t), int(n)] for t, n in ev["clock"]],
            "clock_seq": "".join({int(c): str(i) for i, c in enumerate(clock)}[n]
                                 for _t, n in ev["clock"]),
            "clock_in_settle": [[int(t), int(n)] for t, n in ev["clock"] if t <= settle_end],
            "clock_in_body": [[int(t), int(n)] for t, n in ev["clock"] if t > settle_end],
            "readout_ticks": [int(t) for t in ev["readout"]],
            "readout_in_settle": [int(t) for t in ev["readout"] if t <= settle_end],
            "seed_fired_ticks": [int(t) for t in ev["seed"]],
            "decision_slots": {str(nid): int(sum(1 for _t, fired in ticks if nid in fired))
                               for nid in DECISION_SLOTS},
            "outputs_sig": outputs_sig, "outputs_sha": _sha(outputs_sig),
            "wf_nz": wf_nz, "wf_sha": _sha(wf_nz), "wf_total": int(sum(wf_nz.values())),
            "fired_main_n": len(main_fired), "fired_main_sha": _sha(sorted(main_fired)),
            "fired_main": sorted(main_fired)[:400],
            "watch_per_tick": {str(t): f for t, f in per_tick.items()},
        }
        rows.append(row)
    run_s = round(time.perf_counter() - t_run0, 3)
    net.post_step_hook = None

    clock_ids = [int(x) for x in clock]
    res = {"name": name, "info": info, "rows": rows,
           "clock": _clock_summary(rows, clock_ids, windows),
           "readout": _readout_summary(rows, clock_ids, scen["readout"], int(readout) if scen["readout"] else None),
           "run_s": run_s,
           "edge_view_stp": ({"u_dep": float(net._edge_view.u_dep), "u_fac": float(net._edge_view.u_fac)}
                             if getattr(net, "_edge_view", None) is not None else None),
           "shadow_stats": net.shadow_stats() if scen["shadow"] else None,
           "runtime": runtime}
    if scen["readout"] and getattr(net, "_edge_view", None) is not None:
        # view 运行时：边视图 STP 是表级全局（u_dep/u_fac 取自 net 级，不看 conn._stp_*）
        res["view_stp_note"] = ("view: EdgeView 表级 STP u_dep=%.3f u_fac=%.3f（对象层 conn._stp_u_dep=%s；"
                                "view 下按边关 STP 是否生效见 --ro-stp-off 对照）"
                                % (net._edge_view.u_dep, net._edge_view.u_fac,
                                   info["readout_edge_obj"].get("stp_u_dep")))
    del net
    gc.collect()
    return res


def _clock_summary(rows, clock, windows):
    """时钟：事件序列 / 间隔 / 环序 / 周期 / 每窗计数 / 沉降期 vs 窗内。"""
    idx = {int(c): i for i, c in enumerate(clock)}
    events = [(int(t), int(n)) for r in rows for t, n in r["clock_events"]]
    gaps = sorted({b[0] - a[0] for a, b in zip(events, events[1:])})
    order_ok = all(idx.get(b[1]) == (idx.get(a[1], -1) + 1) % len(clock)
                   for a, b in zip(events, events[1:]))
    per_node = {}
    for c in clock:
        ts = [t for t, n in events if n == c]
        per_node[str(c)] = {"n": len(ts), "periods": sorted({b - a for a, b in zip(ts, ts[1:])}),
                            "first": ts[0] if ts else None, "last": ts[-1] if ts else None}
    per_window = [{"window": r["window"],
                   "n_total": len(r["clock_events"]),
                   "n_settle": len(r["clock_in_settle"]),
                   "n_body": len(r["clock_in_body"]),
                   "seq": r["clock_seq"],
                   "ticks": [t for t, _n in r["clock_events"]]} for r in rows]
    # 跨窗间隔：相邻两窗的「最后一拍 → 第一拍」间隔
    cross = []
    for a, b in zip(rows, rows[1:]):
        if a["clock_events"] and b["clock_events"]:
            cross.append({"between": [a["window"], b["window"]],
                          "gap": int(b["clock_events"][0][0] - a["clock_events"][-1][0]),
                          "node_pair": [int(a["clock_events"][-1][1]), int(b["clock_events"][0][1])]})
        else:
            cross.append({"between": [a["window"], b["window"]], "gap": None, "node_pair": None})
    return {"total": len(events), "gaps_ticks": gaps, "gap_constant": len(gaps) == 1,
            "cycle_order_ok": bool(order_ok), "per_node": per_node,
            "per_window": per_window, "cross_window_gaps": cross,
            "all_events": [[int(t), int(n)] for t, n in events],
            "expected_period": 2 * 5, "expected_gap": 5}


def _readout_summary(rows, clock, enabled, readout):
    if not enabled or readout is None:
        return None
    src = int(clock[0])
    clock_ticks = [int(t) for r in rows for t, _n in r["clock_events"]]
    src_ticks = [int(t) for r in rows for t, n in r["clock_events"] if int(n) == src]
    all_ro = [(r["window"], int(t)) for r in rows for t in r["readout_ticks"]]
    lags = []
    for w, t in all_ro:
        i = 0
        for j, x in enumerate(clock_ticks):
            if x <= t:
                i = j
            else:
                break
        lag_any = int(t - clock_ticks[i]) if clock_ticks and clock_ticks[i] <= t else None
        k = 0
        for j, x in enumerate(src_ticks):
            if x <= t:
                k = j
            else:
                break
        lag_src = int(t - src_ticks[k]) if src_ticks and src_ticks[k] <= t else None
        row = next(r for r in rows if r["window"] == w)
        body_start = int(row["t0"]) + int(row["settle_ticks"])
        lags.append({"window": w, "tick": t, "lag_after_last_clock": lag_any,
                     "lag_after_src_clock": lag_src,
                     "mod_period": (lag_any % 10) if lag_any is not None else None,
                     "step_in_window": int(t - body_start),
                     "step_mod10": int((t - body_start) % 10)})
    per_window = [{"window": r["window"], "n": len(r["readout_ticks"]),
                   "ticks": r["readout_ticks"],
                   "in_settle": r["readout_in_settle"]} for r in rows]
    return {"readout": int(readout), "src": src, "total": len(all_ro),
            "per_window": per_window,
            "ticks": [t for _w, t in all_ro],
            "lags": lags,
            "lag_after_src_set": sorted({x["lag_after_src_clock"] for x in lags
                                         if x["lag_after_src_clock"] is not None}),
            "lag_after_clock_set": sorted({x["lag_after_last_clock"] for x in lags
                                           if x["lag_after_last_clock"] is not None}),
            "step_mod10_set": sorted({x["step_mod10"] for x in lags}),
            "fired_in_settle": [x for r in rows for x in r["readout_in_settle"]],
            "per_window_counts": [len(r["readout_ticks"]) for r in rows],
            "counts_stable": len({len(r["readout_ticks"]) for r in rows}) == 1}


# ── 对照 ──────────────────────────────────────────────────────

def _parity(a, b, label_a, label_b):
    rows = []
    for wa, wb in zip(a["rows"], b["rows"]):
        rows.append({
            "window": wa["window"],
            "outputs_equal": wa["outputs_sha"] == wb["outputs_sha"],
            "window_fires_equal": (wa["wf_sha"] == wb["wf_sha"] and wa["wf_nz"] == wb["wf_nz"]),
            "fired_main_equal": (wa["fired_main_sha"] == wb["fired_main_sha"]
                                 and wa["fired_main_n"] == wb["fired_main_n"]),
            "decision_equal": wa["decision_slots"] == wb["decision_slots"],
            "n_outputs_on": len(wa["outputs_sig"]), "n_outputs_on_b": len(wb["outputs_sig"]),
            "wf_total": wa["wf_total"], "wf_total_b": wb["wf_total"],
            "fired_main_n": wa["fired_main_n"], "fired_main_n_b": wb["fired_main_n"],
        })
    return {"a": label_a, "b": label_b,
            "all_outputs_equal": all(r["outputs_equal"] for r in rows),
            "all_window_fires_equal": all(r["window_fires_equal"] for r in rows),
            "all_fired_main_equal": all(r["fired_main_equal"] for r in rows),
            "all_decision_equal": all(r["decision_equal"] for r in rows),
            "rows": rows}


def _shadow_brief(ss):
    if not ss:
        return None
    out = {"enabled": ss.get("enabled"), "events_dropped": ss.get("events_dropped"),
           "subnets": {}}
    for name, st in (ss.get("subnets") or {}).items():
        out["subnets"][name] = {
            "events_dropped": st.get("events_dropped"),
            "readout_fires": st.get("readout_fires"),
            "readout_ticks": st.get("readout_ticks"),
            "by_target": st.get("by_target"),
            "phase_hist": st.get("phase_hist"),
            "clock_period": st.get("clock_period"),
            "clock_cadence": st.get("clock_cadence"),
            "rotating": st.get("rotating"),
            "windows_total": st.get("windows_total"),
            "readout_events_total": st.get("readout_events_total"),
            "fallback_windows": st.get("fallback_windows"),
            "period_ok_windows": st.get("period_ok_windows"),
            "windows": [{k: w.get(k) for k in ("t0", "t1", "settle_ticks", "fallback_reset",
                                               "clock_fires", "clock_period", "clock_cadence",
                                               "rotating", "readout_events", "phase_hist",
                                               "phase_by_target", "targets")}
                        for w in (st.get("windows") or [])],
        }
    return out


# ── 建议配置 ──────────────────────────────────────────────────

def _suggested_config(clock, seed_input, readout, seed_edge, ro_edge, scen_shadow=True,
                      readout_threshold=1.0):
    return {
        "version": 1,
        "neurons": [{"id": int(readout), "type": "exc", "threshold": float(readout_threshold)}],
        "edges": [{"src": int(seed_input), "tgt": int(clock[0]),
                   "weight": float(seed_edge[0]), "step": int(seed_edge[1])},
                  {"src": int(clock[0]), "tgt": int(readout),
                   "weight": float(ro_edge[0]), "step": int(ro_edge[1])}],
        "subnets": [
            {"name": "clock", "neurons": [int(x) for x in clock], "rest_mode": "persist",
             "ahp_u": 0.0, "allow_out_to": [int(readout)], "stp": "reset",
             "mode": "shadow" if scen_shadow else "live"},
            {"name": "readout", "neurons": [int(readout)], "rest_mode": None, "ahp_u": 0.0,
             "allow_out_to": [], "stp": "reset",
             "mode": "shadow" if scen_shadow else "live"},
        ],
    }


# ── 报告 ──────────────────────────────────────────────────────

def _fmt_ev(evs):
    return " ".join("%d@%d" % (n, t) for t, n in evs) or "-"


def print_report(p):
    pr = print
    pr("=" * 86)
    pr("时钟子网种子 + 专用读出神经元 实验（真实网只读副本）  runtime=%s" % p["runtime"])
    pr("=" * 86)
    pr("net=%s  windows=%d  时钟=%s  种子输入=%s  读出=%s" %
       (p["net"], p["windows"], p["clock"], p["seed_input"], p["readout"]))
    pr("种子边=%s  读出边=%s  每窗输入=%s strength=%.1f  stress_stp=%s" %
       (p["params"]["seed_edge"], p["params"]["readout_edge"], p["params"]["inputs"],
        p["params"]["strength"], p["params"]["stress_stp"]))
    pr("env=%s" % p["env"])
    for name in p["order"]:
        s = p["scenarios"][name]
        inf = s["info"]
        pr("\n── 场景 %s（读出边=%s 影子=%s 种子边=%s 踢法=%s）load=%.1fs build=%.1fs run=%.1fs ──"
           % (name, p["scen_defs"][name]["readout"], p["scen_defs"][name]["shadow"],
              p["scen_defs"][name]["seed_edge"], p["scen_defs"][name]["kick"],
              inf["load_s"], inf["build_s"], s["run_s"]))
        pr("   子网: P=%s rest=%s ahp=%s allow=%s" %
           (inf["persist_ids"], inf["subnet_rest"], inf["subnet_ahp"], inf["subnet_out_allow"]))
        pr("   神经元 AHP=%s 阈值=%s" % (inf["ahp"], inf["threshold"]))
        pr("   net STP=%s" % inf["net_stp"])
        if inf.get("seed_edge_obj"):
            pr("   种子边 %s→%s: %s" % (inf["seed_edge"]["src"], inf["seed_edge"]["tgt"],
                                     inf["seed_edge_obj"]))
        if inf.get("readout_edge_obj"):
            pr("   读出边 %s→%s: %s" % (inf["readout_edge"]["src"], inf["readout_edge"]["tgt"],
                                     inf["readout_edge_obj"]))
            ev = s.get("edge_view_stp")
            pr("   view 边视图 STP=%s %s" % (ev, s.get("view_stp_note", "")))
        c = s["clock"]
        pr("   时钟: 事件=%d 间隔=%s 恒间隔=%s 环序=%s 周期=%s" %
           (c["total"], c["gaps_ticks"], c["gap_constant"], c["cycle_order_ok"],
            {k: v["periods"] for k, v in c["per_node"].items()}))
        for r in s["rows"]:
            pr("   W%d t=%d..%d ticks=%d(沉降%d+窗%d) fallback=%s quiescent=%s maxmem=%s "
               "pending=%s 主网放电n=%d wf合计=%d"
               % (r["window"], r["t0"] + 1, r["t1"], r["ticks"], r["settle_ticks"],
                  r["ticks"] - r["settle_ticks"], r["fallback_reset"], r["quiescent"],
                  r["max_membrane"], r["pending"], r["fired_main_n"], r["wf_total"]))
            pr("      时钟(沉降)=%s  时钟(窗内)=%s  读出=%s  种子放电=%s  决策槽=%s"
               % (_fmt_ev(r["clock_in_settle"]), _fmt_ev(r["clock_in_body"]),
                  r["readout_ticks"], r["seed_fired_ticks"],
                  {k: v for k, v in r["decision_slots"].items() if v}))
        pr("   跨窗间隔=%s" % [(x["between"], x["gap"]) for x in c["cross_window_gaps"]])
        ro = s.get("readout")
        if ro:
            pr("   读出: 合计=%d 每窗次数=%s 恒定=%s 沉降期放电=%s" %
               (ro["total"], ro["per_window_counts"], ro["counts_stable"], ro["fired_in_settle"]))
            pr("   读出 tick=%s" % ro["ticks"])
            pr("   相位: 滞后(相对最近时钟事件)=%s 滞后(相对源 %s)=%s 窗内步mod10=%s" %
               (ro["lag_after_clock_set"], ro["src"], ro["lag_after_src_set"],
                ro["step_mod10_set"]))
            pr("   相位明细(窗, tick, 滞后, mod10, 窗内步, 步mod10)=%s" %
               [(x["window"], x["tick"], x["lag_after_last_clock"], x["mod_period"],
                 x["step_in_window"], x["step_mod10"]) for x in ro["lags"]])
        ss = s.get("shadow_stats")
        if ss:
            b = _shadow_brief(ss)
            pr("   影子: enabled=%s events_dropped=%s" % (b["enabled"], b["events_dropped"]))
            for nm, st in b["subnets"].items():
                pr("     子网 %s: dropped=%s readout_fires=%s readout_events_total=%s "
                   "by_target=%s phase_hist=%s" %
                   (nm, st["events_dropped"], st["readout_fires"], st["readout_events_total"],
                    st["by_target"], st["phase_hist"]))
                pr("       clock_period=%s clock_cadence=%s rotating=%s windows_total=%s "
                   "period_ok_windows=%s fallback_windows=%s" %
                   (st["clock_period"], st["clock_cadence"], st["rotating"], st["windows_total"],
                    st["period_ok_windows"], st["fallback_windows"]))
                for w in st["windows"]:
                    pr("       win t=%s..%s settle=%s fb=%s clock_fires=%s period=%s cadence=%s "
                       "rotating=%s readout_events=%s phase_hist=%s targets=%s" %
                       (w["t0"] + 1, w["t1"], w["settle_ticks"], w["fallback_reset"],
                        w["clock_fires"], w["clock_period"], w["clock_cadence"], w["rotating"],
                        w["readout_events"], w["phase_hist"], w["targets"]))
    for par in p["parity"]:
        pr("\n[对照 %s vs %s] outputs一致=%s window_fires一致=%s 主网放电集合一致=%s 决策槽一致=%s"
           % (par["a"], par["b"], par["all_outputs_equal"], par["all_window_fires_equal"],
              par["all_fired_main_equal"], par["all_decision_equal"]))
        for r in par["rows"]:
            pr("   W%d outputs=%s wf=%s fired=%s 决策=%s (on=%d/%d wf合计=%d/%d 主网放电=%d/%d)" %
               (r["window"], r["outputs_equal"], r["window_fires_equal"], r["fired_main_equal"],
                r["decision_equal"], r["n_outputs_on"], r["n_outputs_on_b"], r["wf_total"],
                r["wf_total_b"], r["fired_main_n"], r["fired_main_n_b"]))
    if p.get("stp"):
        pr("\n[STP 读数] %s" % p["stp"])
    if p.get("suggested_config"):
        pr("\n建议配置 JSON（subnet-config 扩展 schema：neurons / edges / subnets）：")
        pr(json.dumps(p["suggested_config"], ensure_ascii=False, indent=2))
    pr("\nelapsed = %.1fs" % p["elapsed_s"])


# ── 主流程 ────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="时钟子网种子 + 专用读出神经元 离线实验（真实网只读副本）")
    ap.add_argument("--net", default=DEFAULT_NET, help="副本路径（.json；.bin 由 BRAIN_SNN_BIN 推导）")
    ap.add_argument("--windows", type=int, default=6)
    ap.add_argument("--runtime", default="view", choices=("view", "objects"))
    ap.add_argument("--seed-input", type=int, default=DEFAULT_SEED_INPUT)
    ap.add_argument("--readout", type=int, default=DEFAULT_READOUT)
    ap.add_argument("--clock", default=DEFAULT_CLOCK)
    ap.add_argument("--seed-weight", type=float, default=1.2)
    ap.add_argument("--seed-step", type=int, default=1)
    ap.add_argument("--ro-weight", type=float, default=1.2)
    ap.add_argument("--ro-step", type=int, default=1)
    ap.add_argument("--strength", type=float, default=2.0)
    ap.add_argument("--inputs", default="slots",
                    help='"slots"=0..15（16 个档位槽，含种子 15）| "seed"=只给种子输入 | 逗号分隔 id 列表')
    ap.add_argument("--scenarios", default="live,shadow,baseline,noseed,seed_once")
    ap.add_argument("--stress-stp", action="store_true",
                    help="把 STP 换成类默认强参数(0.25/0.12/12/90) 试读出边余量")
    ap.add_argument("--ro-stp-off", action="store_true",
                    help="把读出边的 conn._stp_u_dep/_stp_u_fac 置 0（验证 view 下按边关 STP 是否生效）")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args(argv)

    t_all = time.perf_counter()
    clock = _parse_ids(args.clock)
    names = [x.strip() for x in args.scenarios.split(",") if x.strip()]
    bad = [x for x in names if x not in SCENARIOS]
    if bad:
        raise SystemExit("未知场景: %s（可选: %s）" % (bad, sorted(SCENARIOS)))
    seed_edge = (args.seed_weight, args.seed_step)
    ro_edge = (args.ro_weight, args.ro_step)
    if args.inputs.strip().lower() == "slots":
        base_inputs = list(range(16))
    elif args.inputs.strip().lower() == "seed":
        base_inputs = [int(args.seed_input)]
    else:
        base_inputs = _parse_ids(args.inputs)
    if int(args.seed_input) not in base_inputs:
        print("注意：种子输入 %d 不在 --inputs 里 → 时钟不会被每窗踢（仅测自由运行）"
              % int(args.seed_input))

    payload = {
        "env": {k: os.environ.get(k) for k in
                ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_BIN", "BRAIN_SNN_REST_MODE",
                 "BRAIN_SNN_REST_LEAK", "BRAIN_SNN_REST_QUENCH", "BRAIN_SNN_AHP_U",
                 "BRAIN_SNN_MAX_REST_TICKS", "BRAIN_SNN_PERSIST_HIDDEN",
                 "BRAIN_SNN_SUBNET_SHADOW")},
        "runtime": args.runtime, "net": args.net, "windows": int(args.windows),
        "clock": clock, "seed_input": int(args.seed_input), "readout": int(args.readout),
        "params": {"seed_edge": {"weight": float(args.seed_weight), "step": int(args.seed_step)},
                   "readout_edge": {"weight": float(args.ro_weight), "step": int(args.ro_step)},
                   "inputs": [int(x) for x in base_inputs],
                   "strength": float(args.strength), "online": ONLINE,
                   "stress_stp": bool(args.stress_stp), "ro_stp_off": bool(args.ro_stp_off)},
        "order": names, "scen_defs": {n: SCENARIOS[n] for n in names},
        "scenarios": {},
    }
    for name in names:
        payload["scenarios"][name] = _run_scenario(
            args.net, args.runtime, clock, args.seed_input, args.readout, name, SCENARIOS[name],
            seed_edge, ro_edge, args.windows, base_inputs, args.strength, args.stress_stp,
            args.ro_stp_off)

    # 对照
    S = payload["scenarios"]
    payload["parity"] = []
    for a, b in (("live", "baseline"), ("shadow", "baseline"), ("live", "shadow"),
                 ("noseed", "baseline"), ("seed_once", "baseline")):
        if a in S and b in S:
            payload["parity"].append(_parity(S[a], S[b], a, b))
    # STP 读数
    stp = {}
    if "live" in S:
        inf = S["live"]["info"]
        conn = inf.get("readout_edge_obj") or {}
        if conn:
            stp = {"readout_edge": conn, "net_stp": inf["net_stp"],
                   "factors_gap1": _stp_factors(conn, 1), "factors_gap5": _stp_factors(conn, 5),
                   "factors_gap10": _stp_factors(conn, 10),
                   "view_stp": S["live"].get("edge_view_stp"),
                   "view_note": S["live"].get("view_stp_note"),
                   "readout_per_window": S["live"]["readout"]["per_window_counts"]}
        payload["stp"] = stp
    payload["suggested_config"] = _suggested_config(
        clock, args.seed_input, args.readout, seed_edge, ro_edge, scen_shadow=True,
        readout_threshold=(S["live"]["info"]["threshold"].get(str(args.readout), 1.0)
                           if "live" in S else 1.0))
    payload["elapsed_s"] = round(time.perf_counter() - t_all, 1)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print_report(payload)
    print("json → %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
