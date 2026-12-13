# -*- coding: utf-8 -*-
"""test_group_chat_snn_authentic.py — SNN 表达真实性回归测试

2026-12-14 用户截图发现「SNN 回答突然很流利」：
用户问「你不用帮我什么。反倒是你有什么需要帮助的吗？」，
SNN 显示「谢谢您的关心！我目前不需要帮助。如果您有业务需求，比如审批、
报销或采购，我可以协助您处理。」——但查会话落盘元数据，该文本来自
LLM 脑区（reasoning 字段 [llm] 前缀），lexeme_id=null，SNN 语块库无此句。

根因：_snn_express 取 SNN 表达时，只要 action.type == "chat_reply" 就取
reply_text——但 LLM 脑区（reasoning.py:751）也产 chat_reply（params 无
lexeme_id），SNN 没选中语块时被 LLM 流畅文本冒充，造成「SNN 流利」假象，
反馈回灌的也是 LLM 的话（训练信号失真）。

修复：只有带 params.lexeme_id 的 chat_reply 才是 SNN 真实表达；
无 SNN 语块时回退「我判断这是【decision】」式牙牙学语（不拿 LLM 文本）。
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import group_chat as gc
from models.brain import Action


def _mock_result(decision="chat", confidence=0.75, actions=None):
    class _R:
        pass
    r = _R()
    r.decision = decision
    r.confidence = confidence
    r.actions = actions or []
    r.reasoning = "[snn] test"
    r.signal_id = "test"
    r.risks = []
    r.memory_updates = {}
    return r


class _MockEngine:
    """mock engine：reason 返回固定 result，_call_llm 返回固定回复。"""
    def __init__(self, result, llm_reply="[SNN_VERDICT:correct] 说得好"):
        self.result = result
        self.llm_reply = llm_reply
        self.reason_called = 0
        self.llm_called = 0
        self.last_signal = None

    async def reason(self, signal, working_memory, db, memory_context=None):
        self.reason_called += 1
        self.last_signal = signal
        return self.result

    async def _call_llm(self, prompt, timeout=30.0):
        self.llm_called += 1
        return self.llm_reply


def test_llm_chat_reply_not_taken_as_snn_expression():
    """LLM 脑区产的 chat_reply（无 lexeme_id）不得冒充 SNN 表达。

    这是 2026-12-14 截图 bug 的核心回归：LLM 产 chat_reply 但 params
    无 lexeme_id（reasoning.py:751 的 Action(params=a.get("params",{}))，
    LLM JSON 不填 lexeme_id）。修复前 _snn_express 只按 type 匹配，
    会取走 LLM 的流畅文本；修复后必须回退牙牙学语。
    """
    llm_chat = Action(
        type="chat_reply",
        reason="谢谢您的关心！我目前不需要帮助。如果您有业务需求，"
               "比如审批、报销或采购，我可以协助您处理。",
        params={"reply_text": "谢谢您的关心！我目前不需要帮助。如果您有业务需求，"
                              "比如审批、报销或采购，我可以协助您处理。"},
    )
    engine = _MockEngine(
        result=_mock_result(decision="chat", confidence=0.75,
                            actions=[llm_chat]),
        llm_reply="[SNN_INTENT:chitchat+care_inquiry+no_help_needed]",
    )
    result = asyncio.run(gc.run_round(engine, "你不用帮我什么。反倒是你有什么需要帮助的吗？"))
    snn_msg = [m for m in result["messages"] if m["sender"] == "snn"][0]
    # 不得是 LLM 的流畅文本
    assert "谢谢您的关心" not in snn_msg["text"], \
        f"SNN 表达被 LLM 文本冒充: {snn_msg['text']}"
    # 应为牙牙学语（决策名兜底）或 SNN 语块
    assert snn_msg["text"], "SNN 表达不应为空"
    assert snn_msg["meta"]["lexeme_id"] is None, \
        f"SNN 未选中语块时 lexeme_id 应为 None, got {snn_msg['meta']['lexeme_id']}"


def test_snn_lexeme_still_authentic():
    """带 lexeme_id 的 SNN chat_reply 仍是真实表达（不被破坏）。"""
    snn_chat = Action(
        type="chat_reply",
        reason="你好",
        params={"reply_text": "你好", "lexeme_id": "lexeme:你好"},
    )
    engine = _MockEngine(
        result=_mock_result(decision="chat", confidence=0.9,
                            actions=[snn_chat]),
        llm_reply="[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "你好"))
    snn_msg = [m for m in result["messages"] if m["sender"] == "snn"][0]
    assert snn_msg["text"] == "你好"
    assert snn_msg["meta"]["lexeme_id"] == "lexeme:你好"


def test_llm_chat_reply_before_snn_lexeme_does_not_win():
    """actions 顺序：LLM chat_reply 在前、SNN lexeme 在后，仍取 SNN 语块。

    回归边界：_snn_express 遍历 actions，若 LLM chat_reply 排在 SNN 之前，
    修复后必须跳过 LLM 的（无 lexeme_id）继续找 SNN 的。
    """
    llm_chat = Action(
        type="chat_reply",
        reason="LLM 的流畅回复",
        params={"reply_text": "LLM 的流畅回复"},
    )
    snn_chat = Action(
        type="chat_reply",
        reason="今天多云转晴",
        params={"reply_text": "今天多云转晴", "lexeme_id": "lexeme:今天多云转晴"},
    )
    engine = _MockEngine(
        result=_mock_result(decision="chat", confidence=0.9,
                            actions=[llm_chat, snn_chat]),
        llm_reply="[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "今天天气怎么样"))
    snn_msg = [m for m in result["messages"] if m["sender"] == "snn"][0]
    assert snn_msg["text"] == "今天多云转晴", \
        f"应取 SNN 语块而非 LLM 文本, got {snn_msg['text']}"
    assert snn_msg["meta"]["lexeme_id"] == "lexeme:今天多云转晴"
