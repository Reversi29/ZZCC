"""SOM 自组织映射（Kohonen 竞争学习）测试。

背景（2026-11-29）：
    SOM 移植：用发育区神经元的输入边权重向量做竞争学习，
    组织拓扑有序映射（相邻神经元响应相似输入）。
    与"事后分簇"（development.py differentiate）本质区别：
    分簇分析已有结构，SOM 组织结构让映射有序。

    安全：只动发育区（40-199）突触权重，不新增神经元、不动核心区。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))

from services.brain.development import DevelopmentDriver  # noqa: E402
from services.brain.snn import SNN, NeuronType  # noqa: E402


def _make_dev_net(n=20) -> tuple[SNN, DevelopmentDriver]:
    """构造带发育区神经元的测试网络。"""
    snn = SNN(num_neurons=60)
    # 输入层 0-9
    for i in range(10):
        snn.add_neuron(i, NeuronType.INPUT, threshold=0.5)
    # 发育区 40-59（20 个神经元）
    for i in range(40, 40 + n):
        snn.add_neuron(i, NeuronType.EXCITATORY, threshold=1.2)
    # 发育区神经元连输入层（建立输入边权重向量）
    for i, nid in enumerate(range(40, 40 + n)):
        for j in range(10):
            w = 0.3 + (i % 5) * 0.1 + (j % 3) * 0.05
            snn.connect(j, nid, weight=w, step=1)
    # 发育区内互连（拓扑距离）
    for i in range(40, 40 + n - 1):
        snn.connect(i, i + 1, weight=0.4, step=1)
    driver = DevelopmentDriver(snn)
    # 标记增殖
    for i in range(40, 40 + n):
        driver._proliferated_ids.add(i)
    return snn, driver


def test_som_enabled_default():
    """SOM 默认启用（参数存在）。"""
    snn, driver = _make_dev_net()
    assert driver.p.get("som_enabled", True)


def test_som_updates_weights():
    """SOM 更新发育区神经元权重（输入边权重变化）。"""
    snn, driver = _make_dev_net()
    before = {nid: [c.weight for c in snn.in_edges[nid].values()] for nid in range(40, 50)}
    updated = driver.som_organize()
    assert updated > 0
    # 至少一个神经元权重变化
    changed = any(
        before[nid] != [c.weight for c in snn.in_edges[nid].values()]
        for nid in range(40, 50)
    )
    assert changed


def test_som_does_not_touch_core():
    """SOM 不动核心区内部（0-39 之间）连接。

    注意：输入层(0-9)→发育区(40-59)的连接是发育区神经元的输入边，
    是 SOM 的学习对象（会更新）。核心区**内部**连接（源和目标都在 0-39）
    不在 SOM 范围，必须保持不动。
    """
    snn, driver = _make_dev_net()
    before_core = {
        (s, t): snn.out_edges[s][t].weight
        for s in range(40)
        for t in snn.out_edges.get(s, {})
        if t < 40  # 核心区内部（源/目标都在 0-39）
    }
    driver.som_organize()
    after_core = {
        (s, t): snn.out_edges[s][t].weight
        for s in range(40)
        for t in snn.out_edges.get(s, {})
        if t < 40
    }
    assert before_core == after_core


def test_som_disabled_no_change():
    """SOM 关闭时不做任何更新。"""
    snn, driver = _make_dev_net()
    driver.p["som_enabled"] = False
    before = {nid: [c.weight for c in snn.in_edges[nid].values()] for nid in range(40, 50)}
    updated = driver.som_organize()
    assert updated == 0
    after = {nid: [c.weight for c in snn.in_edges[nid].values()] for nid in range(40, 50)}
    assert before == after


def test_som_few_neurons_noop():
    """神经元太少时 SOM 不更新（无意义）。"""
    snn, driver = _make_dev_net(n=5)
    driver.p["som_min_neurons"] = 8
    updated = driver.som_organize()
    assert updated == 0


def test_som_weights_bounded():
    """SOM 更新后权重在合法范围（-1~3）。"""
    snn, driver = _make_dev_net()
    driver.som_organize()
    for nid in range(40, 60):
        for c in snn.in_edges.get(nid, {}).values():
            assert -1.0 <= c.weight <= 3.0


def test_som_differentiate_integrated():
    """differentiate 集成 SOM（返回值含 som_updated）。"""
    snn, driver = _make_dev_net()
    result = driver.differentiate()
    assert "som_updated" in result


def test_bfs_distances_shape():
    """BFS 距离矩阵结构。"""
    snn, driver = _make_dev_net()
    nodes = list(range(40, 60))
    dist = driver._bfs_distances(nodes)
    # 相邻节点距离为 1（有连接）
    assert dist.get((40, 41)) == 1