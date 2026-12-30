"""test_orphan_pool.py — 孤岛池索引 / 征用 / 验收 / 释放 单测（2026-12-30）。

不依赖生产网络：用 SNN.create_default() + gap-fill 节点构造最小拓扑。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface"))

from services.brain.snn import SNN, NeuronType  # noqa: E402
from services.brain import orphan_pool as op  # noqa: E402


def _mk_snn():
    """默认核心网络 + 3 个 gap-fill 孤岛 + 1 条 3 跳孤岛链 + 若干空闲中继。"""
    snn = SNN.create_default()
    # gap-fill：add_neuron(511) 把 40..510 填成未登记默认 EXC（不在 registered_at）
    snn.add_neuron(511, NeuronType.EXCITATORY)
    # 孤岛链 500 → 501 → 502 → 503（权重 0.5，step 1/2/1）
    snn.connect(500, 501, weight=0.5, step=1)
    snn.connect(501, 502, weight=0.5, step=2)
    snn.connect(502, 503, weight=0.5, step=1)
    # 2 节点孤岛 510 → 511
    snn.connect(510, 511, weight=0.4, step=3)
    return snn


class TestOrphanPoolIndex(unittest.TestCase):
    def test_small_component_becomes_path(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        self.assertGreater(pool.main_size, 30)
        self.assertEqual(len(pool.paths), 2, [p.to_dict() for p in pool.paths])
        p = [x for x in pool.paths if x.hops == 3][0]
        self.assertEqual(p.nodes, (500, 501, 502, 503))
        self.assertEqual(p.head, 500)
        self.assertEqual(p.tail, 503)
        self.assertEqual(p.step_sum, 4)
        self.assertAlmostEqual(p.gain, 0.125, places=6)
        self.assertEqual(p.status, "free")
        # 空闲中继：未登记 + 无入无出 + EXC
        free = op.free_relay_nodes(snn)
        self.assertIn(505, free)
        self.assertNotIn(500, free)      # 有边
        self.assertNotIn(511, free)      # 已登记
        self.assertNotIn(502, free)      # 有边
        self.assertIn(220, free)         # gap-fill 节点（≥220）在
        self.assertNotIn(40, free)       # <220 是核心/发育区，不征用

    def test_summary_and_cache(self):
        snn = _mk_snn()
        op.reset_cache()
        p1 = op.get_pool(snn, max_comp=8)
        p2 = op.get_pool(snn, max_comp=8)
        self.assertIs(p1, p2)
        s = p1.summary()
        self.assertEqual(s["small_paths"], 2)
        self.assertGreaterEqual(s["isolated"], 1)
        self.assertEqual(s["free"], 2)

    def test_pick_prefers_closest_hops(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        self.assertEqual(pool.pick(need_hops=3).hops, 3)
        self.assertEqual(pool.pick(need_hops=1).hops, 1)


class TestRecruit(unittest.TestCase):
    def test_split_steps(self):
        self.assertEqual(op.split_steps(6, 5), [2, 1, 1, 1, 1])
        self.assertEqual(op.split_steps(5, 5), [1, 1, 1, 1, 1])
        self.assertEqual(op.split_steps(10, 4), [3, 3, 2, 2])
        with self.assertRaises(ValueError):
            op.split_steps(3, 5)
        with self.assertRaises(ValueError):
            op.split_steps(50, 5)

    def test_recruit_normalizes_delay_weight_threshold(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        led = op.RecruitLedger()
        res = op.recruit(snn, need_delay=6, src=20, dst=33, pool=pool,
                         ledger=led, consumer="t")
        self.assertTrue(res["ok"], res)
        rec = res["record"]
        self.assertEqual(rec["status"], "probation")
        # 3 跳路径 + 首尾 2 边 = 5 节，总延迟 6
        self.assertEqual(sum(rec["steps"]), 6)
        self.assertEqual(len(rec["steps"]), 5)
        self.assertEqual(rec["steps"][0], 2)   # 余数给前几节
        # 图上的边
        self.assertIn(501, snn.out_edges[500])
        self.assertIn(33, snn.out_edges[503])
        self.assertIn(500, snn.out_edges[20])
        self.assertAlmostEqual(snn.out_edges[501][502].weight, op.DEFAULT_RELAY_WEIGHT)
        self.assertEqual(snn.out_edges[501][502].step, 1)
        self.assertEqual(snn.out_edges[502][503].step, 1)
        self.assertAlmostEqual(snn.out_edges[503][33].weight, op.DEFAULT_DST_WEIGHT)
        # 中继降阈值 + 登记
        for nid in (500, 501, 502, 503):
            self.assertAlmostEqual(snn.neurons[nid].threshold, op.DEFAULT_RELAY_THRESHOLD)
            self.assertIn(nid, snn._registered_at)
        self.assertEqual(pool.get(rec["comp_id"]).status, "reserved")
        self.assertEqual(len(led.probation()), 1)

    def test_recruit_dry_run_no_mutation(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        before = (len(snn.out_edges[500]), len(snn.out_edges.get(20, {})))
        res = op.recruit(snn, need_delay=6, src=20, dst=33, pool=pool, dry_run=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_delay"], 6)
        self.assertEqual(before, (len(snn.out_edges[500]), len(snn.out_edges.get(20, {}))))
        self.assertNotIn(501, snn.out_edges.get(20, {}))
        self.assertEqual(pool.get(res["path"]["comp_id"]).status, "free")

    def test_recruit_verify_keeps(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        led = op.RecruitLedger()
        res = op.recruit(snn, need_delay=5, src=20, dst=33, pool=pool, ledger=led)
        rec = led.probation()[0]
        self.assertFalse(op.verify(snn, rec, pool))
        snn.neurons[502].fire_count += 1
        self.assertTrue(op.verify(snn, rec, pool))
        self.assertEqual(rec.status, "used")
        self.assertEqual(pool.get(rec.comp_id).status, "used")

    def test_recruit_release_restores(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        led = op.RecruitLedger()
        res = op.recruit(snn, need_delay=6, src=20, dst=33, pool=pool, ledger=led)
        rec = led.probation()[0]
        op.release(snn, rec, pool)
        # 新增边断开
        self.assertNotIn(500, snn.out_edges.get(20, {}))
        self.assertNotIn(33, snn.out_edges.get(503, {}))
        # 路径边还原 (step, weight)
        self.assertEqual(snn.out_edges[500][501].step, 1)
        self.assertEqual(snn.out_edges[501][502].step, 2)
        self.assertAlmostEqual(snn.out_edges[501][502].weight, 0.5)
        # 中继阈值还原、未登记的退回未登记
        for nid in (500, 501, 502, 503):
            self.assertAlmostEqual(snn.neurons[nid].threshold, 1.0)
            self.assertNotIn(nid, snn._registered_at)
        self.assertEqual(pool.get(rec.comp_id).status, "free")
        self.assertEqual(rec.status, "released")

    def test_sweep_releases_after_probation(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        led = op.RecruitLedger()
        op.recruit(snn, need_delay=5, src=20, dst=33, pool=pool, ledger=led)
        out = op.sweep(snn, led, pool, probation_ticks=3)
        self.assertEqual(out["released"], 0)
        self.assertEqual(out["probation"], 1)
        op.sweep(snn, led, pool, probation_ticks=3)
        out = op.sweep(snn, led, pool, probation_ticks=3)
        self.assertEqual(out["released"], 1)
        self.assertEqual(out["probation"], 0)
        self.assertNotIn(500, snn.out_edges.get(20, {}))

    def test_no_free_path_returns_error(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        led = op.RecruitLedger()
        self.assertTrue(op.recruit(snn, need_delay=5, src=20, dst=33,
                                   pool=pool, ledger=led)["ok"])
        self.assertTrue(op.recruit(snn, need_delay=3, src=21, dst=34,
                                   pool=pool, ledger=led)["ok"])
        res = op.recruit(snn, need_delay=5, src=22, dst=35, pool=pool, ledger=led)
        self.assertFalse(res["ok"])

    def test_need_delay_incompatible(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        res = op.recruit(snn, need_delay=2, src=20, dst=33, pool=pool)
        self.assertFalse(res["ok"])


class TestReclaim(unittest.TestCase):
    """存量孤岛回收（reclaim / undo_reclaim）。"""

    def _ledger(self, td):
        return op.RecruitLedger(os.path.join(td, "ledger.json"))

    def test_reclaim_dry_run_no_mutation(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        with tempfile.TemporaryDirectory() as td:
            led = self._ledger(td)
            res = op.reclaim(snn, pool=pool, ledger=led, dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["reclaimed"], 2)
            self.assertEqual(res["edges_removed"], 4)
            self.assertEqual(res["nodes_freed"], 6)
            self.assertEqual(len(led.records()), 0)
        # 图未变
        self.assertIn(501, snn.out_edges)
        self.assertEqual(len(op.build_pool(snn, max_comp=8).paths), 2)
        self.assertEqual(pool.free_paths()[0].status, "free")

    def test_reclaim_disconnects_and_frees_nodes(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        with tempfile.TemporaryDirectory() as td:
            led = self._ledger(td)
            res = op.reclaim(snn, pool=pool, ledger=led, consumer="test")
            self.assertTrue(res["ok"])
            self.assertEqual(res["reclaimed"], 2)
            self.assertEqual(res["skipped"], 0)
            self.assertEqual(res["edges_removed"], 4)
            self.assertEqual(res["nodes_freed"], 6)
            st = led.stats()
            self.assertEqual(st["reclaimed"], 2)
            self.assertEqual(st["total"], 2)
            self.assertTrue(all(r["status"] == "reclaimed" for r in res["records"]))
        for u in (500, 501, 502, 510):
            self.assertEqual(len(snn.out_edges.get(u, {})), 0)
        free = op.free_relay_nodes(snn)
        for nid in (500, 501, 502, 503, 510):
            self.assertIn(nid, free)
        self.assertNotIn(511, free)          # 已登记节点不算空闲中继
        self.assertEqual(len(op.build_pool(snn, max_comp=8).paths), 0)
        for p in pool.paths:
            self.assertEqual(p.status, "used")

    def test_reclaim_only_idle_skips_fired(self):
        snn = _mk_snn()
        snn.neurons[502].fire_count = 3
        pool = op.build_pool(snn, max_comp=8)
        res = op.reclaim(snn, pool=pool, consumer="test")
        self.assertEqual(res["reclaimed"], 1)
        self.assertEqual(res["nodes_freed"], 2)      # 只剩 510→511
        self.assertIn(501, snn.out_edges)            # 3 跳链保留
        res2 = op.reclaim(snn, pool=pool, consumer="test", only_idle=False)
        self.assertEqual(res2["reclaimed"], 1)
        self.assertEqual(res2["nodes_freed"], 4)

    def test_reclaim_max_paths(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        res = op.reclaim(snn, pool=pool, max_paths=1, consumer="test")
        self.assertEqual(res["reclaimed"], 1)
        self.assertEqual(len(op.build_pool(snn, max_comp=8).paths), 1)

    def test_undo_reclaim_restores_edges(self):
        snn = _mk_snn()
        pool = op.build_pool(snn, max_comp=8)
        with tempfile.TemporaryDirectory() as td:
            led = self._ledger(td)
            res = op.reclaim(snn, pool=pool, ledger=led, consumer="test")
            rec = [r for r in led.records() if 501 in r.nodes][0]
            self.assertTrue(op.undo_reclaim(snn, rec, pool=pool))
            self.assertEqual(rec.status, "released")
            self.assertEqual(len(op.build_pool(snn, max_comp=8).paths), 1)
            # 恢复的边保留 step / weight
            conn = snn.out_edges[501][502]
            self.assertEqual(int(conn.step), 2)
            self.assertAlmostEqual(float(conn.weight), 0.5, places=6)
            # 已释放的记录不能再回滚
            self.assertFalse(op.undo_reclaim(snn, rec, pool=pool))
        self.assertEqual(len(res["records"]), 2)


class TestLedger(unittest.TestCase):
    def test_ledger_persist(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "ledger.json")
            led = op.RecruitLedger(path)
            rec = op.RecruitRecord(rid="r1", consumer="c", comp_id=3,
                                   nodes=(1, 2, 3), steps=(1, 1))
            led.add(rec)
            led2 = op.RecruitLedger(path)
            self.assertEqual(len(led2.records()), 1)
            self.assertEqual(led2.records()[0].rid, "r1")
            self.assertEqual(led2.records()[0].nodes, (1, 2, 3))

    def test_reachable_from(self):
        snn = _mk_snn()
        r = op.reachable_from(snn, [500])
        self.assertEqual(r, {500, 501, 502, 503})


if __name__ == "__main__":
    unittest.main()
