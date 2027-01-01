# -*- coding: utf-8 -*-
"""位值编码触发（2027-01-01，第三步闭环 + 第七步每 bit 一条读出 + §8.20 扩 4 位）单测。

``SNNRegion._bit_triggers(signal)``：算术求值 → bit3..bit0 → 置位 S3/S2/S1/S0，
另注入 bit_valid（VALID，46209，0≤值≤15 恒触发）。

- bit3=1 → S3(45272)（3+5=8、10+0=10）
- bit2=1 → S2(45273)（3+4=7）
- bit1=1 → S1(46183)（1+1=2、7=0b0111）
- bit0=1 → S0(46189)（1+0=1、7=0b0111）
- 四位全 1 → 15（9+6）
- 0 → 只有 VALID（0+0=0）
- >15 / 负数 → {}（VALID 也不注入：网内无对应位读出）
- 非算术题（报销/你好）→ {}
- payload 缺失 / 非 dict → {}
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn_region import (  # noqa: E402
    SNNRegion, _BIT_SET_NEURON, _BIT_SET_STRENGTH, _BIT_READOUTS,
    _BIND_VALID_NID,
)

_BIT2_SET = _BIT_READOUTS[2]["set_nid"]   # 45273
_BIT1_SET = _BIT_READOUTS[1]["set_nid"]   # 46183
_BIT0_SET = _BIT_READOUTS[0]["set_nid"]   # 46189
_VALID = _BIND_VALID_NID                  # 46209
_S = float(_BIT_SET_STRENGTH)


def _region():
    # 只测纯函数逻辑：绕过 __init__（不需要加载整网）
    return SNNRegion.__new__(SNNRegion)


def _sig(text):
    return SimpleNamespace(payload={"text": text})


def test_bit3_set_for_8():
    """8 = 0b1000 → S3 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("3加5等于几")) == {
        _BIT_SET_NEURON: _S, _VALID: _S}


def test_bit3_bit1_set_for_10():
    """10 = 0b1010 → S3 + S1 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("10加0等于几")) == {
        _BIT_SET_NEURON: _S, _BIT1_SET: _S, _VALID: _S}


def test_bits_2_1_0_set_for_7():
    """7 = 0b0111 → S2 + S1 + S0 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("3加4等于几")) == {
        _BIT2_SET: _S, _BIT1_SET: _S, _BIT0_SET: _S, _VALID: _S}


def test_both_high_bits_set_for_12():
    """12 = 0b1100 → S3 + S2 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("6加6等于几")) == {
        _BIT_SET_NEURON: _S, _BIT2_SET: _S, _VALID: _S}


def test_bit1_set_for_2():
    """2 = 0b0010 → S1 + VALID（1+1=2）。"""
    r = _region()
    assert r._bit_triggers(_sig("1加1等于几")) == {
        _BIT1_SET: _S, _VALID: _S}


def test_bit0_set_for_1():
    """1 = 0b0001 → S0 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("1加0等于几")) == {
        _BIT0_SET: _S, _VALID: _S}


def test_all_four_bits_for_15():
    """15 = 0b1111 → 四个置位 + VALID。"""
    r = _region()
    assert r._bit_triggers(_sig("9加6等于几")) == {
        _BIT_SET_NEURON: _S, _BIT2_SET: _S, _BIT1_SET: _S,
        _BIT0_SET: _S, _VALID: _S}


def test_zero_only_valid():
    """0 = 0b0000 → 不置位，只有 VALID（零由 VALID 驱动）。"""
    r = _region()
    assert r._bit_triggers(_sig("0加0等于几")) == {_VALID: _S}


def test_out_of_range_no_trigger():
    """>15（4 位读不出）→ {}，VALID 也不注入 → 全链静默。"""
    r = _region()
    assert r._bit_triggers(_sig("20加0等于几")) == {}


def test_non_arithmetic_no_trigger():
    r = _region()
    for t in ("报销", "你好", "今天天气怎么样"):
        assert r._bit_triggers(_sig(t)) == {}


def test_missing_payload_no_trigger():
    r = _region()
    assert r._bit_triggers(SimpleNamespace(payload=None)) == {}
    assert r._bit_triggers(SimpleNamespace()) == {}
