# -*- coding: utf-8 -*-
"""test_bitcode_integration.py — 位编码层接入 SNNRegion 集成测试。

验证：
- 概念中继 → 位编码组连接建立
- 位输出放电 → _attach_lexeme_reply 生成 bitcode chat_reply
- 位输出无放电 → 回退现有语块逻辑（零回归）
"""
import os
import sys
import tempfile
import asyncio

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.reasoning import NeuralSignal  # noqa: E402
from services.brain import bitcode as bc  # noqa: E402


@pytest.fixture(scope="module")
def region():
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    yield r


def _make_region_with_concept(concept_name="query_weather"):
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    # 注册概念（概念槽 + 中继）
    cnid = r.concept_registry.get(concept_name)
    if cnid is None:
        cnid = r.concept_registry.register(concept_name)
    return r, cnid


def test_bitcode_register_group(region):
    """概念中继 → 位编码组建立。"""
    cnid = region.concept_registry.get("query_weather")
    if cnid is None:
        cnid = region.concept_registry.register("query_weather")
    relay = 230 + (cnid - 220)
    grp = bc.register_concept_bit_group(region.snn, relay)
    assert len(grp["hidden"]) == 15
    assert len(grp["output"]) == 15
    assert region.snn.bit_groups.get(relay) is not None


def test_bitcode_decode_fired_in_attach(region):
    """位输出放电 → _attach_lexeme_reply 生成 bitcode chat_reply。"""
    from models.brain import CognitionResult
    # 注册概念 + 位编码组
    cnid = region.concept_registry.get("query_weather")
    if cnid is None:
        cnid = region.concept_registry.register("query_weather")
    relay = 230 + (cnid - 220)
    grp = bc.register_concept_bit_group(region.snn, relay)
    # 训练「水」位模式
    bc.train_bit_pattern(region.snn, relay, "水", epochs=200)
    # 模拟位输出放电（水）
    bits = bc.char_to_bits("水")
    outputs = {grp["output"][i]: bool(b) for i, b in enumerate(bits)}
    # 构造 result
    result = CognitionResult(decision="chat", confidence=0.9,
                             reasoning_level=2, reasoning="[snn] test")
    signal = NeuralSignal(type="chat", payload={
        "text": "水",
        "_concept_vector": {"query_weather": 0.75},
    }, urgency=10)
    region._attach_lexeme_reply(result, outputs, signal)
    replies = [a for a in (result.actions or []) if a.type == "chat_reply"]
    assert replies, "位编码放电应生成 chat_reply"
    assert replies[0].params.get("bitcode") is True
    assert replies[0].reason == "水", f"应解码为水, 实际 {replies[0].reason}"


def test_bitcode_no_fire_falls_back(region):
    """位输出无放电 → 回退现有语块逻辑。"""
    from models.brain import CognitionResult
    result = CognitionResult(decision="chat", confidence=0.9,
                            reasoning_level=2, reasoning="[snn] test")
    signal = NeuralSignal(type="chat", payload={
        "text": "你好",
        "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
    }, urgency=10)
    # 无位输出放电
    region._attach_lexeme_reply(result, {}, signal)
    replies = [a for a in (result.actions or []) if a.type == "chat_reply"]
    # 回退语块逻辑：可能无回复（需先训练）或有非 bitcode 回复
    for a in replies:
        assert not a.params.get("bitcode"), "无位放电不应产生 bitcode 回复"
