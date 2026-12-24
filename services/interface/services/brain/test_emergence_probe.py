"""test_emergence_probe.py — 涌现指标探针（EI + 临界性）测试。

验证：
1. compute_criticality 在空历史下优雅降级（不抛）
2. compute_ei 在空网络下优雅降级（不抛）
3. 注入放电后能算出非零临界性 + EI
4. emergence_health 组合评分在 [0,1]
5. 脑区粗粒化：核心区/兴奋体/输出区被识别
"""
import numpy as np
import pytest

from services.brain.emergence_probe import (
    compute_criticality,
    compute_ei,
    emergence_health,
    _zone_of,
    _reset_cache,
    _CRIT_CACHE,
)


@pytest.fixture(autouse=True)
def _reset_crit_cache():
    """每个测试前重置跨推理累积缓存，避免测试间污染。"""
    _reset_cache()
    yield
    _reset_cache()


class TestZoneOf:
    def test_core(self):
        assert _zone_of(10) == "core"
        assert _zone_of(150) == "core"

    def test_body(self):
        assert _zone_of(300) == "body"
        assert _zone_of(4500) == "body"

    def test_v1(self):
        assert _zone_of(5100) == "v1"

    def test_v2(self):
        assert _zone_of(6500) == "v2"

    def test_output(self):
        assert _zone_of(8000) == "output"
        assert _zone_of(99999) == "output"


class TestCriticalityDegrade:
    def test_empty_region(self):
        """空 region（无 snn）→ error，不抛。"""
        r = emergence_health(None)
        assert "error" in r or "emergence_score" in r
        assert 0.0 <= r.get("emergence_score", 0.0) <= 1.0

    def test_no_fire_history(self):
        """有 snn 但无 fire_history → 中性评分（reliable=False），不宣称偏离。"""
        class FakeSNN:
            _fire_history = {}
            neurons = []

        class FakeRegion:
            snn = FakeSNN()

        crit = compute_criticality(FakeRegion())
        assert "error" in crit
        assert crit["criticality_score"] == 0.5
        assert crit["reliable"] is False


class TestCriticalityWithFire:
    def test_synthetic_avalanche(self):
        """构造雪崩序列 → 非零临界性。"""
        class FakeSNN:
            def __init__(self):
                # 制造 3 个雪崩：每个 5 步，每步 3-8 神经元
                self._fire_history = {}
                nid = 0
                for av in range(3):
                    for step in range(5):
                        for _ in range(3 + step):
                            t = av * 10 + step
                            self._fire_history.setdefault(nid, []).append(t)
                            nid += 1

        class FakeRegion:
            snn = FakeSNN()

        crit = compute_criticality(FakeRegion())
        assert "error" not in crit
        assert crit["n_avalanches"] >= 1
        assert crit["criticality_score"] > 0
        assert "reliable" in crit

    def test_reliability_flag(self):
        """雪崩数 < 5 → 中性评分（reliable=False），不宣称偏离。"""
        class FakeSNN:
            def __init__(self):
                self._fire_history = {}
                # 仅 2 个雪崩 → 数据不足
                nid = 0
                for av in range(2):
                    for step in range(3):
                        for _ in range(2):
                            t = av * 10 + step
                            self._fire_history.setdefault(nid, []).append(t)
                            nid += 1

        class FakeRegion:
            snn = FakeSNN()

        crit = compute_criticality(FakeRegion())
        assert crit["reliable"] is False
        assert crit["criticality_score"] == 0.5

    def test_reliable_high_avalanches(self):
        """雪崩数 ≥ 5 → 真实评分。"""
        class FakeSNN:
            def __init__(self):
                self._fire_history = {}
                nid = 0
                for av in range(8):
                    for step in range(4):
                        for _ in range(3):
                            t = av * 20 + step
                            self._fire_history.setdefault(nid, []).append(t)
                            nid += 1

        class FakeRegion:
            snn = FakeSNN()

        crit = compute_criticality(FakeRegion())
        assert crit["reliable"] is True
        assert crit["criticality_score"] != 0.5


