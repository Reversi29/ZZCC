# -*- coding: utf-8 -*-
"""按子网隔离的静息契约测试（subnet rest，2026-12-31）。

覆盖（SNN 与 SNNVectorized 各跑一遍）：
 1. 无子网（P 为空）：无 persist_* 读数；子网存在但不是 persist → 与无子网逐位一致
 2. persist 子网（3 节点环，AHP=0）+ 主网 relax：主网每窗正常沉降（不兜底），
    环跨窗连续 012 轮转（沉降期继续振荡但不影响主网静默判定）；主网放电与无环基线一致
 3. 主网 reset 模式：reset_learning_state 跳过环，环跨窗不断
 4. 隔离约束：persist 子网有指向非本网的出边 → set_subnet 抛 ValueError（且不改状态）
 5. 静默判据忽略 P；事件队列只保留源在 P 的事件；_scale_membranes 不缩 P
 6. subnet_ahp：主网 ahp=0.15 时环（ahp=0）不自熄，set_ahp 不覆盖子网 AHP
"""
import heapq
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

CLASSES = [SNN, SNNVectorized]
RING = (0, 1, 2)          # persist 子网：0→1→2→0
SYM = {0: "0", 1: "1", 2: "2"}


def _build(cls, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0, with_subnet=True):
    """主网（16=INPUT, 17/18 中间, 19=高阈值漏电槽, 20=OUTPUT）+ 可选 clock 环。"""
    net = cls(24)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick
    net._exploration_rate = 0.0          # 关探索（否则随机改权重）
    net.rest_mode = rest_mode
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.rest_quench = 0.2
    net.max_rest_ticks = 60

    net.add_neuron(16, NeuronType.INPUT)
    net.add_neuron(17, NeuronType.EXCITATORY)
    net.add_neuron(18, NeuronType.EXCITATORY)
    net.add_neuron(19, NeuronType.EXCITATORY)
    net.add_neuron(20, NeuronType.OUTPUT)
    net.neurons[19].threshold = 10.0     # 只接收不放电 → 窗口结束留有残余膜电位
    net.connect(16, 17, weight=2.0, step=1)
    net.connect(17, 20, weight=2.0, step=2)
    net.connect(17, 19, weight=2.0, step=1)

    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)

    net.set_ahp(ahp_u, 15)               # 先全网 AHP，再由子网覆盖
    if with_subnet:
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=ring_ahp)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _pending_srcs(net):
    q = net._pending_events
    if hasattr(q, "_src"):
        return [int(x) for x in q._src[:q._n]]
    return [int(e[1]) for e in q]


def _push_event(net, arrive, src, tgt, w):
    """往在途事件队列塞一条事件（对象版 heapq / 向量化 EventQueue 都支持）。"""
    q = net._pending_events
    if hasattr(q, "push_bulk"):
        q.push_bulk([arrive], [src], [tgt], [w])
    else:
        heapq.heappush(q, (arrive, src, tgt, w))


def _window(net, inputs, strength=2.0):
    """跑一个窗口，返回逐 tick 活动 / 环序列 / 主网活动 / rest 读数。

    逐 tick 活动取自持久雪崩日志 `_sustained_fire_log`（每步每个放电神经元
    一条 (t, nid)）——它覆盖沉降 tick，而 activity_trace 只记窗口内的 tick。
    """
    t0 = net.time
    log = net._sustained_fire_log
    assert len(log) < net.SUSTAINED_LOG_CAP, "雪崩日志被裁剪，切片不可靠"
    log0 = len(log)
    out, boundary, wf, trace = net.step_with_learning(list(inputs), strength)
    span = net.time - t0
    per_tick = {}
    for t, nid in log[log0:]:
        per_tick.setdefault(int(t), []).append(int(nid))
    ring_seq = []
    main_active = []
    for t in range(t0 + 1, net.time + 1):
        act = sorted(per_tick.get(t, []))
        ring_seq.append("".join(SYM[x] for x in act if x in SYM))
        main_active.append(tuple(x for x in act if x not in SYM))
    return {
        "t0": t0, "t1": net.time, "span": span,
        "wf": {int(k): int(v) for k, v in wf.items()},
        "ring_seq": "".join(ring_seq), "main_active": main_active,
        "rest": dict(net._last_rest_info),
    }


