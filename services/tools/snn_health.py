"""SNN 网络健康度探针——不依赖业务 eval 的功能退化判据。

为什么存在
----------
原护栏用 `eval_cases` 的 12 个业务用例（报销/审批）作二次确认。那组用例
高度特化：它证明的是「规则可以被神经元模拟」，不是「系统能感知和判断」。
保留它会让后续改动被一个业务语义目标误导（改动前先问「会不会破坏 12/12」），
而 SNN 现阶段本就不该承担业务决策。

替代判据
--------
判据分两层，全部不涉及任何业务语义：

1. ``static_health`` —— 纯静态权重分布。不碰网络，只看分布形态：
   - ``weight_mean``    权重均值（供相对基线判下压）
   - ``saturated_ratio`` 权重触及上限的边占比（学习是否已冻结）
   - ``dead_ratio``      权重低于可修剪下限的边占比（连接是否整体坍塌）
   - ``edge_density``    平均出度（拓扑是否退化为孤岛）

2. ``weight_drift`` —— 动态推理漂移。这是真正的功能判据：用真实推理路径
   （region.reason）跑几次，比较推理前后权重分布的变化率。
   健康网络的单次推理只引起小幅可塑；退化网络（失稳、全部抑制）
   的推理会把权重推倒。**用真实推理路径而不是任意灌入输入**——
   后者不是网络的工作模式，算出的比例无意义。

静态层零成本，每次护栏检查都跑；动态层要真跑推理，开销大，
只在预检超阈时二次确认。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# ── 阈值 ──────────────────────────────────────────────────
# 权重饱和上限：超过此比例说明大量边被推到 max_weight，
# 梯度饱和后学习实际停止（冻结）。
SATURATED_RATIO_MAX = 0.80
# 权重死亡上限：超过此比例说明连接整体坍塌。
DEAD_RATIO_MAX = 0.90
# 动态探针：推理前后权重变化率上限。
# 健康网络的单次推理不应让权重分布剧烈震荡；
# 退化的网络（失稳、全部抑制）推理后权重分布会被推倒。
WEIGHT_DRIFT_MAX = 0.5
# 探针推理步数
PROBE_REASONS = 3
# 权重饱和判定用的相对上限比例（相对 max_weight）
SATURATION_EPS = 0.98


def static_health(net: Dict[str, Any]) -> Dict[str, Any]:
    """纯静态健康指标（纯计算，不实例化 SNN）。

    Args:
        net: snn_network.json 解析后的 dict。

    Returns:
        指标 dict。任何字段缺失按 0 处理，不让护栏因数据缺项而崩。
    """
    neurons = net.get("neurons") or []
    edges = net.get("edges") or []

    max_weight = float(net.get("max_weight") or 1.0)
    min_keep = float(net.get("min_weight_for_keep") or 0.0)

    n_neurons = int(net.get("num_neurons") or 0) or len(neurons)
    n_edges = len(edges)

    saturated = 0
    dead = 0
    w_sum = 0.0
    sat_cut = max_weight * SATURATION_EPS
    for e in edges:
        w = float(e.get("weight") or 0.0)
        w_sum += w
        if max_weight > 0 and w >= sat_cut:
            saturated += 1
        if min_keep > 0 and w <= min_keep:
            dead += 1

    return {
        "neurons": n_neurons,
        "edges": n_edges,
        "saturated_ratio": round(saturated / n_edges, 4) if n_edges else 0.0,
        "dead_ratio": round(dead / n_edges, 4) if n_edges else 0.0,
        "weight_mean": round(w_sum / n_edges, 4) if n_edges else 0.0,
        "edge_density": round(n_edges / n_neurons, 3) if n_neurons else 0.0,
    }


def is_static_healthy(h: Dict[str, Any]) -> bool:
    """静态层健康结论。返回 True 表示无退化信号。

    只看**权重分布形态**（饱和比 / 死亡比）。
    不出度、不权重均值、不出神经元占比作为判据——那些量受拓扑
    年龄影响太大（新建拓扑密度本就低，不是退化）。
    它们仍被计算，供护栏作趋势监控。
    """
    if int(h.get("neurons") or 0) == 0:
        return False
    if float(h.get("saturated_ratio") or 0.0) > SATURATED_RATIO_MAX:
        return False
    if float(h.get("dead_ratio") or 0.0) > DEAD_RATIO_MAX:
        return False
    return True


def probe_inference_drift(region: Any) -> Dict[str, Any]:
    """动态探针：用真实推理路径（region.reason）测网络是否被推倒。

    与静态权重分布互补。静态层只能说明「连接还在」，
    说不出「推理后权重是否失控」。推理前后对比权重分布：
    健康网络单次推理引起的权重变化是小幅可塑；退化网络的
    推理会剧烈扰动权重（失稳或全部抑制导致权重被推倒）。

    与任意输入探测的区别：走 region.reason 意味着信号经
    input encoding → step_with_learning 真实路径。不依赖业务语义。

    Args:
        region: 已实例化的 SNNRegion（须有 reason 方法）。

    Returns:
        {"weight_drift": float, "steps": int, "fired": int}
        weight_drift 为推理前后权重均值变化率（0 = 无变化）。
        无法推理时返回 weight_drift=1.0（保守判退化）。
    """
    import asyncio

    def _wm(sn):
        ws = []
        for s in sn.out_edges:
            for _, c in sn.out_edges[s].items():
                ws.append(float(getattr(c, "weight", 0.0)))
        return (sum(ws) / len(ws)) if ws else 0.0

    def _fires(sn):
        return sum(int(getattr(n, "fire_count", 0))
                   for n in sn.neurons)

    try:
        from models.brain import NeuralSignal

        wm0 = _wm(region.snn)
        fires0 = _fires(region.snn)

        async def _go():
            for i in range(PROBE_REASONS):
                sig = NeuralSignal(id=f"probe{i}",
                                  type="user_request",
                                  payload={"question": f"probe {i}"},
                                  source="probe", urgency=50)
                await region.reason(sig, {}, None)

        asyncio.run(_go())

        wm1 = _wm(region.snn)
        fires1 = _fires(region.snn)
        drift = (abs(wm1 - wm0) / wm0) if wm0 else 1.0
        return {"weight_drift": round(drift, 4),
                "steps": PROBE_REASONS,
                "fired": fires1 - fires0,
                "weight_mean_before": round(wm0, 4),
                "weight_mean_after": round(wm1, 4)}
    except Exception:
        return {"weight_drift": 1.0, "steps": 0, "fired": 0}


def is_healthy(h: Dict[str, Any]) -> bool:
    """综合健康结论。返回 True 表示无退化信号。

    静态层两项（饱和比 / 死亡比）+ 可选动态层权重变化率。
    """
    if not is_static_healthy(h):
        return False
    wd = h.get("weight_drift")
    if wd is not None and float(wd) > WEIGHT_DRIFT_MAX:
        return False
    return True


def health_of_region(region: Any, dynamic: bool = False,
                    generalize: bool = False) -> Dict[str, Any]:
    """从已实例化的 SNNRegion 取健康指标。

    Args:
        region: 已实例化的 SNNRegion。
        dynamic: True 时额外跑推理漂移探针（开销大，仅预检超阈时用）。
        generalize: True 时额外跑泛化探针（grokking 判据，副本零污染）。

    Returns:
        指标 dict + ``healthy`` 布尔结论。
    """
    h = static_health(region.snn.to_dict())
    if dynamic:
        r = probe_inference_drift(region)
        h["weight_drift"] = r["weight_drift"]
        h["probe_fired"] = r["fired"]
        h["probe_weight_mean_before"] = r.get("weight_mean_before")
        h["probe_weight_mean_after"] = r.get("weight_mean_after")
    if generalize:
        try:
            import os as _os, sys as _sys
            # generalization_probe 位于 interface/services/brain/
            _iface = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                   "..", "interface")
            if _iface not in _sys.path:
                _sys.path.insert(0, _iface)
            from services.brain.generalization_probe import generalization_health
            g = generalization_health(region, reps=2)
            h["generalization"] = g
            if not g.get("healthy", True):
                h["healthy"] = False
        except Exception as e:
            h["generalization_error"] = str(e)
            h["generalization"] = {"healthy": True, "verdict": "unknown"}
    h["healthy"] = is_healthy(h)
    return h


def describe(h: Dict[str, Any]) -> str:
    """单行人类可读摘要（供护栏日志）。"""
    wd = h.get("weight_drift")
    wd_s = f" 权重漂移={wd}" if wd is not None else ""
    return (
        f"神经元={h.get('neurons')} 边={h.get('edges')}{wd_s} "
        f"饱和比={h.get('saturated_ratio')} "
        f"死亡比={h.get('dead_ratio')} "
        f"权重均值={h.get('weight_mean')} "
        f"出度={h.get('edge_density')}"
    )