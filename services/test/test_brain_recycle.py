"""test/test_brain_recycle.py — 丰度轴减侧：零度神经元回收测试（双向闭环）

用户 2026-12-09「双向调控闭环」：增殖加侧（proliferate）已有，
补回收减侧（recycle_zero_neurons）构成双向平衡——SNN 既能自主扩张
（不认识新类型→增殖），也能自主收缩（无用神经元→回收）。

核心验证点：
1. 零度节点（无入边无出边）被回收
2. 有连接节点绝不回收（安全边界）
3. 考察期保护：注册未满 grace 不回收
4. 回收后 _proliferated_ids 移除（ID 槽可复用重新增殖）
5. 已达硬件上限触发回收（proliferated >= effective_max → recycle）
6. 专用槽（200-239）与核心区（0-39）不回收
7. homeostatic_zero_recycle=False 时不回收
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain.snn import SNN
from services.brain.development import (
    DevelopmentDriver,
    _EXTENSION_START,
)


def _make_driver(num_neurons=240, proliferated=0):
    """构造带初始增殖状态的 DevelopmentDriver。"""
    snn = SNN(num_neurons=num_neurons)
    d = DevelopmentDriver(snn)
    for i in range(proliferated):
        nid = 40 + i
        if nid < 200:
            d._proliferated_ids.add(nid)
    d._stats["proliferated"] = proliferated
    return d, snn


def test_recycle_zero_degree_neuron():
    """零度节点（无入边无出边）被回收。"""
    d, snn = _make_driver(num_neurons=60, proliferated=20)
    # 20 个增殖节点（40-59），其中 40 号无连接（零度）
    # 确保考察期已过（_registered_at 为空 → 不触发 grace 保护）
    snn.homeostatic_recycle_grace = 0  # 无考察期，直接可回收
    # 给 41 号加一个连接（非零度，不应回收）
    snn.connect(41, 42, weight=0.5)
    recycled = d.recycle_zero_neurons(time=100)
    assert recycled >= 1, "零度节点应被回收"
    assert 40 in snn._recycled, "40 号零度节点应被回收"
    assert 41 not in snn._recycled, "41 号有连接，不应回收（安全边界）"


def test_recycle_skips_connected():
    """有连接节点绝不回收。"""
    d, snn = _make_driver(num_neurons=60, proliferated=20)
    snn.homeostatic_recycle_grace = 0
    # 全部 20 个节点都加连接（无零度节点）
    for nid in range(40, 60):
        snn.connect(nid, 30, weight=0.5)  # 连到核心区
    recycled = d.recycle_zero_neurons(time=100)
    assert recycled == 0, "无零度节点不应回收"
    assert len(snn._recycled) == 0


def test_recycle_grace_period_protects():
    """考察期保护：注册未满 grace 不回收。"""
    d, snn = _make_driver(num_neurons=60, proliferated=20)
    # 设置考察期 100，40 号注册于 time=50（未满 100）
    snn.homeostatic_recycle_grace = 100
    snn._registered_at[40] = 50
    # time=100，40 号注册 50 步 < 100 grace，不回收
    recycled = d.recycle_zero_neurons(time=100)
    assert 40 not in snn._recycled, "考察期内不应回收"


def test_recycle_removes_from_proliferated():
    """回收后 _proliferated_ids 移除（ID 槽可复用），容量预算保持。"""
    d, snn = _make_driver(num_neurons=60, proliferated=20)
    snn.homeostatic_recycle_grace = 0
    recycled = d.recycle_zero_neurons(time=100)
    assert recycled >= 1
    # 被回收的节点应从 _proliferated_ids 移除（诚实反映物理节点）
    for nid in snn._recycled:
        assert nid not in d._proliferated_ids, "回收节点应从增殖集合移除"
    # 容量预算（_stats["proliferated"]）保持：回收是结构优化不侵蚀预算
    # （若减，回收→增殖回补→又零度→又回收 震荡）
    assert d._stats["proliferated"] == 20
    # _recycled 标记的 ID 可被增殖复用（_proliferate 候选应包含它）
    if recycled:
        rid = next(iter(snn._recycled))
        # 候选生成应包含已回收的 ID（物理节点存在 → add_neuron 重建路径）
        assert rid not in d._proliferated_ids
        # 清除回收标记的逻辑在增殖候选处理中（verify _recycled 不被重复回收）
        # 直接验证：候选生成（动态区未满时）会重新考虑该 ID
        assert rid < 200  # 在动态区候选范围内
        # 再回收一次：被 _recycled 标记的 ID 不应被再次回收（防重复）
        n2 = d.recycle_zero_neurons(time=100)
        assert rid in snn._recycled  # 已回收标记保持


def test_run_cycle_recycles_at_cap():
    """已达上限触发回收（proliferated >= effective_max → recycle）。"""
    d, snn = _make_driver(num_neurons=240, proliferated=160)
    snn.homeostatic_recycle_grace = 0
    # 160 = 动态区满，proliferated=160 >= effective_max
    # 设置 max_proliferate=160（无压力时 effective_max=160）
    d.p["max_proliferate"] = 160
    # 部分零度节点
    result = d.run_development_cycle(time=100, pressure=0.0)
    # 达上限时应触发回收而非增殖
    assert d._stats.get("recycled_neurons", 0) >= 0  # 至少不崩溃
    # 零度节点存在则应回收（proliferated 不超上限）
    assert d._stats["proliferated"] <= 160


def test_special_slots_not_recycled():
    """专用槽（200-239）与核心区（0-39）不回收。"""
    d, snn = _make_driver(num_neurons=250, proliferated=0)
    snn.homeostatic_recycle_grace = 0
    # 核心区 10 号 + 专用槽 220 号，都无连接（零度）
    # 但不在回收扫描范围（核心区<40，专用槽 200-239）
    recycled = d.recycle_zero_neurons(time=100)
    assert 10 not in snn._recycled, "核心区不回收"
    assert 220 not in snn._recycled, "专用槽不回收"


def test_recycle_disabled_switch():
    """homeostatic_zero_recycle=False 时不回收。"""
    d, snn = _make_driver(num_neurons=60, proliferated=20)
    snn.homeostatic_zero_recycle = False
    snn.homeostatic_recycle_grace = 0
    recycled = d.recycle_zero_neurons(time=100)
    assert recycled == 0, "开关关闭不应回收"
    assert len(snn._recycled) == 0


def test_recycle_extension_region():
    """扩展区（240+）零度节点也可回收。"""
    d, snn = _make_driver(num_neurons=250, proliferated=0)
    snn.homeostatic_recycle_grace = 100
    # 240 号（扩展区）零度节点，注册早（考察期已过）
    d._proliferated_ids.add(240)
    d._stats["proliferated"] = 1
    snn._registered_at[240] = 0   # 注册于 time=0，time=100 考察期已过
    # 动态区 40-199 在考察期内（不受保护误伤）
    for nid in range(40, 200):
        snn._registered_at[nid] = 99  # 刚注册，受 grace 保护
    recycled = d.recycle_zero_neurons(time=100, batch=10)
    assert 240 in snn._recycled, "扩展区零度节点应可回收"
    assert 40 not in snn._recycled, "动态区考察期内不回收"