def _expected_cycle(n):
    return ("012" * (n // 3 + 1))[:n]


# ── 1. 无子网：零变化 ───────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_no_subnet_zero_change(cls):
    base = _build(cls, with_subnet=False)
    assert base._persist_ids() == frozenset()
    w1 = _window(base, [16])
    ok, info = base.is_quiescent(0.01)
    assert "persist_pending" not in info and "persist_neurons" not in info
    w2 = _window(base, [16])
    assert w2["rest"]["mode"] == "relax"
    assert w2["rest"]["fallback_reset"] is False
    assert w2["rest"]["settle_ticks"] > 0
    assert "persist_neurons" not in w2["rest"]

    # 子网存在但不是 persist（P 仍为空）→ 与无子网逐位一致
    sub = _build(cls, with_subnet=False)
    sub.set_subnet([17], "hidden", rest_mode="relax")
    assert sub._persist_ids() == frozenset()
    v1 = _window(sub, [16])
    v2 = _window(sub, [16])
    assert v1["main_active"] == w1["main_active"]
    assert v2["main_active"] == w2["main_active"]
    assert v2["wf"] == w2["wf"]
    assert v2["rest"]["settle_ticks"] == w2["rest"]["settle_ticks"]
    assert v2["rest"]["max_membrane"] == w2["rest"]["max_membrane"]


# ── 2. persist 环 + 主网 relax ──────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_persist_ring_survives_relax(cls):
    net = _build(cls, rest_mode="relax", ahp_u=0.15, with_subnet=True)
    base = _build(cls, rest_mode="relax", ahp_u=0.15, with_subnet=False)  # 基线：无子网、不播种环
    w1 = _window(net, [16, 0])          # 播种环 + 主网输入
    assert w1["rest"]["persist_neurons"] == 3
    assert w1["ring_seq"] == _expected_cycle(len(w1["ring_seq"]))
    wins = [w1]
    for _ in range(4):
        wk = _window(net, [16])
        r = wk["rest"]
        assert r["mode"] == "relax"
        assert r["fallback_reset"] is False        # 主网真的沉降到静默，没走兜底强清
        assert r["settle_ticks"] > 0               # 主网有残余 → 沉降发生
        assert r["persist_neurons"] == 3
        wins.append(wk)

    # 环跨窗连续：所有窗口拼起来严格 012 轮转、每拍恰好一个环节点（沉降期也在走）
    all_ring = "".join(w["ring_seq"] for w in wins)
    assert all_ring == _expected_cycle(len(all_ring))
    # 每窗都有环放电（相位没丢）
    for w in wins:
        assert len(w["ring_seq"]) == w["span"] >= 10

    # 主网放电与「无 clock 子网」基线逐窗一致（环是孤立的，不污染主网）
    b1 = _window(base, [16])
    b2 = _window(base, [16])
    assert w1["main_active"] == b1["main_active"]
    assert wins[1]["main_active"] == b2["main_active"]
    assert wins[1]["wf"] == b2["wf"]
    assert wins[1]["rest"]["settle_ticks"] == b2["rest"]["settle_ticks"]


# ── 3. 主网 reset 模式：环不被清 ────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_persist_ring_survives_reset_mode(cls):
    net = _build(cls, rest_mode="reset", ahp_u=0.15, with_subnet=True)
    w1 = _window(net, [16, 0])
    wins = [w1]
    for _ in range(3):
        wk = _window(net, [16])
        assert wk["rest"]["mode"] == "reset"
        assert wk["rest"]["persist_neurons"] == 3
        wins.append(wk)
    all_ring = "".join(w["ring_seq"] for w in wins)
    assert all_ring == _expected_cycle(len(all_ring))
    # 主网确实被 reset（每窗同输入 → 同放电集合；环每窗 10 拍）
    wfs = [w["wf"] for w in wins[1:]]
    assert wfs[0] == wfs[1] == wfs[2]
    # 环的放电计数在增长（没被 reset 清零），且每窗都有环放电
    assert net.neurons[0].fire_count > 0
    assert all(len(w["ring_seq"]) == w["span"] for w in wins)


# ── 4. 隔离约束 ─────────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_persist_subnet_out_edge_rejected(cls):
    net = _build(cls, with_subnet=False)
    net.connect(0, 17, weight=0.5, step=1)      # 环 → 主网 出边
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    # 原子：失败后不留半成品
    assert all(net.neurons[i].subnet == "" for i in RING)
    assert "clock" not in net.subnet_rest
    assert net._persist_ids() == frozenset()
    # 断开后即可划分
    net.disconnect(0, 17)
    r = net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    assert r["persist_neurons"] == 3 and r["rest_mode"] == "persist"
    assert net._persist_ids() == frozenset(RING)


# ── 5. 静默判据 / 事件过滤 / 漏电 ───────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_quiescence_ignores_persist_subnet(cls):
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [0])                       # 只播种环，主网全程静默
    ok, info = net.is_quiescent(0.01)
    assert ok is True
    assert info["persist_neurons"] == 3
    assert info["pending"] == 0
    assert info["persist_pending"] >= 0
    assert info["max_membrane"] <= 0.01
    assert info["refractory"] == 0


@pytest.mark.parametrize("cls", CLASSES)
def test_reset_keeps_only_persist_events(cls):
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [16, 0])                   # 播种环
    _push_event(net, net.time + 5, 17, 19, 1.0)   # 再放一条主网在途事件
    srcs = _pending_srcs(net)
    assert any(s not in RING for s in srcs)      # 主网确有在途事件
    assert any(s in RING for s in srcs)          # 环也有在途事件
    fc0 = net.neurons[0].fire_count
    net.reset_learning_state()
    srcs2 = _pending_srcs(net)
    assert all(s in RING for s in srcs2)
    assert net.neurons[0].fire_count == fc0      # 环状态没被清
    assert net.neurons[17].membrane == 0.0       # 主网被清
    assert 17 not in net._fire_history


