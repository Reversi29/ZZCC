# -*- coding: utf-8 -*-
"""群聊 _snn_express 信号类型应为 chat（非 user_request）。

2026-12-14：_snn_express 用 type="user_request" → _classify_signal 返回
BUSINESS → v2 的 chitchat 分支（强制关断推理层 LLM + 激活 SNN）不触发。
改 type="chat" 后 CHITCHAT 分支生效，SNN 是唯一表达来源。

本测试用假 engine 捕获 signal，断言 type=="chat"。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from models.brain import Action, CognitionResult
from services.brain.group_chat import _snn_express


class _CaptureEngine:
    """捕获传入 reason 的 signal，返回带 lexeme 的 CognitionResult。"""
    def __init__(self):
        self.captured = None

    async def reason(self, signal, working_memory, db, memory_context=None):
        self.captured = signal
        act = Action(
            type="chat_reply",
            reason="今天多云转晴",
            params={"reply_text": "今天多云转晴", "lexeme_id": "lexeme:今天多云转晴"},
        )
        return CognitionResult(
            decision="chat", confidence=0.75,
            reasoning="[snn] 语块", reasoning_level="l3",
            actions=[act], memory_updates=[],
        )


def test_snn_express_signal_type_is_chat():
    eng = _CaptureEngine()
    result, text, lexeme_id, state = asyncio.run(
        _snn_express(eng, "今天天气怎么样", {"query_weather": 0.9})
    )
    assert eng.captured is not None
    assert eng.captured.type == "chat", f"expected chat, got {eng.captured.type}"
    assert text == "今天多云转晴"
    assert lexeme_id == "lexeme:今天多云转晴"


def test_snn_express_payload_has_concept_vector():
    eng = _CaptureEngine()
    asyncio.run(_snn_express(eng, "你好", {"chitchat": 0.9}))
    assert eng.captured is not None
    assert "_concept_vector" in (eng.captured.payload or {})
    assert eng.captured.payload["_concept_vector"]["chitchat"] == 0.9
