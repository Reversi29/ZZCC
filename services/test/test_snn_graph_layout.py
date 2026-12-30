"""拓扑布局模块（graph_layout.py）单测。

2026-12-30：拓扑图不再用网格矩阵——神经元距离由边（突触步长 step）决定，
布局在后端离线算（弹簧嵌入），随 4 小时快照下发。
"""
import math

import pytest

from services.brain import graph_layout as gl


def _nodes(ids):
    return [[i, 1, 0] for i in ids]


def _edges(es):
    return [[a, b, 0.5, s] for a, b, s in es]


def _dist(c, i, j):
    return math.hypot(c[i][0] - c[j][0], c[i][1] - c[j][1])


def test_empty_graph():
    r = gl.compute_layout([], [])
    assert r["coords"] == []
    assert r["meta"]["nodes"] == 0


def test_two_node_component_normalized_to_step_world():
    """单条 step=1 的边 → 归一化后边长 = 21 世界单位。"""
    r = gl.compute_layout(_nodes([1, 2]), _edges([(1, 2, 1)]))
    c = r["coords"]
    assert len(c) == 2
    assert abs(_dist(c, 0, 1) - gl.LAYOUT_STEP_WORLD) < 2.0
    assert r["meta"]["components"] == 1


def test_longer_step_means_longer_edge():
    """步长越大，边越长（step=6 明显长于 step=1）。"""
    # 一条链：step 1,6,1,6,1,6,1 —— 让两端有对比
    es = [(i, i + 1, 1 if i % 2 == 0 else 6) for i in range(7)]
    r = gl.compute_layout(_nodes(list(range(8))), _edges(es))
    c = r["coords"]
    d1 = [_dist(c, i, i + 1) for i in range(7) if i % 2 == 0]
    d6 = [_dist(c, i, i + 1) for i in range(7) if i % 2 == 1]
    assert sum(d6) / len(d6) > sum(d1) / len(d1) * 1.3


def test_isolated_nodes_get_positions():
    """孤立节点（无任何边）也要有坐标，且不能全部堆在原点。"""
    r = gl.compute_layout(_nodes([1, 2, 3, 4, 5]), _edges([(1, 2, 1)]))
    c = r["coords"]
    assert len(c) == 5
    assert r["meta"]["isolated"] == 3
    pts = {(round(x, 1), round(y, 1)) for x, y in c[2:]}
    assert len(pts) == 3


def test_deterministic():
    """同一张图两次布局结果完全一致（快照每 4 小时重算，位置不该随机跳动）。"""
    es = [(i, i + 1, (i % 3) + 1) for i in range(20)]
    a = gl.compute_layout(_nodes(list(range(21))), _edges(es))
    b = gl.compute_layout(_nodes(list(range(21))), _edges(es))
    assert a["coords"] == b["coords"]


def test_multiple_components_are_separate():
    """多个连通分量：各自布局后装箱，分量之间不应重叠。"""
    es = [(0, 1, 1), (2, 3, 1), (4, 5, 1)]
    r = gl.compute_layout(_nodes(list(range(6))), _edges(es))
    c = r["coords"]
    assert r["meta"]["components"] == 3
    # 任意两个分量的质心不能重合
    cents = [((c[i][0] + c[i + 1][0]) / 2, (c[i][1] + c[i + 1][1]) / 2)
             for i in (0, 2, 4)]
    for i in range(3):
        for j in range(i + 1, 3):
            d = math.hypot(cents[i][0] - cents[j][0], cents[i][1] - cents[j][1])
            assert d > 5


def test_meta_fields():
    r = gl.compute_layout(_nodes([1, 2]), _edges([(1, 2, 1)]))
    m = r["meta"]
    for key in ("version", "nodes", "edges", "components", "big_component",
                "isolated", "scale", "step_world", "ms", "density_curve"):
        assert key in m


def test_density_curve_from_big_component():
    """密度曲线：大分量（>64 节点）给出「离中心最近 K 个节点的每节点面积」，
    前端按目标神经元数查表反解最小缩放；小图没有曲线时 density 为 0。"""
    r = gl.compute_layout(_nodes(list(range(2))), _edges([(0, 1, 1)]))
    assert r["meta"]["density_curve"] == []
    assert r["meta"]["density"] == 0.0

    n = 80
    es = [(i, i + 1, 1) for i in range(n - 1)]
    r = gl.compute_layout(_nodes(list(range(n))), _edges(es))
    m = r["meta"]
    curve = m["density_curve"]
    assert m["big_component"] == n
    assert curve and curve[-1][0] == n
    assert curve[-1][1] > 0
    assert m["density"] == curve[-1][1]          # 没有 K>=8000 时取最后一个
    # 中心 K 越小、每节点面积越小（中心密）或至少为正
    assert all(a > 0 for _, a in curve)
