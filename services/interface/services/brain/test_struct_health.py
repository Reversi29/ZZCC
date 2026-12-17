"""test_struct_health.py — 图记忆结构健康监测端点。

验证 SemanticMemory.struct_health：
1. disabled 时返回 enabled=False 且不抛异常
2. 空概念下不崩（无 Nebula 环境时降级）
3. 返回字段完整（struct_nodes/tree_edges/link_edges/writes/retrieves/recent_vids）
"""
import os
import unittest

from services.brain import semantic as sem


class TestStructHealth(unittest.TestCase):
    def test_disabled_returns_enabled_false(self):
        """disabled 时返回 enabled=False，不抛异常。"""
        mem = sem.SemanticMemory(enabled=False)
        out = mem.struct_health()
        self.assertFalse(out["enabled"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["struct_nodes"], 0)

    def test_disabled_no_exception(self):
        """disabled 不访问 Nebula，无异常。"""
        mem = sem.SemanticMemory(enabled=False)
        out = mem.struct_health()
        self.assertIn(out["last_error"], (None, ""))

    def test_enabled_requires_client(self):
        """enabled 但 client 未初始化 → 降级不抛异常（部署监测安全）。"""
        mem = sem.SemanticMemory(enabled=True)
        # 不设 _client，直接调：应捕获异常返回 ok=False
        out = mem.struct_health()
        self.assertFalse(out["ok"])
        self.assertTrue(out["errors"] >= 0)

    def test_fields_complete(self):
        """返回字段完整（部署监测必需）。"""
        mem = sem.SemanticMemory(enabled=False)
        out = mem.struct_health()
        for field in ("struct_nodes", "tree_edges", "link_edges",
                     "writes", "retrieves", "errors", "recent_vids",
                     "last_write_at", "last_retrieve_at", "ok"):
            self.assertIn(field, out)


if __name__ == "__main__":
    unittest.main()
