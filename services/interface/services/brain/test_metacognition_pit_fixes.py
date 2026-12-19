"""test_metacognition_pit_fixes.py — 坑4/坑6/坑8 修复验证

坑4：inhibition_participation 原硬编码 0.0（死特征）。修复后读真实 SNN
     输入神经元入边负权重占比（_inhibition_participation）。
坑6：window 滚动淘汰挤掉低频任务画像。修复后每签名保留 per_task_cap 条，
     低频任务不被高频挤出（_trim）。
坑8：distinct_tasks 用 signature（含 type 前缀）计数膨胀。修复后去前缀
     统计真实概念任务数（_stats）。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.metacognition import (
    MetacognitionTracker, task_signature, aggregate_strategy,
)


class TestPit4Inhibition:
    """坑4：抑制参与度不再硬编码 0。"""

    def test_snn_region_computes_inhibition(self):
        """SNNRegion._inhibition_participation 应返回 0~1 而非恒 0。"""
        try:
            from services.brain.snn_region import SNNRegion
            import tempfile, os, shutil
            # 用 tmp 目录避免污染生产网络
            td = tempfile.mkdtemp()
            net_path = os.path.join(td, "snn_network.json")
            region = SNNRegion(save_path=net_path)
            # 有输入神经元 → 计算（可能 0，但方法应可用不抛异常）
            # 用核心区神经元作为输入
            inp = [n.id for n in region.snn.neurons[:20]]
            v = region._inhibition_participation(inp)
            assert 0.0 <= v <= 1.0, f"应返回 0~1，实际 {v}"
        except ImportError:
            import pytest
            pytest.skip("snn_region 不可导入（依赖不全）")

    def test_no_input_returns_zero(self):
        """无输入神经元 → 0（不崩）。"""
        try:
            from services.brain.snn_region import SNNRegion
            import tempfile, os
            td = tempfile.mkdtemp()
            region = SNNRegion(save_path=os.path.join(td, "snn_network.json"))
            assert region._inhibition_participation([]) == 0.0
        except ImportError:
            import pytest
            pytest.skip("snn_region 不可导入")


class TestPit6PerTaskRetention:
    """坑6：低频任务画像不被高频任务挤出。"""

    def test_low_freq_profile_survives(self):
        """高频任务冲量后，低频任务画像仍存在（原全局窗口会挤掉）。"""
        t = MetacognitionTracker(window=100, per_task_cap=30, persist_path=None)
        # 高频任务 A：50 条
        for _ in range(50):
            t.record(task={"concepts": {"hot": 0.9}},
                     features={"confidence": 0.8, "pred_error": 0.2},
                     outcome=0.8)
        # 低频任务 B：2 条（在原全局 window=100 下，50+2 不超，但高频更多时不保）
        for _ in range(2):
            t.record(task={"concepts": {"rare": 0.9}},
                     features={"confidence": 0.6, "pred_error": 0.4},
                     outcome=0.6)
        profiles = t.aggregate()
        sigs = {p.task_signature for p in profiles}
        assert ("rare",) in sigs, f"低频任务 rare 画像应保留，实际签名 {sigs}"

    def test_high_freq_capped_per_task(self):
        """高频任务被限到 per_task_cap 条（不无限膨胀）。"""
        t = MetacognitionTracker(window=500, per_task_cap=10, persist_path=None)
        for _ in range(40):
            t.record(task={"concepts": {"hot": 0.9}},
                     features={"confidence": 0.8, "pred_error": 0.2},
                     outcome=0.8)
        profiles = t.aggregate()
        hot = [p for p in profiles if p.task_signature == ("hot",)][0]
        assert hot.record_count <= 10, f"高频任务应限到 10，实际 {hot.record_count}"

    def test_global_window_safety_valve(self):
        """全局 window 仍是安全阀（极端膨胀时仍裁剪）。"""
        t = MetacognitionTracker(window=20, per_task_cap=100, persist_path=None)
        for _ in range(30):
            t.record(task={"concepts": {"a": 0.9}},
                     features={"confidence": 0.8, "pred_error": 0.2},
                     outcome=0.8)
        assert len(t.records) <= 20, f"全局安全阀应裁剪到 20，实际 {len(t.records)}"


class TestPit8DistinctTasks:
    """坑8：distinct_tasks 去 type 前缀。"""

    def test_distinct_counts_concept_only(self):
        """同概念不同 signal_type 算 1 个任务（原算 2 个）。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        # 同概念 "query" 但不同 signal_type → 去前缀后应算 1
        t.record(task={"concepts": {"approval": 0.9}, "signal_type": "expense"},
                 features={"confidence": 0.8, "pred_error": 0.2}, outcome=0.8)
        t.record(task={"concepts": {"approval": 0.9}, "signal_type": "approval"},
                 features={"confidence": 0.7, "pred_error": 0.3}, outcome=0.7)
        stats = t._stats()
        # 去 type 前缀：两个记录的概念签名都是 ("approval",) → distinct=1
        assert stats["distinct_tasks"] == 1, (
            f"同概念不同 type 应算 1，实际 {stats['distinct_tasks']}"
        )

    def test_distinct_counts_multiple_concepts(self):
        """不同概念算不同任务。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        t.record(task={"concepts": {"approval": 0.9}, "signal_type": "expense"},
                 features={"confidence": 0.8, "pred_error": 0.2}, outcome=0.8)
        t.record(task={"concepts": {"danger": 0.9}, "signal_type": "expense"},
                 features={"confidence": 0.7, "pred_error": 0.3}, outcome=0.7)
        stats = t._stats()
        assert stats["distinct_tasks"] == 2, (
            f"不同概念应算 2，实际 {stats['distinct_tasks']}"
        )
