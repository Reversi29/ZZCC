"""test_closed_loop_feedback.py — 闭环反馈（本体感觉：动作结果回灌 SNN）。

背景（2026-12-18 用户「对比生物脑，SNN 还缺哪些基本感知或结构」）：
- 生物脑是闭合的：感知→决策→动作→本体反馈→修正。
- 当前 ActionExecutor 是开环的——发出动作后无反馈回路告诉 SNN
  「我做完了、结果如何」。
- 本测试验证闭环反馈最小通路：动作结果 → NeuralSignal(action_feedback)
  → SNN 感知「动作→结果」关联。

设计：
1. build_action_feedback_signal(action_type, result, cognition) → NeuralSignal
   type="action_feedback"，payload 带 action_type/ok/error/confidence。
2. replay_action_feedback(region, signal) → SNN _encode_signal 感知动作结果，
   用动作结果概念槽（feedback_ok / feedback_error）注入。
3. 核心断言：SNN 能感知动作成功/失败（概念通道激活），学会区分。
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.action_executor import (
    build_action_feedback_signal,
    replay_action_feedback,
)


class TestActionFeedbackSignal:
    """动作结果 → 反馈信号构造。"""

    def test_ok_result_builds_signal(self):
        """成功结果应构造 type=action_feedback 信号，payload 带 ok=True。"""
        sig = build_action_feedback_signal(
            "chat_reply",
            {"ok": True, "action_type": "chat_reply", "replied": True},
            {"signal_id": "sig_1", "decision": "chat_reply", "confidence": 0.8},
        )
        assert sig.type == "action_feedback"
        assert sig.modality == "structured_event"
        assert sig.payload.get("action_type") == "chat_reply"
        assert sig.payload.get("ok") is True
        assert sig.payload.get("signal_id") == "sig_1"
        assert sig.payload.get("confidence") == 0.8

    def test_error_result_builds_signal(self):
        """失败结果应构造 ok=False 的反馈信号。"""
        sig = build_action_feedback_signal(
            "approve",
            {"ok": False, "error": "db down", "action_type": "approve"},
            {"signal_id": "sig_2", "decision": "approve", "confidence": 0.9},
        )
        assert sig.type == "action_feedback"
        assert sig.payload.get("ok") is False
        assert sig.payload.get("error") == "db down"

    def test_missing_result_defaults(self):
        """结果缺失/异常时应安全降级为 ok=False。"""
        sig = build_action_feedback_signal(
            "chat_reply",
            None,
            {"signal_id": "sig_3"},
        )
        assert sig.type == "action_feedback"
        assert sig.payload.get("ok") is False
        assert sig.payload.get("action_type") == "chat_reply"

    def test_signal_is_replayable(self):
        """反馈信号应能被 replay_action_feedback 接受（不抛异常）。"""
        sig = build_action_feedback_signal(
            "chat_reply",
            {"ok": True, "action_type": "chat_reply"},
            {"signal_id": "sig_4", "decision": "chat_reply"},
        )
        # replay 应返回处理结果（ok 标志或神经元激活）
        result = replay_action_feedback(None, sig)
        assert result is not None


class TestReplayFeedback:
    """反馈回灌 SNN 的感知验证。"""

    def _region(self):
        """构造一个轻量 SNNRegion 用于感知验证。"""
        from services.brain.snn_region import SNNRegion
        return SNNRegion()

    def test_replay_ok_perceived(self):
        """ok 结果应激活 feedback_ok 概念通道（SNN 感知成功）。"""
        r = self._region()
        sig = build_action_feedback_signal(
            "chat_reply",
            {"ok": True, "action_type": "chat_reply"},
            {"signal_id": "sig_5"},
        )
        # 感知：_encode_signal 应包含 feedback_ok 概念神经元
        nids = r._encode_signal(sig)
        assert nids, "反馈信号应产生 SNN 输入神经元激活"
        # 概念通道应包含 feedback_ok（通过 _ensure_concept_channel 映射）
        ok_nid = r._ensure_concept_channel("feedback_ok")
        assert ok_nid in nids, f"feedback_ok 概念应激活，nids={nids}"

    def test_replay_error_perceived(self):
        """error 结果应激活 feedback_error 概念通道。"""
        r = self._region()
        sig = build_action_feedback_signal(
            "approve",
            {"ok": False, "error": "db down"},
            {"signal_id": "sig_6"},
        )
        nids = r._encode_signal(sig)
        err_nid = r._ensure_concept_channel("feedback_error")
        assert err_nid in nids, f"feedback_error 概念应激活，nids={nids}"

    def test_action_type_perceived(self):
        """action_type 应作为可感知的概念（如 feedback_chat_reply）。"""
        r = self._region()
        sig = build_action_feedback_signal(
            "chat_reply",
            {"ok": True},
            {"signal_id": "sig_7"},
        )
        nids = r._encode_signal(sig)
        act_nid = r._ensure_concept_channel("feedback_chat_reply")
        assert act_nid in nids, f"feedback_chat_reply 概念应激活，nids={nids}"
