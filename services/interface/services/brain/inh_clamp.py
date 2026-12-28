"""inh_clamp.py — 方案 E4：抑制入边权重钳制（默认关闭的功能开关）。

## 背景（已实测结论，勿重新论证）

生产 SNN（18504 神经元 / 37683 边）存在超临界雪崩：σ=5.22（另一探针口径 5.683），
雪崩源是 output 区抑制子网（inh 占全部放电 81.3%）。body 区三个「抑制点火器」
（nid 1022/1023/1024）与 v2_free 发育区兴奋一起，把抑制灌进 output 区 inh。

方案 E4 = **只**把 `body→inh` + `v2_free→inh` 的边权重钳到上限 0.35（实测 3920 条）：
- σ 5.42 → 3.88（−28.4%）、放电 175.5 → 53.4（−69.6%）、out_fire −82.9%
- 决策槽 32-37 命中率全保（20.3/9.0/1.3/12.3/66.3/81.0）

## 明确不做的方案

- **C1（output→inh 钳 0.35）**：σ 反升到 5.69。output 自环 4680 条（mean w +1.028）
  是「闸门」，削掉它只会让点火信号更集中地打到剩余 inh 上。
- **D1（所有→inh 都钳）**：σ 3.72 但抑制全瘫，type 结构翻转（exc 占比 8.9%→32.8%）。

## 开关

    BRAIN_INH_CLAMP=1        # 默认 "0"（关）
    BRAIN_INH_CLAMP_CAP      # 钳制上限，默认 0.35

挂载点：`snn_vectorized.load_snn()` 返回前（生产统一加载入口）。
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional

# ── 开关（模块级快照）────────────────────────────────────────────
# 默认关：不设 BRAIN_INH_CLAMP=1 时生产行为零变化。
_E4_ENABLE: bool = os.environ.get("BRAIN_INH_CLAMP", "0") == "1"
# 钳制上限：E4 实测值 0.35（inh 阈值 1.0，0.35 远低于单边点燃门限，
# 保证 body/v2_free 无法再单边点燃一个 inh）。
_E4_CLAMP_CAP: float = float(os.environ.get("BRAIN_INH_CLAMP_CAP", "0.35"))

# ── 区域边界（与 _analyze_cutplan.py / _analyze_dynamics.py 完全一致）──
Z_CORE_MAX = 200          # core:   [0, 200)
Z_BODY_MIN = 200          # body:   [200, 5000)
Z_BODY_MAX = 5000
Z_V1_MAX = 6000           # v1:     [5000, 6000)
Z_V2_CONCEPT_MAX = 6052   # v2_concept: [6000, 6052)
Z_V2_FREE_MIN = 6052      # v2_free: [6052, 7000)
Z_V2_FREE_MAX = 7000
Z_OUTPUT_MIN = 7000       # output: [7000, N)


def enabled() -> bool:
    """开关是否打开（每次重新读环境变量，便于测试/运行时切换）。"""
    return os.environ.get("BRAIN_INH_CLAMP", "0") == "1"


def clamp_cap() -> float:
    """钳制上限（每次重新读环境变量）。"""
    try:
        return float(os.environ.get("BRAIN_INH_CLAMP_CAP", _E4_CLAMP_CAP))
    except (TypeError, ValueError):
        return _E4_CLAMP_CAP


def zone_of(nid: int) -> str:
    """神经元 ID → 脑区名（与 _analyze_cutplan.py:9-11 的 z() 逐行一致）。"""
    if nid < Z_CORE_MAX:
        return "core"
    if nid < Z_BODY_MAX:
        return "body"
    if nid < Z_V1_MAX:
        return "v1"
    if nid < Z_V2_CONCEPT_MAX:
        return "v2_concept"
    if nid < Z_V2_FREE_MAX:
        return "v2_free"
    return "output"


def _is_inh(neuron: Any) -> bool:
    """抑制型判定：兼容 NeuronType 枚举与字符串两种表示。"""
    nt = getattr(neuron, "neuron_type", None)
    if nt is None:
        return False
    val = getattr(nt, "value", nt)
    return str(val).lower() in ("inh", "inhibitory")


def _e4_match(source: int, target: int, weight: float,
              target_is_inh: bool, cap: float) -> Optional[str]:
    """E4 目标集判定。命中返回分区对标签，否则 None。

    目标集（严格 inh 口径）：
        源在 body[200,5000) 或 v2_free[6052,7000)
        且 target >= 7000
        且 target 神经元类型为 inh
        且 weight > cap
    """
    if not target_is_inh:
        return None
    if target < Z_OUTPUT_MIN:
        return None
    if weight <= cap:
        return None
    if Z_V2_FREE_MIN <= source < Z_V2_FREE_MAX:
        return "v2_free->inh"
    if Z_BODY_MIN <= source < Z_BODY_MAX:
        return "body->inh"
    return None


def apply_e4_clamp(snn: Any, cap: Optional[float] = None,
                   probe: Optional[Callable[[Any], float]] = None) -> Dict[str, Any]:
    """把 E4 目标边（body→inh + v2_free→inh）的权重钳到上限 cap。

    幂等：只下调 w > cap 的边，重复调用不产生额外变化（第二次 clamped_edges=0）。

    Args:
        snn: SNN 实例（SNN 或 SNNVectorized 均可）。
        cap: 钳制上限，缺省取 BRAIN_INH_CLAMP_CAP / 0.35。
        probe: 可选 σ 探针 callable(snn) -> float。给了才计算
            sigma_before / sigma_after（会各跑一遍动力学，开销大；
            加载钩子里不传，避免拖慢生产启动）。

    Returns:
        {enabled, cap, clamped_edges, total_matched, already_clamped,
         pairs, weight_before_sum, weight_after_sum, weight_sum_delta,
         skipped_out_of_range, sigma_before, sigma_after, sigma_delta}
    """
    cap_v = clamp_cap() if cap is None else float(cap)

    if snn is None:
        return {"enabled": enabled(), "cap": cap_v, "clamped_edges": 0,
                "total_matched": 0, "already_clamped": 0, "pairs": {},
                "weight_before_sum": 0.0, "weight_after_sum": 0.0,
                "weight_sum_delta": 0.0, "skipped_out_of_range": 0,
                "sigma_before": None, "sigma_after": None, "sigma_delta": None,
                "error": "no snn"}

    hits, pairs = _collect_targets_and_pairs(snn, cap_v)

    total_matched = len(hits)
    already = sum(1 for h in hits if h[3] <= cap_v)
    sigma_before = probe(snn) if probe is not None else None

    w_before = 0.0
    clamped = 0
    for source, target, conn, w, _label in hits:
        w_before += w
        if w > cap_v:
            conn.weight = cap_v
            clamped += 1
    w_after = sum(float(getattr(h[2], "weight", 0.0)) for h in hits)

    sigma_after = probe(snn) if probe is not None else None

    return {
        "enabled": enabled(),
        "cap": cap_v,
        "clamped_edges": clamped,
        "total_matched": total_matched,
        "already_clamped": already,
        "pairs": pairs,
        "weight_before_sum": round(w_before, 6),
        "weight_after_sum": round(w_after, 6),
        "weight_sum_delta": round(w_after - w_before, 6),
        "skipped_out_of_range": _count_candidate_out_of_range(snn),
        "sigma_before": sigma_before,
        "sigma_after": sigma_after,
        "sigma_delta": (None if sigma_before is None or sigma_after is None
                        else round(sigma_after - sigma_before, 6)),
    }


def _collect_targets_and_pairs(snn: Any, cap: float) -> tuple[list, dict]:
    """所有命中 E4 目标集（源区+目标 inh）的边，**不论权重是否已 <= cap**。

    用于 total_matched / already_clamped 统计，与「实际改权数」区分开。
    """
    matched: list = []
    pairs: Dict[str, int] = {}
    neurons = getattr(snn, "neurons", None) or []
    out_edges = getattr(snn, "out_edges", None) or {}
    for source, dsts in list(out_edges.items()):
        if not (Z_V2_FREE_MIN <= source < Z_V2_FREE_MAX or
                Z_BODY_MIN <= source < Z_BODY_MAX):
            continue
        for target, conn in list(dsts.items()):
            if target < Z_OUTPUT_MIN or target >= len(neurons):
                continue
            w = float(getattr(conn, "weight", 0.0))
            # cap=-1：只要落在目标集里就算（含已 <= cap 的边），用于统计
            label = _e4_match(source, target, w, _is_inh(neurons[target]), -1.0)
            if label is None:
                continue
            matched.append((source, target, conn, w, label))
            pairs[label] = pairs.get(label, 0) + 1
    return matched, pairs


def _count_candidate_out_of_range(snn: Any) -> int:
    """源在 body/v2_free 且目标 >= 7000、但目标不是 inh 的边数（E4 不碰）。

    仅用于统计/自检（证明没误伤 exc 与决策槽）；大网遍历一遍约 0.1s。
    """
    n = 0
    neurons = getattr(snn, "neurons", None) or []
    out_edges = getattr(snn, "out_edges", None) or {}
    for source, dsts in list(out_edges.items()):
        if not (Z_V2_FREE_MIN <= source < Z_V2_FREE_MAX or
                Z_BODY_MIN <= source < Z_BODY_MAX):
            continue
        for target in dsts:
            if target < Z_OUTPUT_MIN or target >= len(neurons):
                continue
            if not _is_inh(neurons[target]):
                n += 1
    return n


def maybe_apply(snn: Any) -> Optional[Dict[str, Any]]:
    """加载钩子用：开关打开才钳制，否则返回 None。任何异常都不外抛。"""
    if not enabled() or snn is None:
        return None
    try:
        return apply_e4_clamp(snn)
    except Exception as e:  # 加载路径绝不因钳制失败而中断
        print("snn: E4 inh clamp skipped (%s)" % e)
        return None
