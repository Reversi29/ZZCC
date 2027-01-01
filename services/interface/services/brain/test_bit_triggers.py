# -*- coding: utf-8 -*-
"""位值编码触发（2027-01-01，第三步闭环 + 第七步每 bit 一条读出）单测。

``SNNRegion._bit_triggers(signal)``：算术求值 → bit3/bit2 → 置位 S0/S1。
- bit3=1 → S0(45272) 注入 10.0（3+5=8、10+0=10 → {45272: 10.0}）
- bit2=1 → S1(45273) 注入 10.0（3+4=7 → {45273: 10.0}；7 的 bit3=0）
- 两位都 1 → 两个键都注入（12 → {45272: 10.0, 45273: 10.0}）
- 两位都 0（1+0=1）→ {}（不置位 → 使能 0.8 不过阈 → 不读出）
- 非算术题（报销/你好）→ {}
- payload 缺失 / 非 dict → {}
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn_region import (  # noqa: E402
    SNNRegion, _BIT_SET_NEURON, _BIT_SET_STRENGTH,
)

_BIT2_SET = 45273   # latch 置位 S1（bit2=1 → 置位 H1）


def _region():
    # 只测纯函数逻辑：绕过 __init__（不需要加载整网）
    return SNNRegion.__new__(SNNRegion)


def _sig(text):
    return SimpleNamespace(payload={"text": text})


def test_bit3_set_for_8():
    r = _region()
    assert r._bit_triggers(_sig("3加5等于几")) == {
        _BIT_SET_NEURON: _BIT_SET_STRENGTH}


def test_bit3_set_for_10():
    r = _region()
    assert r._bit_triggers(_sig("10加0等于几")) == {
        _BIT_SET_NEURON: _BIT_SET_STRENGTH}


def test_bit2_set_for_7():
    """7 = 0b111 → bit3=0、bit2=1 → 只置位 S1（每 bit 一条置位）。"""
    r = _region()
    assert r._bit_triggers(_sig("3加4等于几")) == {_BIT2_SET: _BIT_SET_STRENGTH}


def test_both_bits_set_for_12():
    """12 = 0b1100 → bit3=1、bit2=1 → 两个置位键都返回。"""
    r = _region()
    assert r._bit_triggers(_sig("6加6等于几")) == {
        _BIT_SET_NEURON: _BIT_SET_STRENGTH, _BIT2_SET: _BIT_SET_STRENGTH}


def test_no_bit_no_trigger():
    """1 → bit3=0、bit2=0 → 不置位（使能帧 0.8 不过阈，不读出）。"""
    r = _region()
    assert r._bit_triggers(_sig("1加0等于几")) == {}


def test_non_arithmetic_no_trigger():
    r = _region()
    for t in ("报销", "你好", "今天天气怎么样"):
        assert r._bit_triggers(_sig(t)) == {}


def test_missing_payload_no_trigger():
    r = _region()
    assert r._bit_triggers(SimpleNamespace(payload=None)) == {}
    assert r._bit_triggers(SimpleNamespace()) == {}
