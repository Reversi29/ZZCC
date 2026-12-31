#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""决策后主动熄灭（rest_quench）离线实验（2026-12-31）。

在容器内用离线快照（默认 /tmp/prod_copy.json，54MB 线上网络副本）量三件事，
结果写 JSON（默认 /tmp/snn_quench_experiment.json）并打印摘要：

 1. 窗口后零输入沉降 tick 数：rest_quench ∈ {0, 0.5, 0.2, 0.1} × ahp_u ∈ {0.0, 0.15}
    （窗口 = step_with_learning(16 个 INPUT[0..15], 2.0)；读数取下一窗口开窗前
     _prepare_rest 的 settle_ticks / fallback_reset / max_membrane）
 2. 一致性：relax + quench 沉降后再给同一输入，与 reset 基线逐窗口比较
    （window_fires dict 相同、outputs 相同；fallback_reset=False）
 3. 环：3 节点环在 ahp_u=0.15 下开 quench 是否改变环行为

只读快照、只写 /tmp 下的结果文件；不触碰线上服务（不起服务、不写配置、不调接口）。
用法：cd /app && PYTHONPATH=/app python tools/snn_quench_experiment.py
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

SNAP = os.environ.get("SNN_SNAPSHOT", "/tmp/prod_copy.json")
OUT = os.environ.get("SNN_QUENCH_OUT", "/tmp/snn_quench_experiment.json")

INPUTS = list(range(16))        # 线上 16 个档位槽 INPUT 神经元
STRENGTH = 2.0
N_WINDOWS = 3                   # 窗口1 预热（快照本身是静默的），窗口2/3 读沉降
AHP_VALUES = [0.0, 0.15]
QUENCH_VALUES = [0.0, 0.5, 0.2, 0.1]
REST_LEAK = 0.8
REST_EPS = 0.01
MAX_REST_TICKS = 60
AHP_TAU = 15
AHP_MAX = 0.9

ENV_KEYS = ("BRAIN_SNN_MODE", "BRAIN_SNN_RUNTIME", "BRAIN_SNN_REST_MODE",
            "BRAIN_SNN_REST_EPS", "BRAIN_SNN_REST_LEAK", "BRAIN_SNN_REST_QUENCH",
            "BRAIN_SNN_MAX_REST_TICKS", "BRAIN_SNN_AHP_U", "BRAIN_SNN_AHP_TAU",
            "BRAIN_SNN_AHP_MAX")


def _load_snapshot():
    """读快照并构造向量化网络（与 load_snn 的加载步骤一致）。"""
    from services.brain.snn_vectorized import SNNVectorized
    with open(SNAP, "r", encoding="utf-8") as f:
        data = json.load(f)
    net = SNNVectorized.from_dict(data)
    net._ensure_inhibitory_connected()      # 幂等，与 load_snn 一致
    # 确定性：关掉全部学习开关（只改权重/结构，不影响膜电位/沉降动力学）
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.enable_sleep_prune = False
    return net, len(data.get("neurons", [])), len(data.get("edges", []))


def _configure(net, ahp_u, quench, mode="relax"):
    """显式配置，不依赖环境变量默认值。"""
    net.set_ahp(ahp_u, AHP_TAU, AHP_MAX)
    net.rest_mode = mode
    net.rest_eps = REST_EPS
    net.rest_leak = REST_LEAK
    net.max_rest_ticks = MAX_REST_TICKS
    net.rest_quench = quench


def _run_windows(ahp_u, quench, mode="relax", n_windows=N_WINDOWS):
    """跑 n_windows 个窗口，返回每个窗口的读数与 window_fires / outputs。"""
    net, _, _ = _load_snapshot()
    _configure(net, ahp_u, quench, mode)
    readings = []
    wfs = []
    outs = []
    for w in range(n_windows):
        t0 = time.time()
        outputs, _boundary, wf, _trace = net.step_with_learning(INPUTS, STRENGTH)
        info = dict(getattr(net, "_last_rest_info", {}) or {})
        readings.append({
            "window": w + 1,
            "settle_ticks": info.get("settle_ticks"),
            "fallback_reset": info.get("fallback_reset"),
            "quiescent": info.get("quiescent"),
            "max_membrane": info.get("max_membrane"),
            "max_membrane_after_quench": info.get("max_membrane_after_quench"),
            "max_adapt": info.get("max_adapt"),
            "adapt_settled": info.get("adapt_settled"),
            "pending": info.get("pending"),
            "refractory": info.get("refractory"),
            "quench": info.get("quench"),
            "quench_applied": info.get("quench_applied"),
            "mode": info.get("mode"),
            "window_fire_total": int(sum(wf.values())),
            "window_fire_neurons": len(wf),
            "seconds": round(time.time() - t0, 3),
        })
        wfs.append({int(k): int(v) for k, v in wf.items()})
        outs.append({int(k): bool(v) for k, v in outputs.items()})
    return {"readings": readings, "window_fires": wfs, "outputs": outs}


