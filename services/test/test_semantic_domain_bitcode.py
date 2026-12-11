# -*- coding: utf-8 -*-
"""test_semantic_domain_bitcode.py — 语义域→位编码说字闭环测试。

验证：
- observe(text) 统计代表字（域形成后累积触发字频次）
- 代表字首次确定时自动触发位编码训练（_train_domain_say）
- 训练后语义域激活 → 位编码组放电 → 解码出代表字
- 代表字持久化（重启后仍可恢复）
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.semantic_domain import SemanticDomainLearner
from services.brain import bitcode as bc
from services.brain.snn import SNN, NeuronType


class _FakeRegion:
    """最小 fake region：只提供 snn 给语义域学习器。"""
    def __init__(self):
        self.snn = SNN()
        self.snn.enable_hebbian = False
        self.snn._inference_ltp = False


def _make_domain(tmp_path):
    """构造语义域学习器（tmp 持久化）+ 预置一个域。"""
    region = _FakeRegion()
    persist = str(tmp_path / "semantic_domain.json")
    sd = SemanticDomainLearner(region, persist)
    # 语义域神经元必须存在（生产中由字源通道创建）
    region.snn.add_neuron(492, NeuronType.EXCITATORY, threshold=0.5)
    region.snn.add_neuron(240, NeuronType.EXCITATORY, threshold=0.5)
    # 手动建域：水结构神经元 240 映射到域 492
    sd._struct_to_domain[240] = 492
    sd._domain_members[492] = {240}
    sd._struct_count[240] = 3
    sd._stats["domains_formed"] = 1
    return region, sd, persist


class TestRepChar:
    """代表字统计。"""

    def test_rep_char_from_text(self, tmp_path):
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        assert sd._domain_rep_char.get(492) == "水", "代表字应为「水」"

    def test_rep_char_majority(self, tmp_path):
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        sd.observe([240], "水")
        sd.observe([240], "江")
        assert sd._domain_rep_char.get(492) == "水", "频次最高应为「水」"

    def test_rep_char_persist(self, tmp_path):
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        sd.save()
        # 重新加载
        sd2 = SemanticDomainLearner(_FakeRegion(), persist)
        assert sd2._domain_rep_char.get(492) == "水", "重启后代表字应恢复"


class TestDomainSay:
    """语义域→位编码说字。"""

    def test_domain_trains_bitcode_on_rep_char(self, tmp_path):
        """代表字首次确定时自动触发位编码训练。"""
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        # 训练应已触发（_domain_trained 记录）
        assert sd._domain_trained.get(492) == "水", "代表字确定应触发位编码训练"
        # 位编码组存在
        assert 492 in region.snn.bit_groups, "语义域应建位编码组"

    def test_domain_fires_char_after_train(self, tmp_path):
        """训练后语义域激活 → 位编码组放电 → 解码出代表字。"""
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        sd.observe([240], "水")
        sd.observe([240], "水")
        grp = region.snn.bit_groups.get(492)
        assert grp, "位编码组应存在"
        # 模拟语义域激活（注入域神经元）→ 放电解码
        outputs = {}
        region.snn.neurons[492].add_input(2.5, region.snn.time + 1)
        for _ in range(12):
            fired = region.snn.step()
            for nid, f in fired.items():
                if f:
                    outputs[nid] = True
        ch = bc.decode_fired_bits(region.snn, outputs)
        assert ch == "水", f"语义域应说出「水」, 实际 {ch}"

    def test_domain_restore_bitgroup_after_loss(self, tmp_path):
        """重启后位组丢失 → 自动重建（代表字已记录时）。"""
        region, sd, persist = _make_domain(tmp_path)
        sd.observe([240], "水")
        assert 492 in region.snn.bit_groups, "训练后位组应存在"
        # 模拟重启：新 region 加载（位组从 SNN 序列化丢失场景）
        # 直接清空 bit_groups + 重建学习器
        region2 = _FakeRegion()
        region2.snn.add_neuron(492, NeuronType.EXCITATORY, threshold=0.5)
        region2.snn.add_neuron(240, NeuronType.EXCITATORY, threshold=0.5)
        sd2 = SemanticDomainLearner(region2, persist)
        # 代表字已持久化，位组应自动重建
        assert sd2._domain_rep_char.get(492) == "水", "代表字应持久化"
        assert 492 in region2.snn.bit_groups, "重启后位组应自动重建"
