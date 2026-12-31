# -*- coding: utf-8 -*-
"""决策后主动熄灭（rest_quench）测试（2026-12-31）。

rest_quench 语义：relax 模式开窗前，若 rest_quench ∈ (0,1) 且网络非静默，
先施加一次全局抑制脉冲（全部膜电位 × rest_quench），再走原来的零输入沉降；
默认 0=关闭（零行为变化）；reset / persist 不受影响。

覆盖：
 1. 默认关闭零变化：quench=0 时读数与直接 settle_to_rest 完全一致、不标记生效
 2. quench 生效后 settle 更快（tick 更少），且 info 记录生效
 3. quench 沉降后与 reset 基线一致（window_fires / outputs 相同，无兜底强清）
 4. 向量化路径：数组与对象一致（_mem 与 neurons[i].membrane 同步）
 5. reset / persist 不受影响
 6. 参数解析：仅 (0,1) 有效

注意：每个用例显式设置 ahp / rest_mode / rest_quench，不依赖环境变量默认值。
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


def _window_net(cls, ahp_u=0.0):
    """与 test_snn_rest_ahp._window_net 同构：窗口结束后留有残余膜电位。"""
    net = cls(24)
    net.enable_hebbian = False
    net.set_ahp(ahp_u, 15)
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
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.max_rest_ticks = 300
    net.rest_quench = 0.0
    return net


INS = [0, 1, 7]


def _run_two_windows(cls, quench, ahp_u=0.0, mode="relax", leak=0.8):
    net = _window_net(cls, ahp_u)
    net.rest_mode = mode
    net.rest_leak = leak
    net.rest_quench = quench
    net.step_with_learning(INS, 2.0)                    # 窗口1
    r1 = dict(net._last_rest_info)
    outputs, _b, wf, _tr = net.step_with_learning(INS, 2.0)  # 窗口2（开窗前沉降）
    r2 = dict(net._last_rest_info)
    return net, r1, r2, outputs, wf


# ── 1. 默认关闭零变化 ────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_quench_off_is_noop(cls):
    """quench=0：不施加 quench，读数与旧路径（直接 settle_to_rest）完全一致。"""
    net = _window_net(cls)
    net.rest_mode = "relax"
    net.rest_quench = 0.0
    net.step_with_learning(INS, 2.0)
    _ok, pre = net.is_quiescent(net.rest_eps)
    info = dict(net._prepare_rest())

    direct = _window_net(cls)
    direct.rest_mode = "relax"
    direct.rest_quench = 0.0
    direct.step_with_learning(INS, 2.0)
    d = direct.settle_to_rest(direct.max_rest_ticks, direct.rest_eps)

    assert info["quench"] == 0.0
    assert info["quench_applied"] is False
    assert info["settle_ticks"] == d["ticks"]
    assert info["max_membrane"] == pre["max_membrane"]
    assert info.get("quiescent") is d["quiescent"]
    assert "max_membrane_after_quench" not in info


def test_parse_rest_quench_only_open_interval():
    for bad in (0, 0.0, -0.1, 1, 1.0, 1.5, 2.0, None, "abc", float("nan")):
        assert SNN._parse_rest_quench(bad) == 0.0
    for ok in (0.1, 0.2, 0.5, 0.99, "0.3"):
        assert SNN._parse_rest_quench(ok) == pytest.approx(float(ok))


# ── 2. quench 生效 → settle 更快 ──────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_quench_speeds_settle(cls):
    """无额外漏电（leak=1.0）时，quench 越小沉降越快。"""
    ticks = {}
    for q in (0.0, 0.5, 0.2):
        _net, _r1, r2, _o, _wf = _run_two_windows(cls, q, leak=1.0)
        ticks[q] = r2["settle_ticks"]
        assert r2["fallback_reset"] is False
        if q > 0:
            assert r2["quench_applied"] is True
            assert r2["quench"] == pytest.approx(q)
            assert r2["max_membrane_after_quench"] == pytest.approx(
                r2["max_membrane"] * q, abs=1e-3)
        else:
            assert r2["quench_applied"] is False
    assert ticks[0.2] < ticks[0.5] < ticks[0.0]


@pytest.mark.parametrize("cls", CLASSES)
def test_quench_not_applied_when_already_quiescent(cls):
    net = _window_net(cls)
    net.rest_mode = "relax"
    net.rest_quench = 0.2
    info = net._prepare_rest()          # 新网络本就静默
    assert info["settle_ticks"] == 0
    assert info["quench_applied"] is False
    assert info.get("quiescent", True) is True   # 已静默时原实现不写该键
    assert "max_membrane_after_quench" not in info


# ── 3. quench 沉降后与 reset 基线一致 ────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("ahp_u", [0.0, 0.15])
def test_quench_matches_reset_baseline(cls, ahp_u):
    base = _window_net(cls, ahp_u)
    base.rest_mode = "reset"
    base.rest_quench = 0.2              # reset 不受影响
    base.step_with_learning(INS, 2.0)
    out_base, _b, wf_base, _tr = base.step_with_learning(INS, 2.0)

    rel = _window_net(cls, ahp_u)
    rel.rest_mode = "relax"
    rel.rest_quench = 0.2
    rel.step_with_learning(INS, 2.0)
    out_rel, _b2, wf_rel, _tr = rel.step_with_learning(INS, 2.0)
    r2 = dict(rel._last_rest_info)

    assert r2["mode"] == "relax"
    assert r2["quench_applied"] is True
    assert r2["fallback_reset"] is False
    assert r2["settle_ticks"] > 0
    assert wf_rel == wf_base
    assert out_rel == out_base
    assert base._last_rest_info == {"mode": "reset", "settle_ticks": 0,
                                    "fallback_reset": False}


# ── 4. 向量化路径：数组与对象一致 ────────────────────────────


def test_vectorized_quench_keeps_arrays_and_objects_consistent():
    net = _window_net(SNNVectorized)
    net.rest_mode = "relax"
    net.rest_quench = 0.2
    net.step_with_learning(INS, 2.0)
    info = net._prepare_rest()
    assert info["quench_applied"] is True
    assert info["fallback_reset"] is False
    # 数组是权威态：_mem 与对象膜电位必须逐神经元一致
    mem = net._mem
    for i, n in enumerate(net.neurons):
        assert abs(float(mem[i]) - n.membrane) <= 1e-5
    ok, q = net.is_quiescent(net.rest_eps)
    assert ok is True
    assert q["max_membrane"] <= net.rest_eps
    # 再开窗不应受残余膜电位/适应量影响：与 reset 基线一致
    base = _window_net(SNNVectorized)
    base.rest_mode = "reset"
    base.step_with_learning(INS, 2.0)
    out_b, _b, wf_b, _tr = base.step_with_learning(INS, 2.0)
    out_r, _b2, wf_r, _tr = net.step_with_learning(INS, 2.0)
    assert wf_r == wf_b
    assert out_r == out_b


# ── 5. reset / persist 不受影响 ──────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_reset_mode_ignores_quench(cls):
    net = _window_net(cls, 0.3)
    net.rest_mode = "reset"
    net.rest_quench = 0.2
    net.step_with_learning(INS, 2.0)
    assert net.neurons[5].adapt > 0.0
    net._prepare_rest()
    info = dict(net._last_rest_info)
    assert info == {"mode": "reset", "settle_ticks": 0, "fallback_reset": False}
    ok, q = net.is_quiescent(0.01)
    assert ok is True
    assert q["max_adapt"] == 0.0
    assert net.neurons[5].membrane == 0.0
    assert "quench_applied" not in info


@pytest.mark.parametrize("cls", CLASSES)
def test_persist_mode_ignores_quench(cls):
    """persist 不沉降也不缩放膜电位——开 quench 也不改变其状态。"""
    net = _window_net(cls, 0.3)
    net.rest_mode = "persist"
    net.rest_quench = 0.2
    net.step_with_learning(INS, 2.0)
    _ok, before = net.is_quiescent(net.rest_eps)
    mem_before = [n.membrane for n in net.neurons]
    net._prepare_rest()
    info = dict(net._last_rest_info)
    assert info["mode"] == "persist"
    assert info.get("quench_applied", False) is False
    mem_after = [n.membrane for n in net.neurons]
    assert mem_after == pytest.approx(mem_before, abs=1e-9)
    _ok2, after = net.is_quiescent(net.rest_eps)
    assert after["max_membrane"] == pytest.approx(before["max_membrane"], abs=1e-6)
