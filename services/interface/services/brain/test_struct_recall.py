"""test_struct_recall.py — 两段式检索第三步：图召回结构候选 → 先验注入。

验证：
1. signature_source_neurons 往返（签名 → 源神经元 → 重新签名一致）
2. _recall_struct_priors 开关关闭时返回 []（不查图）
3. _recall_struct_priors 开关开启时从图召回结构还原源神经元
4. 概念映射失败时优雅降级
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface")))

from services.brain import snn_region as sr  # noqa: E402
from services.brain.struct_externalize import (  # noqa: E402
    edges_to_signature,
    signature_source_neurons,
)


def _mk_region():
    return sr.SNNRegion(save_path=None)


class TestSignatureSourceNeurons(unittest.TestCase):
    """signature_source_neurons：签名 ↔ 源神经元往返。"""

    def test_roundtrip(self):
        """签名 → 源神经元 → 重新签名应一致。"""
        edges = [(45, 46, 0.8), (46, 47, 0.5), (48, 49, 0.3)]
        sig = edges_to_signature(edges)
        restored = signature_source_neurons(sig)
        self.assertEqual(restored, [(45, 46, 0.8), (46, 47, 0.5), (48, 49, 0.3)])
        # 往返稳定
        self.assertEqual(edges_to_signature(restored), sig)

    def test_empty(self):
        """空签名 → 空列表。"""
        self.assertEqual(signature_source_neurons(""), [])
        self.assertEqual(signature_source_neurons(None), [])

    def test_malformed_tolerated(self):
        """畸形片段被跳过，不抛异常。"""
        out = signature_source_neurons("5-8:0.9;junk;12-13;bad-xx:1.0")
        # 只有 "5-8:0.9" 合法
        self.assertEqual(out, [(5, 8, 0.9)])


class TestRecallStructPriors(unittest.TestCase):
    """_recall_struct_priors：图召回结构候选 → 先验注入。"""

    def test_disabled_returns_empty(self):
        """开关关闭（默认）→ 空列表，不查图。"""
        region = _mk_region()
        region._struct_recall_enabled = False
        from models.brain import NeuralSignal

        sig = NeuralSignal(type="text", payload={"text": "今天天气怎么样"}, urgency=20)
        out = asyncio.run(region._recall_struct_priors(sig))
        self.assertEqual(out, [])

    def test_enabled_recalls_and_restores(self):
        """开关开启 + 图返回候选 → 还原源神经元为先验。"""
        region = _mk_region()
        region._struct_recall_enabled = True
        from models.brain import NeuralSignal

        sig = NeuralSignal(type="text", payload={"text": "今天天气怎么样"}, urgency=20)

        # 概念映射：mock _text_to_concepts + concept_registry
        fake_concepts = {"query_weather": 0.75, "query": 0.7}
        fake_nid = {"query_weather": 220, "query": 221}
        with mock.patch("services.brain.cognitive_coder._text_to_concepts",
                        side_effect=lambda t: fake_concepts), \
             mock.patch.object(region.concept_registry, "get",
                               side_effect=lambda n: fake_nid.get(n)), \
             mock.patch("services.brain.semantic.semantic_memory") as mock_mem:
            # 图返回一个候选结构
            fake_vertex = {
                "structure_hash": "h001",
                "signature": "220-45:0.9;221-46:0.8",
            }
            mock_mem.recall_struct_by_concept = mock.AsyncMock(
                return_value={"vertices": [fake_vertex], "edges": []}
            )
            out = asyncio.run(region._recall_struct_priors(sig))

        # 候选结构签名还原出源神经元 220/221
        self.assertIn(220, [n for n, _w in out])
        self.assertIn(221, [n for n, _w in out])

    def test_no_concept_returns_empty(self):
        """无概念（无法映射）→ 空列表。"""
        region = _mk_region()
        region._struct_recall_enabled = True
        from models.brain import NeuralSignal

        sig = NeuralSignal(type="text", payload={"text": "啊"}, urgency=20)
        with mock.patch("services.brain.cognitive_coder._text_to_concepts",
                        side_effect=lambda t: {}):
            out = asyncio.run(region._recall_struct_priors(sig))
        self.assertEqual(out, [])

    def test_enabled_registers_open_set_concept(self):
        """开放集概念（apple）经 _ensure_concept_channel 注册，不因只读 get 失败。"""
        region = _mk_region()
        region._struct_recall_enabled = True
        from models.brain import NeuralSignal

        sig = NeuralSignal(type="text", payload={"text": "苹果"}, urgency=20)
        fake_concepts = {"apple": 0.9}
        fake_nid = {"apple": 303}
        with mock.patch("services.brain.cognitive_coder._text_to_concepts",
                        side_effect=lambda t: fake_concepts), \
             mock.patch.object(region.concept_registry, "get",
                               side_effect=lambda n: fake_nid.get(n)), \
             mock.patch.object(region, "_ensure_concept_channel",
                               side_effect=lambda n: fake_nid.get(n)), \
             mock.patch("services.brain.semantic.semantic_memory") as mock_mem:
            mock_mem.recall_struct_by_concept = mock.AsyncMock(
                return_value={"vertices": [], "edges": []}
            )
            out = asyncio.run(region._recall_struct_priors(sig))
        self.assertEqual(out, [])  # 无候选结构，返回空，但概念已尝试注册

    def test_business_scope_granted_when_graph_has_concept(self):
        """业务拦截放行：图有概念结构知识 → 放行推理。"""
        region = _mk_region()
        region._struct_recall_enabled = True
        from services.brain.cognitive_coder import _text_to_concepts

        # 直接测 _struct_graph_has_concept
        fake_concepts = {"apple": 0.9}
        with mock.patch("services.brain.cognitive_coder._text_to_concepts",
                        side_effect=lambda t: fake_concepts), \
             mock.patch.object(region, "_ensure_concept_channel",
                               side_effect=lambda n: 303), \
             mock.patch("services.brain.semantic.semantic_memory") as mock_mem:
            mock_mem.recall_struct_by_concept = mock.AsyncMock(
                return_value={"vertices": [{"structure_hash": "h001"}], "edges": []}
            )
            granted = asyncio.run(region._struct_graph_has_concept("苹果"))
        self.assertTrue(granted)

    def test_business_scope_blocked_when_no_graph_knowledge(self):
        """业务拦截不放行：图无概念知识 → 仍拦截。"""
        region = _mk_region()
        region._struct_recall_enabled = True

        fake_concepts = {"apple": 0.9}
        with mock.patch("services.brain.cognitive_coder._text_to_concepts",
                        side_effect=lambda t: fake_concepts), \
             mock.patch.object(region, "_ensure_concept_channel",
                               side_effect=lambda n: 303), \
             mock.patch("services.brain.semantic.semantic_memory") as mock_mem:
            mock_mem.recall_struct_by_concept = mock.AsyncMock(
                return_value={"vertices": [], "edges": []}
            )
            granted = asyncio.run(region._struct_graph_has_concept("苹果"))
        self.assertFalse(granted)


if __name__ == "__main__":
    unittest.main()
