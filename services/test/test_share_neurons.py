"""test_share_neurons.py — SNN 主动向外分享（share_priority）验证。

验证 _mark_disclosure 计算 share_priority、get_shared_neurons 排序、
序列化持久化、status() 暴露 shared_neurons。
"""
import os
import sys
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.snn import SNN, NeuronType


def _make_snn() -> SNN:
    snn = SNN(num_neurons=10)
    for i in range(8):
        snn.add_neuron(i, NeuronType.INPUT if i < 3 else (
            NeuronType.EXCITATORY if i < 6 else NeuronType.OUTPUT
        ), threshold=0.5 if i < 6 else 0.3)
    snn.connect(0, 3, weight=1.5)
    snn.connect(1, 4, weight=1.5)
    snn.connect(2, 5, weight=1.5)
    snn.connect(3, 6, weight=1.2)
    snn.connect(4, 7, weight=1.2)
    return snn


def test_share_priority_computed_on_mark():
    snn = _make_snn()
    # 构造 EWC（模拟固化知识）
    snn._ewc_importance[(0, 3)] = 1.2
    snn._ewc_importance[(1, 4)] = 0.8
    result = snn._mark_disclosure(readiness_score=0.0, bridge_nodes=set())
    assert "marked" in result
    # high_ewc 神经元被标记且 priority>0
    marked = {m["id"]: m for m in result["marked"]}
    assert 3 in marked
    assert marked[3]["priority"] > 0.0


def test_get_shared_neurons_sorted():
    snn = _make_snn()
    snn._ewc_importance[(0, 3)] = 1.5
    snn._ewc_importance[(1, 4)] = 0.6
    snn._mark_disclosure(readiness_score=0.0)
    shared = snn.get_shared_neurons(top_k=5)
    assert len(shared) >= 1
    # 按 priority 降序
    priorities = [s["priority"] for s in shared]
    assert priorities == sorted(priorities, reverse=True)
    # 高 EWC 的神经元优先级更高
    assert shared[0]["id"] == 3


def test_share_priority_serialization():
    snn = _make_snn()
    snn._ewc_importance[(0, 3)] = 1.5
    snn._mark_disclosure(readiness_score=0.0)
    data = snn.to_dict()
    # 找神经元 3
    n3 = next(nd for nd in data["neurons"] if nd["id"] == 3)
    assert n3["share_priority"] > 0.0
    # 恢复
    snn2 = SNN.from_dict(data)
    assert snn2.neurons[3].share_priority > 0.0
    assert snn2.neurons[3].disclosed is True


def test_get_shared_neurons_empty_by_default():
    snn = _make_snn()
    shared = snn.get_shared_neurons()
    assert shared == []


def test_status_exposes_shared_neurons(snn_region_factory):
    """status() 暴露 shared_neurons。"""
    region = snn_region_factory
    status = region.status()
    assert "shared_neurons" in status
    assert isinstance(status["shared_neurons"], list)


@pytest.fixture
def snn_region_factory():
    from services.brain.snn_region import SNNRegion
    with tempfile.TemporaryDirectory() as td:
        save_path = os.path.join(td, "snn_network.json")
        region = SNNRegion(save_path=save_path)
        yield region
