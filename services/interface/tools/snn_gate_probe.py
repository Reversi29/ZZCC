#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""snn_gate_probe.py — 神经元版逻辑门的「接受窗」相位扫描探针（2026-12-31）。

背景
----
神经元版 AND 门 = 两路输入汇聚到同一目标、加权求和过阈（0.6 + 0.6 >= 1.0）。
两个信号**不一定同时到达**，于是「门能接受多大的到达间隔」成了核心指标。
本探针把这个间隔（delay）扫一遍，给出每个配置的**接受窗宽度**，并回答三个问题：

  Q1 decay=0.95 的门能容忍多大间隔？           → 窗 0–7（宽 8）
  Q2 把门放进 persist 子网能变宽吗？            → 不能（persist 不豁免 decay）
  Q3 要跨窗寄存，正确配方是什么？               → persist + decay=1.0
  Q4 用时钟沿把门清零，窗口怎么变？             → 宽 = 周期 − 相位偏移

结论（实测，见下表）
--------------------
- ``decay`` 每拍 ``×decay`` 是**无条件**的：persist 子网只豁免沉降 / quench /
  漏电，**不豁免 decay**。所以「等待另一信号」必须同时给 ``rest_mode=persist``
  （跨窗不被沉降清）和 ``decay=1.0``（跨拍不衰减）。
- ``clear_on``（采样即清零）：时钟沿在 t 拍放电 → 门在 t+1 拍末清零。门在每个
  周期内从 0 开始累加，于是**最大可容忍间隔 = 周期 − 相位偏移**（偏移越大窗越窄）。
  这是「寄存 / 采样即清」的正确用法：**不清零则跨周期累积、阈值失去意义**。

用法（容器内，只读离线，不碰线上存档）
--------------------------------------
    docker cp services/tools/snn_gate_probe.py nebula-interface:/app/tools/
    docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_gate_probe.py'
    # 可选：--runtime view|objects|both（对拍边视图 / 对象路径）；--out /tmp/gate_probe.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

# ── 网络编号（5 个神经元）────────────────────────────────────
A, B, G, C0, C1 = 0, 1, 2, 3, 4
N_NEURONS = 5
#: 两路输入权重（0.6 + 0.6 = 1.2 >= 阈值 1.0）
W_IN = 0.6
#: 时钟环：c0→c1 step5、c1→c0 step6 → 周期 11
RING_W, RING_S1, RING_S2 = 1.2, 5, 6
#: 种子注入强度（直接过阈 → 当拍放电）
SEED = 1.2
HORIZON = 40
MAX_DELAY = 20

#: 待扫的配置（key, gate_decay, persist, clear）
DEFAULT_CFGS = [
    {"key": "d0.95",      "gate_decay": 0.95, "persist": False, "clear": False},
    {"key": "d0.95+P",    "gate_decay": 0.95, "persist": True,  "clear": False},
    {"key": "d1.0",       "gate_decay": 1.0,  "persist": False, "clear": False},
    {"key": "d1.0+P",     "gate_decay": 1.0,  "persist": True,  "clear": False},
    {"key": "d1.0+P+clr", "gate_decay": 1.0,  "persist": True,  "clear": True},
]

# ── 8 神经元最小 latch（2-bit 寄存器）────────────────────────
L_C0, L_C1, L_H0, L_H1, L_S0, L_S1, L_R, L_O = range(8)
L_NAME = {L_C0: "C0", L_C1: "C1", L_H0: "H0", L_H1: "H1",
          L_S0: "S0", L_S1: "S1", L_R: "R", L_O: "O"}


# ── 注入（必须双写对象态 + 数组态）──────────────────────────

def _inject(net, nid: int, strength: float) -> None:
    """注入一个脉冲：数组态是权威态，对象态同步跟上。

    不能用 ``net.inject_input()``：它置 ``_needs_sync=True``，下一步 ``_sync_all``
    会把**所有非 P 节点**的数组值从（可能陈旧一拍的）对象值重读——正在衰减的
    门会被「复活」到上一拍的值。实测这会把 d0.95 的接受窗从 8 拉成 21（假窗）。
    这里直接双写，不触发全量同步。
    """
    net._ensure_cache()
    new = float(net._mem[nid]) + float(strength)
    net._mem[nid] = new
    net.neurons[nid].membrane = new


