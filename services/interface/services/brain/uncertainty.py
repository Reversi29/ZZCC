# -*- coding: utf-8 -*-
"""uncertainty.py — 不确定度探针（阶段①）。

「SNN 主动查工具」的前提是它先知道自己不懂。本模块把 SNN 自己的读出信号
变成 0~1 的不确定度 u，供 `ToolRegistry.choose(u)` 决定是否查工具。

信号来源（全部是 SNN 自己的输出，不外挂）：
- 语块竞争（`SNNRegion._lexeme_competition` 的结果，存于 `_last_lexeme_comp`）：
  p1（最强者占比）、p2、margin = p1-p2、entropy、gate（是否过竞争闸门）。
  没放电 / 没竞争数据 → u = 1.0（完全不确定）；
  否则 u = 1 - margin（领先越少越不确定）。
- `_stats["prediction_error"]`（概念中继 → 输出层的预测误差，附带回参考）。

阈值：u >= BRAIN_TOOL_MIN_U（默认 0.5）才认为「该查工具」。
不预设任何语义/词表：u 完全由网络当次的输出分布决定。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

_DEFAULT_THRESHOLD = 0.5


def threshold() -> float:
    """触发工具的不确定度阈值（环境变量 BRAIN_TOOL_MIN_U 可调）。"""
    try:
        v = float(os.environ.get("BRAIN_TOOL_MIN_U", _DEFAULT_THRESHOLD))
        return max(0.0, min(1.0, v))
    except Exception:
        return _DEFAULT_THRESHOLD


def level(u: float) -> str:
    """不确定度分档（只用于展示/日志）。"""
    if u >= 0.66:
        return "高"
    if u >= 0.33:
        return "中"
    return "低"


def from_competition(comp: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """语块竞争结果（`_lexeme_competition` 输出）→ 不确定度。"""
    if not comp or not comp.get("n"):
        reason = "no_data"
        if isinstance(comp, dict):
            reason = comp.get("reason") or "no_fire"
        return {"u": 1.0, "n": 0, "p1": 0.0, "p2": 0.0, "margin": 0.0,
                "entropy": 0.0, "gate": False, "reason": reason}
    p1 = float(comp.get("p1") or 0.0)
    p2 = float(comp.get("p2") or 0.0)
    margin = comp.get("margin")
    margin = float(margin) if margin is not None else max(0.0, p1 - p2)
    u = max(0.0, min(1.0, 1.0 - margin))
    return {
        "u": round(u, 4),
        "n": int(comp.get("n") or 0),
        "p1": round(p1, 4), "p2": round(p2, 4),
        "margin": round(margin, 4),
        "entropy": round(float(comp.get("entropy") or 0.0), 4),
        "gate": bool(comp.get("gate")),
        "reason": comp.get("reason") or "",
    }


def need_tool(u: float, th: Optional[float] = None) -> bool:
    """u 超过阈值 → 该查工具。"""
    return float(u) >= (threshold() if th is None else float(th))


def probe(region: Any) -> Dict[str, Any]:
    """从 SNNRegion 读最近一次读出 → 不确定度探针结果。

    返回 {u, level, need_tool, n, p1, p2, margin, entropy, gate, reason,
          prediction_error}。region 没有读出记录时 u=1.0（当作「不懂」）。
    """
    comp = getattr(region, "_last_lexeme_comp", None)
    out = from_competition(comp)
    st = getattr(region, "_stats", None) or {}
    try:
        out["prediction_error"] = st.get("prediction_error")
    except Exception:
        out["prediction_error"] = None
    out["level"] = level(out["u"])
    out["need_tool"] = need_tool(out["u"])
    return out
