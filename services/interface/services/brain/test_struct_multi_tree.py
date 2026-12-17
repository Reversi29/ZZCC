"""test_struct_multi_tree.py — 多树 + 跨树边 + 权重精排（缺口 4）。

验证：
1. 共享神经元多的结构 → STRUCT_TREE 树边（父子）
2. 共享神经元少但 >0 → STRUCT_LINK 跨树联想边
3. 无共享 → 无边
4. recall_structs_tree BFS 下探 + 跨树扩展
5. 去重 + 按 stability 降序
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface")))

from services.brain import semantic as sem  # noqa: E402


def _struct(signature, concepts=None, stability=0.8, h=None):
    return {
        "signature": signature,
        "structure_hash": h or ("h_" + signature.replace(";", "_")[:12]),
        "consolidated_at": "2026-12-17T12:00:00",
        "concepts": concepts or [],
        "source_episode": "test",
        "stability": stability,
        "region": "test",
        "edge_count": 1,
        "weight_sum": 0.5,
    }


class TestStructTreeEdgeDecide(unittest.TestCase):
    """树边/跨树边判定逻辑。"""

    def _shares(self, a, b):
        """两签名共享神经元数。"""
        from services.brain.struct_externalize import signature_source_neurons
        sa, sb = set(), set()
        for src, tgt, _w in signature_source_neurons(a):
            sa.add(src); sa.add(tgt)
        for src, tgt, _w in signature_source_neurons(b):
            sb.add(src); sb.add(tgt)
        return len(sa & sb)

    def test_tree_edge_threshold(self):
        """共享 ≥ 2 → 树边。"""
        s = self._shares("10-20:0.9;21-22:0.8", "10-20:0.9;21-22:0.8")
        self.assertGreaterEqual(s, sem.STRUCT_TREE_SHARE_MIN)
        s2 = self._shares("10-20:0.9", "10-20:0.9;30-31:0.7")
        self.assertGreaterEqual(s2, sem.STRUCT_TREE_SHARE_MIN)

    def test_link_edge_threshold(self):
        """共享 1 → 跨树联想边。"""
        s = self._shares("10-20:0.9", "21-22:0.8")
        self.assertEqual(s, 0)  # 无共享
        s2 = self._shares("10-20:0.9", "10-30:0.8")
        self.assertEqual(s2, 1)  # 共享 10
        self.assertGreater(s2, 0)
        self.assertLess(s2, sem.STRUCT_TREE_SHARE_MIN)

    def test_edge_types_registered(self):
        """新边类型名已定义。"""
        self.assertEqual(sem.STRUCT_TREE_EDGE, "STRUCT_TREE")
        self.assertEqual(sem.STRUCT_LINK_EDGE, "STRUCT_LINK")
        self.assertGreaterEqual(sem.STRUCT_TREE_SHARE_MIN, 2)
        self.assertGreaterEqual(sem.STRUCT_LINK_SHARE_MIN, 1)


class TestRecallStructsTree(unittest.TestCase):
    """多树召回。"""

    def test_disabled_returns_empty(self):
        sm = sem.SemanticMemory()
        sm.enabled = False
        import asyncio
        r = asyncio.run(sm.recall_structs_tree([220], limit=5))
        self.assertFalse(r["enabled"])

    def test_empty_concepts_returns_empty(self):
        sm = sem.SemanticMemory()
        import asyncio
        r = asyncio.run(sm.recall_structs_tree([], limit=5))
        self.assertEqual(r["vertices"], [])
        self.assertEqual(r["root_vids"], [])

    def test_tree_sync_dedupe_and_sort(self):
        """_recall_structs_tree_sync 去重 + stability 排序（mock 图）。"""
        sm = sem.SemanticMemory()
        import asyncio

        # 构造两棵概念树 + 跨树共享
        low = _struct("10-20:0.9", concepts=[220], stability=0.4, h="h_low")
        high = _struct("30-40:0.9", concepts=[221], stability=0.9, h="h_high")

        fake_rows_by_concept = {
            220: [{"vid": "struct_low", "structure_hash": "h_low",
                    "signature": "10-20:0.9", "stability": 0.4,
                    "concepts": json.dumps([220])}],
            221: [{"vid": "struct_high", "structure_hash": "h_high",
                    "signature": "30-40:0.9", "stability": 0.9,
                    "concepts": json.dumps([221])}],
        }

        def fake_concept_sync(cnid, limit):
            return {"vertices": fake_rows_by_concept.get(int(cnid), []), "edges": []}

        def fake_fetch_vertex(client, sess, space, vid):
            # 跨树边召回后展开的新顶点
            if vid == "struct_linked":
                return [{"vid": "struct_linked", "structure_hash": "h_linked",
                        "signature": "10-50:0.9", "stability": 0.7,
                        "concepts": json.dumps([222])}]
            return []

        def fake_query(sess, space, nql):
            return _Resp(_FakeGraph().parse(nql))

        with mock.patch.object(sm, "_recall_struct_by_concept_sync", fake_concept_sync), \
             mock.patch.object(sm, "_client_obj") as mo, \
             mock.patch("services.graph.fetch_vertex", fake_fetch_vertex):
            mo.return_value = _FakeClient()
            out = asyncio.run(sm.recall_structs_tree([220], limit=10, tree_depth=1))

        self.assertIn("vertices", out)
        self.assertIn("edges", out)
        self.assertIn("root_vids", out)
        # 根 vid 应含 struct_low
        self.assertIn("struct_low", out["root_vids"])
        # stability 降序
        stabs = [float(v.get("stability") or 0) for v in out["vertices"]]
        self.assertEqual(stabs, sorted(stabs, reverse=True))


class _Resp:
    """模拟 Nebula 查询响应。"""
    def __init__(self, rows):
        self._rows = rows

    def is_succeeded(self):
        return True

    def get_size(self):
        return len(self._rows)

    def get_value(self, i):
        return self._rows[i]


class _FakeGraph:
    """解析 nql，返回边行（模拟 STRUCT_LINK 跨树边）。"""
    def parse(self, nql):
        if "STRUCT_LINK" in nql and "struct_low" in nql:
            return [{"src": "struct_low", "dst": "struct_linked",
                      "edge": {"confidence": 0.5}}]
        return []


class _FakeClient:
    def __init__(self):
        self._data = {}

    def query(self, sess, space, nql):
        return _Resp(_FakeGraph().parse(nql))

    def session(self):
        return _FakeSession()


class _FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


if __name__ == "__main__":
    unittest.main()
