"""test_interoception.py — 内感受（第三优先：自身生理状态通道）。

背景（2026-12-18 用户「对比生物脑」）：
- 现有 SentienceNet 6 个感受维度全部是「信号属性」感受
  （threat/safety/interest/confusion/urgency/familiarity——
  信号危不危险、熟不熟悉）。
- 没有「自身生理状态」感受——内感受缺口（interoception）。
- 生物脑内感受（James-Lange / Damasio 躯体标记）：自身唤醒水平、
  情绪价、身体能量/疲劳、负荷/压力。是决策层「我现在状态如何」
  的关键输入（累了该休息、过载该减速）。

设计：
1. Interoception 从系统运行指标 → 自身状态维度。
   - arousal：唤醒水平（活动量 + 推理时长）
   - fatigue：疲劳（累计负荷 / 时长）
   - load：当前负荷（队列深度 + 错误率）
   - valence：情绪价（成功/失败比例）
2. state_to_concepts() → 概念映射（arousal_high/low、fatigue_high/low、
   load_high/low、valence_pos/neg），供 SNN _encode_signal 感知。
3. 边界：空指标安全降级中性；缺失字段按 0 计。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.interoception import (
    Interoception,
    state_to_concepts,
)


class TestInteroception:
    """系统指标 → 内感受状态。"""

    def test_low_activity_low_arousal(self):
        """低活动量 → 低唤醒。"""
        it = Interoception()
        state = it.sense({"activity": 0.05, "avg_reason_ms": 100})
        assert state["arousal"] < 0.4

    def test_high_activity_high_arousal(self):
        """高活动量 → 高唤醒。"""
        it = Interoception()
        state = it.sense({"activity": 0.9, "avg_reason_ms": 500})
        assert state["arousal"] > 0.6

    def test_high_load_high_fatigue(self):
        """高队列深度 + 高错误率 → 高负荷 + 高疲劳。"""
        it = Interoception()
        state = it.sense({"queue_depth": 0.9, "error_rate": 0.4})
        assert state["load"] > 0.6
        assert state["fatigue"] > 0.4

    def test_low_load_low_fatigue(self):
        """低队列深度 + 低错误率 → 低负荷 + 低疲劳。"""
        it = Interoception()
        state = it.sense({"queue_depth": 0.05, "error_rate": 0.01})
        assert state["load"] < 0.3
        assert state["fatigue"] < 0.3

    def test_success_dominant_positive_valence(self):
        """成功多 → 正情绪价。"""
        it = Interoception()
        state = it.sense({"success_rate": 0.9, "error_rate": 0.05})
        assert state["valence"] > 0.0

    def test_error_dominant_negative_valence(self):
        """失败多 → 负情绪价。"""
        it = Interoception()
        state = it.sense({"success_rate": 0.1, "error_rate": 0.6})
        assert state["valence"] < 0.0

    def test_empty_metrics_neutral(self):
        """空指标 → 中性（不抛异常，安全降级）。"""
        it = Interoception()
        state = it.sense({})
        assert state["arousal"] == pytest.approx(0.0, abs=0.1)
        assert state["fatigue"] == pytest.approx(0.0, abs=0.1)
        assert state["load"] == pytest.approx(0.0, abs=0.1)


class TestStateToConcepts:
    """内感受状态 → SNN 概念。"""

    def test_high_arousal_maps_concept(self):
        """高唤醒 → arousal_high 概念。"""
        state = {"arousal": 0.9, "fatigue": 0.1, "load": 0.1, "valence": 0.2}
        concepts = state_to_concepts(state)
        assert "arousal_high" in concepts

    def test_low_arousal_maps_concept(self):
        """低唤醒 → arousal_low 概念。"""
        state = {"arousal": 0.1, "fatigue": 0.1, "load": 0.1, "valence": 0.2}
        concepts = state_to_concepts(state)
        assert "arousal_low" in concepts

    def test_negative_valence_maps_concept(self):
        """负情绪价 → valence_neg 概念。"""
        state = {"arousal": 0.5, "fatigue": 0.1, "load": 0.1, "valence": -0.7}
        concepts = state_to_concepts(state)
        assert "valence_neg" in concepts

    def test_fatigue_high_maps_concept(self):
        """高疲劳 → fatigue_high 概念。"""
        state = {"arousal": 0.5, "fatigue": 0.8, "load": 0.1, "valence": 0.2}
        concepts = state_to_concepts(state)
        assert "fatigue_high" in concepts

    def test_neutral_no_extreme_concepts(self):
        """中性状态 → 无极端概念（不误报）。"""
        state = {"arousal": 0.4, "fatigue": 0.3, "load": 0.3, "valence": 0.05}
        concepts = state_to_concepts(state)
        assert "arousal_high" not in concepts
        assert "fatigue_high" not in concepts
        assert "load_high" not in concepts


class TestInteroceptionPerception:
    """SNN 感知内感受概念（_encode_signal 读 _interoception）。"""

    def _region(self):
        from services.brain.snn_region import SNNRegion
        return SNNRegion()

    def test_high_fatigue_activates_concept(self):
        """高疲劳 → fatigue_high 概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(
            type="heartbeat", modality="structured_event",
            payload={"_interoception": {"arousal": 0.5, "fatigue": 0.85, "load": 0.3, "valence": 0.1}})
        nids = r._encode_signal(sig)
        cnid = r._ensure_concept_channel("fatigue_high")
        assert cnid in nids, f"fatigue_high 应激活，nids={nids}"

    def test_high_arousal_activates_concept(self):
        """高唤醒 → arousal_high 概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(
            type="heartbeat", modality="structured_event",
            payload={"_interoception": {"arousal": 0.9, "fatigue": 0.1, "load": 0.1, "valence": 0.1}})
        nids = r._encode_signal(sig)
        cnid = r._ensure_concept_channel("arousal_high")
        assert cnid in nids, f"arousal_high 应激活，nids={nids}"

    def test_negative_valence_activates_concept(self):
        """负情绪价 → valence_neg 概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(
            type="heartbeat", modality="structured_event",
            payload={"_interoception": {"arousal": 0.4, "fatigue": 0.1, "load": 0.1, "valence": -0.8}})
        nids = r._encode_signal(sig)
        cnid = r._ensure_concept_channel("valence_neg")
        assert cnid in nids, f"valence_neg 应激活，nids={nids}"

    def test_no_interoception_no_concept(self):
        """无内感受 → 无内感受概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(type="heartbeat", modality="structured_event", payload={})
        nids = r._encode_signal(sig)
        for c in ("fatigue_high", "arousal_high", "valence_neg"):
            cnid = r._ensure_concept_channel(c)
            assert cnid not in nids, f"{c} 不应激活，nids={nids}"
