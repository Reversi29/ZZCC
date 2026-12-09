#!/usr/bin/env python3
"""结构可塑性参数自动调优器。

目标: 找一组结构可塑性参数, 使:
  1. 网络状态健康 (核心约束, 硬性 — 护栏判据, 见 snn_health)
  2. 动态区演化活跃 (优化目标: 步长多样化 + 通断发生)

方法: 网格搜索关键参数(min_weight_for_keep, step_max, step_evolve_rate),
每个组合跑多次蒙特卡洛(随机注入+反馈训练), 要求每次网络状态健康,
再比较演化活跃度(动态区步长方差 / 通断次数)。

注意: 原硬约束是 eval_cases 的 12/12 业务用例——那组用例高度特化,
证明的是「规则可被神经元模拟」, 不是「系统能感知和判断」。用它们调参
会把研究目标锚死在业务语义上, 已改为网络自身状态判据。

核心区冻结(plasticity_core_freeze=True)始终开启, 保证 0-39 不被扰动。
调优只针对动态区参数。

用法:
  python3 snn_plasticity_tuner.py                  # 全网格
  python3 snn_plasticity_tuner.py --quick          # 快速(减半组合)
  python3 snn_plasticity_tuner.py --rounds 3       # 每组合蒙特卡洛轮数
  python3 snn_plasticity_tuner.py --best-only      # 只报告最优
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from typing import Any

# 导入根: services/interface
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "interface"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from snn_health import static_health, is_static_healthy  # noqa: E402

# ── 动态区定义 ────────────────────────────────────────────
# 核心区 0-39 冻结(plasticity_core_freeze), 调优只作用 ≥40
DYNAMIC_MIN = 40


def build_region(params: dict) -> Any:
    """构造带参数的 SNNRegion(干净拓扑, 临时存储)。"""
    from services.brain.snn_region import SNNRegion

    tmp = tempfile.mkdtemp()
    region = SNNRegion(save_path=os.path.join(tmp, "s.json"))
    # 开启结构可塑性 + 核心区冻结
    region.snn.enable_structural_plasticity = True
    region.snn.plasticity_core_freeze = True
    # 应用待调参数
    region.snn.min_weight_for_keep = params.get("min_weight_for_keep", 0.05)
    region.snn.step_max = params.get("step_max", 5)
    region.snn.step_evolve_rate = params.get("step_evolve_rate", 0.01)
    region.snn.allow_synaptogenesis = params.get("allow_synaptogenesis", False)
    return region


def simulate_feedback(region: Any, rounds: int = 5) -> None:
    """模拟真实流量: 随机信号 + 反馈训练(动态区演化驱动)。"""
    import random
    from models.brain import NeuralSignal

    random.seed(42)
    signal_types = ["expense", "user_request", "approval_pending", "threshold_breach"]
    decisions = ["auto_approve", "escalate", "reject", "flag", "chat"]
    for i in range(rounds):
        st = random.choice(signal_types)
        urg = random.randint(20, 90)
        pl = {"amount": random.randint(100, 100000)}
        sig = NeuralSignal(id=f"tune{i}", type=st, payload=pl,
                           source="tune", urgency=urg)
        dec = random.choice(decisions)
        region.train_from_feedback(sig, dec, True, wrong_decision=None)


def measure_evolution(region: Any) -> dict:
    """测量动态区演化活跃度。"""
    snn = region.snn
    dyn_steps = [c.step for s in snn.out_edges
                 for t, c in snn.out_edges[s].items()
                 if s >= DYNAMIC_MIN or t >= DYNAMIC_MIN]
    dyn_edges = sum(1 for s in snn.out_edges
                    for _ in snn.out_edges[s].items()
                    if s >= DYNAMIC_MIN or _[0] >= DYNAMIC_MIN)
    step_variance = (max(dyn_steps) - min(dyn_steps)) if dyn_steps else 0
    return {
        "dyn_edges": dyn_edges,
        "dyn_step_spread": step_variance,
        "dyn_step_distinct": len(set(dyn_steps)),
    }


def health_score(region: Any) -> dict:
    """算网络状态健康度, 返回健康指标 dict。"""
    from snn_health import static_health, is_static_healthy
    h = static_health(region.snn.to_dict())
    h["healthy"] = is_static_healthy(h)
    return h


def tune(params_grid: dict, rounds: int = 3) -> list[dict]:
    """网格搜索, 返回按活跃度排序的结果列表。"""
    import itertools

    keys = list(params_grid.keys())
    combos = list(itertools.product(*[params_grid[k] for k in keys]))
    results = []
    for combo in combos:
        params = dict(zip(keys, combo))
        region = build_region(params)
        # 蒙特卡洛: 多轮模拟反馈(动态区演化)
        for _ in range(rounds):
            simulate_feedback(region, rounds=rounds)
        # 硬约束: 每次网络状态必须健康
        h = health_score(region)
        evo = measure_evolution(region)
        if not h["healthy"]:
            results.append({
                "params": params, "health": h, "evolution": evo,
                "viable": False,
            })
            continue
        results.append({
            "params": params, "health": h, "evolution": evo,
            "viable": True,
        })
        print(f"  ✓ {params} → 健康 "
              f"(死亡比={h['dead_ratio']} 出度={h['edge_density']}), "
              f"演化 {evo}")
    # 排序: 可行优先, 再按演化活跃度
    results.sort(key=lambda r: (not r["viable"],
                                -r["evolution"]["dyn_step_spread"],
                                -r["evolution"]["dyn_edges"]))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="快速(减半组合)")
    ap.add_argument("--rounds", type=int, default=3, help="每组合蒙特卡洛轮数")
    ap.add_argument("--best-only", action="store_true", help="只报告最优")
    args = ap.parse_args()

    # 网格: 关键参数范围
    grid = {
        "min_weight_for_keep": [0.02, 0.05, 0.10],
        "step_max": [3, 5, 8],
        "step_evolve_rate": [0.005, 0.01, 0.05],
    }
    if args.quick:
        grid = {
            "min_weight_for_keep": [0.05, 0.10],
            "step_max": [5, 8],
            "step_evolve_rate": [0.01, 0.05],
        }

    print(f"网格搜索: {len(list(__import__('itertools').product(*grid.values())))} 组合, "
          f"每组合 {args.rounds} 轮蒙特卡洛")
    results = tune(grid, rounds=args.rounds)

    viable = [r for r in results if r["viable"]]
    print(f"\n{'='*60}")
    print(f"可行组合: {len(viable)}/{len(results)}")
    if viable:
        print("最优(按演化活跃度排序):")
        for r in viable[:5]:
            print(f"  {r['params']} → 死亡比={r['health'].get('dead_ratio')} "
                  f"出度={r['health'].get('edge_density')}, "
                  f"演化 {r['evolution']}")
    else:
        print("⚠️ 无可行组合 — 所有参数都破坏 eval。需放宽核心区冻结或降演化速率。")
        # 报告最接近的
        best = min(results, key=lambda r: r["health"].get("dead_ratio", 1))
        print(f"最接近: {best['params']} → "
              f"死亡比={best['health'].get('dead_ratio')} "
              f"出度={best['health'].get('edge_density')}")
    if args.best_only:
        return

    print(f"\n{'='*60}")
    print("全部结果:")
    for r in results:
        tag = "✓" if r["viable"] else "✗"
        print(f"  {tag} {r['params']} → 死亡比={r['health'].get('dead_ratio')}, "
              f"步长展布{r['evolution']['dyn_step_spread']}, "
              f"动态边{r['evolution']['dyn_edges']}")


if __name__ == "__main__":
    main()