def experiment_settle():
    """实验 1：各 quench × ahp 的沉降 tick / 兜底强清 / 最大膜电位。"""
    out = {}
    for ahp_u in AHP_VALUES:
        row = {}
        for q in QUENCH_VALUES:
            r = _run_windows(ahp_u, q, mode="relax")
            # 窗口2 是"窗口1 结束后的第一次沉降"；窗口3 是稳态复测
            row["quench_%s" % q] = {
                "settle_ticks": [x["settle_ticks"] for x in r["readings"]],
                "fallback_reset": [x["fallback_reset"] for x in r["readings"]],
                "max_membrane": [x["max_membrane"] for x in r["readings"]],
                "max_membrane_after_quench": [x["max_membrane_after_quench"]
                                              for x in r["readings"]],
                "quench_applied": [x["quench_applied"] for x in r["readings"]],
                "readings": r["readings"],
            }
        out["ahp_%s" % ahp_u] = row
    return out


def experiment_consistency():
    """实验 2：relax+quench 沉降后再开窗 vs reset 基线（逐窗口）。"""
    out = {}
    for ahp_u in AHP_VALUES:
        base = _run_windows(ahp_u, 0.0, mode="reset")     # reset 清 adapt，与 quench 无关
        row = {"reset_baseline": {
            "window_fires": [str(i + 1) + ":n=%d" % sum(w.values())
                             for i, w in enumerate(base["window_fires"])],
            "fallback_reset": [x["fallback_reset"] for x in base["readings"]],
            "windows_identical": all(w == base["window_fires"][0]
                                     for w in base["window_fires"]),
        }}
        for q in QUENCH_VALUES:
            r = _run_windows(ahp_u, q, mode="relax")
            per_window = []
            for i in range(len(r["window_fires"])):
                same_wf = r["window_fires"][i] == base["window_fires"][i]
                same_out = r["outputs"][i] == base["outputs"][i]
                per_window.append({
                    "window": i + 1,
                    "window_fires_equal": bool(same_wf),
                    "outputs_equal": bool(same_out),
                    "fallback_reset": r["readings"][i]["fallback_reset"],
                    "settle_ticks": r["readings"][i]["settle_ticks"],
                    "max_adapt_after_rest": r["readings"][i]["max_adapt"],
                    "relax_fire_total": sum(r["window_fires"][i].values()),
                    "base_fire_total": sum(base["window_fires"][i].values()),
                })
            # 只比"有沉降"的窗口（窗口2 起）；窗口1 两边都是初始静默态
            settled = [p for p in per_window if p["window"] >= 2]
            row["quench_%s" % q] = {
                "per_window": per_window,
                "all_settled_windows_identical": all(
                    p["window_fires_equal"] and p["outputs_equal"] for p in settled),
                "no_fallback_reset": all(p["fallback_reset"] is False for p in per_window),
            }
        out["ahp_%s" % ahp_u] = row
    return out


def _ring_trace(ahp_u, quench, T=40, w=1.2, L=3, prepare_at=None):
    """3 节点环（ahp_u 下）：返回逐拍放电数序列与窗口边界读数。"""
    from services.brain.snn import SNN
    net = SNN(8)
    net.enable_hebbian = False
    net.set_ahp(ahp_u, AHP_TAU, AHP_MAX)
    net.rest_mode = "relax"
    net.rest_eps = REST_EPS
    net.rest_leak = REST_LEAK
    net.max_rest_ticks = MAX_REST_TICKS
    net.rest_quench = quench
    for i in range(L):
        net.neurons[i].threshold = 1.0
        net.connect(i, (i + 1) % L, weight=w, step=1)
    net.reset_stp()
    net.inject_input(0, 2.0)
    net._needs_sync = True
    fc = [x.fire_count for x in net.neurons]
    seq = []
    rest_at = None
    for k in range(T):
        if prepare_at is not None and k == prepare_at:
            _ok0, i0 = net.is_quiescent(REST_EPS)
            net._prepare_rest()
            _ok1, i1 = net.is_quiescent(REST_EPS)
            rest_at = {
                "max_membrane_before": i0["max_membrane"],
                "max_membrane_after": i1["max_membrane"],
                "quiescent_after": bool(_ok1),
                "info": dict(net._last_rest_info),
            }
        net.step()
        cur = [x.fire_count for x in net.neurons]
        seq.append(sum(1 for i in range(L) if cur[i] > fc[i]))
        fc = cur
    return seq, rest_at


