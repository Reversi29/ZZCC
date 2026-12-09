# -*- coding: utf-8 -*-
"""test_group_chat.py — SNN-LLM-用户三方群聊测试

验证：
- 会话创建/查询/列出
- _build_llm_prompt 含用户发言+SNN表达+历史
- SNN 表达提取（优先 chat_reply 的 lexeme 语块）
- LLM 回复 verdict 解析（correct/wrong）
- run_round 端到端（mock engine，不真实调 LLM）
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import group_chat as gc
from models.brain import NeuralSignal, Action, CognitionResult


class MockAction:
    def __init__(self, type, reason="", params=None):
        self.type = type
        self.reason = reason
        self.params = params or {}
        self.priority = 0


class MockResult:
    def __init__(self, decision="chat", confidence=0.9, actions=None,
                 reasoning="[snn] test"):
        self.decision = decision
        self.confidence = confidence
        self.actions = actions or []
        self.reasoning = reasoning
        self.signal_id = "test"
        self.risks = []
        self.memory_updates = {}


class MockEngine:
    """mock ReasoningEngine：reason 返回固定 result，_call_llm 返回固定回复。"""
    def __init__(self, result=None, llm_reply="[SNN_VERDICT:correct] 说得好"):
        self.result = result
        self.llm_reply = llm_reply
        self.reason_called = 0
        self.llm_called = 0

    async def reason(self, signal, working_memory, db, memory_context=None):
        self.reason_called += 1
        return self.result

    async def _call_llm(self, prompt, timeout=30.0):
        self.llm_called += 1
        return self.llm_reply


def _snn_chat_reply():
    """构造 SNN 的 chat_reply action（lexeme 语块表达）。"""
    return MockResult(
        decision="chat", confidence=0.9,
        actions=[MockAction(
            type="chat_reply",
            reason="你好",
            params={"reply_text": "你好", "lexeme_id": "lexeme:你好",
                    "lexeme_roots": {}},
        )],
    )


def test_create_session():
    """创建会话：返回 id，消息列表为空。"""
    s = gc.create_session()
    assert s["id"].startswith("group_")
    assert s["messages"] == []
    assert gc.get_session(s["id"])["id"] == s["id"]


def test_list_sessions():
    """列出会话：含新会话。"""
    s = gc.create_session()
    lst = gc.list_sessions()
    assert any(x["id"] == s["id"] for x in lst)


def test_append_message():
    """追加消息：sender/text/meta。"""
    s = gc.create_session()
    m = gc._append(s, "user", "你好", {"k": "v"})
    assert m["sender"] == "user"
    assert m["text"] == "你好"
    assert m["meta"]["k"] == "v"
    assert s["messages"][0]["ts"]


def test_build_llm_prompt():
    """LLM prompt：含用户发言 + SNN 表达 + 会话历史 + SNN 状态。"""
    s = gc.create_session()
    gc._append(s, "user", "今天天气怎么样")
    gc._append(s, "snn", "你好")
    gc._append(s, "llm", "引导中")
    prompt = gc._build_llm_prompt(
        s, "今天天气怎么样", "你好",
        {"decision": "chat", "confidence": 0.9})
    assert "今天天气怎么样" in prompt
    assert "你好" in prompt
    assert "chat" in prompt
    assert "LLM老师" in prompt or "老师" in prompt


def test_run_round_end_to_end(mocker=None):
    """run_round 端到端：mock engine，验证 SNN 表达 + LLM 回应 + verdict。"""
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="说得好，你回答了。\n[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "今天天气怎么样"))
    assert result["session_id"]
    senders = [m["sender"] for m in result["messages"]]
    assert senders == ["user", "snn", "llm"]
    # SNN 表达 = lexeme 语块（你好），非推理状态
    snn_msg = [m for m in result["messages"] if m["sender"] == "snn"][0]
    assert snn_msg["text"] == "你好"
    assert snn_msg["meta"]["lexeme_id"] == "lexeme:你好"
    # LLM 回应 + verdict
    llm_msg = [m for m in result["messages"] if m["sender"] == "llm"][0]
    assert llm_msg["meta"]["verdict"] is True
    assert engine.reason_called == 1
    assert engine.llm_called == 1


def test_run_round_snn_no_lexeme():
    """SNN 无 lexeme 语块时：兜底用决策名（牙牙学语）。"""
    engine = MockEngine(
        result=MockResult(decision="escalate", confidence=0.5,
                          actions=[MockAction(type="escalate", reason="高风险")]),
        llm_reply="[SNN_VERDICT:wrong] 需要引导",
    )
    result = asyncio.run(gc.run_round(engine, "报销500"))
    snn_msg = [m for m in result["messages"] if m["sender"] == "snn"][0]
    # 无 chat_reply → 兜底（找长 reason 或决策名）
    assert snn_msg["text"]  # 非空即可
    assert result["snn_verdict"] is False


def test_llm_verdict_parse():
    """LLM 回复里 [SNN_VERDICT] 解析。"""
    # 直接测 run_round 里的解析逻辑（通过 mock engine 返回带 verdict 的回复）
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="不错。\n[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "你好"))
    assert result["snn_verdict"] is True


def test_run_round_creates_session_when_none():
    """无 session_id 时自动创建。"""
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "测试"))
    assert gc.get_session(result["session_id"]) is not None
