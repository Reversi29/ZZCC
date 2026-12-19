"""test_metacognition_tasktype.py — 任务类型标签（signal.type 参与签名）

原签名是纯概念元组，把不同 signal.type 的推理混在同一组。
加 signal_type 到 task 后，签名变 (signal_type, concepts...)，
同概念但不同类型（如 query vs approval_pending）独立统计。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.metacognition import MetacognitionTracker, task_signature


class TestTaskTypeLabel:
    def test_signature_includes_signal_type(self):
        """签名应包含 signal_type 前缀。"""
        sig = task_signature({"a": 0.9}, signal_type="query")
        assert sig[0] == "query"
        assert "a" in sig

    def test_different_type_different_signature(self):
        """同概念不同 signal.type → 不同签名。"""
        s1 = task_signature({"a": 0.9}, signal_type="query")
        s2 = task_signature({"a": 0.9}, signal_type="approval_pending")
        assert s1 != s2

    def test_profile_lookup_respects_type(self):
        """画像查询按 (type, concepts) 精确匹配。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        for _ in range(3):
            t.record(task={"concepts": {"a": 0.9}, "signal_type": "query"},
                     features={"confidence": 0.9, "urgency": 0.5,
                               "concept_diversity": 0.3, "pred_error": 0.1},
                     outcome=0.9)
        for _ in range(3):
            t.record(task={"concepts": {"a": 0.9}, "signal_type": "approval_pending"},
                     features={"confidence": 0.3, "urgency": 0.5,
                               "concept_diversity": 0.3, "pred_error": 0.7},
                     outcome=0.3)
        p_query = t.get_profile({"a": 0.9}, signal_type="query")
        p_appr = t.get_profile({"a": 0.9}, signal_type="approval_pending")
        assert p_query is not None and p_query.is_mastered()
        assert p_appr is not None and not p_appr.is_mastered()
        # 不同 signature
        assert p_query.task_signature != p_appr.task_signature

    def test_no_signal_type_backward_compat(self):
        """无 signal_type → 签名不含前缀（向后兼容）。"""
        sig = task_signature({"a": 0.9})
        assert sig[0] == "a"
