"""test_cultivate_chain.py — 止血（填充节点不参与概念区探索）+ 培育直线链 单测（2026-12-30）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface"))

from services.brain.snn import SNN, NeuronType  # noqa: E402
from services.brain.development import DevelopmentDriver  # noqa: E402
from services.brain import orphan_pool as op  # noqa: E402


def _mk_snn(n=511):
    """默认核心网络 + gap-fill 填充节点（40..n-1 未登记默认 EXC）。"""
    snn = SNN.create_default()
    snn.add_neuron(n, NeuronType.EXCITATORY)
    return snn


class TestStopGapFill(unittest.TestCase):
    def test_concept_zone_excludes_fill(self):
        snn = _mk_snn()
        dev = DevelopmentDriver(snn)
        zones = dev._dev_zones()
        fill = [nid for nid in zones["concept"] if dev._is_fill(nid)]
        self.assertEqual(fill, [])
        # 登记过的概念神经元仍在
        snn.add_neuron(230, NeuronType.EXCITATORY)
        zones = dev._dev_zones()
        self.assertIn(230, zones["concept"])
        self.assertNotIn(231, zones["concept"])
        # 目标池同样排除填充节点
        targets = dev._concept_targets()
        self.assertIn(230, targets)
        self.assertFalse(any(dev._is_fill(t) for t in targets))
        # 死端计数不把填充节点算进去（只剩 230 与 511 这两个已登记孤立点）
        self.assertEqual(dev._concept_dead_end_count(), 2)

    def test_explore_zone_does_not_wire_fill(self):
        snn = _mk_snn()
        dev = DevelopmentDriver(snn)
        # 概念区只有填充节点 → 不再有「死端优先源」
        before = sum(len(v) for v in snn.out_edges.values())
        created = dev._explore_zone("concept", dev._dev_zones()["concept"], 12)
        self.assertEqual(created, 0)
        self.assertEqual(before, sum(len(v) for v in snn.out_edges.values()))


class TestCultivateChain(unittest.TestCase):
    def _dev(self, snn, **kw):
        params = {
            "cultivate_max_chains": 1,
            "cultivate_goal_prob": 0.0,
            "cultivate_hops_min": 4,
            "cultivate_hops_max": 4,
            "cultivate_probation_ticks": 2,
        }
        params.update(kw)
        dev = DevelopmentDriver(snn, params)
        snn._actual_firing_exc = {25}      # 种子：隐藏层 25（推理真放电过）
        return dev

    def test_grows_one_hop_per_tick_into_straight_chain(self):
        snn = _mk_snn()
        dev = self._dev(snn)
        self.assertEqual(dev._cultivate_chains(), 1)
        ch = list(dev._chains.values())[0]
        self.assertEqual(len(ch["nodes"]), 2)        # 每轮只长 1 节
        self.assertEqual(ch["nodes"][0], 25)
        self.assertEqual(ch["status"], "growing")
        for _ in range(3):
            dev._cultivate_chains()
        ch = list(dev._chains.values())[0]
        self.assertEqual(len(ch["nodes"]), 5)
        self.assertEqual(ch["status"], "probation")
        nodes = ch["nodes"]
        # 线性链：内部节点 in=out=1、权重 1.2、阈值 0.6、步长=计划（等步长均摊）
        for i in range(1, len(nodes) - 1):
            self.assertEqual(len(snn.out_edges[nodes[i]]), 1)
            self.assertEqual(len(snn.in_edges[nodes[i]]), 1)
        for i, (a, b) in enumerate(zip(nodes, nodes[1:])):
            conn = snn.out_edges[a][b]
            self.assertAlmostEqual(conn.weight, 1.2)
            self.assertEqual(conn.step, ch["steps"][i])
            self.assertEqual(conn.provenance, "cultivate:chain")
            self.assertAlmostEqual(snn.neurons[b].threshold, 0.6)
            self.assertIn(b, snn._registered_at)
        self.assertEqual(sum(ch["steps"]), ch["delay"])
        self.assertLessEqual(ch["delay"], 10)

    def test_probation_releases_without_fire(self):
        snn = _mk_snn()
        dev = self._dev(snn)
        for _ in range(4):
            dev._cultivate_chains()
        ch = list(dev._chains.values())[0]
        relays = list(ch["nodes"][1:])
        dev._cultivate_chains()        # ticks 1
        self.assertEqual(len(dev._chains), 1)
        dev._cultivate_chains()        # ticks 2 → release
        self.assertEqual(len(dev._chains), 0)
        self.assertEqual(dev._chain_stats["released"], 1)
        for nid in relays:
            self.assertAlmostEqual(snn.neurons[nid].threshold, 1.0)
            self.assertNotIn(nid, snn._registered_at)
        # 链边已断（节点回到孤立）
        self.assertFalse(snn.out_edges.get(relays[-1]))
        # 节点重新可被培育/征用取用
        free = op.free_relay_nodes(snn)
        self.assertIn(relays[0], free)

    def test_probation_matures_on_fire(self):
        snn = _mk_snn()
        dev = self._dev(snn)
        for _ in range(4):
            dev._cultivate_chains()
        ch = list(dev._chains.values())[0]
        relay = ch["nodes"][2]
        snn.neurons[relay].fire_count += 1
        dev._cultivate_chains()
        self.assertEqual(len(dev._chains), 0)
        self.assertEqual(dev._chain_stats["matured"], 1)
        self.assertEqual(dev._chain_history[-1]["status"], "matured")
        self.assertEqual(dev._chain_history[-1]["fired"], [relay])
        # 留用：边还在、中继仍是登记态
        self.assertIn(relay, snn._registered_at)

    def test_goal_edge_is_subthreshold(self):
        snn = _mk_snn()
        dev = self._dev(snn, cultivate_goal_prob=1.0, cultivate_hops_min=3,
                        cultivate_hops_max=3)
        for _ in range(3):
            dev._cultivate_chains()
        ch = list(dev._chains.values())[0]
        self.assertIsNotNone(ch["goal"])
        conn = snn.out_edges[ch["head"]][ch["goal"]]
        self.assertAlmostEqual(conn.weight, 0.9)
        self.assertEqual(conn.step, 1)
        self.assertEqual(ch["status"], "probation")

    def test_evolve_steps_skips_cultivated_edges(self):
        snn = _mk_snn()
        dev = self._dev(snn)
        for _ in range(4):
            dev._cultivate_chains()
        ch = list(dev._chains.values())[0]
        nodes = ch["nodes"]
        before = [(snn.out_edges[a][b].step, snn.out_edges[a][b].weight)
                  for a, b in zip(nodes, nodes[1:])]
        dev._evolve_steps(time=100)
        after = [(snn.out_edges[a][b].step, snn.out_edges[a][b].weight)
                 for a, b in zip(nodes, nodes[1:])]
        self.assertEqual(before, after)

    def test_status_exposes_chains(self):
        snn = _mk_snn()
        dev = self._dev(snn)
        dev._cultivate_chains()
        st = dev.status()
        self.assertEqual(st["chains"]["active"], 1)
        self.assertEqual(st["chains"]["started"], 1)


if __name__ == "__main__":
    unittest.main()
