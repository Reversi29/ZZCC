"""test_metacognition_feedback.py — 元认知回灌（方法论影响推理）

回灌是自主总结的闭环：统计出的"任务结构→策略倾向"反过来校准推理置信度。
陌生任务（历史 mastered=False）→ 置信度下调（更谨慎）
掌握任务（历史 mastered=True）→ 置信度维持

这符合 SNN 自身倾向：知道自己"会不会"，据此调整把握程度。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.metacognition import MetacognitionTracker, calibrate_confidence


class TestCalibrateConfidence:
    def test_unknown_task_unchanged(self):
        """无历史画像 → 不校准（零回归）。"""
        assert calibrate_confidence(0.8, None) == 0.8

    def test_mastered_task_rewards(self):
        """掌握的任务 → 温和奖励上调（双向校准）。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        for _ in range(5):
            t.record(task={"concepts": {"sequence": 0.9}},
                     features={"confidence": 0.9, "pred_error": 0.1},
                     outcome=0.95)
        profile = t.get_profile({"sequence": 0.9})
        assert profile is not None and profile.is_mastered()
        new_conf = calibrate_confidence(0.6, profile)
        # 0.6 + 0.10*0.95 = 0.695
        assert new_conf > 0.6, "掌握任务应温和奖励上调"
        assert new_conf <= 0.7, "奖励不超过 10%"
        assert abs(new_conf - 0.695) < 0.01

    def test_unmastered_task_downgrades(self):
        """陌生任务（历史低 outcome）→ 置信度下调。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        for _ in range(5):
            t.record(task={"concepts": {"limit": 0.9}},
                     features={"confidence": 0.2, "pred_error": 0.9},
                     outcome=0.2)
        profile = t.get_profile({"limit": 0.9})
        assert profile is not None and not profile.is_mastered()
        new_conf = calibrate_confidence(0.6, profile)
        assert new_conf < 0.6, (
            f"陌生任务应下调置信度（更谨慎），实际 {new_conf}"
        )

    def test_calibration_is_bounded(self):
        """置信度校准不越界（≥0）。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        for _ in range(5):
            t.record(task={"concepts": {"x": 0.9}},
                     features={"confidence": 0.1, "pred_error": 0.9},
                     outcome=0.1)
        profile = t.get_profile({"x": 0.9})
        new_conf = calibrate_confidence(0.05, profile)
        assert new_conf >= 0.0
