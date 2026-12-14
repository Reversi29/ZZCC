# -*- coding: utf-8 -*-
"""群聊：bitcode 位编码表达也应被当作 SNN 真实表达（非 LLM 冒充）。

2026-12-14 修复：_attach_lexeme_reply 的 bit_char 分支产出 chat_reply
（lexeme_id=None, bitcode=True），此前 _snn_express 只认 lexeme_id，
导致 bitcode 回复被丢弃 → 降级为牙牙学语模板「我判断这是【chat】」。
修复后 bitcode 表达应被识别为 SNN 真实表达（state 带 bit_char）。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from models.brain import Action, CognitionResult
from services.brain.group_chat import _snn_express, _snn_uncertain


class _FakeEngine:
    """假引擎：reason() 返回带 bitcode chat_reply 的 CognitionResult。"""
    def __init__(self, actions):
        self._actions = actions

    async def reason(self, signal, working_memory, db, memory_context=None):
        return CognitionResult(
            decision="chat",
            confidence=0.7,
            reasoning="[bitcode] SNN 位编码表达",
            reasoning_level="l3",
            actions=self._actions,
            memory_updates=[],
        )


def _bitcode_action(ch):
    return Action(
        type="chat_reply",
        reason=ch,
        params={"reply_text": ch, "lexeme_id": None, "bitcode": True, "bit_char": ch},
    )


def test_bitcode_expression_is_snn_authentic():
    """bitcode chat_reply 应被 _snn_express 识别为 SNN 真实表达。"""
    eng = _FakeEngine([_bitcode_action("好")])
    result, text, lexeme_id, state = asyncio.run(
        _snn_express(eng, "你好", {"chitchat": 0.9})
    )
    assert text == "好"
    assert lexeme_id is None
    assert state.get("bit_char") == "好"


def test_bitcode_not_uncertain():
    """bitcode 表达（有 bit_char）不应判为不确定（不再触发追问循环）。"""
    result, text, lexeme_id, state = asyncio.run(
        _snn_express(_FakeEngine([_bitcode_action("好")]), "你好", {"chitchat": 0.9})
    )
    assert _snn_uncertain(result, lexeme_id, state) is False


def test_bitcode_takes_precedence_over_babbling():
    """bitcode 表达应覆盖牙牙学语模板（不出现「我判断这是」）。"""
    eng = _FakeEngine([_bitcode_action("在")])
    result, text, lexeme_id, state = asyncio.run(
        _snn_express(eng, "在吗", {"chitchat": 0.9})
    )
    assert "我判断这是" not in text
    assert text == "在"


def test_llm_chat_reply_still_not_taken():
    """无 lexeme_id 且无 bitcode 的 LLM chat_reply 仍不冒充 SNN 表达。"""
    llm_act = Action(
        type="chat_reply",
        reason="谢谢您的关心！我目前不需要帮助。",
        params={"reply_text": "谢谢您的关心！我目前不需要帮助。", "lexeme_id": None},
    )
    eng = _FakeEngine([llm_act])
    result, text, lexeme_id, state = asyncio.run(
        _snn_express(eng, "你好", {"chitchat": 0.9})
    )
    assert lexeme_id is None
    assert state.get("bit_char") is None
    # 应降级为牙牙学语，而非拿走 LLM 的流畅文本
    assert "我判断这是" in text
