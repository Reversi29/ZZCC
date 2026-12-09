# -*- coding: utf-8 -*-
"""组合生成 SNN 接入集成测试（阶段D）。

验证 SNN 级接入：当 SNN 未学会语块、预置候选无法产出文本时，
_attach_lexeme_reply 的降级路径用字根按字源结构组合出可解释表达。

关键验证：
- 既有预置候选优先（零回归）
- 预置候选缺失时，组合生成兜底产出结构可解释表达
- 组合生成的回复带字源注释（结构可解释）
"""
import os
import sys
import tempfile
import asyncio

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.reasoning import NeuralSignal  # noqa: E402


@pytest.fixture(scope="module")
def region():
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    yield r


def test_composition_lazy_load(region):
    """组合生成器懒加载成功。"""
    assert region._has_composition() is True
    assert region._composition is not None
    st = region._composition.status()
    assert st["roots"] > 0, "字根基底应已加载"


def test_presets_take_priority(region):
    """既有预置候选优先（零回归）：正常意图应走预置语块，不走组合生成。"""
    sig = NeuralSignal(type="chat", payload={
        "text": "你好",
        "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
    }, urgency=10)
    rr = asyncio.run(region.reason(sig, {}))
    assert rr.ok
    replies = [a for a in (rr.result.actions or []) if a.type == "chat_reply"]
    assert replies, "应生成 chat_reply"
    # 预置候选存在 → 走预置语块（你好），非组合生成
    assert replies[0].reason == "你好", f"预置优先，应回「你好」，实际 {replies[0].reason}"
    assert replies[0].params.get("composition") is None, \
        "预置候选存在时不应走组合生成"


def test_composition_fallback_when_no_presets(region):
    """预置候选缺失且 SNN 未放电语块时，组合生成兜底产出可解释表达。

    直接调 _attach_lexeme_reply：空 outputs（SNN 未放电语块槽）
    + 清空预置候选 → 降级路径应用组合生成。
    比走 reason 全链路更可控（fired 路径会绕过降级）。
    """
    from types import SimpleNamespace
    lk = region.lexeme
    assert lk is not None, "BRAIN_LEXEME_GENERATION=1 应已加载语块库"
    saved = dict(lk._intent_lexemes)
    try:
        # 模拟 SNN 完全未学会语块：清空所有意图候选
        lk._intent_lexemes.clear()
        sig = NeuralSignal(type="chat", payload={
            "text": "你好",
            "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
        }, urgency=10)
        result = SimpleNamespace(
            decision="chat", confidence=0.5, actions=[],
            memory_updates={}, signal_id=None)
        # 空 outputs = SNN 未放电语块槽 → fired 为空 → 走降级路径
        region._attach_lexeme_reply(result, {}, sig)
        replies = [a for a in (result.actions or []) if a.type == "chat_reply"]
        assert replies, "预置候选缺失时组合生成兜底应仍产出回复"
        p = replies[0].params
        # 组合生成兜底：应带字源结构注释
        comp = p.get("composition")
        assert comp is not None, f"应走组合生成兜底（带字源注释），实际 params={p}"
        assert comp.get("rule") in ("shared_radical", "shared_phonetic"), \
            f"组合规则应是字源结构，实际 {comp.get('rule')}"
        assert replies[0].reason, "组合生成应产出非空表达"
        # 组合短语注册为语块 → SNN 可经 train_from_lexeme_feedback 学会选它
        p = replies[0].params
        assert p.get("lexeme_id") is not None, \
            "组合短语应注册为语块（供 SNN 主动学习），实际 None"
        assert p.get("lexeme_id").startswith("lexeme:"), \
            f"组合短语应注册为语块 ID，实际 {p.get('lexeme_id')}"
        # 组合短语应已注册进 lexeme 库（可在意图候选中）
        lxid = p.get("lexeme_id")
        assert region.lexeme.text_of(lxid) == replies[0].reason, \
            "组合短语应已在 lexeme 库"
    finally:
        lk._intent_lexemes = saved
        region._composition_used = None


def test_composition_learnable_via_feedback(region):
    """组合短语可经 train_from_lexeme_feedback 学会（SNN 主动学习组合通路）。

    组合短语注册为语块后，train_from_lexeme_feedback 应能建立
    概念→语块输出槽连接（_learn_concept_drives_output 自动加强）。
    这验证「SNN 学会选组合短语」的学习通路已打通。
    """
    lk = region.lexeme
    assert lk is not None
    # 组合短语注册为语块
    comp = region._composition
    phrases = comp.compose("chat", max_phrases=3)
    assert phrases, "组合生成应产出候选"
    text = phrases[0]["text"]
    cid = lk.register(text, source="composition")
    assert cid, "组合短语应注册成功"
    # 经 train_from_lexeme_feedback 学会（SNN 主动学习组合）
    sig = NeuralSignal(type="chat", payload={
        "text": text,
        "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
    }, urgency=10)
    res = region.train_from_lexeme_feedback(sig, cid, was_correct=True)
    assert res.get("ok"), f"组合短语反馈学习应成功：{res}"
    # 组合短语已注册为动态输出槽（SNN 可输出）
    nid = region.output_registry.get(cid)
    assert nid is not None, f"组合短语应注册动态输出槽，实际 {nid}"
