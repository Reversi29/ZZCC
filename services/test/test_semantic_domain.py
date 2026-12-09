# -*- coding: utf-8 -*-
"""test_semantic_domain.py — 语义域统计学习测试。

验证核心行为（用户裁定：不查 _RADICAL_SEMANTIC，SNN 自己统计）：
1. 共享部首的字反复共现 → 形成语义域神经元
2. 语义域能泛化到新字（没见过但激活共享结构 → 域激活）
3. 不依赖 _RADICAL_SEMANTIC 表（纯统计）
"""
import sys
import os
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture
def learner():
    """创建一个空的语义域学习器（无 region 依赖，只测统计逻辑）。"""
    from services.brain.semantic_domain import SemanticDomainLearner
    with tempfile.TemporaryDirectory() as tmp:
        learner = SemanticDomainLearner.__new__(SemanticDomainLearner)
        # 手动初始化核心状态（绕开 region 依赖）
        learner._struct_to_domain = {}
        learner._domain_members = {}
        learner._struct_count = {}
        learner._cooccur = {}
        learner._next_domain = 260
        learner._next_relay = 270
        learner._stats = {"observed": 0, "domains_formed": 0, "domains_activated": 0}
        learner._persist_path = os.path.join(tmp, "semantic_domain.json")
        learner._region = None  # 单元测试只测统计逻辑，不接 SNN
        yield learner


def test_shared_radical_forms_domain(learner):
    """共享部首的字反复共现 → 形成语义域。"""
    # 模拟「水」旁字：江(水+工)、河(水+可)、湖(水+胡)
    # 结构神经元 ID 由字源通道注册，此处用假 ID 测统计逻辑
    rad_water = 250  # rad:水
    for _ in range(3):
        learner.observe([rad_water, 251, 252])  # 每次带不同声符
        learner.observe([rad_water, 253, 254])
        learner.observe([rad_water, 255, 256])
    # 达到阈值 → 形成语义域
    assert rad_water in learner._struct_to_domain
    domain_nid = learner._struct_to_domain[rad_water]
    assert domain_nid >= 260
    assert learner._domain_members[domain_nid] == {rad_water}


def test_domain_generalizes_to_new_char(learner):
    """语义域泛化：新字（从未见过）激活共享结构 → 域激活。"""
    rad_water = 250
    for _ in range(3):
        learner.observe([rad_water, 251, 252])
    domain_nid = learner._struct_to_domain[rad_water]
    # 新字「汊」=水+叉：只激活 rad_water，从未见过
    active = learner.active_domains([rad_water, 999])
    assert domain_nid in active


def test_domain_not_formed_below_threshold(learner):
    """低于阈值不形成语义域。"""
    rad_water = 250
    learner.observe([rad_water, 251])
    learner.observe([rad_water, 252])
    assert rad_water not in learner._struct_to_domain


def test_no_semantic_table_lookup(learner):
    """不查 _RADICAL_SEMANTIC：语义域形成不依赖语义表。"""
    # AST 检查：代码体不含 radical_semantic 调用（纯统计，docstring 说明不算）
    import ast
    import services.brain.semantic_domain as sd
    src = open(sd.__file__, encoding="utf-8").read()
    tree = ast.parse(src)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    names = []
    for c in calls:
        if isinstance(c.func, ast.Name):
            names.append(c.func.id)
        elif isinstance(c.func, ast.Attribute):
            names.append(c.func.attr)
    assert "radical_semantic" not in names, f"代码体引用查表: {names}"
    assert "_RADICAL_SEMANTIC" not in names, f"代码体引用语义表: {names}"


def test_persistence_roundtrip(learner):
    """持久化往返：统计状态不丢失。"""
    rad_water = 250
    for _ in range(3):
        learner.observe([rad_water, 251, 252])
    learner.save()
    # 重新加载
    from services.brain.semantic_domain import SemanticDomainLearner
    learner2 = SemanticDomainLearner.__new__(SemanticDomainLearner)
    learner2._persist_path = learner._persist_path
    learner2._struct_to_domain = {}
    learner2._domain_members = {}
    learner2._struct_count = {}
    learner2._cooccur = {}
    learner2._next_domain = 260
    learner2._next_relay = 270
    learner2._stats = {"observed": 0, "domains_formed": 0, "domains_activated": 0}
    learner2._load()
    assert rad_water in learner2._struct_to_domain
    assert learner2._domain_members[learner2._struct_to_domain[rad_water]] == {rad_water}
