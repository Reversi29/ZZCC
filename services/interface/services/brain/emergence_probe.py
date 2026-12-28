"""emergence_probe.py — SNN 涌现指标探针（EI + 临界性）。

背景（2026-12-23 用户问题「有没有参数评判 SNN 涌现智能的概率」）：
    ZZCC readiness 只测「健康度/稳定性」，不测「涌现」本身。
    本探针补两个量化指标，组合成 emergence_score：

    1. EI（有效信息，Tononi/Hoel 粗粒化框架）：
       网络整体传递的信息 vs 组成部分之和。EI > 0 且
       宏观层 > 微观层（粗粒化不丢信息）才是真涌现。
       在脑区层（核心/概念/V1/V2/输出）粗粒化计算，可操作。

    2. 临界性（放电雪崩，大脑在混沌边缘工作）：
       - 幂律指数 α（P(S) ~ S^-α，临界 ≈ 1.5）
       - 分支比 σ（后代/父代，临界 ≈ 1）
       偏离临界 = 涌现概率低（过序=僵化，过乱=噪声）。

    组合评分（0-1）：
       emergence_score = w1·EI_norm + w2·criticality_score

设计原则：与 generalization_probe 一致——不污染生产推理路径，
纯读取/独立注入，只报告不训练。探针用副本或只读访问。
"""
from __future__ import annotations

import time as _time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


# ── 持久累积：跨推理累积放电历史，弥补 _fire_history 窗口短/被清 ──
# 模块级缓存：探针每次调用读取当前 _fire_history 并合并累积，
# 这样即使推理清空 fire_history，探针累积的跨推理数据仍在。
_CRIT_CACHE: Dict[str, Any] = {"_events": [], "_last_seen_ts": None, "_last_len": 0}


# ── 常量 ──────────────────────────────────────────────────
# 脑区层定义（ID 区间 → 脑区名），用于粗粒化
_ZONES = {
    "core": (0, 199),        # 核心+概念
    "body": (200, 4999),     # 兴奋体
    "v1": (5000, 5999),      # V1 视觉层
    "v2": (6000, 6999),      # V2 空间概念层+游离增殖区
    "output": (7000, 10**9), # 输出/动态区
}
# 细粒度：区分 V2 概念层（6000-6051）与游离增殖区（6052-6999）
# 生产诊断（2026-12-24）：6052-6999 是发育增殖游离区（fan-in 仅 3.6），
# 非 V2 概念层（fan-in 64.4）。游离区无 V1→V2 链路，是超临界大雪崩来源候选。
_ZONES_FINE = {
    "core": (0, 199),
    "body": (200, 4999),
    "v1": (5000, 5999),
    "v2_concept": (6000, 6051),
    "v2_free": (6052, 6999),
    "output": (7000, 10**9),
}
# EI 归一化上限（log2(N) 理论最大值，实际网络远低）
_EI_MAX = 8.0
# 临界性理想值
_IDEAL_ALPHA = 1.5
_IDEAL_BRANCH = 1.0
# 权重
_W_EI = 0.5
_W_CRIT = 0.5


def _zone_of(nid: int) -> str:
    """神经元 ID → 脑区名。"""
    for zone, (lo, hi) in _ZONES.items():
        if lo <= nid < hi:
            return zone
    return "other"


def _reset_cache() -> None:
    """重置跨推理累积缓存（测试隔离用）。"""
    _CRIT_CACHE["_events"] = []
    _CRIT_CACHE["_last_seen_ts"] = None
    _CRIT_CACHE["_last_len"] = 0


