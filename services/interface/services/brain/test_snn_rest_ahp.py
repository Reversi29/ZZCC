# -*- coding: utf-8 -*-
"""放电适应（AHP）与静息契约（rest_mode）测试（2026-12-31）。

覆盖：
 1. 默认关闭：ahp_u=0 → 阈值判定与无 AHP 完全一致，adapt 恒 0
 2. AHP 生效：放电后阈值上抬 u，再以 tau 指数回落；上抬期间同等强度不再放电
 3. 向量化实例：_adp 数组与对象同步，reset_learning_state 清零
 4. 环振荡器：无 AHP 持续振荡；AHP 足够大时自熄
 5. rest_mode=relax：沉降到静默（不触发兜底强清），再开窗结果与 reset 基线一致
 6. rest_mode=reset：强制清（现状），清后静默且适应量归零
 7. rest_leak：沉降阶段更快漏电 → 沉降 tick 更少
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

CLASSES = [SNN, SNNVectorized]


def _single(u):
    net = CLASSES[0](4)
    net.enable_hebbian = False
    net.neurons[1].threshold = 1.0
    net.set_ahp(u, 15)
    return net


def _ring(cls, u, L=3, w=1.2, T=40):
    net = cls(8)
    net.enable_hebbian = False
    net.set_ahp(u, 15)
    for i in range(L):
        net.neurons[i].threshold = 1.0
        net.connect(i, (i + 1) % L, weight=w, step=1)
    net.reset_stp()
    net.inject_input(0, 2.0)
    net._needs_sync = True
    fc = [x.fire_count for x in net.neurons]
    seq = []
    for _ in range(T):
        net.step()
        cur = [x.fire_count for x in net.neurons]
        seq.append(sum(1 for i in range(L) if cur[i] > fc[i]))
        fc = cur
    return seq


def _window_net(cls):
    net = cls(24)
    net.enable_hebbian = False
    net.add_neuron(0, NeuronType.INPUT)
    net.add_neuron(1, NeuronType.INPUT)
    net.add_neuron(5, NeuronType.EXCITATORY)
    net.add_neuron(6, NeuronType.EXCITATORY)
    net.add_neuron(10, NeuronType.OUTPUT)
    net.add_neuron(7, NeuronType.EXCITATORY)
    net.neurons[7].threshold = 10.0      # 只接收不放电 → 窗口结束留有残余膜电位
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)   # 向量化：_thr 缓存需重建
    net.connect(0, 5, weight=2.0, step=1)
    net.connect(1, 6, weight=2.0, step=1)
    net.connect(5, 10, weight=2.0, step=2)
    net.connect(6, 10, weight=2.0, step=2)
    return net


# ── 1. 默认关闭 ──────────────────────────────────────────────


def test_ahp_default_off():
    net = SNN(4)
    net.set_ahp(0.0)          # 显式关闭（环境可能配了 BRAIN_SNN_AHP_U）
    assert net.ahp_u == 0.0
    net.neurons[1].threshold = 1.0
    net.enable_hebbian = False
    net.inject_input(1, 1.05)
    net.step()
    assert net.neurons[1].fire_count == 1
    assert net.neurons[1].adapt == 0.0


# ── 2. AHP 生效 ──────────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_ahp_blocks_refire(cls):
    """u=0.3：t=1 放电后 adapt 抬高阈值，t=4 同强度不再放电；u=0 则放两次。"""
    off = cls(4)
    off.enable_hebbian = False
    off.neurons[1].threshold = 1.0
    off.set_ahp(0.0, 15)
    on = cls(4)
    on.enable_hebbian = False
    on.neurons[1].threshold = 1.0
    on.set_ahp(0.3, 15)

    for net in (off, on):
        net.inject_input(1, 1.05)
        net.step()          # t=1 → 放电
        assert net.neurons[1].fire_count == 1
        net.step()          # t=2
        net.step()          # t=3
        net.step()          # t=4（不应期已过：refractory_until=4，4>4 为假）
        net.inject_input(1, 1.05)
        net.step()          # t=5
    assert off.neurons[1].fire_count == 2
    assert on.neurons[1].fire_count == 1
    assert on.neurons[1].adapt > 0.1


def test_ahp_decay_matches_tau():
    net = _single(0.3)
    net.inject_input(1, 1.05)
    net.step()
    a1 = net.neurons[1].adapt
    # 放电当拍末尾就回落一次：0.3 → 0.3*(14/15)
    assert a1 == pytest.approx(0.3 * (1.0 - 1.0 / 15), abs=1e-6)
    net.step()
    a2 = net.neurons[1].adapt
    assert a2 == pytest.approx(0.3 * (1.0 - 1.0 / 15) ** 2, abs=1e-5)
    assert a2 < a1


def test_ahp_capped_by_max():
    net = _single(0.5)
    net.neurons[1].adapt = 0.85
    net.inject_input(1, 2.0)
    net.step()
    assert net.neurons[1].adapt <= net.ahp_max + 1e-9


# ── 3. 向量化实例 ────────────────────────────────────────────


def test_vectorized_adapt_array_and_reset():
    net = SNNVectorized(4)
    net.enable_hebbian = False
    net.neurons[1].threshold = 1.0
    net.set_ahp(0.3, 15)
    net.inject_input(1, 1.05)
    net.step()
    assert net.neurons[1].adapt == pytest.approx(0.28, abs=1e-4)
    ok, info = net.is_quiescent(0.01)
    assert info["max_adapt"] == pytest.approx(0.28, abs=1e-3)
    net.reset_learning_state()
    ok, info = net.is_quiescent(0.01)
    assert ok is True
    assert info["max_adapt"] == 0.0
    # 再开窗不应受旧适应量影响
    net.inject_input(1, 1.05)
    net.step()
    assert net.neurons[1].fire_count == 2


# ── 4. 环振荡器 ──────────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_ring_persists_without_ahp(cls):
    seq = _ring(cls, 0.0)
    assert sum(1 for x in seq if x > 0) >= 30


@pytest.mark.parametrize("cls", CLASSES)
def test_ring_extinguishes_with_ahp(cls):
    seq = _ring(cls, 0.2)
    # 前几拍振荡，随后连续 3 拍以上全空
    assert seq[0] > 0
    assert seq[-3:] == [0, 0, 0]


# ── 5/6/7. 静息契约 ──────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_relax_settles_and_matches_reset(cls):
    base = _window_net(cls)
    ins = [0, 1, 7]
    base.step_with_learning(ins, 2.0)
    _, _, wf_base, _ = base.step_with_learning(ins, 2.0)   # reset 基线（窗口2）

    rel = _window_net(cls)
    rel.rest_mode = "relax"
    rel.rest_eps = 0.01
    rel.rest_leak = 0.8
    rel.max_rest_ticks = 60
    rel.step_with_learning(ins, 2.0)
    r1 = dict(rel._last_rest_info)
    assert r1["mode"] == "relax" and r1["fallback_reset"] is False
    assert r1["settle_ticks"] == 0          # 新网络本来就是静默的
    _, _, wf_rel, _ = rel.step_with_learning(ins, 2.0)
    r2 = dict(rel._last_rest_info)
    assert r2["fallback_reset"] is False    # 真的沉降了，没走兜底强清
    assert r2["settle_ticks"] > 0
    assert wf_rel == wf_base


@pytest.mark.parametrize("cls", CLASSES)
def test_reset_mode_clears(cls):
    net = _window_net(cls)
    net.set_ahp(0.3, 15)
    net.rest_mode = "reset"
    net.step_with_learning([0, 1, 7], 2.0)
    assert net.neurons[5].adapt > 0.0
    net._prepare_rest()
    assert net._last_rest_info["mode"] == "reset"
    ok, info = net.is_quiescent(0.01)
    assert ok is True
    assert info["max_adapt"] == 0.0
    assert net.neurons[5].membrane == 0.0


@pytest.mark.parametrize("cls", CLASSES)
def test_rest_leak_speeds_settle(cls):
    ticks = {}
    for leak in (1.0, 0.8):
        net = _window_net(cls)
        net.rest_mode = "relax"
        net.rest_eps = 0.01
        net.rest_leak = leak
        net.max_rest_ticks = 300
        net.step_with_learning([0, 1, 7], 2.0)
        net.step_with_learning([0, 1, 7], 2.0)
        ticks[leak] = net._last_rest_info["settle_ticks"]
    assert ticks[0.8] < ticks[1.0]
