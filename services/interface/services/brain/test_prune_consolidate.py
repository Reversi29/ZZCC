"""test_prune_consolidate.py — sleep_prune 结构外化闭环测试。

睡眠记忆整理：sleep_prune 修剪后，被剪结构外化为图签名。
验证：
1. sleep_prune 返回 pruned_signatures 列表
2. 有被剪边时签名非空且稳定
3. 无被剪边时签名为空
4. pruned_subnet_signature 对比正确提取被剪边
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface")))

from services.brain import snn_region as sr  # noqa: E402
from services.brain.struct_externalize import (  # noqa: E402
    edges_to_signature,
    pruned_subnet_signature,
    signature_hash,
)


def _mk_region():
    """构造最小 SNNRegion（不连生产网络）。"""
    return sr.SNNRegion(save_path=None)


class TestPrunedSubnetSignature(unittest.TestCase):
    """pruned_subnet_signature：修剪前后对比提取被剪边。"""

    def test_no_prune_returns_empty(self):
        """无被剪边 → 空签名 + 空列表。"""
        before = {5: {6: 0.8}, 6: {7: 0.5}}
        after = {5: {6: 0.8}, 6: {7: 0.5}}
        sig, edges = pruned_subnet_signature(before, after)
        self.assertEqual(sig, "")
        self.assertEqual(edges, [])

    def test_prune_detects_removed_edge(self):
        """被剪边（after 无）→ 签名含该边。"""
        before = {5: {6: 0.8, 8: 0.9}, 6: {7: 0.5}}
        after = {5: {6: 0.8}, 6: {7: 0.5}}
        sig, edges = pruned_subnet_signature(before, after)
        self.assertIn("5-8:0.9", sig)
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0], (5, 8, 0.9))

    def test_prune_detects_weight_drop(self):
        """权重跌破阈值（<0.001）视作剪掉。"""
        before = {5: {6: 0.8, 8: 0.05}}
        after = {5: {6: 0.8, 8: 0.0}}  # 8 权重归零
        sig, edges = pruned_subnet_signature(before, after)
        # 权重量化到 2 位：0.05 保留
        self.assertIn("5-8:0.05", sig)
        self.assertEqual(len(edges), 1)

    def test_signature_stable_and_hashable(self):
        """同一被剪边 → 稳定签名 + 可哈希（跨会话可比对）。"""
        before = {5: {6: 0.8, 8: 0.9}, 6: {7: 0.5}}
        after = {5: {6: 0.8}, 6: {7: 0.5}}
        sig1, _ = pruned_subnet_signature(before, after)
        sig2, _ = pruned_subnet_signature(before, after)
        self.assertEqual(sig1, sig2)
        self.assertEqual(signature_hash(sig1), signature_hash(sig2))


class TestSleepPruneSignatures(unittest.TestCase):
    """sleep_prune 返回 pruned_signatures（真实 SNNRegion 验证）。"""

    def test_sleep_prune_returns_signatures_field(self):
        """sleep_prune 总是返回 pruned_signatures 字段（即使无修剪）。"""
        region = _mk_region()
        with mock.patch.object(region, "_auto_save"):
            result = region.sleep_prune()
        self.assertIn("pruned_signatures", result)

    def test_pruned_subnet_signature_helper(self):
        """_pruned_subnet_signature 提取被剪边（真实 snn.out_edges）。

        模拟：before 有边，after 边消失 → 签名非空。
        """
        region = _mk_region()
        # 真实 snn 结构：out_edges[src][tgt] = Connection（与生产路径一致）
        from services.brain.snn import Connection

        before = {45: {46: Connection(source=45, target=46, weight=0.8),
                        47: Connection(source=45, target=47, weight=0.9)}}
        after_edges = {45: {46: Connection(source=45, target=46, weight=0.8)},
                        46: {}}
        sig = region._pruned_subnet_signature(before, after_edges)
        self.assertIn("45-47:0.9", sig)

    def test_pruned_subnet_signature_no_change(self):
        """无变化 → 空签名。"""
        region = _mk_region()
        from services.brain.snn import Connection

        c46 = Connection(source=45, target=46, weight=0.8)
        before = {45: {46: 0.8}}
        after_edges = {45: {46: c46}}
        sig = region._pruned_subnet_signature(before, after_edges)
        self.assertEqual(sig, "")


if __name__ == "__main__":
    unittest.main()
