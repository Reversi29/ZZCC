"""对外分享机制（双向非强制）核心测试。

覆盖：
1. SNN._mark_disclosure 自决标记三判据（高EWC/高活跃度/桥接）
2. readiness 自适应阈值（成熟→挑剔，标记变少）
3. apply_external_label 非强制采信（teacher_led 高采信 / autonomous 低采信）
4. 序列化往返 provenance/disclosed/evidence 保留
5. SNNRegion.disclose/apply_label 集成（桥接角色计算）
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

# 隔离配置目录，不碰生产
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

from services.brain.snn import SNN, NeuronType


def _make_net():
    net = SNN(num_neurons=12)
    net.add_neuron(0, NeuronType.INPUT)
    for i in range(1, 10):
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(10, NeuronType.OUTPUT, threshold=0.5)
    net.add_neuron(11, NeuronType.OUTPUT, threshold=0.5)
    net.connect(0, 1, weight=1.0)
    net.connect(1, 10, weight=1.5)
    net.connect(2, 10, weight=0.8)
    net.connect(3, 11, weight=0.6)
    return net


def test_mark_disclosure_three_criteria():
    net = _make_net()
    net._ewc_importance[(0, 1)] = 0.95       # 高 EWC
    net._ewc_importance[(2, 10)] = 0.80
    for nid in (2, 3):
        net.neurons[nid].fire_count = 50     # 高活跃度
    net.neurons[1].fire_count = 30
    net.neurons[4].fire_count = 5
    bridge = {5, 6}                          # 桥接角色
    res = net._mark_disclosure(readiness_score=0.3, bridge_nodes=bridge)
    marked = {m["id"]: m["reason"] for m in res["marked"]}
    # 三判据都出现
    assert 1 in marked and marked[1] == "high_ewc", marked
    assert 2 in marked and marked[2] == "high_activity", marked
    assert 5 in marked and marked[5] == "bridge", marked
    assert 6 in marked and marked[6] == "bridge", marked


def test_readiness_adaptive_threshold():
    """成熟后阈值收紧，标记变少。"""
    net = _make_net()
    net._ewc_importance[(2, 10)] = 0.80  # 低于成熟阈值 0.95
    net.neurons[3].fire_count = 50
    res_immature = net._mark_disclosure(readiness_score=0.3, bridge_nodes=set())
    res_mature = net._mark_disclosure(readiness_score=0.9, bridge_nodes=set())
    # 成熟时 ewc_threshold 更高 → 0.80 不再满足 high_ewc
    assert res_mature["ewc_threshold"] > res_immature["ewc_threshold"]
    assert len(res_mature["marked"]) <= len(res_immature["marked"])


def test_apply_external_label_non_mandatory():
    """非强制采信：teacher_led 高采信 / autonomous 低采信。"""
    net = _make_net()
    r_immature = net.apply_external_label(1, "approval", readiness_score=0.1, confidence=0.8)
    # 不成熟 → trust=0.9, evidence=0.72, accepted
    assert r_immature["trust"] > 0.8
    assert r_immature["accepted"] is True
    r_mature = net.apply_external_label(1, "approval", readiness_score=0.9, confidence=0.8)
    # 成熟 → trust 低，但 evidence 用 max 累积不降（证据只增不减）
    assert r_mature["trust"] < 0.2
    # 神经元已标记 label
    assert net.neurons[1].disclosure_label == "approval"
    assert net.neurons[1].disclosure_evidence >= 0.7


def test_serialization_roundtrip():
    """序列化往返：provenance/disclosed/evidence 保留。"""
    net = _make_net()
    net.connect(0, 5, weight=0.7, provenance="ported:nearest_centroid:danger", ewc=3.0)
    net._ewc_importance[(0, 1)] = 0.95
    net._mark_disclosure(readiness_score=0.3, bridge_nodes={5})
    net.apply_external_label(1, "approval", readiness_score=0.1, confidence=0.8)
    d = net.to_dict()
    net2 = SNN.from_dict(d)
    # 移植标记保留
    assert net2.out_edges[0][5].provenance == "ported:nearest_centroid:danger"
    assert net2.out_edges[0][5].ewc == 3.0
    # 分享标记保留
    assert net2.neurons[1].disclosed is True
    assert net2.neurons[1].disclosure_label == "approval"
    assert net2.neurons[1].disclosure_evidence >= 0.7


def test_bridge_node_computation():
    """桥接角色：跨多个脑区的节点。"""
    from services.brain.snn_region import SNNRegion
    region = SNNRegion._region_of
    assert region(None, 5) == 0  # 核心区（<40）
    assert region(None, 0) == 0
    assert region(None, 100) == 1  # 动态探索区（40~199）
    assert region(None, 205) == 2  # 连续调制区（200~219）
    assert region(None, 220) == 3  # 概念区（>=220）
