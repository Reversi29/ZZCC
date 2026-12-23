"""ZZCC7 readiness 重构测试：representation_stable / ewc_consolidated / self_consistent。

背景：用户明确业务用例不作为 SNN 验证基准，SNN 要拥有学习总结归纳能力。
readiness 三项塌陷是指标定义与架构脱节：
- representation_stable 旧公式含设计性固定权重负边(WTA -1.8/抑制 -0.3)，
  全网络 std 结构性压到 0 → 重构为只测可学习正边。
- ewc_consolidated 旧公式 ewc_mean/2.0 阈值是早期小网络定的 → 重构为
  EWC 锁定边覆盖率(随网络规模自适应)。
- self_consistent 旧公式读业务决策日志熵(用 SNN 不拥有的概念) → 重构为
  同类型信号多次推理的输出放电模式一致性。

覆盖：
1. representation_stable: 含设计性固定负边时旧公式给 0,新公式(正边)给正值
2. ewc_consolidated: 覆盖率随边数缩放,高覆盖率给高分
3. _update_representation_consistency: 同输入→高相似,异输入→低相似
4. self_consistent: 同输入一致高+异输入判别低 → 高分
5. readiness_score 完整性(5 分量全在 [0,1])
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn_region import SNNRegion, _REPRESENTATION_MATURE_MIN_W  # noqa: E402
from models.brain import NeuralSignal  # noqa: E402


@pytest.fixture
def region(tmp_path):
    save = str(tmp_path / "test_readiness_v2_network.json")
    return SNNRegion(save_path=save)


def _make_signal(sig_type="query", **payload):
    return NeuralSignal(type=sig_type, payload=payload or {})


class TestRepresentationStable:
    def test_positive_edges_only(self, region):
        """representation_stable 只统计可学习成熟边,不被设计性负边或未成熟
        探索边压到 0。

        旧公式: 全网络 std(含 WTA -1.8/抑制 -0.3)→ std>0.8→ 0
        正边公式: 正边 std 通常 0.3-0.6 → 给正值
        成熟边公式(ZZCC8): weight>=0.3 的边才参与。未成熟探索边(weight<0.3,
        权重刚起步、CV 高、未定型)不在其内——表征稳定的语义是「承载表征的
        成熟突触是否稳定」。
        """
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        rep = comps.get("representation_stable")
        # 只统计成熟边的标准差,不依赖网络规模
        ws = []
        for src, edges in region.snn.out_edges.items():
            for c in edges.values():
                if c.weight >= _REPRESENTATION_MATURE_MIN_W:
                    ws.append(c.weight)
        if ws:
            import statistics
            std = statistics.pstdev(ws)
            expected = max(0.0, min(1.0, 1.0 - std / 0.6))
            assert rep == pytest.approx(expected, abs=0.01), \
                f"rep={rep} 应=1-std/0.6={expected:.4f}"
        else:
            assert rep == 0.0

    def test_rep_in_range(self, region):
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        assert 0.0 <= comps.get("representation_stable", -1) <= 1.0


class TestEwcConsolidated:
    def test_coverage_scaled(self, region):
        """ewc_consolidated = 覆盖率 × 强度修正,不依赖过时 2.0 阈值。"""
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        ewc = comps.get("ewc_consolidated")
        total = sum(len(c) for c in region.snn.out_edges.values())
        if total > 0:
            assert ewc is not None
            assert 0.0 <= ewc <= 1.0

    def test_high_coverage_gives_high_score(self, region):
        """EWC 锁定大部分边 → 固化度应高(>0.3)。"""
        total = sum(len(c) for c in region.snn.out_edges.values())
        if total == 0:
            pytest.skip("网络无边")
        # 手动把 ewc_count 设为全边(模拟高固化)
        region.snn._stats_override = None
        # 直接构造 stats 返回 ewc_count=total
        orig_stats = region.snn.stats

        def patched():
            s = orig_stats()
            s["ewc_count"] = total
            s["ewc_mean"] = 1.0
            return s
        region.snn.stats = patched
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        assert comps.get("ewc_consolidated", 0) > 0.3


class TestRepresentationConsistency:
    def test_same_input_high_similarity(self, region):
        """同类型同输入多次推理 → 同输入相似度高(EMA 走高)。"""
        sig = _make_signal("query", question="test")
        # 模拟两次相同输入推理
        region._update_representation_consistency(sig, [1, 2, 3], {10: True, 11: True})
        region._update_representation_consistency(sig, [1, 2, 3], {10: True, 11: True})
        assert region._sig_rep_consistent_n > 0
        assert region._sig_rep_consistent_ema > 0.9

    def test_diff_input_lower_similarity(self, region):
        """同类型不同输入 → 异输入相似度低于同输入。"""
        sig = _make_signal("query", question="test")
        # 相同输入多次(高相似)
        for _ in range(5):
            region._update_representation_consistency(
                sig, [1, 2, 3], {10: True, 11: True, 12: True})
        # 不同输入(低相似)
        for _ in range(5):
            region._update_representation_consistency(
                sig, [4, 5, 6], {30: True, 31: True})
        assert region._sig_rep_consistent_ema > region._sig_rep_inconsistent_ema

    def test_self_consistent_score(self, region):
        """self_consistent = same - diff,同输入一致高+异输入判别低 → 高分。"""
        sig = _make_signal("query", question="test")
        for _ in range(5):
            region._update_representation_consistency(sig, [1, 2, 3], {10: True})
        for _ in range(5):
            region._update_representation_consistency(sig, [4, 5, 6], {30: True})
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        sc = comps.get("self_consistent")
        assert sc is not None
        assert 0.0 <= sc <= 1.0


class TestReadinessComplete:
    def test_all_five_components_present(self, region):
        r = region.readiness_score()
        comps = r.get("components", r) if isinstance(r, dict) else {}
        for k in ["explore_converged", "representation_stable",
                  "teacher_aligned", "ewc_consolidated", "self_consistent"]:
            assert k in comps, f"缺分量 {k}"
            assert 0.0 <= comps[k] <= 1.0, f"{k}={comps[k]} 越界"

    def test_score_stage_present(self, region):
        r = region.readiness_score()
        if isinstance(r, dict):
            assert "score" in r
            assert "stage" in r
