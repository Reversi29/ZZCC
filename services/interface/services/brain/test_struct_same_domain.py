"""test_struct_same_domain.py — 概念同域判定（树边误判优化）。

验证 classify_struct_edge 纯函数：
1. 同域 + 共享≥2 → STRUCT_TREE（树边）
2. 异域 + 共享≥2 → STRUCT_LINK（跨树联想，置信度衰减 0.5）
3. 同域 + 共享1 → STRUCT_LINK
4. 异域 + 共享1 → STRUCT_LINK（衰减）
5. 共享0 → 无边
"""
import os
import sys
import unittest

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface")))

from services.brain import semantic as sem  # noqa: E402


class TestClassifyStructEdge(unittest.TestCase):
    def test_same_domain_high_share_tree(self):
        """同域 + 共享≥2 → 树边。"""
        et, conf = sem.classify_struct_edge(2, True, 6)
        self.assertEqual(et, sem.STRUCT_TREE_EDGE)
        self.assertGreater(conf, 0)

    def test_cross_domain_high_share_link(self):
        """异域 + 共享≥2 → 跨树联想（非树边！），置信度衰减。"""
        et, conf = sem.classify_struct_edge(2, False, 6)
        self.assertEqual(et, sem.STRUCT_LINK_EDGE)  # 不是树边
        self.assertLess(conf, 0.4)  # 2/6*0.5=0.167

    def test_same_domain_low_share_link(self):
        """同域 + 共享1 → 跨树边（不足阈值）。"""
        et, conf = sem.classify_struct_edge(1, True, 6)
        self.assertEqual(et, sem.STRUCT_LINK_EDGE)

    def test_cross_domain_low_share_link(self):
        """异域 + 共享1 → 跨树边（衰减）。"""
        et, conf = sem.classify_struct_edge(1, False, 6)
        self.assertEqual(et, sem.STRUCT_LINK_EDGE)

    def test_no_share_no_edge(self):
        """共享0 → 无边。"""
        et, conf = sem.classify_struct_edge(0, True, 6)
        self.assertIsNone(et)
        self.assertEqual(conf, 0.0)

    def test_same_domain_decay_half(self):
        """异域联想置信度 = 同域一半。"""
        et_same, conf_same = sem.classify_struct_edge(2, True, 6)
        et_cross, conf_cross = sem.classify_struct_edge(2, False, 6)
        self.assertEqual(et_same, sem.STRUCT_TREE_EDGE)
        self.assertAlmostEqual(conf_cross, round(conf_same * 0.5, 4))


class TestParseConcepts(unittest.TestCase):
    def test_json_string(self):
        self.assertEqual(sem._parse_concepts('[220, 221]'), [220, 221])

    def test_list(self):
        self.assertEqual(sem._parse_concepts([220, 221]), [220, 221])

    def test_bad(self):
        self.assertEqual(sem._parse_concepts('not json'), [])
        self.assertEqual(sem._parse_concepts(None), [])


if __name__ == "__main__":
    unittest.main()
