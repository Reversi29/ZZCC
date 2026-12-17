"""test_struct_externalize.py — SNN 结构外化到 Nebula 图的链路测试。

用户核心问题：SNN 获得的稳定知识/技能，自主把神经元结构以图形式
融合进 Nebula Graph 大图（睡眠记忆整理）。被剪的结构不是毁灭，是外化。

本文件测最小通路（TDD）：
1. 结构签名提取：SNN 局部拓扑 → 稳定可哈希签名（跨会话可比对）
2. 签名语义标签：拓扑签名 → 概念/技能语义标签（供图节点存储）
3. BrainStruct tag 写入：结构快照 → Nebula 图节点（语义化）
4. 两段式检索：图做结构候选召回，SNN 放电态做精排（权重）
"""
import json
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

from services.brain.struct_externalize import (  # noqa: E402
    extract_structure_signature,
    structure_signature_to_semantics,
    signature_hash,
    TOPOLOGY_SIGNATURE_VERSION,
)


class TestStructureSignature(unittest.TestCase):
    """结构签名提取：SNN 局部拓扑 → 稳定哈希。"""

    def _build_snn(self, n_neurons: int = 10):
        """构造最小 SNN 用于签名提取。"""
        from services.brain.snn import SNN

        snn = SNN(num_neurons=n_neurons)
        return snn

    def test_signature_stable_across_sessions(self):
        """同一拓扑两次签名应完全一致（跨会话可比对）。"""
        snn = self._build_snn(20)
        # 构造一个有意义的局部结构：5-7 神经元子网络
        for src, tgt, w in [(5, 6, 0.8), (6, 7, 0.5), (7, 8, 0.9), (5, 8, 0.3)]:
            snn.connect(src, tgt, w)
        sig1 = extract_structure_signature(snn, region=(5, 9))
        sig2 = extract_structure_signature(snn, region=(5, 9))
        self.assertEqual(sig1, sig2)
        self.assertEqual(signature_hash(sig1), signature_hash(sig2))

    def test_signature_detects_topology_change(self):
        """增删边应改变签名（签名对结构敏感）。"""
        snn = self._build_snn(20)
        for src, tgt, w in [(5, 6, 0.8), (6, 7, 0.5)]:
            snn.connect(src, tgt, w)
        base = extract_structure_signature(snn, region=(5, 8))
        # 加一条边 → 签名变化
        snn.connect(7, 8, 0.9)
        changed = extract_structure_signature(snn, region=(5, 9))
        self.assertNotEqual(base, changed)

    def test_signature_ignores_core_region(self):
        """核心区（<40）不应被提取（受冻结保护，非探索区）。

        默认 region（不传）跳过核心区。显式 region 时以调用者为准。
        """
        snn = self._build_snn(60)
        # 核心区连边
        snn.connect(3, 5, 0.7)
        snn.connect(5, 8, 0.4)
        # 默认 region（不传）→ 跳过核心区
        sig = extract_structure_signature(snn)
        # 核心区边（3-5）应被排除；5-8 也是核心区（<40）同样排除
        self.assertNotIn("3-5", sig)
        self.assertNotIn("5-8", sig)
        # 探索区边才保留：40+
        snn.connect(40, 41, 0.6)
        sig2 = extract_structure_signature(snn)
        self.assertIn("40-41", sig2)

    def test_signature_includes_weights_quantized(self):
        """权重应量化后包含（避免浮点噪声破坏稳定性）。"""
        snn = self._build_snn(20)
        snn.connect(5, 6, 0.81234)
        sig = extract_structure_signature(snn, region=(5, 7))
        # 量化到 2 位小数
        self.assertIn("0.81", sig)

    def test_signature_empty_region(self):
        """空区域返回空签名（不崩溃）。"""
        snn = self._build_snn(20)
        sig = extract_structure_signature(snn, region=(50, 60))
        self.assertEqual(sig, "")


class TestSignatureSemantics(unittest.TestCase):
    """签名语义标签：拓扑签名 → 概念/技能语义标签。"""

    def test_semantics_from_known_pattern(self):
        """已知放电模式 → 语义标签映射。"""
        # 一个典型的概念放电模式（概念区 220+）
        sig = "220:1.0;221:0.9;222:0.8;230:1.0"
        sem = structure_signature_to_semantics(sig)
        self.assertIsInstance(sem, dict)
        self.assertIn("concepts", sem)
        self.assertIn("structure_hash", sem)

    def test_semantics_has_consolidated_at(self):
        """语义标签含巩固时间戳（时间锚外置）。"""
        sem = structure_signature_to_semantics("5:0.8;6:0.7")
        self.assertIn("consolidated_at", sem)
        self.assertIn("signature_version", sem)
        self.assertEqual(sem["signature_version"], TOPOLOGY_SIGNATURE_VERSION)

    def test_semantics_empty_sig(self):
        """空签名 → 空语义（不崩溃）。"""
        sem = structure_signature_to_semantics("")
        self.assertIsInstance(sem, dict)
        self.assertNotIn("concepts", sem)


if __name__ == "__main__":
    unittest.main()
