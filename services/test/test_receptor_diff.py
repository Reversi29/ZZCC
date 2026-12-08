"""P4 神经调质受体分化测试。

生物对应：同一调质信号，D1 受体促进传递、D2 受体抑制——一个信号，
多种相反效应，取决于突触装了哪种受体亚型。受体亚型是突触结构属性（静态）。

验证：
1. receptor_factor：d1>1，d2<1，none=1
2. 传播调制：d1 边传递增强，d2 边传递减弱
3. 持久化：receptor_type 序列化/反序列化
4. connect 传 receptor_type
"""
import sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn import SNN, Connection, NeuronType  # noqa: E402


def _make_net():
    net = SNN(num_neurons=5)
    net.add_neuron(0, NeuronType.INPUT)
    net.add_neuron(1, NeuronType.INPUT)
    net.add_neuron(2, NeuronType.EXCITATORY)
    net.add_neuron(3, NeuronType.EXCITATORY)
    net.add_neuron(4, NeuronType.OUTPUT)
    return net


def test_receptor_factor_values():
    """d1>1，d2<1，none=1"""
    c_none = Connection(source=0, target=1, receptor_type="none")
    assert c_none.receptor_factor() == 1.0
    c_d1 = Connection(source=0, target=1, receptor_type="d1")
    c_d1._receptor_d1_factor = 1.2
    assert c_d1.receptor_factor() == 1.2
    c_d2 = Connection(source=0, target=1, receptor_type="d2")
    c_d2._receptor_d2_factor = 0.8
    assert c_d2.receptor_factor() == 0.8


def test_connect_receptor_type():
    """connect 传 receptor_type"""
    net = _make_net()
    net.connect(0, 2, weight=1.0, step=1, receptor_type="d1")
    assert net.out_edges[0][2].receptor_type == "d1"
    assert net.out_edges[0][2].receptor_factor() == net.out_edges[0][2]._receptor_d1_factor


def test_persistence_roundtrip():
    """receptor_type 持久化（to_dict → from_dict）"""
    net = _make_net()
    net.connect(0, 2, weight=1.0, step=1, receptor_type="d2")
    net.connect(1, 3, weight=1.0, step=1, receptor_type="d1")
    data = net.to_dict()
    net2 = SNN.from_dict(data)
    assert net2.out_edges[0][2].receptor_type == "d2"
    assert net2.out_edges[1][3].receptor_type == "d1"


def test_d1_enhances_propagation():
    """d1 边传递增强：d1 因子 >1 让亚阈值权重越过阈值放电"""
    net = _make_net()
    # 权重 0.9（亚阈值，none 时不放电），d1 因子 1.2 → 1.08 > 1.0 阈值 → 放电
    net.connect(0, 2, weight=0.9, step=1, receptor_type="d1")
    net.out_edges[0][2]._receptor_d1_factor = 1.2
    net.inject_input(0, 3.0)
    net.step()
    net.step()
    assert net.neurons[2].last_fire_time >= 0  # d1 增强越过阈值


def test_d2_suppresses_propagation():
    """d2 边传递减弱：d2 因子 <1 让超阈值权重低于阈值不放电"""
    net = _make_net()
    # 权重 1.2（超阈值，none 时放电），d2 因子 0.8 → 0.96 < 1.0 阈值 → 不放电
    net.connect(0, 2, weight=1.2, step=1, receptor_type="d2")
    net.out_edges[0][2]._receptor_d2_factor = 0.8
    net.inject_input(0, 3.0)
    net.step()
    net.step()
    assert net.neurons[2].last_fire_time < 0  # d2 抑制低于阈值


def test_default_none_no_modulation():
    """默认 none 无调制：权重 1.0 恰好到达阈值（无分化因子）"""
    net = _make_net()
    net.connect(0, 2, weight=1.0, step=1)
    net.inject_input(0, 3.0)
    net.step()
    net.step()
    assert net.neurons[2].last_fire_time >= 0  # none 无调制，权重 1.0 到阈值


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
