"""SNNVectorized 功能等价性测试。

验证：
1. 向量化 step 与原版 SNN.step 放电集合完全一致（语义等价）
2. get_outputs 预计算结果与原版一致
3. reset 后缓存同步正确
4. add_neuron 后缓存刷新正确
5. BRAIN_SNN_MODE 开关
"""
import os
import sys

import pytest


def _make_default(save_dir="/tmp"):
    """构造一个默认 40 神经元拓扑，返回 SNN 与 SNNVectorized。"""
    from services.brain.snn import SNN
    from services.brain.snn_vectorized import SNNVectorized
    a = SNN.create_default()
    b = SNNVectorized.create_default()
    return a, b


def test_outputs_equivalence():
    """get_outputs 预计算结果与原版一致。"""
    a, b = _make_default()
    assert a.get_outputs() == b.get_outputs()


def test_outputs_equivalence_after_firing():
    """放电后 get_outputs 仍一致。"""
    from services.brain.snn import SNN
    a, b = _make_default()
    # 注入强信号触发输出层
    for n in [a.neurons[0], b.neurons[0]]:
        n.gain = 2.0
    a.inject_pattern([0], strength=5.0)
    b.inject_pattern([0], strength=5.0)
    a.step()
    b.step()
    assert a.get_outputs() == b.get_outputs(), (
        f"原版 {a.get_outputs()} vs 向量化 {b.get_outputs()}"
    )


def test_step_firing_set_equivalence():
    """多步推进后放电集合逐步一致。"""
    a, b = _make_default()
    a.inject_pattern([0, 1, 2], strength=1.5)
    b.inject_pattern([0, 1, 2], strength=1.5)
    for i in range(6):
        a.step()
        b.step()
        fa = {n.id for n in a.neurons if n.is_firing}
        fb = {n.id for n in b.neurons if n.is_firing}
        assert fa == fb, f"step{i+1}: 原版 {sorted(fa)} vs 向量化 {sorted(fb)}"


def test_reset_cache_sync():
    """reset 后数组与对象膜电位同步。"""
    a, b = _make_default()
    b.inject_pattern([0, 1], strength=2.0)
    b.step()
    b.reset()
    for n in b.neurons:
        assert n.membrane == 0.0
    assert float(b._mem.max()) == 0.0
    assert int(b._ref.min()) == -1


def test_add_neuron_invalidates_cache():
    """add_neuron 后缓存刷新，OUTPUT 列表更新。"""
    a, b = _make_default()
    from services.brain.snn import NeuronType
    # 两边都加同一个 OUTPUT 神经元，再比较
    a.add_neuron(99, NeuronType.OUTPUT, threshold=1.0)
    b.add_neuron(99, NeuronType.OUTPUT, threshold=1.0)
    assert 99 in b._output_ids, "新 OUTPUT 神经元应在缓存中"
    assert a.get_outputs() == b.get_outputs()


def test_remove_neuron_invalidates_cache():
    """remove_neuron（标记法）后阈值同步，缓存仍含神经元。"""
    a, b = _make_default()
    a.remove_neuron(33)
    b.remove_neuron(33)
    # 标记法：神经元仍在列表，但阈值 99999
    assert 33 in b._output_ids, "标记法不移除神经元"
    assert b.neurons[33].threshold == 99999
    assert float(b._thr[33]) == 99999, "阈值数组应同步"
    assert a.get_outputs() == b.get_outputs()


def test_set_persistence_invalidates_cache():
    """set_persistence 后 decay 数组刷新。"""
    import numpy as np
    a, b = _make_default()
    b.set_persistence(decay=0.8)
    assert float(b._decay[0]) == pytest.approx(0.8, abs=1e-6)


def test_mode_switch():
    """BRAIN_SNN_MODE 开关：关 → SNN，开 → SNNVectorized。"""
    from services.brain import snn_vectorized as m
    os.environ["BRAIN_SNN_MODE"] = ""
    s = m.make_snn(40)
    assert type(s).__name__ == "SNN"
    os.environ["BRAIN_SNN_MODE"] = "vectorized"
    s = m.make_snn(40)
    assert type(s).__name__ == "SNNVectorized"
    os.environ["BRAIN_SNN_MODE"] = ""


def test_load_snn_mode():
    """load_snn 按开关返回正确类型。"""
    from services.brain import snn_vectorized as m
    from services.brain.snn import SNN

    path = "/tmp/_vec_test_snn.json"
    net = SNN.create_default()
    net.save(path)
    try:
        os.environ["BRAIN_SNN_MODE"] = ""
        r = m.load_snn(path)
        assert isinstance(r, SNN) and not isinstance(r, m.SNNVectorized)
        os.environ["BRAIN_SNN_MODE"] = "vectorized"
        r = m.load_snn(path)
        assert isinstance(r, m.SNNVectorized)
    finally:
        os.environ["BRAIN_SNN_MODE"] = ""
        os.remove(path)


def test_missing_file_returns_none():
    """缺失文件返回 None。"""
    from services.brain import snn_vectorized as m
    assert m.load_snn("/tmp/_nonexistent_snn_file_12345.json") is None


def test_hebbian_disabled_equivalence():
    """Hebbian 关闭时（推理路径）逐步等价。"""
    a, b = _make_default()
    a.enable_hebbian = False
    b.enable_hebbian = False
    a.inject_pattern([0, 3, 7], strength=2.0)
    b.inject_pattern([0, 3, 7], strength=2.0)
    for i in range(10):
        a.step()
        b.step()
        fa = {n.id for n in a.neurons if n.is_firing}
        fb = {n.id for n in b.neurons if n.is_firing}
        assert fa == fb, f"step{i+1} 不一致: 原版 {sorted(fa)} 向量化 {sorted(fb)}"
        assert a.get_outputs() == b.get_outputs()


def test_hebbian_enabled_equivalence():
    """Hebbian 开启时逐步等价（权重演化一致）。"""
    a, b = _make_default()
    a.enable_hebbian = True
    b.enable_hebbian = True
    a.inject_pattern([0, 1], strength=3.0)
    b.inject_pattern([0, 1], strength=3.0)
    for i in range(8):
        a.step()
        b.step()
        fa = {n.id for n in a.neurons if n.is_firing}
        fb = {n.id for n in b.neurons if n.is_firing}
        assert fa == fb, f"step{i+1} 不一致"


def test_fire_counts_match():
    """放电计数一致。"""
    a, b = _make_default()
    a.inject_pattern([0, 1, 2, 3, 4], strength=2.0)
    b.inject_pattern([0, 1, 2, 3, 4], strength=2.0)
    for _ in range(12):
        a.step()
        b.step()
    for i in range(a.num_neurons):
        assert a.neurons[i].fire_count == b.neurons[i].fire_count, (
            f"神经元 {i} fire_count 不一致: {a.neurons[i].fire_count} vs "
            f"{b.neurons[i].fire_count}"
        )
