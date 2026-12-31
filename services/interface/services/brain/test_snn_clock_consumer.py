# -*- coding: utf-8 -*-
"""时钟读出消费者（记账型，2026-12-31）单测。

「消费者」= 下游谁读 208（readout.clock）的读出脉冲。本版只做记账型：
  - SNNRegion._record_clock_readout：每窗记 1 条账本（208 是否在 active /
    距上次读出多少 tick / 相邻读出间隔），写 _stats["clock_readout_*"]；
  - _decode_output 把账本放进 memory_updates["clock_readout"]（不改 decision /
    confidence）；
  - 208 不进 snn._actual_firing_exc（防抑制重连把它当高活动靶点连抑制边）；
  - development._pick_inh_targets 跳过子网成员（subnet != ""）——208/环边不被
    抑制边改写时序。
"""
import os
import sys
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_region import SNNRegion, _CLOCK_READOUT_NID  # noqa: E402


# ── 轻量实例（不走 SNNRegion.__init__，只测账本逻辑）─────────────

def _light(last_tick=-1, now=0):
    r = SNNRegion.__new__(SNNRegion)
    r._stats = {}
    r._clock_readout_state = {"last_tick": -1, "gaps": [], "gap_hist": {}}
    r._last_clock_readout = None
    ns = [types.SimpleNamespace(id=i, last_fire_time=-1) for i in range(240)]
    if last_tick >= 0:
        ns[_CLOCK_READOUT_NID].last_fire_time = last_tick
    r.snn = types.SimpleNamespace(neurons=ns, time=now)
    return r, ns


def test_constant_is_208():
    assert _CLOCK_READOUT_NID == 208


def test_no_fire_counts_window_only():
    """208 没放电：只记窗数，fired=False，fires 不增。"""
    r, _ = _light()
    info = r._record_clock_readout(active=[16, 17], window_fires={16: 1})
    assert info["nid"] == 208 and info["window"] == 1
    assert info["fired"] is False and info["fires_in_window"] == 0
    assert info["last_fire_tick"] is None and info["ticks_since_last"] is None
    assert r._stats["clock_readout_windows"] == 1
    assert r._stats["clock_readout_fires"] == 0
    assert r._stats["clock_readout_fired_windows"] == 0


def test_fire_in_active_recorded():
    """208 落在 active：fired=True，记账 fires=1、相位年龄=当前tick-放电tick。"""
    r, _ = _light(last_tick=11, now=13)
    info = r._record_clock_readout(active=[208, 16], window_fires={208: 1})
    assert info["fired"] is True and info["fires_in_window"] == 1
    assert info["last_fire_tick"] == 11 and info["ticks_since_last"] == 2
    assert r._stats["clock_readout_fires"] == 1
    assert r._stats["clock_readout_fired_windows"] == 1
    assert r._stats["clock_readout_last_tick"] == 11
    assert r._stats["clock_readout_last"]["window"] == 1


def test_gap_mode_is_clock_period():
    """相邻两次读出的 tick 间隔 → 众数（应≈clock_period）。"""
    r, ns = _light()
    for t in (11, 22, 33):
        ns[208].last_fire_time = t
        r.snn.time = t + 1
        info = r._record_clock_readout(active=[208])
        assert info["gap"] == (None if t == 11 else 11)
    assert r._stats["clock_readout_fires"] == 3
    assert r._stats["clock_readout_gap_mode"] == 11
    assert r._clock_readout_state["gaps"] == [11, 11]


def test_same_tick_not_double_counted():
    """同一放电 tick 被多窗看到：fires 只记 1 次，窗数/可见窗数照常累加。"""
    r, _ = _light(last_tick=11, now=12)
    r._record_clock_readout(active=[208])
    r._record_clock_readout(active=[208])
    assert r._stats["clock_readout_fires"] == 1
    assert r._stats["clock_readout_windows"] == 2
    assert r._stats["clock_readout_fired_windows"] == 2


