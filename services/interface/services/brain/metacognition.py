"""services/brain/metacognition.py — 方法论自主总结（元认知层）

设计原则：不预设方法论表（归纳法/极限法/微积分/概率论写死），
而是从真实推理记录中统计"什么任务结构 → 什么策略有效"。
策略从行为特征中涌现，不是外生注入。

背景
----
晶体智力（方法论）可教可移植，但移植有两种：
1. 预设注入（外生）：人工定义"面对序列用归纳法" → 网络不查外部表也能工作 = 假内化
2. 自主总结（内化）：从"任务结构 → 有效策略"的统计中涌现 → 真内化

本模块实现第 2 种：追踪推理记录，按任务签名聚合策略特征，
统计出"该任务结构下什么策略带来高 outcome"。

与人格实验教训一致：exploration_rate 恒 0.1 是死字段，因为没人真的
统计行为。方法也必须从任务表现里统计，不是写死的表。

数据流
------
每次推理后：record(task, features, outcome)
    task       = 概念向量（任务长什么样）
    features   = confidence/urgency/concept_diversity/pred_error（这次怎么应对）
    outcome    = 决策置信度 proxy 或反馈奖励

窗口聚合：aggregate() → 按 task_signature 分组，统计各特征均值
涌现判据：高 outcome 任务结构 → 高置信策略被保留（策略倾向从数据来）

回灌：get_profile() 提供"任务签名 → 有效策略特征"映射，
供推理前给 SNN 注入策略偏置（同人格移植路径，但来源是自主统计）。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


# 进入任务签名的概念权重阈值（低于此忽略，避免尾部噪声）
_SIG_MIN_WEIGHT = 0.3
# 签名保留的最大概念数
_SIG_MAX_CONCEPTS = 5


# 一致性标志：感受与决策冲突 → outcome 打折
_CONSISTENCY_PENALTY = {
    "threat_but_approved": 0.35,   # 威胁却批准
    "confused_but_escalated": 0.40,  # 困惑却升级
    "safe_but_escalated": 0.45,   # 安全却升级
    "urgent_but_noaction": 0.30,  # 紧急却不动
}


def _compute_outcome(confidence: float,
                     consistency_flags: List[str]) -> float:
    """计算质量代理（独立于 confidence 的自变量，避免自我指涉）。

    outcome 不再由 confidence 直接推出，而是基于：
    - 决策一致性：感受与决策不冲突（_CONSISTENCY_PENALTY 打折）
    - confidence 仅作基础权重（不一致时打折幅度更大）

    高置信但威胁却批准 → 低 outcome（决策质量差）
    高置信且一致 → 高 outcome

    Args:
        confidence: 决策置信度（基础分，但非唯一决定因素）
        consistency_flags: 一致性冲突标志列表

    Returns:
        0~1 质量代理
    """
    base = max(0.0, min(1.0, float(confidence)))
    if not consistency_flags:
        return base
    # 多个冲突取最严重（最低乘数）
    worst = min((_CONSISTENCY_PENALTY.get(f, 1.0) for f in consistency_flags),
                default=1.0)
    return round(base * worst, 4)


def _mastered_from_outcome(outcome_mean: float,
                           pred_error_mean: float) -> bool:
    """掌握判据：结果质量达标 + 预测误差可控。"""
    return outcome_mean > 0.5 and pred_error_mean < 0.5


@dataclass
class TaskStrategyProfile:
    """一类任务结构的策略画像（从统计涌现）。"""
    task_signature: Tuple[str, ...]
    record_count: int
    confidence_mean: float
    urgency_mean: float
    concept_diversity_mean: float
    pred_error_mean: float
    outcome_mean: float
    sentience_arousal_mean: float = 0.0
    memory_retrieval_mean: float = 0.0
    inhibition_participation_mean: float = 0.0

    def is_mastered(self) -> bool:
        """该任务结构下是否"掌握"：高 outcome + 低预测误差。"""
        return self.outcome_mean > 0.5 and self.pred_error_mean < 0.5

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_signature": list(self.task_signature),
            "record_count": self.record_count,
            "confidence_mean": round(self.confidence_mean, 4),
            "urgency_mean": round(self.urgency_mean, 4),
            "concept_diversity_mean": round(self.concept_diversity_mean, 4),
            "pred_error_mean": round(self.pred_error_mean, 4),
            "outcome_mean": round(self.outcome_mean, 4),
            "sentience_arousal_mean": round(self.sentience_arousal_mean, 4),
            "memory_retrieval_mean": round(self.memory_retrieval_mean, 4),
            "inhibition_participation_mean": round(self.inhibition_participation_mean, 4),
            "mastered": self.is_mastered(),
        }


def task_signature(concepts: Dict[str, float],
                   signal_type: str = "",
                   min_weight: float = _SIG_MIN_WEIGHT,
                   max_concepts: int = _SIG_MAX_CONCEPTS) -> Tuple[str, ...]:
    """从概念向量 + 信号类型提取任务结构签名（稳定分组键）。

    signal_type 作前缀：同概念但不同信号类型（query vs approval_pending）
    独立统计，不混组。无 signal_type 时不加前缀（向后兼容）。

    高权重概念主导，尾部噪声忽略，按权重降序截断后排序（保证确定性）。
    """
    if not concepts:
        return ((signal_type,) if signal_type else ())
    kept = [(k, float(v)) for k, v in concepts.items() if float(v) >= min_weight]
    kept.sort(key=lambda kv: (-kv[1], kv[0]))
    names = tuple(k for k, _ in kept[:max_concepts])
    return (signal_type,) + names if signal_type else names


def aggregate_strategy(records: List[Dict[str, Any]]) -> List[TaskStrategyProfile]:
    """按任务签名聚合策略特征均值。"""
    groups: Dict[Tuple[str, ...], List[Dict[str, Any]]] = {}
    for r in records:
        groups.setdefault(r["signature"], []).append(r)

    profiles = []
    for sig, recs in groups.items():
        n = len(recs)
        def _m(key):
            return sum(float(r["features"].get(key, 0.0)) for r in recs) / n
        profiles.append(TaskStrategyProfile(
            task_signature=sig,
            record_count=n,
            confidence_mean=_m("confidence"),
            urgency_mean=_m("urgency"),
            concept_diversity_mean=_m("concept_diversity"),
            pred_error_mean=_m("pred_error"),
            outcome_mean=sum(float(r.get("outcome", 0.0)) for r in recs) / n,
            sentience_arousal_mean=_m("sentience_arousal"),
            memory_retrieval_mean=_m("memory_retrieval"),
            inhibition_participation_mean=_m("inhibition_participation"),
        ))
    # 按 outcome 降序（高 outcome 任务结构优先）
    profiles.sort(key=lambda p: -p.outcome_mean)
    return profiles


def calibrate_confidence(confidence: float,
                         profile: TaskStrategyProfile | None) -> float:
    """元认知回灌：按历史策略画像双向校准置信度。

    双向（修复单向收敛陷阱）：
    - 掌握任务（mastered=True）→ 温和奖励上调（+≤10%，封顶 1.0）。
    - 陌生任务（mastered=False）→ 按缺口下调，最低保留 20%。
    - 无画像 / 样本<3 → 原样返回（零回归）。
    """
    if profile is None or profile.record_count < 3:
        return confidence  # 样本不足不校准
    if profile.is_mastered():
        # 掌握：温和奖励，confidence 越高奖励越多但封顶
        reward = 0.10 * min(1.0, profile.outcome_mean)
        return min(1.0, confidence + reward)
    # 陌生：按 outcome 缺口下调，最低保留 20%
    gap = max(0.0, 0.5 - profile.outcome_mean)
    return max(0.0, confidence * (1.0 - min(0.5, gap)))


class MetacognitionTracker:
    """元认知追踪器：记录推理，涌现任务→策略映射。

    持久化：records 落盘到 config_data/metacognition_records.json，
    重启不丢积累（修复坑2：原纯内存，重启归零）。
    """

    def __init__(self, window: int = 200,
                 persist_path: Optional[str] = None,
                 per_task_cap: int = 60):
        self.window = max(1, window)
        # 坑6 修复：全局窗口淘汰会挤掉低频任务画像。改为每任务签名保留最近
        # per_task_cap 条（低频任务不再被高频任务挤出）。全局上限仍用 window
        # 作为安全阀（防极端膨胀），但默认不靠它淘汰低频画像。
        self.per_task_cap = max(1, per_task_cap)
        self.records: List[Dict[str, Any]] = []
        # persist_path=None 显式禁用持久化（纯内存）：用于测试隔离，
        # 避免多个 tracker 共享默认路径互相污染。None → 不落盘。
        if persist_path is None:
            self.persist_path: Optional[str] = None
        else:
            self.persist_path = persist_path or os.path.join(
                os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data"),
                "metacognition_records.json")
        self._load()

    def _load(self):
        """从磁盘加载历史（重启不丢积累）。persist_path=None 时跳过（纯内存）。"""
        if not self.persist_path:
            return
        try:
            if os.path.exists(self.persist_path):
                with open(self.persist_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                recs = data.get("records") if isinstance(data, dict) else None
                if isinstance(recs, list):
                    # 兼容：signature 落盘为 list，读回转 tuple
                    self.records = []
                    for r in recs[-self.window * 2:]:
                        r = dict(r)
                        r["signature"] = tuple(r.get("signature", []))
                        self.records.append(r)
        except Exception:
            pass  # 加载失败不阻塞

    def _save(self):
        """落盘（尽力而为，失败不阻塞推理）。persist_path=None 时跳过。"""
        if not self.persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self.persist_path), exist_ok=True)
            with open(self.persist_path, "w", encoding="utf-8") as f:
                json.dump({"records": self._trim()}, f,
                          ensure_ascii=False)
        except Exception:
            pass

    def _trim(self) -> List[Dict[str, Any]]:
        """坑6：按任务签名裁剪——每签名保留最近 per_task_cap 条，全局不超 window。

        替代全局窗口 records[-window:]：高频任务被限到 per_task_cap 条，
        低频任务保留其全部记录（直到 per_task_cap），不再被高频挤出。

        裁剪策略：
        1. 先按签名裁剪，每签名保留最近 per_task_cap 条（坑6 核心）。
        2. 若总量仍超全局 window（安全阀），按时间淘汰最旧，但保证
           每个签名至少保留 1 条（低频画像不被彻底清空）。
        """
        if not self.records:
            return []
        # 1. 按签名裁剪（每签名最近 per_task_cap 条）
        by_sig: Dict[Tuple[str, ...], List[Dict[str, Any]]] = {}
        for r in self.records:
            by_sig.setdefault(tuple(r["signature"]), []).append(r)
        kept: List[Dict[str, Any]] = []
        for sig, recs in by_sig.items():
            if len(recs) > self.per_task_cap:
                kept.extend(recs[-self.per_task_cap:])
            else:
                kept.extend(recs)
        # 2. 全局安全阀：超 window 时淘汰最旧，但每签名保留最近 1 条
        if len(kept) > self.window:
            # 每签名最近 1 条必保
            protected: List[Dict[str, Any]] = []
            for sig, recs in by_sig.items():
                if recs:
                    protected.append(recs[-1])
            protected_ids = {id(r) for r in protected}
            # 可淘汰的（非保护）按时间序
            droppable = [r for r in kept if id(r) not in protected_ids]
            # 保留：protected + 最新可淘汰的，直到 window
            remain = list(protected)
            droppable_sorted = droppable  # records 已按时间序（append 有序）
            # 从最新往前取
            for r in reversed(droppable_sorted):
                if len(remain) >= self.window:
                    break
                remain.append(r)
            kept = remain
        return kept

    def record(self, task: Dict[str, Any], features: Dict[str, Any],
               outcome: float) -> None:
        """记录一次推理的策略特征与结果。

        task       = {"concepts": {...}, "signal_type": "..."}
        features   = {"confidence","urgency","concept_diversity","pred_error", ...}
        outcome    = 0~1 质量代理
        """
        concepts = task.get("concepts") or {}
        sig_type = task.get("signal_type") or ""
        self.records.append({
            "signature": task_signature(concepts, signal_type=sig_type),
            "concepts": dict(concepts),
            "signal_type": sig_type,
            "features": dict(features),
            "outcome": float(outcome),
        })
        # 坑6：按任务签名裁剪（每签名保留最近 per_task_cap 条，低频不丢）
        self.records = self._trim()
        # 持久化（节流：每 5 条落盘一次，平衡 IO 与丢失）
        if len(self.records) % 5 == 0:
            self._save()

    def aggregate(self) -> List[TaskStrategyProfile]:
        return aggregate_strategy(self.records)

    def get_profile(self, concepts: Dict[str, float],
                   signal_type: str = "") -> TaskStrategyProfile | None:
        """查询当前任务结构的历史策略画像（回灌用）。

        按 (signal_type, concepts) 精确匹配。无 signal_type 时向后兼容。
        """
        sig = task_signature(concepts, signal_type=signal_type)
        for p in self.aggregate():
            if p.task_signature == sig:
                return p
        return None

    def _stats(self) -> Dict[str, Any]:
        # 坑8 修复：distinct_tasks 用 signature 计数时含 type 前缀，同概念不同
        # 类型算 2 个，统计口径膨胀。改为去 type 前缀的纯概念签名计数。
        _concept_only = set()
        for r in self.records:
            sig = tuple(r["signature"])
            # 去掉首元素（signal_type 前缀）后的概念部分
            if sig and (r.get("signal_type") or "") == sig[0]:
                _concept_only.add(sig[1:])
            else:
                _concept_only.add(sig)
        return {"window": self.window, "records": len(self.records),
                "distinct_tasks": len(_concept_only)}
