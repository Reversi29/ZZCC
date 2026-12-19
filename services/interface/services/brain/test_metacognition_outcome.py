"""test_metacognition_outcome.py — outcome 独立性（坑1 修复）

原 outcome=result.confidence，is_mastered 两条件退化为一（confidence>0.5），
置信度≠正确性。修复：outcome 用独立于 confidence 的质量代理——
决策一致性（感受与决策不冲突）+ 动作有效性（决策映射到合理动作）。

关键：outcome 不再由 confidence 直接推出，is_mastered 才有判别力。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.metacognition import MetacognitionTracker, task_signature


class TestPersistence:
    def test_records_persist_across_restart(self):
        """坑2：重启后积累不丢（持久化）。"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "meta.json")
            t = MetacognitionTracker(window=100, persist_path=path)
            for i in range(15):
                t.record(task={"concepts": {"seq": 0.9}},
                         features={"confidence": 0.8, "pred_error": 0.2},
                         outcome=0.9)
            # 模拟重启：新实例读同一路径
            t2 = MetacognitionTracker(window=100, persist_path=path)
            assert len(t2.records) == 15, f"重启后应恢复 15 条，实际 {len(t2.records)}"

    def test_persist_write_does_not_crash_on_readonly(self):
        """持久化失败不阻塞（只读/无权限降级）。"""
        t = MetacognitionTracker(window=100, persist_path="/nonexistent/dir/meta.json")
        for i in range(12):
            t.record(task={"concepts": {"seq": 0.9}},
                     features={"confidence": 0.8, "pred_error": 0.2},
                     outcome=0.9)
        # 不抛异常即通过

    def test_old_format_signature_tuple_restored(self):
        """兼容：signature 落盘为 list，读回转 tuple。"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "meta.json")
            import json
            json.dump({"records": [{"signature": ["query", "a"],
                                    "concepts": {"a": 0.9},
                                    "signal_type": "query",
                                    "features": {"confidence": 0.8},
                                    "outcome": 0.9}]}, open(path, "w"))
            t = MetacognitionTracker(window=100, persist_path=path)
            assert len(t.records) == 1
            assert t.records[0]["signature"] == ("query", "a")


class TestOutcomeIndependence:
    def test_is_mastered_no_longer_pure_confidence(self):
        """高置信但决策不一致 → 不判定 mastered（outcome 独立）。"""
        # 模拟：高置信 0.9，但 threat>0.7 却 auto_approve（威胁但批准，不一致）
        # outcome 由一致性+动作有效性计算，应低
        from services.brain.metacognition import _compute_outcome
        # 不一致信号：威胁 0.8 + 决策 auto_approve
        outcome = _compute_outcome(confidence=0.9, consistency_flags=["threat_but_approved"])
        assert outcome < 0.5, f"不一致应低 outcome，实际 {outcome}"

    def test_is_mastered_high_conf_consistent(self):
        """高置信且一致 → 高 outcome，可判定 mastered。"""
        from services.brain.metacognition import _compute_outcome
        outcome = _compute_outcome(confidence=0.9, consistency_flags=[])
        assert outcome >= 0.5, f"一致高置信应高 outcome，实际 {outcome}"

    def test_is_mastered_low_conf_inconsistent(self):
        """低置信且不一致 → 极低 outcome。"""
        from services.brain.metacognition import _compute_outcome
        outcome = _compute_outcome(confidence=0.3, consistency_flags=["confused_but_escalated"])
        assert outcome < 0.3, f"低置信不一致应极低，实际 {outcome}"

    def test_outcome_not_equal_confidence(self):
        """outcome ≠ confidence 成立（证明不再自我指涉）。"""
        from services.brain.metacognition import _compute_outcome
        for conf in [0.5, 0.7, 0.9]:
            o = _compute_outcome(confidence=conf, consistency_flags=["urgent_but_noaction"])
            assert o != conf, f"conf={conf} 时 outcome 不应等于 confidence"

    def test_is_mastered_has_discrimination(self):
        """is_mastered 现在能区分高置信不一致 vs 高置信一致。"""
        from services.brain.metacognition import _compute_outcome, _mastered_from_outcome
        # 高置信不一致 → 不 mastered
        o_incons = _compute_outcome(0.9, ["threat_but_approved"])
        # 高置信一致 → mastered
        o_cons = _compute_outcome(0.9, [])
        m_incons = _mastered_from_outcome(o_incons, 0.1)  # pred_error 低
        m_cons = _mastered_from_outcome(o_cons, 0.1)
        assert m_incons is False
        assert m_cons is True
