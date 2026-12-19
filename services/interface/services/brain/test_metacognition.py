"""test_metacognition.py — 方法论自主总结（元认知层）

核心：不是预设方法论表（归纳法/极限法/微积分/概率论写死），
而是从真实推理记录中统计"什么任务结构 → 什么策略有效"。
策略从行为特征中涌现，不是外生注入。

这与人格实验的教训一致：exploration_rate 恒 0.1 是死字段，
因为没人真的统计行为。方法也必须从任务表现里统计，不是写死。

设计：
- 每次推理记录：{task_structure, strategy_features, outcome_quality}
  - task_structure: 概念共现模式（任务长什么样）
  - strategy_features: confidence/urgency/概念多样性/预测误差
  - outcome_quality: 决策置信度（proxy）或反馈奖励
- 窗口聚合：按 task_structure 分组，统计各策略特征与 outcome 的关联
- 涌现：高置信 + 低预测误差 = 该任务结构下"掌握"策略
        低置信 + 高预测误差 = 该任务结构下"陌生"策略
- 元认知输出：{task_signature -> 有效策略特征}，供回灌
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

import pytest

from services.brain.metacognition import (
    MetacognitionTracker,
    task_signature,
    aggregate_strategy,
    TaskStrategyProfile,
)


class TestTaskSignature:
    def test_signature_from_concepts(self):
        """任务结构从概念共现模式提取。"""
        concepts = {"sequence": 0.8, "extrapolate": 0.6, "apple": 0.1}
        sig = task_signature(concepts)
        # 高权重概念主导，低权重噪声忽略
        assert "sequence" in sig
        assert "extrapolate" in sig
        assert "apple" not in sig

    def test_signature_deterministic(self):
        """同一概念集 → 同一签名（稳定分组用）。"""
        a = task_signature({"x": 0.9, "y": 0.5})
        b = task_signature({"x": 0.9, "y": 0.5})
        assert a == b

    def test_signature_ignores_tail(self):
        """尾部低权重概念不进签名（避免噪声）。"""
        sig = task_signature({"main": 0.9, "tail": 0.01})
        assert "tail" not in sig


class TestStrategyFeatures:
    def test_record_accumulates(self):
        """记录推理特征到窗口。"""
        t = MetacognitionTracker(window=10, persist_path=None)
        t.record(
            task={"concepts": {"sequence": 0.9}},
            features={"confidence": 0.8, "urgency": 0.3},
            outcome=0.9,
        )
        assert len(t.records) == 1
        assert t.records[0]["outcome"] == 0.9

    def test_window_bounded(self):
        """窗口有上限，旧记录被淘汰。"""
        t = MetacognitionTracker(window=5, persist_path=None)
        for i in range(8):
            t.record(task={"concepts": {"seq": 0.9}}, features={"c": 0.5}, outcome=0.5)
        assert len(t.records) == 5


class TestAggregation:
    def test_aggregate_groups_by_signature(self):
        """聚合按任务签名分组，统计策略特征均值。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        # 任务 A：sequence 主导，多次高置信
        for _ in range(4):
            t.record(task={"concepts": {"sequence": 0.9}},
                     features={"confidence": 0.85, "pred_error": 0.1},
                     outcome=0.9)
        # 任务 B：极限主导，低置信
        for _ in range(4):
            t.record(task={"concepts": {"limit": 0.9}},
                     features={"confidence": 0.3, "pred_error": 0.8},
                     outcome=0.3)
        profiles = t.aggregate()
        assert len(profiles) >= 2
        # sequence 任务高置信，limit 任务低置信
        seq = [p for p in profiles if "sequence" in p.task_signature][0]
        lim = [p for p in profiles if "limit" in p.task_signature][0]
        assert seq.confidence_mean > lim.confidence_mean
        assert seq.pred_error_mean < lim.pred_error_mean

    def test_strategy_emerges_from_outcome(self):
        """策略倾向从 outcome 涌现：高 outcome 的任务 → 高置信策略被保留。

        元认知核心：不是预设"归纳法好"，而是统计"这个任务结构下，
        高置信策略确实带来高 outcome" → 涌现为该任务的推荐策略。
        """
        t = MetacognitionTracker(window=100, persist_path=None)
        # 任务 X：高置信策略 → 高 outcome
        for _ in range(5):
            t.record(task={"concepts": {"sequence": 0.9}},
                     features={"confidence": 0.9, "pred_error": 0.1},
                     outcome=0.95)
        # 任务 X：低置信策略 → 低 outcome
        for _ in range(5):
            t.record(task={"concepts": {"sequence": 0.9}},
                     features={"confidence": 0.2, "pred_error": 0.9},
                     outcome=0.2)
        profiles = t.aggregate()
        seq = [p for p in profiles if "sequence" in p.task_signature][0]
        # 高置信策略的 outcome 显著高于低置信 → 涌现出"sequence 任务用高置信"
        assert seq.confidence_mean > 0.5, (
            f"应涌现出高置信策略（高 outcome 支撑），实际 {seq.confidence_mean}"
        )


class TestMetacognitionIntegration:
    def test_full_flow_record_aggregate_profile(self):
        """完整流：记录 → 聚合 → 产出可回灌的策略画像。"""
        t = MetacognitionTracker(window=50, persist_path=None)
        # 模拟 3 类任务
        for task in ["sequence", "limit", "bayes"]:
            for _ in range(6):
                t.record(
                    task={"concepts": {task: 0.9}},
                    features={"confidence": 0.7, "urgency": 0.4,
                              "concept_diversity": 0.6, "pred_error": 0.3},
                    outcome=0.75,
                )
        profiles = t.aggregate()
        assert len(profiles) == 3
        for p in profiles:
            assert isinstance(p, TaskStrategyProfile)
            assert p.confidence_mean > 0
            assert p.record_count >= 6