def _mem_of(net, nid: int) -> float:
    """读膜电位：优先数组态（对象态对非 P 节点滞后一拍）。"""
    try:
        return float(net._mem[nid])
    except Exception:
        return float(net.neurons[nid].membrane)


# ── 建网 ────────────────────────────────────────────────────

def build(cfg: dict) -> SNNVectorized:
    """建 5 神经元探针网：A/B → G（两路汇聚），c0↔c1 时钟环。

    学习 / 结构可塑 / 丰度调控全关（纯前向），rest_mode=relax（非 persist 基线）。
    """
    net = SNNVectorized(N_NEURONS)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停
    net.rest_mode = "relax"
    net.connect(A, G, weight=W_IN, step=1)
    net.connect(B, G, weight=W_IN, step=1)
    net.connect(C0, C1, weight=RING_W, step=RING_S1)
    net.connect(C1, C0, weight=RING_W, step=RING_S2)
    net.neurons[G].decay = float(cfg["gate_decay"])
    net.invalidate_cache(rebuild=True)   # 让向量化的 _decay 数组跟上
    if cfg["persist"]:
        net.set_subnet([C0, C1], "clock", rest_mode="persist", ahp_u=0.0)
        net.set_subnet([G], "gate", rest_mode="persist", ahp_u=0.0,
                       clear_on=([C0] if cfg["clear"] else None))
    return net


# ── 单次运行 ────────────────────────────────────────────────

def run(cfg: dict, delay: int, a_offset: int = 1, horizon: int = HORIZON) -> dict:
    """跑一次：t=1 种时钟环；t=1+a_offset 注入 A；再隔 delay 拍注入 B。

    返回 {fired, fire_ticks, g_trace}。``a_offset`` 是 A 相对「清零沿」的相位偏移
    （A 在 t=1+a_offset 放电 → 到达 G 于 t=2+a_offset；清零沿在 t=1 放电 → 清在 t=2）。
    """
    net = build(cfg)
    fire_ticks = []
    g_trace = []
    t_a = 1 + int(a_offset)
    t_b = t_a + int(delay)
    for t in range(1, horizon + 1):
        if t == 1:
            _inject(net, C0, SEED)              # 种时钟环
        if t == t_a:
            _inject(net, A, SEED)
        if t == t_b:
            _inject(net, B, SEED)
        net.step()
        if net.neurons[G].last_fire_time == t:
            fire_ticks.append(t)
        g_trace.append(round(_mem_of(net, G), 4))
    return {"fired": bool(fire_ticks), "fire_ticks": fire_ticks, "g_trace": g_trace}


def ring_ticks(cfg: dict, horizon: int = HORIZON) -> list:
    """时钟环 c0 的放电 tick（应等间隔 → 周期）。"""
    net = build(cfg)
    ticks = []
    for t in range(1, horizon + 1):
        if t == 1:
            _inject(net, C0, SEED)
        net.step()
        if net.neurons[C0].last_fire_time == t:
            ticks.append(t)
    return ticks


def ring_period(cfg: dict, horizon: int = HORIZON) -> int:
    tk = ring_ticks(cfg, horizon)
    return int(tk[1] - tk[0]) if len(tk) >= 2 else -1


# ── 扫描 ────────────────────────────────────────────────────

def scan(cfg: dict, a_offset: int = 1, max_delay: int = MAX_DELAY) -> dict:
    """扫 delay=0..max_delay，返回 {width, max_delay, cells, offset, period}。

    width = 从 delay=0 起连续命中的个数（接受窗宽度，含 delay=0）。
    max_delay = width − 1（最大可容忍到达间隔）。
    """
    cells = []
    for d in range(max_delay + 1):
        cells.append(bool(run(cfg, d, a_offset)["fired"]))
    width = 0
    for ok in cells:
        if not ok:
            break
        width += 1
    return {"key": cfg["key"], "offset": int(a_offset), "width": width,
            "max_delay": width - 1, "cells": cells, "period": ring_period(cfg)}


