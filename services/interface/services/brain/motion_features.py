"""services/brain/motion_features.py — 视觉运动检测（对标 MT/V5 视觉运动区）。

生物脑对照：
- 视觉皮层 MT/V5 专门检测运动信号（注意、捕食、回避的关键）。
- 现有视觉特征全部单帧静态（颜色/形状/边缘/色相），无运动维度。
- 扫视路径的多窗口序列天然就是帧序列——相邻窗口的差分 = 视觉运动。

特征（与静态特征同形，供 SNN 感知「图像在动」）：
- flow：窗口中心位移量（扫视速度，归一化 0~1）
- lum_change：亮度变化率（内容变化强度）
- edge_change：边缘密度变化（运动边缘强度）
- color_shift：颜色均值位移（色差运动）

设计：
- 纯静态函数，无副作用；异常安全降级（空/缺失返回零运动）。
- 兼容 scan_image 的真实窗口键（center_x/center_y）与 cx/cy 简写。
- 特征字典与 _stats_from_pixels 同形（bright/edge/red/green/blue）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def _g(d: Optional[Dict[str, Any]], key: str, default: float = 0.0) -> float:
    """安全取特征值（dict 缺失/None/非数均返回 default）。"""
    if not d:
        return default
    v = d.get(key)
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _win_center(win: Optional[Dict[str, Any]]) -> (float, float):
    """窗口中心（兼容 window 子键与裸 dict、center_x/cx 简写）。"""
    if not win:
        return (0.5, 0.5)
    # 裸 dict（无 window 包装）：用自身；有 window 子键：用子键
    w = win.get("window") if isinstance(win.get("window"), dict) else win
    return (
        _g(w, "center_x", _g(w, "cx", 0.5)),
        _g(w, "center_y", _g(w, "cy", 0.5)),
    )


def flow_features_from_windows(prev: Optional[Dict[str, Any]],
                              nxt: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """两相邻窗口的运动特征（帧差分）。

    Args:
        prev: 前一窗口的视觉特征（None/空 → 零运动）
        nxt:  后一窗口的视觉特征

    Returns:
        {lum_change, edge_change, color_shift}（flow 由路径位置算，不在此）
    """
    if not prev or not nxt:
        return {"flow": 0.0, "lum_change": 0.0, "edge_change": 0.0, "color_shift": 0.0}
    lum = abs(_g(nxt, "bright") - _g(prev, "bright"))
    edge = abs(_g(nxt, "edge") - _g(prev, "edge"))
    # 颜色位移：RGB 三通道绝对变化之和（归一化）
    cshift = sum(
        abs(_g(nxt, ch) - _g(prev, ch)) for ch in ("red", "green", "blue")) / 3.0
    return {
        "flow": 0.0,
        "lum_change": round(lum, 4),
        "edge_change": round(edge, 4),
        "color_shift": round(cshift, 4),
    }


def motion_from_scan_path(path: Optional[List[Dict[str, Any]]]) -> Dict[str, float]:
    """扫视路径 → 运动特征聚合。

    沿路径逐对窗口差分：位移算 flow，特征算 lum/edge/color。
    单窗口或空路径 → 全 0（无差分对）。

    Returns:
        {flow, lum_change, edge_change, color_shift}
        （多个差分对的均值，代表本次扫视的整体运动强度）
    """
    if not path or len(path) < 2:
        return {"flow": 0.0, "lum_change": 0.0, "edge_change": 0.0, "color_shift": 0.0}
    flows: List[float] = []
    lum: List[float] = []
    edge: List[float] = []
    cshift: List[float] = []
    for i in range(1, len(path)):
        prev = path[i - 1]
        nxt = path[i]
        f = flow_features_from_windows(prev.get("features"), nxt.get("features"))
        lum.append(f["lum_change"])
        edge.append(f["edge_change"])
        cshift.append(f["color_shift"])
        # 窗口中心位移 = 扫视速度
        x1, y1 = _win_center(prev)
        x2, y2 = _win_center(nxt)
        dist = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        flows.append(round(dist, 4))
    def avg(xs):  # noqa: E306
        return round(sum(xs) / len(xs), 4) if xs else 0.0

    return {
        "flow": avg(flows),
        "lum_change": avg(lum),
        "edge_change": avg(edge),
        "color_shift": avg(cshift),
    }