class TestEIWithRegion:
    def test_ei_normalized(self):
        """真实 region（SNNRegion）→ EI 在 [0,1]。"""
        from services.brain.snn_region import SNNRegion
        r = SNNRegion()
        r.auto_save = False
        ei = compute_ei(r)
        assert "error" not in ei or "ei_norm" in ei
        assert 0.0 <= ei.get("ei_norm", 0.0) <= 1.0
        assert "zones" in ei


class TestAccumulation:
    def test_cache_accumulates(self):
        """多次调用累积放电事件，雪崩数增加。"""
        class FakeSNN:
            _fire_history: Dict[int, list] = {}
            neurons = []

        class FakeRegion:
            snn = FakeSNN()

        region = FakeRegion()
        # 第一次：2 个雪崩（间隔 >1，独立）
        # _fire_history[nid] = [times]
        region.snn._fire_history = {
            0: [0], 1: [1], 2: [2],        # 神经元 0/1/2 在 t=0/1/2 放电（雪崩1：t=0-2 连续）
            3: [10], 4: [11], 5: [12],      # 神经元 3/4/5 在 t=10/11/12（雪崩2：间隔7>1 独立）
        }
        c1 = compute_criticality(region)
        n1 = c1["n_avalanches"]
        assert n1 == 2, f"第一次应有 2 个雪崩，实际 {n1}"

        # 第二次：追加新时间段（t=100+）
        region.snn._fire_history = {
            6: [100], 7: [101], 8: [102],
            9: [200], 10: [201], 11: [202],
        }
        c2 = compute_criticality(region)
        n2 = c2["n_avalanches"]
        assert n2 > n1, f"累积后雪崩数应增加：{n1} -> {n2}"

    def test_cache_dedup(self):
        """重复相同数据不增加事件（去重）。"""
        class FakeSNN:
            _fire_history: Dict[int, list] = {}
            neurons = []

        class FakeRegion:
            snn = FakeSNN()

        region = FakeRegion()
        region.snn._fire_history = {0: [0], 1: [1], 2: [2]}
        compute_criticality(region)
        n_events_1 = len(_CRIT_CACHE["_events"])
        compute_criticality(region)
        n_events_2 = len(_CRIT_CACHE["_events"])
        assert n_events_2 == n_events_1, "重复数据不应累积"


    def test_sustained_log_preferred(self):
        """优先读持久日志 _sustained_fire_log（跨推理累积）。"""
        class FakeSNN:
            neurons = []
            _sustained_fire_log = [(0, 0), (1, 1), (2, 2), (10, 3), (11, 4), (12, 5)]
            _fire_history = {}  # 空，应被忽略

        class FakeRegion:
            snn = FakeSNN()

        c = compute_criticality(FakeRegion())
        assert c["n_avalanches"] == 2, f"持久日志应有 2 个雪崩，实际 {c['n_avalanches']}"
        assert c["reliable"] is False or c["criticality_score"] > 0

    def test_sustained_log_survives_reset(self):
        """模拟 reset_learning_state：fire_history 清空，但持久日志保留。"""
        class FakeSNN:
            neurons = []
            _sustained_fire_log = [(0, 0), (1, 1), (2, 2)]
            _fire_history = {}  # 模拟被 reset 清空

        class FakeRegion:
            snn = FakeSNN()

        c = compute_criticality(FakeRegion())
        # 持久日志仍有数据，不降级为中性 0
        assert c["n_avalanches"] >= 1


class TestEmergenceHealth:
    def test_score_range(self):
        """组合评分在 [0,1]。"""
        class FakeSNN:
            _fire_history = {}
            neurons = []

        class FakeRegion:
            snn = FakeSNN()

        h = emergence_health(FakeRegion())
        assert 0.0 <= h["emergence_score"] <= 1.0
        assert h["verdict"] in ("emerging", "suppressed", "developing", "marginal")
        assert isinstance(h["healthy"], bool)