def compute_criticality(region: Any, max_steps: int = 200) -> Dict[str, Any]:
    """测放电雪崩临界性（幂律指数 α + 分支比 σ）。

    用 region.snn 的 _fire_history（神经元→放电时间戳列表）重建雪崩。
    雪崩定义：连续放电级联，相邻时间步间隔 ≤ 1 步内放电神经元集合。

    跨推理累积：_fire_history 每次推理前可能被 reset_learning_state 清空、
    窗口仅 20 步，单次推理雪崩统计不足。模块级缓存 _CRIT_CACHE 累积
    跨调用的放电事件（按 (t,nid) 去重），提高雪崩样本量。

    Returns:
        {alpha, branch_ratio, avalanche_sizes, n_avalanches, criticality_score}
    """
    snn = getattr(region, "snn", None)
    if snn is None:
        return {"error": "no snn", "criticality_score": 0.0}

    # 收集所有放电事件 (time, neuron_id)
    # 优先持久日志 _sustained_fire_log（不随 reset 清、跨推理累积，且已随
    # to_dict/from_dict 落盘 → 冷启动即可拿到真实雪崩样本，不再结构性写死 0.5），
    # 回退 _fire_history（短窗口，旧路径）。
    sustained = getattr(snn, "_sustained_fire_log", None)
    if sustained:
        events = []
        for ev in sustained:
            # 防御：持久日志可能来自旧存档/手工导出（[[t,n],...]）或脏条目，
            # 单条坏数据跳过即可，绝不让探针整体抛错（抛错会让 emergence_score
            # 掉成 0.0，比降级到中性 0.5 更失真）。
            try:
                t, n = ev
            except (TypeError, ValueError):
                continue
            if isinstance(t, (int, float)) and isinstance(n, (int, float)):
                events.append((int(t), int(n)))
    else:
        fire_history = getattr(snn, "_fire_history", {}) or {}
        events = []  # (t, nid)
        for nid, times in fire_history.items():
            if not times:
                continue
            for t in times:
                if isinstance(t, (int, float)):
                    events.append((int(t), int(nid)))

    if not events:
        # 无放电历史 → 中性，不宣称偏离
        return {"error": "no fire history", "criticality_score": 0.5,
                "n_avalanches": 0, "avalanche_sizes": [], "reliable": False}

    # 跨推理累积：把当前事件合并进缓存（去重），扩大雪崩样本
    cache = _CRIT_CACHE
    cur_ts = max((t for t, _ in events), default=0)
    # 只追加新时间戳（缓存未见过的时间段）
    cached = cache["_events"]
    existing = {(t, n) for t, n in cached}
    for t, n in events:
        if (t, n) not in existing:
            cached.append((t, n))
            existing.add((t, n))
    # 控制缓存规模（防止无限增长）：保留最近 50000 事件
    if len(cached) > 50000:
        cached = cached[-50000:]
        cache["_events"] = cached
    events = cached

    events.sort(key=lambda e: e[0])
    # 按时间步分桶：同一 t 的放电集合
    by_time: Dict[int, set] = {}
    for t, nid in events:
        by_time.setdefault(t, set()).add(nid)
    times = sorted(by_time.keys())

    # 重建雪崩：连续时间步（间隔 1）的放电合并为一个雪崩
    avalanches = []
    cur: List[set] = []
    for i, t in enumerate(times):
        if cur and t - times[i - 1] > 1:
            avalanches.append(cur)
            cur = []
        cur.append(by_time[t])
    if cur:
        avalanches.append(cur)

    # 雪崩大小 = 雪崩内所有放电神经元去重数
    sizes = []
    for av in avalanches:
        all_n = set()
        for step_set in av:
            all_n |= step_set
        sizes.append(len(all_n))
    sizes = [s for s in sizes if s > 0]

    if not sizes:
        return {"error": "no avalanches", "criticality_score": 0.5,
                "n_avalanches": 0, "avalanche_sizes": [], "reliable": False}

    # 幂律指数 α（最大似然估计，连续幂律）
    sizes_arr = np.array(sizes, dtype=float)
    s_min = sizes_arr.min()
    log_sum = np.sum(np.log(sizes_arr / s_min))
    if len(sizes) > 1 and log_sum > 0:
        alpha = 1.0 + len(sizes) / log_sum
    else:
        alpha = 2.0  # 全等大小 → 无法估计，取默认（非临界）

    # 分支比 σ = 后代/父代（每个雪崩内，后一步神经元数 / 前一步）
    branch_ratios = []
    for av in avalanches:
        for k in range(1, len(av)):
            parent = len(av[k - 1])
            child = len(av[k])
            if parent > 0:
                branch_ratios.append(child / parent)
    branch_ratio = float(np.mean(branch_ratios)) if branch_ratios else 1.0

    # 临界性评分：离理想值越近越高
    # 可靠性：雪崩数 < 5 时统计不足，评分降级为中性 0.5（不宣称可靠）
    reliable = len(sizes) >= 5
    alpha_score = max(0.0, 1.0 - abs(alpha - _IDEAL_ALPHA) / _IDEAL_ALPHA)
    branch_score = max(0.0, 1.0 - abs(branch_ratio - _IDEAL_BRANCH) / _IDEAL_BRANCH)
    if reliable:
        criticality_score = float(0.5 * alpha_score + 0.5 * branch_score)
    else:
        criticality_score = 0.5  # 中性：数据不足不宣称偏离

    # 雪崩主区分布（细粒度）：每个雪崩的神经元区分布，定位大雪崩来源
    def _zone_of_fine(nid: int) -> str:
        for z, (lo, hi) in _ZONES_FINE.items():
            if lo <= nid <= hi:
                return z
        return "other"

    zone_profile: Dict[str, int] = {}
    for av in avalanches:
        all_n = set()
        for step_set in av:
            all_n |= step_set
        for nid in all_n:
            z = _zone_of_fine(nid)
            zone_profile[z] = zone_profile.get(z, 0) + 1

    return {
        "alpha": float(alpha),
        "branch_ratio": float(branch_ratio),
        "n_avalanches": len(sizes),
        "avalanche_sizes": sizes[:50],  # 截断，避免超大 payload
        "criticality_score": criticality_score,
        "reliable": reliable,
        "zone_profile": zone_profile,
    }


