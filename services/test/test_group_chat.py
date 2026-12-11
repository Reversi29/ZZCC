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
        self.last_signal = None  # 捕获最近一次 reason 的信号

    async def reason(self, signal, working_memory, db, memory_context=None):
        self.reason_called += 1
        self.last_signal = signal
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


def test_run_round_injects_concept_vector():
    """run_round 注入 _concept_vector：SNN 能识别 query_weather 子意图。

    2026-12-10 修复：群聊信号此前未注入概念向量，SNN 对「今天天气怎么样」
    只能回通用 query 语块「我来查查这个」，而非 query_weather 预置候选
    「今天天气怎么样」——意图子类型永远无法激活，语义域塑造无法进行。
    注入后 SNN 才能学会「天气→查天气应用」而非「打招呼」。
    """
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="[SNN_VERDICT:correct]",
    )
    asyncio.run(gc.run_round(engine, "今天天气怎么样"))
    # 捕获信号含概念向量，且 query_weather 子意图已识别
    sig = engine.last_signal
    assert sig is not None
    cv = (sig.payload or {}).get("_concept_vector")
    assert cv is not None, "群聊信号应注入 _concept_vector"
    assert cv.get("query_weather", 0) > 0, "天气文本应激活 query_weather 子意图"
    assert cv.get("query", 0) > 0, "天气文本也应激活通用 query"


def test_run_round_creates_session_when_none():
    """无 session_id 时自动创建。"""
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="[SNN_VERDICT:correct]",
    )
    result = asyncio.run(gc.run_round(engine, "测试"))
    assert gc.get_session(result["session_id"]) is not None


def test_parse_intent_elements():
    """_parse_intent_elements：从 LLM 回复解析意图要素。

    2026-12-10 用户裁定：LLM 教 SNN 理解意图（引导为主），
    输出 [SNN_INTENT:intent1+intent2] 而非仅 [SNN_VERDICT]。
    """
    # 标准格式：query_weather + city:北京
    assert gc._parse_intent_elements(
        "用户想知道北京的天气。\n[SNN_INTENT:query_weather+city:北京]") == [
        "query_weather", "city:北京"]
    # 带反引号/空格（LLM 可能格式化）
    assert gc._parse_intent_elements(
        "[SNN_INTENT: `query_weather` + `location` ]") == [
        "query_weather", "location"]
    # 无标记 → 空
    assert gc._parse_intent_elements("只是普通回复，没有意图标记") == []
    # 去重
    assert gc._parse_intent_elements(
        "[SNN_INTENT:query_weather+query_weather+city:北京]") == [
        "query_weather", "city:北京"]
    # 逗号分隔
    assert gc._parse_intent_elements(
        "[SNN_INTENT:query, time, city:上海]") == ["query", "time", "city:上海"]


def test_run_round_captures_intent_elements():
    """run_round 解析 LLM 意图要素并存入消息 meta。"""
    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="用户想知道北京的天气，你感受到了吗？\n"
                  "[SNN_INTENT:query_weather+city:北京]",
    )
    result = asyncio.run(gc.run_round(engine, "北京今天天气怎么样"))
    assert result["intent_elements"] == ["query_weather", "city:北京"]
    # 消息 meta 也含意图要素
    llm_msg = [m for m in result["messages"] if m.get("sender") == "llm"][0]
    assert llm_msg["meta"].get("intent_elements") == ["query_weather", "city:北京"]
    # 信号概念向量含 query_weather（注入路径仍工作）
    sig = engine.last_signal
    assert sig is not None
    cv = (sig.payload or {}).get("_concept_vector")
    assert cv is not None and cv.get("query_weather", 0) > 0


class _SeqEngine(MockEngine):
    """顺序返回结果的 mock：reason 第 n 次返回 results[n-1]。"""
    def __init__(self, results, llm_reply="[SNN_VERDICT:correct] 引导"):
        super().__init__(llm_reply=llm_reply)
        self.results = results
        self.reason_called = 0

    async def reason(self, signal, working_memory, db, memory_context=None):
        self.reason_called += 1
        self.last_signal = signal
        idx = min(self.reason_called - 1, len(self.results) - 1)
        return self.results[idx]


def _low_conf_result():
    """低置信度 SNN 结果：无 lexeme 语块，置信度低 → 触发追问。"""
    return MockResult(
        decision="chat", confidence=0.3,
        actions=[MockAction(type="chat", reason="SNN 脉冲神经网络推理")],
    )


def _confused_reply():
    """SNN 追问语块：confused 意图 → 疑问句。"""
    return MockResult(
        decision="chat", confidence=0.75,
        actions=[MockAction(
            type="chat_reply", reason="什么意思呀",
            params={"reply_text": "什么意思呀", "lexeme_id": "lexeme:什么意思呀",
                    "lexeme_roots": {}},
        )],
    )


