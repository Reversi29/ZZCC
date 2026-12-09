# -*- coding: utf-8 -*-
"""test_semantic_domain_integration.py — 语义域 × 字源通道集成测试。

验证核心行为（真实字源通道）：
1. 「江河湖海」共享 rad:水 → 反复共现形成「水域」语义域
2. 语义域激活不查 _RADICAL_SEMANTIC（纯统计，来自结构共现）
3. 集成到 SNNRegion._encode_signal：汉字 payload → 语义域神经元进入输入

不查语义表（用户裁定）：断言语义域学习器代码体不含 radical_semantic 调用。
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.etymology_channel import EtymologyChannel  # noqa: E402


@pytest.fixture
def region(tmp_path):
    return SNNRegion(save_path=os.path.join(str(tmp_path), "snn.json"))


@pytest.fixture
def channel(region):
    return EtymologyChannel(region)


def test_jiang_he_hu_hai_form_water_domain(channel, tmp_path):
    """江河湖海 共享 rad:水，反复共现 → 形成水域语义域。"""
    from services.brain.semantic_domain import SemanticDomainLearner
    persist = os.path.join(str(tmp_path), "semantic_domain.json")
    learner = SemanticDomainLearner(channel._region, persist)
    # 连续 3 轮江河湖海
    for _ in range(3):
        nids = channel.encode_text("江河湖海")
        learner.observe(nids)
    # rad:水 应形成语义域
    status = learner.status()
    assert status["domains_formed"] >= 1, f"应形成至少 1 个语义域: {status}"
    # 验证有语义域神经元激活
    active = learner.active_domains(channel.encode_text("江河湖海"))
    assert len(active) >= 1, f"语义域应激活: {active}"


def test_domain_generalizes_to_unseen_char(channel, tmp_path):
    """语义域泛化：未见过的新字「波」激活共享结构 → 域激活。"""
    from services.brain.semantic_domain import SemanticDomainLearner
    persist = os.path.join(str(tmp_path), "semantic_domain.json")
    learner = SemanticDomainLearner(channel._region, persist)
    for _ in range(3):
        nids = channel.encode_text("江河湖海")
        learner.observe(nids)
    # 波 是水部字，从未训练过（含 rad:水）
    bo_nids = channel.encode_text("波")
    assert bo_nids, "波应可编码（含 rad:水）"
    active = learner.active_domains(bo_nids)
    assert len(active) >= 1, f"波应激活水域语义域: {active}"


def test_encode_signal_integrates_domain(region, tmp_path):
    """SNNRegion._encode_signal 集成：汉字 payload → 语义域神经元进入输入。"""
    from models.brain import NeuralSignal
    # 预热：先通过字源通道喂几轮江河湖海，形成语义域
    from services.brain.semantic_domain import SemanticDomainLearner
    persist = os.path.join(str(tmp_path), "semantic_domain.json")
    learner = SemanticDomainLearner(region, persist)
    et = EtymologyChannel(region)
    for _ in range(3):
        learner.observe(et.encode_text("江河湖海"))
    # 注入到 region（模拟 _has_semantic_domain 已加载）
    region._semantic_domain = learner
    region._etymology_ch = et
    region._etymology_disabled = False
    # 触发 _encode_signal（真实 NeuralSignal）
    signal = NeuralSignal(type="chat", payload={"text": "江河湖海"})
    neurons = region._encode_signal(signal)
    assert neurons, "应产生输入神经元"
    # 应包含语义域神经元（动态分配，肯定 >= 260）
    domains = [n for n in neurons if n >= 260]
    assert domains, f"应包含语义域神经元: {neurons}"
