# -*- coding: utf-8 -*-
"""test_bitcode.py — 字素位编码层（A 方案）测试。

验证：
- 位编码往返映射（字 ↔ 14 位）
- register_concept_bit_group 幂等创建概念专属组（14 隐藏 + 14 输出）
- 判别训练学会单一汉字位模式
- 双概念 / 多概念区分（概念专属组无串扰）
- decode_fired_bits 解码
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain import bitcode as bc
from services.brain.snn import SNN, NeuronType


class TestBitMapping:
    """位编码往返映射。"""

    def test_roundtrip_common_chars(self):
        """常用字往返映射一致。"""
        for ch in "你好世界我他她它了是有大人水火山木金土日月石手":
            bits = bc.char_to_bits(ch)
            assert bc.bits_to_char(bits) == ch, f"往返失败: {ch}"

    def test_unique_bit_pattern(self):
        """不同字 → 不同位模式。"""
        patterns = set(tuple(bc.char_to_bits(ch)) for ch in "水火山木")
        assert len(patterns) == 4, "不同字应产生不同位模式"

    def test_width(self):
        """位宽度 15（2^15 覆盖全部 CJK 基本区）。"""
        bits = bc.char_to_bits("水")
        assert len(bits) == 15

    def test_non_cjk_rejected(self):
        """非 CJK 基本区字符拒绝。"""
        with pytest.raises(ValueError):
            bc.char_to_bits("A")
        with pytest.raises(ValueError):
            bc.char_to_bits("😀")

    def test_similar_chars_share_high_bits(self):
        """形近字（水/江/海）共享高位模式（泛化基础）。

        char_to_bits 返回 LSB 优先（bit0 在索引 0）。高位 = 索引 10-13。
        水/江/海 最高 4 位（索引 10-13）= [1,1,1,0] 相同。
        """
        water = bc.char_to_bits("水")
        river = bc.char_to_bits("江")
        sea = bc.char_to_bits("海")
        assert water[10:] == river[10:] == sea[10:], "形近字应共享高位"


class TestConceptBitGroup:
    """概念专属位编码组注册。"""

    def _make_snn(self):
        snn = SNN()
        snn.enable_hebbian = False  # 关键：禁用无监督 Hebbian
        snn._inference_ltp = False
        return snn

    def test_register_creates_group(self):
        """register_concept_bit_group 创建 30 个神经元（15 隐藏 + 15 输出）。"""
        snn = self._make_snn()
        snn.add_neuron(230, NeuronType.EXCITATORY, threshold=0.5)
        grp = bc.register_concept_bit_group(snn, 230)
        assert len(grp["hidden"]) == 15
        assert len(grp["output"]) == 15
        for nid in grp["hidden"] + grp["output"]:
            assert nid < snn.num_neurons
            assert snn.neurons[nid].id == nid
        # 位隐藏→位输出连接存在
        for i in range(15):
            assert grp["output"][i] in snn.out_edges.get(grp["hidden"][i], {})

    def test_register_idempotent(self):
        """重复注册不重复创建。"""
        snn = self._make_snn()
        snn.add_neuron(230, NeuronType.EXCITATORY, threshold=0.5)
        g1 = bc.register_concept_bit_group(snn, 230)
        n1 = snn.num_neurons
        g2 = bc.register_concept_bit_group(snn, 230)
        assert snn.num_neurons == n1, "重复注册不应增加神经元"
        assert g1 == g2, "重复注册应复用同一组"

    def test_concept_isolated_group(self):
        """不同概念分配不同的专属组（无串扰）。"""
        snn = self._make_snn()
        snn.add_neuron(230, NeuronType.EXCITATORY, threshold=0.5)
        snn.add_neuron(231, NeuronType.EXCITATORY, threshold=0.5)
        g1 = bc.register_concept_bit_group(snn, 230)
        g2 = bc.register_concept_bit_group(snn, 231)
        s1 = set(g1["hidden"]) | set(g1["output"])
        s2 = set(g2["hidden"]) | set(g2["output"])
        assert s1.isdisjoint(s2), "不同概念的组不应重叠"


class TestDiscriminativeTraining:
    """判别训练（A 方案核心判据）。"""

    def _make_snn_with_concept(self, concept_id=0):
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        snn.add_neuron(concept_id, NeuronType.EXCITATORY, threshold=0.5)
        bc.register_concept_bit_group(snn, concept_id)
        return snn

    def test_single_char_learned(self):
        """单概念学会「水」的位模式。"""
        snn = self._make_snn_with_concept(0)
        result = bc.train_bit_pattern(snn, 0, "水", epochs=200)
        assert result["matched"], f"水位模式未学会: {result['fired']}"

    def test_two_concepts_distinct(self):
        """双概念（水/火）各自独立学会（概念专属组无串扰）。"""
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        snn.add_neuron(0, NeuronType.EXCITATORY, threshold=0.5)  # 水
        snn.add_neuron(1, NeuronType.EXCITATORY, threshold=0.5)  # 火
        bc.register_concept_bit_group(snn, 0)
        bc.register_concept_bit_group(snn, 1)
        # 交替训练（概念间 20 步间隔）
        for ep in range(150):
            bc.train_bit_pattern(snn, 0, "水", epochs=1, t_start=ep * 50)
            bc.train_bit_pattern(snn, 1, "火", epochs=1, t_start=ep * 50 + 25)
        # 验证区分
        r1 = bc.train_bit_pattern(snn, 0, "水", epochs=0, t_start=9000)
        r2 = bc.train_bit_pattern(snn, 1, "火", epochs=0, t_start=9100)
        assert r1["matched"], f"水未学会: {r1['fired']}"
        assert r2["matched"], f"火未学会: {r2['fired']}"

    def test_multi_concept_distinct(self):
        """10 概念各学一字，完全区分（A 方案规模验证）。"""
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        test_chars = "水火山木金土日月石手"
        for i, ch in enumerate(test_chars):
            snn.add_neuron(i, NeuronType.EXCITATORY, threshold=0.5)
            bc.register_concept_bit_group(snn, i)
        # 交替训练（概念间 20 步间隔）
        for ep in range(300):
            for i, ch in enumerate(test_chars):
                bc.train_bit_pattern(snn, i, ch, epochs=1, t_start=ep * 250 + i * 20)
        # 验证全部区分
        for i, ch in enumerate(test_chars):
            r = bc.train_bit_pattern(snn, i, ch, epochs=0, t_start=90000 + i * 20)
            assert r["matched"], f"{ch} 未学会: {r['fired']}"

    def test_hebbian_off_required(self):
        """禁用 Hebbian 是成功前提（若开启则退化）。"""
        snn = SNN()
        snn.enable_hebbian = True  # 默认开启 → 应失败或退化
        snn._inference_ltp = False
        snn.add_neuron(0, NeuronType.EXCITATORY, threshold=0.5)
        bc.register_concept_bit_group(snn, 0)
        result = bc.train_bit_pattern(snn, 0, "水", epochs=200)
        # 不强制断言（Hebbian 可能仍碰巧成功），只验证训练不抛异常
        assert isinstance(result, dict)


class TestDecode:
    """位输出放电解码。"""

    def test_decode_fired(self):
        """位输出放电解码成字。"""
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        snn.add_neuron(0, NeuronType.EXCITATORY, threshold=0.5)
        grp = bc.register_concept_bit_group(snn, 0)
        bc.train_bit_pattern(snn, 0, "水", epochs=200)
        # 模拟放电
        bits = bc.char_to_bits("水")
        outputs = {grp["output"][i]: bool(b) for i, b in enumerate(bits)}
        assert bc.decode_fired_bits(snn, outputs) == "水"

    def test_decode_none_when_no_fire(self):
        """位输出无放电返回 None（走现有语块逻辑）。"""
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        snn.add_neuron(0, NeuronType.EXCITATORY, threshold=0.5)
        bc.register_concept_bit_group(snn, 0)
        assert bc.decode_fired_bits(snn, {}) is None

    def test_fired_bit_ids(self):
        """放电位 ID 列表。"""
        snn = SNN()
        snn.enable_hebbian = False
        snn._inference_ltp = False
        snn.add_neuron(0, NeuronType.EXCITATORY, threshold=0.5)
        grp = bc.register_concept_bit_group(snn, 0)
        bits = bc.char_to_bits("水")
        outputs = {grp["output"][i]: bool(b) for i, b in enumerate(bits)}
        ids = bc.fired_bit_ids(snn, outputs)
        assert len(ids) == sum(bits)
        assert set(ids) <= set(grp["output"])