def scan_offset_sweep(cfg: dict, offsets=(1, 4, 8)) -> dict:
    """对每个相位偏移算窗宽（验证「最大可容忍间隔 = 周期 − 偏移」）。"""
    per = ring_period(cfg)
    rows = []
    for off in offsets:
        w = scan(cfg, a_offset=off)["width"]
        rows.append({"offset": int(off), "width": int(w), "max_delay": int(w) - 1,
                     "expect_max_delay": int(per - off) if per > 0 else None})
    return {"key": cfg["key"], "period": per, "rows": rows}


# ── 8 神经元 latch ──────────────────────────────────────────

def build_latch() -> SNNVectorized:
    """时钟环(0,1) + 2 位保持(2,3) + 2 路置位(4,5) + 复位(6) + 读出(7)。"""
    net = SNNVectorized(8)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0
    net.rest_mode = "relax"
    net.set_ahp(0.15, 15)
    net.connect(L_C0, L_C1, weight=RING_W, step=RING_S1)
    net.connect(L_C1, L_C0, weight=RING_W, step=RING_S2)
    for h in (L_H0, L_H1):
        net.neurons[h].decay = 1.0            # 跨拍不衰减
    net.connect(L_S0, L_H0, weight=0.6, step=1)   # 置位：只给 0.6（低于阈值）
    net.connect(L_S1, L_H1, weight=0.6, step=1)
    net.connect(L_C0, L_H0, weight=0.6, step=1)   # 读出沿：把 0.6 顶过阈值
    net.connect(L_C0, L_H1, weight=0.6, step=1)
    net.connect(L_H0, L_O, weight=1.2, step=1)
    net.connect(L_H1, L_O, weight=1.2, step=1)
    net.set_subnet([L_C0, L_C1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[L_H0, L_H1])
    net.set_subnet([L_H0, L_H1], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[L_O], clear_on=[L_C0, L_R])
    net.invalidate_cache(rebuild=True)
    return net


def latch_demo(horizon: int = 26) -> str:
    """跑一遍：t=1 种时钟环，t=3 置位 bit0 → 保持 → 时钟沿读出 → 自动归零。

    对照（括号内）：同一网不给 reset 沿时 O 在 t=14 放电；给了 reset（t=6）则不放电。
    """
    out = ["== 8 神经元 latch（2-bit 寄存器，置位 bit0）==",
           "%-5s %-8s %-8s %-8s %s" % ("tick", "fired", "H0", "H1", "note")]
    net = build_latch()
    plan = {1: [(L_C0, SEED)], 3: [(L_S0, SEED)]}
    for t in range(1, horizon + 1):
        for nid, s in plan.get(t, ()):
            _inject(net, nid, s)
        net.step()
        fired_ids = [n.id for n in net.neurons if n.last_fire_time == t]
        fired = [L_NAME[i] for i in fired_ids]
        note = ""
        if L_C0 in fired_ids:
            note = "时钟沿（清零沿 → 下一拍末清）"
        elif L_S0 in fired_ids:
            note = "置位"
        elif L_H0 in fired_ids:
            note = "读出：0.6+0.6 过阈"
        elif L_O in fired_ids:
            note = "输出"
        elif t == 4:
            note = "置位到达 → 保持 0.6"
        if t in (1, 2, 3, 4, 12, 13, 14, 23, 24) or fired:
            out.append("%-5d %-8s %-8.3f %-8.3f %s"
                       % (t, ",".join(fired) or "-", _mem_of(net, L_H0),
                          _mem_of(net, L_H1), note))
    out.append("")
    out.append("结论：置位后 H0 恒 0.6（persist 不被沉降清 + decay=1.0 不衰减）；"
               "时钟沿读出一次（O@t=14）后自动归零；")
    out.append("      reset 沿（R 放电）把已置位清掉，此后读出沿不再放电。")
    out.append("")
    out.append("声明式配置片段（可写进 snn_subnets.json）：")
    out.append(json.dumps({
        "neurons": [{"id": L_C0, "type": "exc", "threshold": 1.0},
                    {"id": L_C1, "type": "exc", "threshold": 1.0},
                    {"id": L_H0, "type": "exc", "threshold": 1.0, "decay": 1.0},
                    {"id": L_H1, "type": "exc", "threshold": 1.0, "decay": 1.0},
                    {"id": L_S0, "type": "exc", "threshold": 1.0},
                    {"id": L_S1, "type": "exc", "threshold": 1.0},
                    {"id": L_R, "type": "exc", "threshold": 1.0},
                    {"id": L_O, "type": "exc", "threshold": 1.0}],
        "edges": [{"src": L_C0, "tgt": L_C1, "weight": RING_W, "step": RING_S1},
                  {"src": L_C1, "tgt": L_C0, "weight": RING_W, "step": RING_S2},
                  {"src": L_S0, "tgt": L_H0, "weight": 0.6, "step": 1},
                  {"src": L_S1, "tgt": L_H1, "weight": 0.6, "step": 1},
                  {"src": L_C0, "tgt": L_H0, "weight": 0.6, "step": 1},
                  {"src": L_C0, "tgt": L_H1, "weight": 0.6, "step": 1},
                  {"src": L_H0, "tgt": L_O, "weight": 1.2, "step": 1},
                  {"src": L_H1, "tgt": L_O, "weight": 1.2, "step": 1}],
        "subnets": [{"name": "clock", "neurons": [L_C0, L_C1],
                     "rest_mode": "persist", "ahp_u": 0.0,
                     "allow_out_to": [L_H0, L_H1]},
                    {"name": "latch", "neurons": [L_H0, L_H1],
                     "rest_mode": "persist", "ahp_u": 0.0,
                     "allow_out_to": [L_O], "clear_on": [L_C0, L_R]}],
    }, ensure_ascii=False))
    return "\n".join(out)


# ── 输出 ────────────────────────────────────────────────────

def _fmt_table(results: list) -> str:
    lines = []
    head = "%-14s %-6s | " % ("config", "width")
    head += "".join("%d" % (d % 10) for d in range(MAX_DELAY + 1))
    lines.append(head)
    lines.append("-" * len(head))
    for r in results:
        row = "%-14s %-6d | " % (r["key"], r["width"])
        row += "".join("+" if c else "." for c in r["cells"])
        lines.append(row)
    lines.append("")
    lines.append("注：+ 命中 / . 未命中；delay 从 0 起连续命中的个数 = 接受窗宽度。")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SNN 逻辑门接受窗相位扫描探针（离线只读）")
    ap.add_argument("--runtime", default=None, choices=["view", "objects", "both"],
                    help="边视图 / 对象路径对拍（默认用环境变量 / 默认）")
    ap.add_argument("--out", default=None, help="结果 JSON 落盘路径")
    ap.add_argument("--horizon", type=int, default=HORIZON)
    ap.add_argument("--latch", action="store_true",
                    help="只跑 8 神经元 latch 时间线（置位 → 保持 → 读出 → 归零）")
    args = ap.parse_args(argv)

    if args.latch:
        print(latch_demo(args.horizon))
        return 0

    runtimes = [args.runtime] if args.runtime in ("view", "objects") else (
        ["view", "objects"] if args.runtime == "both" else [None])

    out_all = {}
    for rt in runtimes:
        if rt:
            os.environ["BRAIN_SNN_RUNTIME"] = rt
        tag = rt or "default"
        results = [scan(c) for c in DEFAULT_CFGS]
        print("== runtime: %s ==" % tag)
        print(_fmt_table(results))
        print()
        print("时钟环 c0 放电 tick: %s" % (ring_ticks(DEFAULT_CFGS[0], args.horizon),))
        print("时钟环周期: %d" % (ring_period(DEFAULT_CFGS[0]),))
        print()
        print("相位偏移扫描（d1.0+P+clr）：")
        for row in scan_offset_sweep(DEFAULT_CFGS[4])["rows"]:
            print("  偏移 %-2d → 最大间隔 %-3d（周期−偏移 = %s），窗宽 %d"
                  % (row["offset"], row["max_delay"], row["expect_max_delay"],
                     row["width"]))
        print()
        out_all[tag] = {
            "results": results,
            "ring_ticks": ring_ticks(DEFAULT_CFGS[0], args.horizon),
            "ring_period": ring_period(DEFAULT_CFGS[0]),
            "offset_sweep": scan_offset_sweep(DEFAULT_CFGS[4])["rows"],
        }

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out_all, f, ensure_ascii=False, indent=2)
        print("已写入 %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
