# -*- coding: utf-8 -*-
"""snn_subnet_experiment.py — 真实子网（线上快照副本）上的 persist 时钟复验（2026-12-31）。

做什么
------
1. 读离线快照（默认 /tmp/prod_copy.json，**只读**，绝不写回 data 目录）；
2. 在快照里找真实的强连通分量（SCC），挑一个 2–8 节点的「能自持」小环
   （内部边权重 ≥ 目标阈值，即不需要外部驱动也能跑）作为 clock 子网；
3. 在**内存副本**里裁掉它的全部外部边（出边 + 入边），记录被断边数；
4. 主网 relax（ahp=0.15 / leak=0.8 / quench=0.2 / max_rest_ticks=60），
   clock 子网 persist + ahp=0；学习类开关全关；
5. 窗口 1 用 INPUT[0..15] + 环种子，随后若干窗口喂 INPUT、再若干窗口零输入；
   逐窗量主网 settle_ticks / fallback_reset / max_membrane / 主网放电集合，
   以及 clock 的逐拍放电序列（周期、是否跨窗连续）；
6. 同图跑一份「无 clock 子网、不播种」的基线，对比主网放电集合是否一致。

用法（容器内；不要 restart/stop 容器）：
    docker cp services/tools/snn_subnet_experiment.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_experiment.py'
    # 可选：--runtime view|objects（默认 view，线上路径）；--out /tmp/xxx.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

DEFAULT_SNAPSHOT = "/tmp/prod_copy.json"
DEFAULT_OUT = "/tmp/snn_subnet_experiment.json"
INPUTS = list(range(16))          # 输入层 0-15（TOPOLOGY_VERSION=2）
STRENGTH = 2.0
N_WITH_INPUT = 3                  # 窗口 1 播种；窗口 2..3 喂 INPUT；其余零输入
N_ZERO = 5                        # 零输入窗口数
SYMS = "0123456789ABCDEFGH"       # clock 节点符号（按环内 id 升序编号）

# 主网设置（显式写死，不依赖容器 env）
MAIN = {"rest_mode": "relax", "rest_eps": 0.01, "rest_leak": 0.8,
        "rest_quench": 0.2, "max_rest_ticks": 60,
        "ahp_u": 0.15, "ahp_tau": 15, "ahp_max": 0.9}


# ── SCC（迭代 Tarjan）────────────────────────────────────────

def tarjan_sccs(adj, n):
    """迭代 Tarjan，返回全部强连通分量（list[list[int]]）。"""
    index = 0
    idx = [-1] * n
    low = [0] * n
    onst = [False] * n
    stack = []
    out = []
    for root in range(n):
        if idx[root] != -1:
            continue
        work = [(root, 0)]
        while work:
            v, i = work[-1]
            if i == 0:
                idx[v] = low[v] = index
                index += 1
                stack.append(v)
                onst[v] = True
            nbrs = adj[v]
            if i < len(nbrs):
                work[-1] = (v, i + 1)
                w = nbrs[i]
                if idx[w] == -1:
                    work.append((w, 0))
                elif onst[w] and idx[w] < low[v]:
                    low[v] = idx[w]
            else:
                work.pop()
                if work:
                    p = work[-1][0]
                    if low[v] < low[p]:
                        low[p] = low[v]
                if low[v] == idx[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        onst[w] = False
                        comp.append(w)
                        if w == v:
                            break
                    out.append(comp)
    return out


def analyze_graph(data):
    """返回 SCC 概览 + 候选小环（按「自持度」打分）。"""
    n = int(data["num_neurons"])
    adj = [[] for _ in range(n)]
    for e in data["edges"]:
        adj[e["source"]].append(e["target"])
    comps = tarjan_sccs(adj, n)
    big = [c for c in comps if len(c) > 1]
    thr = {int(x["id"]): float(x["threshold"]) for x in data["neurons"]}
    internal = {}
    for e in data["edges"]:
        s, t = e["source"], e["target"]
        internal.setdefault(s, []).append((t, float(e["weight"]), int(e["step"])))
    cands = []
    for c in big:
        if not (2 <= len(c) <= 8):
            continue
        S = set(c)
        ie = []
        for s in c:
            for t, w, st in internal.get(s, ()):
                if t in S:
                    ie.append((s, t, w, st))
        # 「能自持」：内部边里权重 ≥ 目标阈值的比例（2 节点 w=1.0 环 = 1.0）
        pos = sum(1 for _, t, w, _ in ie if w >= thr.get(t, 1.0))
        cands.append({
            "nodes": sorted(c), "size": len(c), "internal_edges": len(ie),
            "self_sustaining_edges": pos,
            "ratio": round(pos / len(ie), 3) if ie else 0.0,
            "internal": [[s, t, round(w, 3), st] for s, t, w, st in ie],
        })
    cands.sort(key=lambda d: (-d["ratio"], d["size"], d["nodes"]))
    overview = {
        "num_neurons": n, "num_edges": len(data["edges"]),
        "scc_total": len(comps), "scc_nontrivial": len(big),
        "nodes_on_cycles": sum(len(c) for c in big),
        "nontrivial_sizes": sorted((len(c) for c in big)),
        "small_candidates": cands,
    }
    return overview, cands


def external_edges(data, S):
    """S 与外部之间的边：out = S→外，in = 外→S（去重）。"""
    S = set(S)
    seen = set()
    out, inn = [], []
    for e in data["edges"]:
        s, t = e["source"], e["target"]
        if s in S and t in S:
            continue
        if s in S or t in S:
            key = (s, t)
            if key in seen:
                continue
            seen.add(key)
            (out if s in S else inn).append(key)
    return out, inn


# ── 建网 / 配置 ─────────────────────────────────────────────

def build_net(data, runtime, cut=(), clock=None):
    os.environ["BRAIN_SNN_RUNTIME"] = runtime
    net = SNNVectorized.from_dict(data)
    net._ensure_inhibitory_connected()
    # 学习/结构/丰度开关全关（复验只关心静息契约与时钟）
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
    cut_done = 0
    for s, t in cut:
        if net.disconnect(s, t):
            cut_done += 1
    if clock:
        net.set_subnet(list(clock), "clock", rest_mode="persist", ahp_u=0.0)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net, cut_done


def make_hook(net, clock_set):
    """每 tick 记录实际放电的神经元（post_step_hook，step 末尾调用）。"""
    rec = {"ticks": []}

    def hook(t):
        rec["ticks"].append((int(t), [n.id for n in net.neurons if n.is_firing]))

    net.post_step_hook = hook
    return rec


def run_windows(net, clock_ids, clk_sym, seed=None, n_input=N_WITH_INPUT,
                n_zero=N_ZERO):
    clock_set = set(clock_ids)
    rec = make_hook(net, clock_set)
    rows = []
    total = 1 + n_input + n_zero
    for wi in range(total):
        if wi == 0:
            ins = list(INPUTS) + ([seed] if seed is not None else [])
        elif wi <= n_input:
            ins = list(INPUTS)
        else:
            ins = []
        t0, T0 = time.perf_counter(), net.time
        rec["ticks"].clear()
        out, boundary, wf, trace = net.step_with_learning(ins, STRENGTH)
        dt = time.perf_counter() - t0
        ticks = rec["ticks"]
        # 主网放电集合（窗口内的 10 tick，不含 clock）
        win_fired = set()
        for fr in trace:
            win_fired.update(int(x) for x in fr["active"])
        main_win = sorted(x for x in win_fired if x not in clock_set)
        all_fired = set()
        clk_seq = []
        for t, fired in ticks:
            all_fired.update(fired)
            tok = "".join(clk_sym[x] for x in sorted(fired) if x in clock_set)
            clk_seq.append(tok or ".")
        rows.append({
            "window": wi + 1,
            "inputs": "INPUT+seed" if (wi == 0 and seed is not None)
                      else ("INPUT" if ins else "zero"),
            "t0": int(T0), "t1": int(net.time),
            "ticks": int(net.time - T0),
            "rest": dict(net._last_rest_info),
            "main_fired_window": main_win,
            "main_fired_all": sorted(x for x in all_fired if x not in clock_set),
            "clock_seq": "".join(clk_seq),
            "elapsed_s": round(dt, 4),
        })
    return rows, total


def clock_stats(rows, clock_ids, clk_sym):
    clock_set = set(clock_ids)
    ev = []
    for w in rows:
        t = w["t0"]
        for tok in w["clock_seq"]:
            t += 1
            if tok != ".":
                for ch in tok:
                    for nid in clock_ids:
                        if clk_sym[nid] == ch:
                            ev.append((t, nid))
    periods = {}
    for nid in clock_ids:
        ts = [t for t, x in ev if x == nid]
        periods[str(nid)] = sorted({b - a for a, b in zip(ts, ts[1:])})
    per_window = [sum(1 for tok in w["clock_seq"] if tok != ".") for w in rows]
    # 相邻两次时钟放电的间隔（跨窗也连续计数：拼接后按绝对 tick 求差）
    gaps = sorted({b[0] - a[0] for a, b in zip(ev, ev[1:])})
    # 跨窗连续性：拼接后的符号串是否严格按环序轮转
    joined = "".join(tok for w in rows for tok in w["clock_seq"])
    order = {clk_sym[n]: n for n in clock_ids}
    idx = {n: i for i, n in enumerate(clock_ids)}
    ok_order = all(
        idx[order[b]] == (idx[order[a]] + 1) % len(clock_ids)
        for a, b in zip(joined, joined[1:]) if a != "." and b != ".")
    return {"events": len(ev), "gaps_ticks": gaps,
            "no_missed_beats": bool(len(gaps) == 1),
            "per_node_periods": periods, "per_window_fires": per_window,
            "fires_in_every_window": bool(all(x > 0 for x in per_window)),
            "cycle_order_ok": bool(ok_order), "joined": joined,
            "first": ev[0] if ev else None, "last": ev[-1] if ev else None}


# ── 主流程 ──────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="真实子网上的 persist 时钟复验")
    ap.add_argument("--snapshot", default=DEFAULT_SNAPSHOT)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--runtime", default="view", choices=("view", "objects"))
    ap.add_argument("--seed-node", type=int, default=-1,
                    help="clock 种子节点（默认取环内最小 id）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.snapshot):
        print("快照不存在: %s（请先把只读副本拷进容器 /tmp）" % args.snapshot)
        return 2
    t_all = time.perf_counter()
    t0 = time.perf_counter()
    with open(args.snapshot, "r", encoding="utf-8") as f:
        data = json.load(f)
    load_json_s = time.perf_counter() - t0

    overview, cands = analyze_graph(data)
    if not cands:
        print("没有 2–8 节点的 SCC 候选，无法选 clock 子网")
        return 3
    best = cands[0]
    clock = list(best["nodes"])
    cut_out, cut_in = external_edges(data, clock)
    cut = cut_out + cut_in
    seed = clock[0] if args.seed_node < 0 else int(args.seed_node)

    # 基线（无 clock 子网、不播种、不裁边）
    t0 = time.perf_counter()
    base_net, _ = build_net(data, args.runtime)
    build_base_s = time.perf_counter() - t0
    base_rows, _ = run_windows(base_net, [], {}, seed=None)
    del base_net

    # clock 运行（裁边 + 划子网 + 播种）
    t0 = time.perf_counter()
    clk_net, cut_done = build_net(data, args.runtime, cut=cut, clock=clock)
    build_clock_s = time.perf_counter() - t0
    clk_sym = {nid: SYMS[i] for i, nid in enumerate(clock)}
    clk_rows, _ = run_windows(clk_net, clock, clk_sym, seed=seed)
    cstats = clock_stats(clk_rows, clock, clk_sym)

    # 主网放电集合 vs 基线
    cmp_rows = []
    for i, (b, c) in enumerate(zip(base_rows, clk_rows)):
        same = (b["main_fired_window"] == c["main_fired_window"])
        cmp_rows.append({
            "window": i + 1,
            "same_window_fired": bool(same),
            "base_n": len(b["main_fired_window"]),
            "clock_n": len(c["main_fired_window"]),
            "only_base": sorted(set(b["main_fired_window"]) - set(c["main_fired_window"]))[:20],
            "only_clock": sorted(set(c["main_fired_window"]) - set(b["main_fired_window"]))[:20],
            "base_settle": b["rest"].get("settle_ticks"),
            "clock_settle": c["rest"].get("settle_ticks"),
        })

    payload = {
        "env": {k: os.environ.get(k) for k in
                ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_REST_MODE",
                 "BRAIN_SNN_AHP_U", "BRAIN_SNN_REST_LEAK", "BRAIN_SNN_REST_QUENCH",
                 "BRAIN_SNN_MAX_REST_TICKS")},
        "runtime": args.runtime,
        "snapshot": args.snapshot,
        "graph": overview,
        "chosen_clock": {
            "nodes": clock, "size": len(clock), "seed": seed,
            "internal": best["internal"],
            "cut_out_edges": len(cut_out), "cut_in_edges": len(cut_in),
            "cut_done": cut_done,
            "cut_out": cut_out[:20], "cut_in": cut_in[:20],
        },
        "settings": MAIN,
        "baseline_windows": base_rows,
        "clock_windows": clk_rows,
        "clock_stats": cstats,
        "compare": cmp_rows,
        "timing": {
            "json_load_s": round(load_json_s, 3),
            "build_base_s": round(build_base_s, 3),
            "build_clock_s": round(build_clock_s, 3),
            "baseline_total_s": round(sum(w["elapsed_s"] for w in base_rows), 3),
            "clock_total_s": round(sum(w["elapsed_s"] for w in clk_rows), 3),
            "elapsed_s": round(time.perf_counter() - t_all, 3),
        },
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    print_report(payload)
    print("json → %s" % args.out)
    return 0


def print_report(p):
    pr = print
    g, ch = p["graph"], p["chosen_clock"]
    pr("=" * 78)
    pr("真实子网 persist 时钟复验  runtime=%s  snapshot=%s" % (p["runtime"], p["snapshot"]))
    pr("=" * 78)
    pr("图：%d 神经元 / %d 边 | SCC 总数 %d，非平凡 %d，环上节点 %d"
       % (g["num_neurons"], g["num_edges"], g["scc_total"], g["scc_nontrivial"],
          g["nodes_on_cycles"]))
    pr("非平凡 SCC 大小: %s" % g["nontrivial_sizes"])
    pr("小 SCC 候选（2–8 节点，按自持度排序）:")
    for c in g["small_candidates"]:
        pr("   nodes=%s size=%d 内部边=%d 自持边(w>=thr)=%d ratio=%.3f"
           % (c["nodes"], c["size"], c["internal_edges"], c["self_sustaining_edges"], c["ratio"]))
    pr("选中 clock: %s（size=%d，种子=%d）" % (ch["nodes"], ch["size"], ch["seed"]))
    pr("   内部边: %s" % ch["internal"])
    pr("   裁掉外部边: 出边 %d + 入边 %d = %d（实际断开 %d）"
       % (ch["cut_out_edges"], ch["cut_in_edges"],
          ch["cut_out_edges"] + ch["cut_in_edges"], ch["cut_done"]))
    pr("主网设置: %s" % p["settings"])
    pr("\n── 逐窗（clock 运行）──")
    for w, c in zip(p["clock_windows"], p["compare"]):
        r = w["rest"]
        pr("W%d %-10s ticks=%3d settle=%3d fallback=%s max_mem=%.4f pending=%d persist_pend=%d"
           % (w["window"], w["inputs"], w["ticks"], r.get("settle_ticks", -1),
              r.get("fallback_reset"), r.get("max_membrane", -1.0),
              r.get("pending", -1), r.get("persist_pending", -1)))
        pr("     clock=%s  (每窗时钟放电=%d)  %.3fs"
           % (w["clock_seq"], sum(1 for t in w["clock_seq"] if t != "."), w["elapsed_s"]))
        pr("     主网放电(窗内) n=%d  vs 基线 n=%d 一致=%s | settle 基线=%s clock=%s"
           % (c["clock_n"], c["base_n"], c["same_window_fired"],
              c["base_settle"], c["clock_settle"]))
    cs = p["clock_stats"]
    pr("\n── clock 子网 ──")
    pr("放电事件 %d，相邻放电间隔(tick)=%s（无漏拍=%s），环序轮转=%s，每窗都有放电=%s"
       % (cs["events"], cs["gaps_ticks"], cs["no_missed_beats"],
          cs["cycle_order_ok"], cs["fires_in_every_window"]))
    pr("各节点周期: %s" % cs["per_node_periods"])
    pr("每窗放电数: %s" % cs["per_window_fires"])
    pr("拼接序列: %s" % cs["joined"])
    pr("\n── 基线（无 clock 子网、不播种）──")
    for w in p["baseline_windows"]:
        r = w["rest"]
        pr("W%d %-10s ticks=%3d settle=%3d fallback=%s max_mem=%.4f 主网放电(窗内) n=%d %.3fs"
           % (w["window"], w["inputs"], w["ticks"], r.get("settle_ticks", -1),
              r.get("fallback_reset"), r.get("max_membrane", -1.0),
              len(w["main_fired_window"]), w["elapsed_s"]))
    pr("\n耗时: %s" % p["timing"])


if __name__ == "__main__":
    sys.exit(main())