def test_fire_outside_active_window():
    """208 放过但已滑出 active（>10 tick）：fired=False，fires 仍按 last_fire_time 记。"""
    r, _ = _light(last_tick=11, now=30)
    info = r._record_clock_readout(active=[16])
    assert info["fired"] is False
    assert info["last_fire_tick"] == 11 and info["ticks_since_last"] == 19
    assert r._stats["clock_readout_fires"] == 1
    assert r._stats["clock_readout_fired_windows"] == 0


def test_never_raises():
    """账本内部任何异常都吞掉（返回 {}），不影响解码。"""
    r, _ = _light()
    r._stats = None
    assert r._record_clock_readout(active=[208]) == {}


# ── 逐拍补齐（2026-12-31）：窗口采样假象 ─────────────────────────

class _PadNeurons:
    """按需补位的神经元表：22234 这类大 id 也能安全访问（默认不放电）。"""

    def __init__(self, base):
        self._base = base
        self._pad = types.SimpleNamespace(id=-1, last_fire_time=-1)

    def __len__(self):
        return max(len(self._base), 22240)

    def __getitem__(self, i):
        if 0 <= i < len(self._base):
            return self._base[i]
        return self._pad


def _light_with_hist(hist, persist=()):
    r, ns = _light()
    r.snn.neurons = _PadNeurons(ns)
    r.snn._fire_history = {int(k): list(v) for k, v in hist.items()}
    for k, v in hist.items():
        if v and int(k) < len(ns):
            ns[int(k)].last_fire_time = v[-1]
    r.snn._persist_ids = lambda: frozenset(persist)
    return r, ns


def test_multiple_fires_in_one_window_all_counted():
    """一窗内 208 放了多次（含沉降拍）：全部记账，gap=11 而非 22。"""
    r, _ = _light_with_hist({208: [11, 22, 33]})
    info = r._record_clock_readout(active=[208])
    assert info["last_fire_tick"] == 33
    assert info["gap"] == 11
    assert r._stats["clock_readout_fires"] == 3
    assert r._stats["clock_readout_gap_mode"] == 11
    assert r._clock_readout_state["gaps"] == [11, 11]


def test_ring_gap_mode_from_persist_neurons():
    """环周期取自 persist 子网（排除 208）：沉降期 208 静音也能读出 11。"""
    r, _ = _light_with_hist(
        {208: [12, 34], 22234: [11, 22, 33]}, persist=(208, 22234, 22235))
    info = r._record_clock_readout(active=[])
    assert info["ring_gap_mode"] == 11
    assert info["ring_last_tick"] == 33
    assert info["ring_gap"] == 11
    assert r._stats["clock_readout_ring_gap_mode"] == 11
    # 208 的读出节奏与环周期解耦（这里 208 间隔 22，环 11）
    assert r._stats["clock_readout_gap_mode"] == 22


def test_ring_metric_absent_without_persist():
    """无 persist 子网（影子/未启用）→ 环读数缺省，不报错。"""
    r, _ = _light_with_hist({208: [11]}, persist=())
    info = r._record_clock_readout(active=[208])
    assert info["ring_gap_mode"] == 0
    assert info["ring_last_tick"] is None


def test_ring_metric_keeps_history_across_reset():
    """persist 环的 _fire_history 跨 reset 保留：下一次调用只补新拍，不重复记。"""
    r, _ = _light_with_hist({22234: [11, 22]}, persist=(22234,))
    r._record_clock_readout(active=[])
    r.snn._fire_history[22234].append(33)
    info = r._record_clock_readout(active=[])
    assert info["ring_last_tick"] == 33
    assert r._clock_readout_state["ring_gap_hist"] == {"11": 2}


# ── _decode_output 集成：memory_updates["clock_readout"] ─────────

