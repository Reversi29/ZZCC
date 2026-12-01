# -*- coding: utf-8 -*-
"""test_etymology.py — 汉字字源知识库测试（阶段A：词根/语块层）。

验证 EtymologyKB：
1. 说文数据加载完整性（9815 字）
2. 简体/异体归一化（明→朙、学→斆、门→門）
3. 声符词根提取（江=工声、河=可声）
4. 部首语义映射（水→water、心→emotion）
5. 词根结构（形声/会意）
6. lookup 整句解析
"""

import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services", "brain"))

from etymology import EtymologyKB


@pytest.fixture(scope="module")
def kb():
    return EtymologyKB()


def test_stats_loaded(kb):
    s = kb.stats()
    assert s["chars"] >= 9000, f"说文字数应≥9000，实际 {s['chars']}"
    assert s["phonetic_families"] >= 1000
    assert s["radicals"] >= 500


def test_char_info_found(kb):
    info = kb.char_info("江")
    assert info is not None
    assert "从水工聲" in info["e"]  # 形声：从水，工声


def test_simplified_normalize(kb):
    """简体→说文键归一化。"""
    assert kb.char_info("门")["_shuowen_key"] == "門"
    assert kb.char_info("国")["_shuowen_key"] == "國"
    assert kb.char_info("说")["_shuowen_key"] == "說"
    assert kb.char_info("汉")["_shuowen_key"] == "漢"


def test_chongwen_normalize(kb):
    """异体字（重文）归一化：明→朙。"""
    info = kb.char_info("明")
    assert info is not None
    assert info["_shuowen_key"] == "朙"
    assert "照也" in info["e"]


def test_phonetic_family(kb):
    """声符字族：同声符的形声字。"""
    fam = kb.phonetic_family("工")
    assert "江" in fam or "攻" in fam or "功" in fam, f"工声族应含江/攻/功，实际 {fam[:5]}"


def test_radical_semantic(kb):
    assert kb.radical_semantic("水") == "water"
    assert kb.radical_semantic("心") == "emotion"
    assert kb.radical_semantic("木") == "plant"


def test_word_root_xingsheng(kb):
    """形声字结构：江=水部首+工声符。"""
    r = kb.word_root("江")
    assert r["found"]
    assert r["structure"] == "形声"
    assert r["radical"] == "水"
    assert r["radical_semantic"] == "water"
    assert r["phonetic"] == "工"
    assert "江" in r["family"]


def test_word_root_huiji(kb):
    """会意字结构：好=女+子。"""
    r = kb.word_root("好")
    assert r["found"]
    assert r["structure"] in ("会意", "形声")
    assert r["radical"] == "女"


def test_word_root_not_found(kb):
    r = kb.word_root("你")
    assert not r["found"]


def test_lookup_text(kb):
    """整句字源解析。"""
    res = kb.lookup("江河湖海")
    assert len(res["chars"]) == 4
    assert "水" in res["radicals"]  # 四字均水部首
    assert res["radical_semantics"].get("水") == "water"


def test_lookup_simplified(kb):
    res = kb.lookup("学习")
    assert len(res["chars"]) >= 1
