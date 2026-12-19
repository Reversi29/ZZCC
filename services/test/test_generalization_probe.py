"""test_generalization_probe.py — SNN 泛化探针（记忆 vs 泛化判据）。

背景（2026-12-19 grokking 讨论）：
    snn_health 的判据全是结构层（权重饱和比/死亡比/漂移），
    测不出「拟合好 ≠ 泛化」。grokking 的核心警告是：
    训练分布上验证归零 ≠ 学到规则。

    本探针用**训练时从未共现的概念组合**探测泛化：
    - 记忆表：新组合的响应与成分响应无系统关联（随机构造）
    - 泛化（算法表示）：新组合的响应 ≈ 成分响应的线性组合（可组合性）

    不碰生产容器、不污染推理路径——纯静态结构测量
    （检查是否存在「概念组合 → 输出」的结构通路可支撑泛化）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from types import SimpleNamespace

from services.brain.generalization_probe import (
    GeneralizationProbe,
    generalization_health,
    pair_cooccurrence_count,
    is_linearly_composable,
)
from services.brain.snn import SNN


class _FakeRegistry:
    """假概念注册表（供 generalization_health 读取语义概念槽）。"""

    def __init__(self, slots):
        self._slots = slots

    def all_concepts(self):
        return dict(self._slots)


class _FakeRegion:
    """假 region：只暴露 generalization_health 需要的接口。"""

    def __init__(self, snn=None, slots=None):
        self.snn = snn or SNN.create_default()
        self.concept_registry = _FakeRegistry(slots or {})


def _mk_net(concept_slots, edges=None):
    """构造最小网络 dict（供探针读取，不实例化 SNN）。"""
    return {
        "num_neurons": 300,
        "neurons": [{"id": i} for i in range(300)],
        "edges": edges or [],
        "concept_slots": concept_slots,
    }


class TestPairCooccurrence:
    def test_no_cooccurrence(self):
        """无共现记录时返回 0。"""
        assert pair_cooccurrence_count({"a", "b"}, {}) == 0

    def test_cooccurrence_counted(self):
        """共现次数正确统计。"""
        counts = {("a", "b"): 5, ("c", "d"): 2}
        assert pair_cooccurrence_count({"a", "b"}, counts) == 5
        assert pair_cooccurrence_count({"b", "a"}, counts) == 5  # 无序对

    # 三元组：所有两两对的共现次数之和
    def test_triple_includes_pairs(self):
        """三元组的所有两两对都计入（含 0 次对）。"""
        counts = {("a", "b"): 3, ("a", "c"): 1, ("b", "c"): 0}
        # 三元组的未共现对 (b,c) 记 0
        total = pair_cooccurrence_count({"a", "b", "c"}, counts)
        assert total == 4, f"应累加所有对: 3+1+0=4, 得 {total}"


class TestLinearComposability:
    def test_perfectly_composable(self):
        """组合响应等于成分响应之和 → 完全可组合（泛化）。"""
        parts = {"a": 0.5, "b": 0.3}
        combo = {"combo": 0.8}  # 0.5+0.3
        assert is_linearly_composable(combo, parts, tolerance=0.05)

    def test_memorized_combo(self):
        """组合响应与成分无关（记忆表特征）→ 不可组合。"""
        parts = {"a": 0.5, "b": 0.3}
        combo = {"combo": 0.99}  # 远超成分之和
        assert not is_linearly_composable(combo, parts, tolerance=0.05)

    def test_empty_parts(self):
        """无成分时返回 False（无法判断）。"""
        assert not is_linearly_composable({"combo": 0.5}, {})


class TestGeneralizationProbe:
    def test_probe_reads_concept_slots(self):
        """探针能从网络读取概念槽。"""
        slots = {"danger": 220, "approval": 221}
        net = _mk_net(slots)
        probe = GeneralizationProbe(net)
        assert probe.num_concepts == 2
        assert "danger" in probe.concepts

    def test_detects_no_combination_path(self):
        """概念槽无出边到输出层 → 无可组合通路（泛化缺失）。"""
        # 概念槽 220/221 无任何出边
        net = _mk_net({"danger": 220, "approval": 221}, edges=[])
        probe = GeneralizationProbe(net)
        report = probe.evaluate()
        assert report["concepts_without_output_path"] == 2, \
            f"两个概念均无输出通路，应报 2: {report}"

    def test_detects_combination_path(self):
        """概念槽有出边到输出层 → 有可组合通路。"""
        edges = [
            {"source": 220, "target": 32, "weight": 0.8},  # danger → 输出32
            {"source": 221, "target": 32, "weight": 0.6},  # approval → 输出32
        ]
        net = _mk_net({"danger": 220, "approval": 221}, edges=edges)
        probe = GeneralizationProbe(net)
        report = probe.evaluate()
        # 两个概念都有输出通路
        assert report["concepts_without_output_path"] == 0, f"{report}"
        # 共享同一输出 → 存在组合可能
        assert report["composable_concepts"] >= 1, f"{report}"


class TestGeneralizationHealth:
    """动态 grokking 判据（副本探针，零污染）。"""

    def test_returns_verdict_on_fake_region(self):
        """在假 region 上能返回完整报告结构。"""
        region = _FakeRegion(slots={"danger": 220, "approval": 221})
        h = generalization_health(region, reps=1)
        assert "verdict" in h
        assert "memorized_ratio" in h
        assert "pairs_tested" in h
        assert "healthy" in h

    def test_zero_pairs_no_crash(self):
        """无语义概念槽时优雅降级，不崩。"""
        region = _FakeRegion(slots={})
        h = generalization_health(region, reps=1)
        assert h["healthy"] is True
        assert h["verdict"] in ("unknown", "generalizing", "memorizing", "mixed")

    def test_copy_never_mutates_original(self):
        """副本探针不污染原 region 的 SNN。"""
        region = _FakeRegion(slots={"danger": 220, "approval": 221})
        before = region.snn.to_dict()["num_neurons"]
        generalization_health(region, reps=1)
        after = region.snn.to_dict()["num_neurons"]
        assert before == after

    def test_exception_returns_safe(self):
        """异常时返回安全默认（不阻塞护栏）。"""
        class _Broken:
            pass
        h = generalization_health(_Broken(), reps=1)
        assert h["healthy"] is True
        assert h["verdict"] == "unknown"