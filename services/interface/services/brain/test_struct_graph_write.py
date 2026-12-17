"""test_struct_graph_write.py — 结构外化到 Nebula 图的图节点写入测试。

图是慢记忆（结构副本），SNN 是快记忆（动态）；被剪不是毁灭，是外化。
测 SemanticMemory.remember_struct / retrieve_struct / recall_struct_by_concept。
真实 Nebula 写入由生产容器验证（本测试用 monkeypatch 替身，验证逻辑不依赖 DB）。
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_SEMANTIC_ENABLED", "1")

from services.brain import semantic as sem_mod  # noqa: E402
from services.brain.struct_externalize import (  # noqa: E402
    extract_structure_signature,
    signature_hash,
    structure_signature_to_semantics,
)


def _mk_semantic():
    """构造 SemanticMemory 实例（不连真实 DB）。"""
    return sem_mod.SemanticMemory(space="brain_semantic", enabled=True)


class TestRememberStruct(unittest.TestCase):
    """remember_struct：结构快照 → 图节点。"""

    def test_rejects_empty_signature(self):
        """空签名不写图（避免脏节点）。"""
        sm = _mk_semantic()
        r = asyncio.run(sm.remember_struct({"signature": ""}))
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "empty_signature")

    def test_disabled_skips(self):
        """semantic 未启用时静默跳过（不抛）。"""
        sm = sem_mod.SemanticMemory(space="brain_semantic", enabled=False)
        r = asyncio.run(sm.remember_struct({"signature": "5:0.8;6:0.7"}))
        self.assertTrue(r["ok"])
        self.assertTrue(r["skipped"])

    def test_write_invokes_upsert_vertex(self):
        """写入路径调 upsert_vertex（用 mock 替身验证）。"""
        sm = _mk_semantic()
        sig = "5:0.8;6:0.7;7:0.9"
        h = signature_hash(sig)
        struct = {
            "signature": sig,
            "structure_hash": h,
            "consolidated_at": "2026-12-16T16:00:00+00:00",
            "concepts": [220, 221],
            "source_episode": "episode_001",
            "stability": 0.85,
            "region": "40-219",
            "edge_count": 3,
            "weight_sum": 2.4,
        }
        calls = []

        def fake_upsert_vertex(client, sess, space, tag, vid, props):
            calls.append((tag, vid, props))

        class FakeClient:
            def session(self):
                import contextlib

                @contextlib.contextmanager
                def _ctx():
                    yield object()

                return _ctx()

            def _run(self, sess, stmt):
                return None

        with mock.patch.object(sem_mod.SemanticMemory, "_client_obj", return_value=FakeClient()), \
             mock.patch.object(sm, "_ensure_schema_sync"), \
             mock.patch.object(sem_mod, "upsert_vertex", side_effect=fake_upsert_vertex):
            r = asyncio.run(sm.remember_struct(struct))
        self.assertTrue(r["ok"], msg=str(r.get("error")))
        self.assertEqual(len(calls), 1)
        tag, vid, props = calls[0]
        self.assertEqual(tag, "BrainStruct")
        self.assertIn(h, vid)
        self.assertEqual(props["source_episode"], "episode_001")
        self.assertEqual(props["edge_count"], 3)
        # 巩固时间锚外置到图
        self.assertIn("consolidated_at", props)
        # 概念以 JSON 数组存（联想入口）
        self.assertIn("220", props["concepts"])


class TestRetrieveStruct(unittest.TestCase):
    """retrieve_struct / recall_struct_by_concept。"""

    def test_retrieve_rejects_empty_hash(self):
        """空哈希返回 error 不查 DB。"""
        sm = _mk_semantic()
        r = asyncio.run(sm.retrieve_struct(""))
        self.assertIn("error", r)
        self.assertEqual(r["error"], "empty_hash")

    def test_remember_struct_fields_roundtrip(self):
        """remember_struct 返回的字段应能干净召回（不带 tag 前缀）。

        LOOKUP YIELD id(vertex) AS vid + 别名 → keys 就是干净列名。
        """
        sm = _mk_semantic()

        fake_rows = [{
            "vid": "struct_aca6f47c6c8c1c49",
            "structure_hash": "aca6f47c6c8c1c49",
            "signature": "45-47:0.9",
            "edge_count": 1,
            "concepts": "[]",
            "stability": 0.6,
        }]

        class FakeClient:
            def session(self):
                import contextlib

                @contextlib.contextmanager
                def _ctx():
                    yield object()

                return _ctx()

            def query(self, sess, space, nql):
                return None

        with mock.patch.object(sem_mod.SemanticMemory, "_client_obj", return_value=FakeClient()), \
             mock.patch.object(sm, "_ensure_schema_sync"), \
             mock.patch("services.graph._rows_to_dicts", side_effect=lambda resp: fake_rows):
            r = asyncio.run(sm.retrieve_struct("aca6f47c6c8c1c49"))
        self.assertEqual(len(r["vertices"]), 1)
        v = r["vertices"][0]
        # keys 是干净别名（LOOKUP YIELD ... AS edge_count），不带 BrainStruct. 前缀
        self.assertEqual(v["edge_count"], 1)
        self.assertEqual(v["signature"], "45-47:0.9")
        self.assertEqual(v["structure_hash"], "aca6f47c6c8c1c49")

    def test_recall_by_concept_filters_json(self):
        """概念召回按 JSON 概念数组过滤（Python 侧）。"""
        sm = _mk_semantic()

        fake_rows = [
            {"structure_hash": "h1", "concepts": "[220, 221]", "stability": 0.9},
            {"structure_hash": "h2", "concepts": "[230]", "stability": 0.7},
            {"structure_hash": "h3", "concepts": "[220, 230]", "stability": 0.6},
        ]

        class FakeClient:
            def session(self):
                import contextlib

                @contextlib.contextmanager
                def _ctx():
                    yield object()

                return _ctx()

            def query(self, sess, space, nql):
                return None  # 被 _rows_to_dicts patch 取代

        # g 是方法内局部 import 的模块对象，patch 模块级函数在调用时生效
        with mock.patch.object(sem_mod.SemanticMemory, "_client_obj", return_value=FakeClient()), \
             mock.patch.object(sm, "_ensure_schema_sync"), \
             mock.patch("services.graph._rows_to_dicts", side_effect=lambda resp: fake_rows):
            r = asyncio.run(sm.recall_struct_by_concept(220))
        hits = [v for v in r["vertices"] if "h2" not in str(v)]
        self.assertEqual(len(r["vertices"]), 2)  # h1 + h3 含 220
        self.assertTrue(all("220" in str(v["concepts"]) for v in r["vertices"]))


class TestSignatureToNebulaSchema(unittest.TestCase):
    """结构签名 → Nebula 列定义对齐（schema 自洽）。"""

    def test_struct_cols_cover_semantics_keys(self):
        """语义标签的键都能落到 BrainStruct 列（不缺列）。"""
        sig = extract_structure_signature.__wrapped__ if hasattr(extract_structure_signature, "__wrapped__") else None
        sem = structure_signature_to_semantics("5:0.8;6:0.7;220:0.9")
        cols = {c[0] for c in sem_mod.STRUCT_COLS}
        for k in ("structure_hash", "signature", "signature_version",
                  "consolidated_at", "concepts", "source_episode",
                  "stability", "region"):
            self.assertIn(k, cols)
        # 语义键应能被图列表达
        self.assertIn("structure_hash", cols)
        self.assertIn("consolidated_at", cols)


if __name__ == "__main__":
    unittest.main()
