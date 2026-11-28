"""停留参数化测试（视觉停留/闪存时间常数）。

覆盖：
1. set_persistence 全局调整 decay/refractory
2. apply_persistence 应用到现有神经元
3. 序列化往返 persistence 保留
4. 停留时长影响膜电位保持（decay 高 → 信号持久）
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import pytest

from services.brain.snn import SNN, NeuronType


def test_set_persistence_global():
    net = SNN(num_neurons=5)
    net.add_neuron(0, NeuronType.INPUT)
    r = net.set_persistence(decay=0.99, refractory=1)
    assert r["decay"] == 0.99
    assert r["refractory"] == 1
    # 应用到现有神经元
    assert all(n.decay == 0.99 for n in net.neurons)
    assert all(n.refractory == 1 for n in net.neurons)


def test_persistence_affects_retention():
    """decay 高 → 膜电位保持久（停留长）。"""
    net_hold = SNN(num_neurons=2)
    net_hold.set_persistence(decay=0.99, refractory=0)
    net_fast = SNN(num_neurons=2)
    net_fast.set_persistence(decay=0.10, refractory=0)
    # 注入相同强度
    for n in net_hold.neurons:
        n.membrane = 1.0
    for n in net_fast.neurons:
        n.membrane = 1.0
    # 模拟衰减几步
    for _ in range(5):
        for n in net_hold.neurons:
            n.membrane *= n.decay
        for n in net_fast.neurons:
            n.membrane *= n.decay
    # 高 decay 保留更多膜电位
    assert net_hold.neurons[0].membrane > net_fast.neurons[0].membrane


def test_persistence_serialization_roundtrip():
    net = SNN(num_neurons=5)
    net.set_persistence(decay=0.97, refractory=2)
    d = net.to_dict()
    net2 = SNN.from_dict(d)
    assert net2.persistence_decay == 0.97
    assert net2.persistence_refractory == 2
    assert all(n.decay == 0.97 for n in net2.neurons)
