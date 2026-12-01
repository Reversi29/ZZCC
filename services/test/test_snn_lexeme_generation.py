"""SNN 语块生成层测试（阶段A：意图→语块→字符）。

验证：
- EtymologyKB：字源加载、简繁/异体归一化、声符字族、部首语义、词根结构
- LexemeKB：字源派生语块、意图候选、语块→文本、字源注释
- SNNRegion：语块输出动作注册、反馈学习、推理生成 chat_reply
"""
import os
import sys
import tempfile
import asyncio

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.etymology import EtymologyKB  # noqa: E402
from services.brain.lexeme import LexemeKB  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.reasoning import NeuralSignal  # noqa: E402


@pytest.fixture(scope="module")
def ety():
    return EtymologyKB()


@pytest.fixture(scope="module")
def lexemes(ety):
    lk = LexemeKB(etymology=ety)
    lk.derive_from_etymology()
    lk.seed_intent_lexemes()
    return lk


# ── EtymologyKB ──────────────────────────────────────────

def test_ety_stats(ety):
    s = ety.stats()
    assert s["chars"] >= 9000
    assert s["phonetic_families"] >= 1000
    assert s["radicals"] >= 500


def test_ety_normalize(ety):
    assert ety.char_info("门")["_shuowen_key"] == "門"
    assert ety.char_info("明")["_shuowen_key"] == "朙"


def test_ety_phonetic(ety):
    fam = ety.phonetic_family("工")
    assert any(c in fam for c in ("江", "攻", "功"))


def test_ety_word_root(ety):
    r = ety.word_root("江")
    assert r["structure"] == "形声" and r["radical"] == "水" and r["phonetic"] == "工"
    assert ety.word_root("好")["radical"] == "女"
    assert not ety.word_root("你")["found"]


# ── LexemeKB ────────────────────────────────────────────

def test_lexeme_derive(lexemes):
    assert lexemes.count() > 50
    assert lexemes.stats()["intent_relations"] >= 10


def test_lexeme_text_of(lexemes):
    assert lexemes.text_of("lexeme:你好") == "你好"
    assert lexemes.text_of("lexeme:不存在") is None


def test_lexeme_roots(lexemes):
    g = lexemes.generate("chat", "lexeme:危险")
    assert g["roots"].get("radicals"), "危险 应有部首字源"


def test_lexeme_intent_candidates(lexemes):
    cands = lexemes.intent_candidates("chitchat")
    assert any("你好" in lexemes.text_of(c) for c in cands)


def test_lexeme_generate_empty(lexemes):
    assert lexemes.generate("chat", None)["text"] is None


# ── SNNRegion 集成 ─────────────────────────────────────

@pytest.fixture(scope="module")
def region():
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    yield r


def test_region_lexeme_disabled_by_default():
    tmp = tempfile.mkdtemp()
    saved = os.environ.pop("BRAIN_LEXEME_GENERATION", None)
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    assert r.lexeme is None, "默认关时不应加载语块库"
    n_lex = sum(1 for a in r.output_registry.all_actions()
                if isinstance(a, str) and a.startswith("lexeme:"))
    assert n_lex == 0, "默认关时不应注册语块输出"
    if saved is not None:
        os.environ["BRAIN_LEXEME_GENERATION"] = saved


def test_region_lexeme_outputs_registered(region):
    assert region.lexeme is not None
    n = sum(1 for a in region.output_registry.all_actions()
            if isinstance(a, str) and a.startswith("lexeme:"))
    assert n >= 5, f"应注册语块输出，实际 {n}"


def test_region_train_from_lexeme_feedback(region):
    sig = NeuralSignal(type="chat", payload={
        "text": "你好",
        "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
    }, urgency=10)
    res = region.train_from_lexeme_feedback(sig, "lexeme:你好", was_correct=True)
    assert res.get("ok"), res


def test_region_reason_generates_chat_reply(region):
    sig = NeuralSignal(type="chat", payload={
        "text": "你好",
        "_concept_vector": {"chitchat": 0.8, "hello": 0.5},
    }, urgency=10)
    for _ in range(3):
        assert region.train_from_lexeme_feedback(sig, "lexeme:你好").get("ok")
    rr = asyncio.run(region.reason(sig, {}))
    assert rr.ok
    replies = [a for a in (rr.result.actions or []) if a.type == "chat_reply"]
    assert replies, "应生成 chat_reply action"
    assert replies[0].reason, "chat_reply 应带回复文本"