def compute_ei(region: Any, n_steps: int = 12) -> Dict[str, Any]:
    """测有效信息 EI（脑区层粗粒化）。

    用神经元放电状态（fire_count 二元化）在各脑区的转移，
    估计宏观转移矩阵 → 计算 EI。

    Returns:
        {ei, ei_norm, macro_ei, micro_ei, zones, emergence_signal}
    """
    snn = getattr(region, "snn", None)
    if snn is None:
        return {"error": "no snn", "ei_norm": 0.0}

    # 脑区层：各脑区放电神经元数
    zone_fire: Dict[str, int] = {}
    zone_total: Dict[str, int] = {}
    for n in getattr(snn, "neurons", []):
        z = _zone_of(n.id)
        zone_total[z] = zone_total.get(z, 0) + 1
        if getattr(n, "fire_count", 0) > 0:
            zone_fire[z] = zone_fire.get(z, 0) + 1

    zones = sorted(zone_total.keys())
    if not zones:
        return {"error": "no neurons", "ei_norm": 0.0}

    # 宏观 EI：脑区层放电比例向量，计算有效信息
    # EI = Σ p(z) log2( p(z) / Σ p(z') )   （归一化：各脑区贡献）
    p = np.array([zone_fire.get(z, 0) / max(1, zone_total[z]) for z in zones])
    p = p / (p.sum() + 1e-9)
    # 熵 H = -Σ p log2 p
    H = -np.sum(p * np.log2(p + 1e-9))
    # 有效信息近似 = 熵（信息量），归一化到 [0,1]
    ei_norm = float(H / np.log2(len(zones) + 1e-9))

    # 微观 EI：单神经元层（抽样，避免全量）
    # 用神经元放电状态的转移多样性作为微观 EI 近似
    micro_p = []
    for n in getattr(snn, "neurons", [])[:5000]:
        fc = getattr(n, "fire_count", 0)
        micro_p.append(min(1.0, fc / 10.0))
    if micro_p:
        mp = np.array(micro_p)
        mp = mp / (mp.sum() + 1e-9)
        micro_H = -np.sum(mp * np.log2(mp + 1e-9))
        micro_ei = float(micro_H / np.log2(len(mp) + 1e-9))
    else:
        micro_ei = 0.0

    # 涌现信号：宏观 EI > 微观 EI（粗粒化不丢信息反而增强）
    emergence_signal = ei_norm > micro_ei

    return {
        "ei": float(H),
        "ei_norm": ei_norm,
        "macro_ei": ei_norm,
        "micro_ei": micro_ei,
        "zones": {z: {"total": zone_total[z], "fired": zone_fire.get(z, 0)}
                  for z in zones},
        "emergence_signal": bool(emergence_signal),
    }


def emergence_health(region: Any, reps: int = 1) -> Dict[str, Any]:
    """组合涌现评分（EI + 临界性），一次性报告。

    Returns:
        {
            "emergence_score": float,   # 0-1
            "ei": {...},
            "criticality": {...},
            "emergence_signal": bool,
            "healthy": bool,
            "verdict": str,
        }
    """
    ei = compute_ei(region)
    crit = compute_criticality(region)

    ei_norm = ei.get("ei_norm", 0.0)
    crit_score = crit.get("criticality_score", 0.0)

    emergence_score = float(_W_EI * ei_norm + _W_CRIT * crit_score)
    emergence_signal = ei.get("emergence_signal", False)
    # 健康判定：涌现信号 + 评分 > 0.3
    healthy = emergence_signal and emergence_score > 0.3

    verdict = "emerging" if healthy else ("suppressed" if not emergence_signal else "developing")
    if not healthy and emergence_score > 0.5:
        verdict = "marginal"

    return {
        "emergence_score": emergence_score,
        "ei": ei,
        "criticality": crit,
        "emergence_signal": emergence_signal,
        "healthy": healthy,
        "verdict": verdict,
    }
