# -*- coding: utf-8 -*-
"""逻辑位读出账本（记账型，2027-01-01）单测。

O(45275) 是「这一位 = 1」的单脉冲读出。本文件只测账本：
  - `_record_logic_bit_readout`：**按窗口**记 bit（O 本窗放电 → bit=1），
    写 `_stats["logic_bit_readout_*"]`；
  - `_decode_output` 把账本放进 `memory_updates["logic_bit_readout"]`
    （不改 decision / confidence，与 clock_readout 同模式）；
  - 常量与 latch 线上拓扑一致（O=45275、槽=45462、中继=45463）。

为什么不能看 last_fire_time：它是历史累积（推理前不 reset），O 放过一次后
永远 >= 0，用它判位值会把「这一窗读出的位」和「曾经放过电」混为一谈。
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_region import (  # noqa: E402
    SNNRegion,
    _LOGIC_BIT_OUT_NID,
    _LOGIC_BIT_RELAY_NID,
    _LOGIC_BIT_SLOT_NID,
)


def _light():
    r = SNNRegion.__new__(SNNRegion)
    r._stats = {}
    r._last_logic_bit_readout = None
    return r


def test_constants_match_latch_topology():
    """常量必须与线上 latch 拓扑一致（O=45275、槽=45462、中继=45463）。"""
    assert _LOGIC_BIT_OUT_NID == 45275
    assert _LOGIC_BIT_SLOT_NID == 45462
    assert _LOGIC_BIT_RELAY_NID == 45463


def test_no_fire_bit_zero():
    """O 本窗没放电：只记窗数，bit=0。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[16, 17], window_fires={16: 1})
    assert info["nid"] == 45275 and info["window"] == 1
    assert info["fired"] is False and info["bit"] == 0
    assert info["fires_in_window"] == 0
    assert r._stats["logic_bit_readout_windows"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 0


def test_fire_in_window_fires_bit_one():
    """window_fires 记到 O：fired=True，bit=1。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[], window_fires={45275: 1})
    assert info["fired"] is True and info["bit"] == 1
    assert info["fires_in_window"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 1
    assert r._stats["logic_bit_readout_last"]["bit"] == 1


def test_fire_in_active_only_also_bit_one():
    """window_fires 缺失但 O 落在 active（最近 10 tick 放电集）→ bit=1。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[45275, 16], window_fires=None)
    assert info["fired"] is True and info["bit"] == 1
    assert info["fires_in_window"] == 0


def test_bit_is_window_scoped_not_cumulative():
    """上一窗放过电，本窗没放 → bit=0（不被历史放电污染）。"""
    r = _light()
    a = r._record_logic_bit_readout(active=[45275], window_fires={45275: 1})
    b = r._record_logic_bit_readout(active=[16], window_fires={16: 1})
    assert a["bit"] == 1 and b["bit"] == 0
    assert r._stats["logic_bit_readout_windows"] == 2
    assert r._stats["logic_bit_readout_fired_windows"] == 1


def test_never_raises():
    """账本内部任何异常都吞掉（返回 {}），不影响解码。"""
    r = _light()
    r._stats = None
    assert r._record_logic_bit_readout(active=[45275]) == {}
    r2 = _light()
    assert r2._record_logic_bit_readout(active=None, window_fires=None)["bit"] == 0


# ── _decode_output 集成：memory_updates["logic_bit_readout"] ─────────

def _fresh_region(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    # 不让线上 data/snn_subnets.json 被应用（避免测试依赖线上配置）
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    return r


def test_decode_output_attaches_logic_bit_readout(tmp_path, monkeypatch):
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = None
    for n in r.snn.neurons:
        if n.neuron_type == NeuronType.OUTPUT and r._decision_for_output(n.id) is not None:
            out_nid = n.id
            break
    assert out_nid is not None, "默认网络里应有带决策名的输出神经元"
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, 45275],
                           window_fires={out_nid: 1, 45275: 1})
    assert res is not None
    br = res.memory_updates["logic_bit_readout"]
    assert br["nid"] == 45275 and br["fired"] is True and br["bit"] == 1
    assert br["fires_in_window"] == 1
    assert r._stats["logic_bit_readout_windows"] == 1
    # 同窗时钟账本照记（两个账本互不干扰）
    assert "clock_readout" in res.memory_updates


def test_decode_output_records_window_even_without_output(tmp_path, monkeypatch):
    """没有输出放电（_decode_output 返回 None）也照记一窗账本。"""
    r = _fresh_region(tmp_path, monkeypatch)
    res = r._decode_output({}, active=[16], window_fires=None)
    assert res is None
    assert r._stats["logic_bit_readout_windows"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 0