def _fresh_region(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    # 不让线上 data/snn_subnets.json 被应用（避免测试依赖线上配置）
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    return r


def test_decode_output_attaches_clock_readout(tmp_path, monkeypatch):
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = None
    for n in r.snn.neurons:
        if n.neuron_type == NeuronType.OUTPUT and r._decision_for_output(n.id) is not None:
            out_nid = n.id
            break
    assert out_nid is not None, "默认网络里应有带决策名的输出神经元"
    now = int(r.snn.time)
    r.snn.neurons[_CLOCK_READOUT_NID].last_fire_time = now
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True},
                           active=[_CLOCK_READOUT_NID, out_nid],
                           window_fires={_CLOCK_READOUT_NID: 1})
    assert res is not None
    cr = res.memory_updates["clock_readout"]
    assert cr["nid"] == 208 and cr["fired"] is True
    assert cr["fires_in_window"] == 1 and cr["last_fire_tick"] == now
    assert r._stats["clock_readout_windows"] == 1
    assert r._stats["clock_readout_fires"] == 1


def test_decode_output_records_window_even_without_output(tmp_path, monkeypatch):
    """没有输出放电（_decode_output 返回 None）也照记一窗账本。"""
    r = _fresh_region(tmp_path, monkeypatch)
    res = r._decode_output({}, active=[16], window_fires=None)
    assert res is None
    assert r._stats["clock_readout_windows"] == 1
    assert r._stats["clock_readout_fires"] == 0


# ── 保护：子网成员不被抑制重连当靶点 ───────────────────────────

def test_pick_inh_targets_skips_subnet_members(monkeypatch):
    """subnet != "" 的神经元（时钟环 / 208 读出 / 种子）不进抑制靶点候选。"""
    from services.brain.development import DevelopmentDriver
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = SNN(64)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    for nid in range(8, 16):
        net.add_neuron(nid, NeuronType.EXCITATORY)
        net.neurons[nid].fire_count = 10
    net.add_neuron(3, NeuronType.EXCITATORY)
    net.neurons[3].fire_count = 100
    drv = DevelopmentDriver(net, {})
    # 对照：不挂子网时 3 是高活动兴奋 → 应在候选里
    assert 3 in drv._pick_inh_targets(2, exclude={2})
    net.neurons[3].subnet = "clock"        # 挂上子网 → 被排除
    cands = drv._pick_inh_targets(2, exclude={2})
    assert 3 not in cands
    assert set(range(8, 16)) <= set(cands)


def test_hebbian_update_freezes_subnet_edges(monkeypatch):
    """声明式子网边（任一端点 subnet != ""）不做 STDP 增/减，也不吃全局权重衰减。

    背景（离线实测）：live 第 1 窗 STDP 把 22235→22234 从 1.0 削到 0.95
    （< 阈值 1.0）→ 时钟环停振。冻结后环边权重恒为声明值。
    """
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = SNN(64)
    net.enable_hebbian = True
    net.enable_istdp = False
    net.weight_decay = 0.01
    for nid in (0, 1, 2, 3):
        net.add_neuron(nid, NeuronType.EXCITATORY)
    net.connect(0, 1, weight=1.0, step=1)     # 子网内边（clock 环）
    net.connect(2, 3, weight=1.0, step=1)     # 对照：普通边
    net.neurons[0].subnet = "clock"
    net.neurons[1].subnet = "clock"
    # 0/2 先放（t=5），1/3 后放（t=6）：gap=1 落在 LTP 窗口内
    net.neurons[0].last_fire_time = 5
    net.neurons[2].last_fire_time = 5
    net.neurons[1].last_fire_time = 6
    net.neurons[3].last_fire_time = 6
    w_sub0 = net.out_edges[0][1].weight
    w_ctl0 = net.out_edges[2][3].weight
    net._hebbian_update(6, {1, 3})
    assert net.out_edges[0][1].weight == w_sub0, "子网边权重不应被 STDP 改写"
    assert net.out_edges[2][3].weight != w_ctl0, "对照边应被 STDP 改写（证明 STDP 真的跑了）"
    # 全局衰减：只作用于非子网边
    w_sub1 = net.out_edges[0][1].weight
    w_ctl1 = net.out_edges[2][3].weight
    net._hebbian_update(7, set())
    assert net.out_edges[0][1].weight == w_sub1, "子网边不应被权重衰减"
    assert net.out_edges[2][3].weight < w_ctl1, "对照边应被衰减"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