def test_run_round_low_conf_triggers_followup():
    """低置信度 → SNN 主动追问（注入 confused 概念，选疑问语块）。"""
    engine = _SeqEngine([_low_conf_result(), _confused_reply()],
                        llm_reply="用户问的是天气，你在问什么意思——"
                                  "这是好习惯，不懂就问。\n[SNN_INTENT:query_weather]")
    result = asyncio.run(gc.run_round(engine, "今天天气怎么样"))
    # SNN 表达了追问语块
    snn_msg = [m for m in result["messages"] if m.get("sender") == "snn"][0]
    assert snn_msg["text"] == "什么意思呀", f"应选追问语块: {snn_msg['text']}"
    assert snn_msg["meta"].get("followup") is True, "应标记为追问"
    assert result.get("followup") is True
    # reason 被调 2 次（主表达 + 追问），LLM 1 次（对追问回应）
    assert engine.reason_called == 2
    assert engine.llm_called == 1
    # 追问信号注入了 confused 概念
    assert engine.last_signal is not None
    cv = (engine.last_signal.payload or {}).get("_concept_vector")
    assert cv is not None and cv.get("confused", 0) >= 0.9, "追问应注入 confused"


def test_run_round_high_conf_no_followup():
    """高置信度 + 有语块 → 不追问（避免无限循环烧 token）。"""
    engine = MockEngine(result=_snn_chat_reply(),
                        llm_reply="说得好。\n[SNN_VERDICT:correct]")
    result = asyncio.run(gc.run_round(engine, "你好"))
    assert result.get("followup") in (None, False), "高置信度不应追问"
    assert engine.reason_called == 1, "高置信度只调 1 次 reason"
    snn_msg = [m for m in result["messages"] if m.get("sender") == "snn"][0]
    assert snn_msg["meta"].get("followup") in (None, False)


def test_run_round_no_lexeme_triggers_followup():
    """SNN 无语块（表达失败）→ 也触发追问。"""
    engine = _SeqEngine(
        [MockResult(decision="escalate", confidence=0.5,
                    actions=[MockAction(type="escalate", reason="高风险")]),
         _confused_reply()],
        llm_reply="你不太确定对吧？\n[SNN_INTENT:escalation]")
    result = asyncio.run(gc.run_round(engine, "报销500"))
    snn_msg = [m for m in result["messages"] if m.get("sender") == "snn"][0]
    assert snn_msg["text"] == "什么意思呀", f"无语块应追问: {snn_msg['text']}"
    assert snn_msg["meta"].get("followup") is True
    assert engine.reason_called == 2


def test_run_round_snn_char_triggers_bitcode(monkeypatch):
    """LLM 输出 [SNN_CHAR:水] → 群聊反馈触发位编码训练。"""
    import tempfile
    from services.brain import snn_region as snn_mod
    from services.brain.snn_region import SNNRegion

    # 真实 SNNRegion（非 mock），验证 train_concept_char 真的执行
    tmp = tempfile.mkdtemp()
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    # 先形成语义域：域形成需 struct_count>=3，模拟多次观察水字结构。
    # 群聊训练白名单（bitcode_domain_ids）依赖域已形成，否则无真语义域可训。
    region._has_etymology(); region._has_semantic_domain()
    sd = region._semantic_domain
    ech = region._etymology_ch
    for _ in range(4):
        sd.observe(ech.encode("水"), "水")
    monkeypatch.setattr(snn_mod, "snn_region", region)

    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="用户提到水，你应该学会说「水」。\n"
                  "[SNN_INTENT:query_weather]\n[SNN_CHAR:水]",
    )
    result = asyncio.run(gc.run_round(engine, "水怎么写的"))
    assert result["intent_elements"] == ["query_weather"]

    # 位编码训练应已执行：region 的 snn 有 bit_groups
    snn = region.snn
    assert getattr(snn, "bit_groups", None), "群聊反馈应触发位编码组注册"


def test_run_round_no_snn_char_no_bitcode(monkeypatch):
    """无 [SNN_CHAR] 标记 → 不触发位编码训练。"""
    import tempfile
    from services.brain import snn_region as snn_mod
    from services.brain.snn_region import SNNRegion

    tmp = tempfile.mkdtemp()
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    # 同样先形成语义域（与正向用例一致，保证对照有效）
    region._has_etymology(); region._has_semantic_domain()
    sd = region._semantic_domain
    ech = region._etymology_ch
    for _ in range(4):
        sd.observe(ech.encode("水"), "水")
    monkeypatch.setattr(snn_mod, "snn_region", region)

    engine = MockEngine(
        result=_snn_chat_reply(),
        llm_reply="用户想知道天气，你感受到问天气了吗？\n"
                  "[SNN_INTENT:query_weather]",
    )
    snn = region.snn
    n_before = len(getattr(snn, "bit_groups", {}) or {})
    result = asyncio.run(gc.run_round(engine, "今天天气怎么样"))
    # 无 [SNN_CHAR] → 群聊反馈不新增位编码训练（零副作用）
    n_after = len(getattr(snn, "bit_groups", {}) or {})
    assert n_after == n_before, \
        f"无标记不应新增位编码组: {n_before} -> {n_after}"