@pytest.mark.parametrize("cls", CLASSES)
def test_scale_membranes_skips_persist_subnet(cls):
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [0])
    net.neurons[0].membrane = 5.0
    net.neurons[17].membrane = 1.0
    if hasattr(net, "_mem"):
        net._needs_sync = False
        net._mem[0] = 5.0
        net._mem[17] = 1.0
    net._scale_membranes(0.5)                    # quench / rest_leak 同一条路径
    assert net.neurons[0].membrane == pytest.approx(5.0)     # P 不缩
    assert net.neurons[17].membrane == pytest.approx(0.5)
    if hasattr(net, "_mem"):
        assert float(net._mem[0]) == pytest.approx(5.0)
        assert float(net._mem[17]) == pytest.approx(0.5)


# ── 6. subnet_ahp ───────────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_subnet_ahp_ring_does_not_extinguish(cls):
    net = _build(cls, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0, with_subnet=True)
    wins = [_window(net, [16, 0])] + [_window(net, [16]) for _ in range(8)]
    total = sum(len(w["ring_seq"]) for w in wins)
    assert total >= sum(w["span"] for w in wins) - 1     # 环几乎每拍都在放
    assert all("0" in w["ring_seq"] for w in wins)       # 每窗都有环活动（不自熄）
    assert net.neurons[0].adapt == 0.0                   # 环 ahp=0 → 不积累适应
    assert net.neurons[17].adapt > 0.0                   # 主网 ahp=0.15 生效
    # set_ahp 之后子网 AHP 覆盖仍在（环仍是 0）
    net.set_ahp(0.15, 15)
    assert net.neurons[0].ahp_u == 0.0
    assert net.neurons[17].ahp_u == pytest.approx(0.15)
    # 对照：不给环降 AHP（ring_ahp=0.15）→ 环自熄
    ctrl = _build(cls, rest_mode="relax", ahp_u=0.15, ring_ahp=0.15, with_subnet=True)
    cw = [_window(ctrl, [16, 0])] + [_window(ctrl, [16]) for _ in range(8)]
    assert sum(len(w["ring_seq"]) for w in cw) < sum(len(w["ring_seq"]) for w in wins)
