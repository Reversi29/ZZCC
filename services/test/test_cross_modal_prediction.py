"""test_cross_modal_prediction.py — 跨模态预测编码闭环（最深缺口）。

背景（2026-12-18 用户「对比生物脑」）：
- 现有预测编码是**特征级单模态**（ModalSNNEncoder._predictive_error，
  默认关闭，仅训练时更新）——预测特征自身下一值，做习惯化。
- SNN 有输出放电预测（snn_region prediction_* stats）——预测输出。
- 缺**跨模态预测**：视觉预测音频、音频预测视觉（生物脑多感觉联合区
  核心能力——看到红→预测警报，听到警报→预测红色）。

设计：PredictionEngine 实现跨模态预测闭环：
- 视觉特征 → 音频特征预测（及反向），EMA 预测器
- 误差大（预测不中）→ 跨模态 mismatch 概念（预测失败信号）
- 误差小（预测中）→ 跨模态 expect 概念（预测确认，习惯化）
- 在线学习：每次感知更新预测器（推理时学习，非仅训练）
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.prediction_engine import PredictionEngine


class TestCrossModalPrediction:
    """跨模态预测引擎。"""

    def _engine(self):
        return PredictionEngine()

    def test_initial_no_prediction(self):
        """初始无预测 → 空预测（冷启动）。"""
        eng = self._engine()
        pred = eng.predict_from("visual", {"red": 0.9})
        assert pred == {}, "初始应无预测"

    def test_learns_visual_to_audio_mapping(self):
        """视觉红→音频警报映射可学习。"""
        eng = self._engine()
        # 多次观察：红视觉 → 警报音频
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8, "pitch": 0.7})
        pred = eng.predict_from("visual", {"red": 0.9})
        assert pred.get("alarm", 0.0) > 0.3, f"应学到警报预测: {pred}"

    def test_mismatch_when_prediction_wrong(self):
        """预测不中 → mismatch 概念。"""
        eng = self._engine()
        # 学习：红视觉→警报音频
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8})
        # 视觉红但音频是音乐（不是警报）→ 预测失败
        concepts = eng.check(visual={"red": 0.9}, audio={"music": 0.8, "pitch": 0.4})
        assert "mismatch" in concepts, f"预测不中应 mismatch: {concepts}"

    def test_match_when_prediction_correct(self):
        """预测中 → expect 概念（习惯化）。"""
        eng = self._engine()
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8})
        concepts = eng.check(visual={"red": 0.9}, audio={"alarm": 0.8, "pitch": 0.7})
        assert "expect" in concepts or "mismatch" not in concepts, f"预测中不应 mismatch: {concepts}"

    def test_no_audio_no_cross_modal(self):
        """无音频 → 无跨模态预测检查。"""
        eng = self._engine()
        # 先建立预测（3+ 次观察）
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8})
        concepts = eng.check(visual={"red": 0.9}, audio=None)
        assert concepts == [], f"无音频不应跨模态: {concepts}"

    def test_online_learning_each_observe(self):
        """每次 observe 在线更新预测器（推理时学习）。"""
        eng = self._engine()
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8})
        # 预测器应已更新（EMA 靠近 0.8）
        pred = eng.predict_from("visual", {"red": 0.9})
        assert 0.7 < pred.get("alarm", 0.0) < 0.95, f"EMA 应更新: {pred}"

    def test_reverse_audio_to_visual(self):
        """反向：音频→视觉也可学习。"""
        eng = self._engine()
        for _ in range(5):
            eng.observe(visual={"red": 0.9}, audio={"alarm": 0.8})
        pred = eng.predict_from("audio", {"alarm": 0.8})
        assert pred.get("red", 0.0) > 0.3, f"应学到视觉预测: {pred}"
