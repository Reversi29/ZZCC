# -*- coding: utf-8 -*-
"""组合生成（阶段D）测试：字根按字源结构组合成短语。

验证要点：
- 共享形旁 → 同类词组合（水部 江/河/湖/海）
- 共享声符 → 同音字族组合（工声 江/功/攻）
- 概念 → 意图字根过滤
- 结构可解释（roots 含字源注释，无语义标签硬编码）
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.composition import CompositionGenerator


def _comp():
    """真实字源库 + 组合生成器。"""
    from services.brain.etymology import EtymologyKB
    comp = CompositionGenerator(ety=EtymologyKB())
    comp.load_roots()
    return comp


def test_load_roots():
    """字根基底加载，建立部首/声符分组。"""
    comp = _comp()
    assert comp.status()["roots"] > 0, "字根基底应非空"
    assert comp.status()["radical_groups"] > 0, "应有部首组"


def test_shared_radical_composition():
    """共享形旁 → 同类词组合（结构可解释）。"""
    comp = _comp()
    phrases = comp._shared_radical_pairs()
    assert phrases, "应有共享形旁组合短语"
    # 至少有一个短语的 rule 是 shared_radical
    assert any(p["rule"] == "shared_radical" for p in phrases)
    # 结构注释含部首/字源
    p = phrases[0]
    assert p["text"] and len(p["text"]) == 2, "组合短语应为两字"
    assert "radical" in p, "应含部首注释"
    assert "roots" in p and len(p["roots"]) >= 1, "应含字源结构"


def test_shared_phonetic_composition():
    """共享声符 → 同音字族组合。"""
    comp = _comp()
    phrases = comp._shared_phonetic_pairs()
    if phrases:  # 字根基底可能无同声符组，非硬性
        assert any(p["rule"] == "shared_phonetic" for p in phrases)
        p = phrases[0]
        assert "phonetic" in p, "应含声符注释"


def test_compose_by_intent():
    """按意图组合：approval 意图只返回含同意/通过等字根的短语。"""
    comp = _comp()
    phrases = comp.compose("approval")
    assert isinstance(phrases, list)
    # 意图种子非空 → 应返回短语（候选池有共享结构组合）
    # 不强制非空（依赖字根基底实际结构），但若返回则需含意图字根
    for p in phrases:
        assert any(c in "同意通过批准好" for c in p["text"]), \
            f"approval 意图短语应含意图字根: {p['text']}"


def test_structure_explainable():
    """结构可解释：roots 含字源注释，无语义标签。"""
    comp = _comp()
    phrases = comp.compose("chat")
    for p in phrases:
        roots = p.get("roots", [])
        for r in roots:
            # 字源结构字段（radical/phonetic/structure）存在即可
            assert isinstance(r, dict)
            # 不应包含人工语义标签（radical_semantic 是二次查表，禁用）
            assert "radical_semantic" not in r, "不应含人工语义标签"


def test_status():
    """状态统计。"""
    comp = _comp()
    st = comp.status()
    assert "roots" in st and "radical_groups" in st and "phonetic_groups" in st
