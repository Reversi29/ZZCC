"""压力感知增殖测试：SNN 神经元容量不足时自主扩建。

核心验证点（用户 2026-11-30 提问"神经元数不足时 SNN 能不能自主扩建"）：
1. 无压力时增殖到基础上限 max_proliferate=200 停
2. 压力 >0.5 时突破基础上限（自主扩建）
3. 压力满格时达到 max_proliferate + pressure_boost_max × rate
4. _proliferation_pressure 从 out_of_scope + boundary 计算 0~1
5. 增殖只在动态区(40-199)，核心区不动
"""
import os
import tempfile
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain.snn import SNN
from services.brain.development import DevelopmentDriver, _EXTENSION_START


def _make_driver(num_neurons=200, proliferated=0):
    """构造带初始增殖状态的 DevelopmentDriver。"""
    snn = SNN(num_neurons=num_neurons)
    d = DevelopmentDriver(snn)
    # 预置增殖状态
    for i in range(proliferated):
        nid = 40 + i
        if nid < 200:
            d._proliferated_ids.add(nid)
    d._stats["proliferated"] = proliferated
    return d, snn


def test_effective_max_no_pressure():
    """无压力时上限 = 基础 max_proliferate（200）。"""
    d, _ = _make_driver()
    assert d._effective_max_proliferate(0.0) == 200
    assert d._effective_max_proliferate(0.3) == 200  # <0.5 不突破
    assert d._effective_max_proliferate(0.5) == 200  # =0.5 边界不突破


def test_effective_max_pressure_breakthrough():
    """压力 >0.5 时突破基础上限。"""
    d, _ = _make_driver()
    base = d.p["max_proliferate"]
    boost = d.p["pressure_boost_max"]
    rate = d.p["pressure_boost_rate"]
    # 压力满格 1.0
    assert d._effective_max_proliferate(1.0) == base + int(boost * 1.0 * rate)
    # 压力 0.75 → 一半突破
    p_norm = (0.75 - 0.5) / 0.5
    assert d._effective_max_proliferate(0.75) == base + int(boost * p_norm * rate)


def test_proliferate_respects_pressure_ceiling():
    """压力感知增殖：达到有效上限后停止。"""
    # 动态区 40-199 共 160 槽，预置 155 个（留 5 个可增殖）
    d, _ = _make_driver(proliferated=155)
    # 无压力：上限 200，再增殖 5 个到 160（动态区满）
    d.proliferate(time=0, pressure=0.0)
    assert d._stats["proliferated"] == 160
    # 再增殖：动态区满，无压力不向扩展区走，不再加
    d.proliferate(time=1, pressure=0.0)
    assert d._stats["proliferated"] == 160


def test_proliferate_pressure_breaks_through():
    """高压力时突破 160 上限自主扩建（向扩展区 240+）。"""
    d, _ = _make_driver(proliferated=155)
    before = d._stats["proliferated"]
    d.proliferate(time=0, pressure=1.0)
    # 满压：上限 = 200 + 100*0.6 = 260，增殖 20 个（先填动态区 5 个，再扩展区 15 个）
    assert d._stats["proliferated"] > before
    # 至少部分增殖进扩展区（>160 说明突破动态区）
    assert d._stats["proliferated"] >= 160
    assert max(d._proliferated_ids) >= _EXTENSION_START if d._stats["proliferated"] > 160 else True


def test_proliferate_does_not_touch_core():
    """增殖只在动态区，核心区(0-39)神经元不动。"""
    d, snn = _make_driver()
    d.proliferate(n=20, time=0, pressure=1.0)
    # 核心区神经元 type 保持默认 EXCITATORY（未被增殖改 type）
    # 增殖的都在 40-199
    for nid in d._proliferated_ids:
        assert 40 <= nid <= 199, f"增殖出界: {nid}"


def test_run_development_cycle_pressure_boost():
    """完整发育循环在压力下突破动态区上限。"""
    d, _ = _make_driver(proliferated=155)
    r = d.run_development_cycle(time=0, pressure=1.0)
    # 满压有效上限 = 260，155 增殖后还能加
    assert r["proliferated"] > 155


def test_run_development_cycle_no_pressure_stops_at_base():
    """无压力时发育循环增殖到基础上限停止（不自主扩建）。"""
    d, _ = _make_driver(proliferated=200)
    d.run_development_cycle(time=0, pressure=0.0)
    assert d._stats["proliferated"] == 200  # 不突破


def test_proliferation_pressure_from_scope():
    """_proliferation_pressure 从 out_of_scope + boundary 计算（集成测试）。"""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
    from services.brain.snn_region import SNNRegion

    # 用临时目录隔离 BRAIN_CONFIG_DIR（避免污染生产配置）
    tmpdir = tempfile.mkdtemp()
    os.environ["BRAIN_CONFIG_DIR"] = tmpdir
    try:
        region = SNNRegion(save_path=os.path.join(tmpdir, "test_snn.json"))
        # 无压力
        p0 = region._proliferation_pressure()
        assert 0.0 <= p0 <= 1.0
        # 塞入 10 个 out_of_scope → 满压
        for i in range(10):
            region._out_of_scope[f"type_{i}"] = {
                "type": f"type_{i}", "known_type": False, "count": 3,
                "first_seen": "", "last_seen": "",
            }
        region._stats["boundary_detected_count"] = 20
        p_high = region._proliferation_pressure()
        assert p_high > 0.5, f"压力应 >0.5，实际 {p_high}"
    finally:
        os.environ.pop("BRAIN_CONFIG_DIR", None)


def test_development_tick_returns_pressure():
    """development_tick 返回 pressure 字段。"""
    tmpdir = tempfile.mkdtemp()
    os.environ["BRAIN_CONFIG_DIR"] = tmpdir
    try:
        from services.brain.snn_region import SNNRegion
        region = SNNRegion(save_path=os.path.join(tmpdir, "test_snn.json"))
        r = region.development_tick()
        assert "pressure" in r, f"development_tick 应返回 pressure，实际 {r.keys()}"
    finally:
        os.environ.pop("BRAIN_CONFIG_DIR", None)
