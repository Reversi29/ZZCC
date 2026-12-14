# -*- coding: utf-8 -*-
"""step 演化时延判据：最近邻配对 + 相对快慢分位（v4→v5 修复）。

背景（2026-12-14「step=4 集中」）：生产 step 分布坍缩成
{1: 1933, 2: 33, 3: 19, 4: 5419, 5: 5391} 对称双峰。

根因链：
- v3 二值化 weight>=0.4 → 弱边全顶到 step_max，双端坍缩
- v4 最近邻配对绝对时延 → 全网时延本身集中 4-5，依旧对称双峰；
  step 反哺放电时序形成自证锁定（step大→传播慢→时延大→step更大）
- v5 相对快慢分位 + ties 展开 → 快慢是相对量，分布真正拉开

本测试证明：
1. 全配对 → 伪相关聚窗中值（v4 前根因）
2. 最近邻配对 → 真实传播间隔（v4 修复方向）
3. 相对分位 + ties 展开 → 对称双峰真正展宽（v5 核心）
4. inverse 权重映射 → 权重强=路径快
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.development import (
    nearest_neighbor_lags,
    all_pair_lags,
    relative_step_map,
    _percentile,
)


# ── v4：最近邻配对 vs 全配对 ─────────────────────────
def test_all_pair_lags_concentrates_at_window_mid():
    """独立活跃神经元：全配对时延中位数聚到窗中值（伪相关双峰根因）。"""
    window = 20
    src_hist = list(range(0, window, 2))      # 0,2,4,...,18
    tgt_hist = list(range(1, window + 1, 2))  # 1,3,5,...,19
    lags = all_pair_lags(src_hist, tgt_hist)
    lags.sort()
    med = lags[len(lags) // 2]
    assert 6 <= med <= 10, f"全配对中位 {med} 应聚窗中值附近"


def test_nearest_neighbor_spreads():
    """最近邻配对：时延反映真实跟随间隔，不再聚中值。"""
    window = 20
    src_hist = list(range(0, window, 2))
    tgt_hist = list(range(1, window + 1, 2))
    lags = nearest_neighbor_lags(src_hist, tgt_hist)
    assert lags, "应有配对结果"
    assert all(d == 1 for d in lags), f"最近邻时延应全为1（真实跟随），got {lags[:5]}"


def test_nearest_neighbor_fixed_delay():
    """真实传播场景：src 放电后 tgt 固定延迟 3 跟随 → 最近邻时延集中 3。"""
    src_hist = [0, 10, 20, 30, 40]
    tgt_hist = [3, 13, 23, 33, 43]
    lags = nearest_neighbor_lags(src_hist, tgt_hist)
    assert lags == [3, 3, 3, 3, 3], f"固定延迟3应全部检出，got {lags}"


def test_nearest_neighbor_no_follow_no_lag():
    src_hist = [0, 5, 10]
    tgt_hist = [1, 2]
    lags = nearest_neighbor_lags(src_hist, tgt_hist)
    assert len(lags) <= 2, "tgt 耗尽后不应再有伪配对"


def test_empty_histories():
    assert nearest_neighbor_lags([], []) == []
    assert nearest_neighbor_lags([1, 2], []) == []
    assert nearest_neighbor_lags([], [3, 4]) == []


# ── v5：相对快慢分位 + ties 展开 ────────────────────
def test_relative_map_spreads_discrete_dual_peak():
    """生产实际场景：时延 {4:5419, 5:5409} 对称双峰 → 分位+ties展开真正拉开。

    核心断言：同值 ties（5419 条 4 / 5409 条 5）不再聚成单值，而是各自
    铺开成区间；且时延4（快）整体偏小步长、时延5（慢）整体偏大步长。
    """
    items = [((i, 4), 4) for i in range(5419)] + [((i, 5), 5) for i in range(5409)]
    m = relative_step_map(items, 1, 6, inverse=False)
    vals_4 = {m[k] for k, v in items if v == 4}
    vals_5 = {m[k] for k, v in items if v == 5}
    # 全局秩映射：时延4（快）整体偏小步长、时延5（慢）整体偏大步长，
    # 且各自铺开成区间（ties 在排序后相邻、按秩铺开）
    assert min(vals_4) < min(vals_5), f"时延4应整体快于时延5，got 4={vals_4} 5={vals_5}"
    assert len(vals_4) > 1, f"时延4 ties 应铺开，got {vals_4}"
    assert len(vals_5) > 1, f"时延5 ties 应铺开，got {vals_5}"
    # 两个值组覆盖整个量程（min→1, max→6 附近）
    # 全局秩映射精确断言：lag4 占秩 0..5418（fraction 0..0.5）→ step 1..4；
    # lag5 占秩 5419..10827（fraction 0.5..1）→ step 4..6。
    assert min(vals_4) == 1 and max(vals_4) == 4, f"时延4应覆盖1-4，got {vals_4}"
    assert min(vals_5) == 4 and max(vals_5) == 6, f"时延5应覆盖4-6，got {vals_5}"


def test_relative_map_distinct_values():
    """不同时延值 → 全局秩映射铺满量程且端点命中。"""
    items = [("a", 1), ("b", 2), ("c", 3), ("d", 4), ("e", 5)]
    m = relative_step_map(items, 1, 6)
    assert m["a"] == 1, f"最快应step=1，got {m}"
    assert m["e"] == 6, f"最慢应step=6，got {m}"
    assert m["a"] < m["b"] < m["c"] < m["d"] < m["e"], f"单调，got {m}"
    # 全局秩映射：rank 0/4→1/6，rank 1/2/3→2/4/6（round）
    assert m["b"] == 2, f"rank1→2，got {m}"
    assert m["c"] == 4, f"rank2→4，got {m}"
    assert m["d"] == 5, f"rank3→5，got {m}"


def test_relative_map_single_item():
    """单元素：映射到中值，不崩。"""
    m = relative_step_map([("solo", 4)], 1, 6)
    assert m["solo"] == 4, f"单元素应中值4，got {m}"


def test_relative_map_two_items_endpoints():
    """两元素：端点精确命中 min/max。"""
    m = relative_step_map([("fast", 1), ("slow", 5)], 1, 6)
    assert m["fast"] == 1 and m["slow"] == 6, f"两端应命中1/6，got {m}"


def test_relative_map_inverse_for_weights():
    """inverse=True：权重大 → step 小（权重强=路径快）。"""
    items = [("w1", 0.9), ("w2", 0.5), ("w3", 0.1)]
    m = relative_step_map(items, 1, 6, inverse=True)
    assert m["w1"] < m["w2"] < m["w3"], f"权重大应步长小，got {m}"


def test_relative_map_empty():
    assert relative_step_map([], 1, 6) == {}


def test_percentile_boundaries():
    vals = [1, 2, 3, 4]
    assert _percentile(1, vals) == 0.125
    assert _percentile(4, vals) == 0.875
    assert _percentile(2, [2, 2, 2]) == 0.5
    assert _percentile(1, []) == 0.5