def experiment_ring():
    """实验 3：3 节点环在 ahp_u=0.15 下开 quench 是否改变环行为。"""
    out = {}
    for ahp_u in (0.15, 0.0):
        s0, _ = _ring_trace(ahp_u, 0.0)
        s2, _ = _ring_trace(ahp_u, 0.2)
        out["ahp_%s" % ahp_u] = {
            "trace_identical_quench_0_vs_0.2": s0 == s2,
            "trace_quench_0": s0,
            "trace_quench_0.2": s2,
            "firing_steps": sum(1 for x in s0 if x > 0),
        }
    # 窗口边界处 quench 的实际作用（环振荡中开窗）：同一时刻 quench=0 vs 0.2。
    # 说明：quench 只在窗口开窗前生效（step 循环内不触发），所以"环行为是否改变"
    # 的关键是——同一窗口内逐拍轨迹是否一致（见上 trace_identical），以及开窗前
    # 的一瞬网络是否有残余膜电位可供熄灭（下面几个 prepare_at 取样）。
    for k in (1, 2, 3, 6):
        for q in (0.0, 0.2):
            seq, rest = _ring_trace(0.15, q, prepare_at=k)
            out.setdefault("boundary_ahp_0.15", {})["prepare_at_%d_quench_%s" % (k, q)] = {
                "max_membrane_before": rest["max_membrane_before"],
                "max_membrane_after": rest["max_membrane_after"],
                "quiescent_after": rest["quiescent_after"],
                "quench_applied": rest["info"].get("quench_applied"),
                "settle_ticks": rest["info"].get("settle_ticks"),
                "fallback_reset": rest["info"].get("fallback_reset"),
                "trace_after_window": seq,
            }
    return out


def _summary(settle):
    s = {}
    for ahp_k, row in settle.items():
        s[ahp_k] = {}
        for qk, v in row.items():
            # 取窗口2（窗口1 结束后的第一次沉降）
            s[ahp_k][qk] = {
                "settle_ticks_win2": v["settle_ticks"][1],
                "fallback_reset_win2": v["fallback_reset"][1],
                "max_membrane_win2": v["max_membrane"][1],
                "max_membrane_after_quench_win2": v["max_membrane_after_quench"][1],
                "quench_applied_win2": v["quench_applied"][1],
            }
    return s


def main():
    t0 = time.time()
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": SNAP,
        "env": {k: os.environ.get(k) for k in ENV_KEYS},
        "config": {
            "inputs": INPUTS, "strength": STRENGTH, "n_windows": N_WINDOWS,
            "ahp_values": AHP_VALUES, "quench_values": QUENCH_VALUES,
            "rest_leak": REST_LEAK, "rest_eps": REST_EPS,
            "max_rest_ticks": MAX_REST_TICKS, "ahp_tau": AHP_TAU, "ahp_max": AHP_MAX,
            "learning_flags": "all False (deterministic)",
        },
    }
    _net, n_neurons, n_edges = _load_snapshot()
    result["snapshot_stats"] = {"neurons": n_neurons, "edges": n_edges}

    print("[1/3] settle ticks ...", flush=True)
    settle = experiment_settle()
    result["settle"] = settle
    result["summary"] = _summary(settle)
    print("  done %.1fs" % (time.time() - t0), flush=True)

    print("[2/3] consistency vs reset baseline ...", flush=True)
    result["consistency"] = experiment_consistency()
    print("  done %.1fs" % (time.time() - t0), flush=True)

    print("[3/3] ring ...", flush=True)
    result["ring"] = experiment_ring()
    result["elapsed_s"] = round(time.time() - t0, 1)

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1, default=str)

    # ── 摘要打印 ──
    print("\n== 实验1：窗口后零输入沉降（窗口2 读数；窗口1 结束后的第一次沉降）==")
    print("ahp_u   quench  settle_ticks  fallback  max_membrane  after_quench  applied")
    for ahp_k, row in result["summary"].items():
        for qk, v in row.items():
            print("%-7s %-7s %-13s %-9s %-13s %-13s %s" % (
                ahp_k, qk, v["settle_ticks_win2"], v["fallback_reset_win2"],
                v["max_membrane_win2"], v["max_membrane_after_quench_win2"],
                v["quench_applied_win2"]))
    print("\n== 实验2：一致性（relax+quench vs reset 基线）==")
    for ahp_k, row in result["consistency"].items():
        for qk, v in row.items():
            if qk == "reset_baseline":
                continue
            print("%-7s %-7s settled_windows_identical=%s no_fallback_reset=%s" % (
                ahp_k, qk, v["all_settled_windows_identical"], v["no_fallback_reset"]))
            for p in v["per_window"]:
                print("    win%d wf_equal=%s out_equal=%s fallback=%s ticks=%s "
                      "max_adapt=%s relax_fire=%s base_fire=%s" % (
                          p["window"], p["window_fires_equal"], p["outputs_equal"],
                          p["fallback_reset"], p["settle_ticks"],
                          p["max_adapt_after_rest"], p["relax_fire_total"],
                          p["base_fire_total"]))
    print("\n== 实验3：环 ==")
    for k, v in result["ring"].items():
        if k == "boundary_ahp_0.15":
            continue
        print("%s: trace_identical(quench 0 vs 0.2)=%s firing_steps=%s" % (
            k, v["trace_identical_quench_0_vs_0.2"], v["firing_steps"]))
    for k, v in result["ring"].get("boundary_ahp_0.15", {}).items():
        print("  %-26s mem_before=%-9s mem_after=%-9s applied=%-5s quiescent=%s "
              "ticks=%-3s fallback=%s" % (
                  k, v["max_membrane_before"], v["max_membrane_after"],
                  v["quench_applied"], v["quiescent_after"], v["settle_ticks"],
                  v["fallback_reset"]))
    print("\nwritten: %s (%.1fs)" % (OUT, result["elapsed_s"]))


if __name__ == "__main__":
    main()
