# -*- coding: utf-8 -*-
"""位值编码触发（2027-01-01，第三步闭环）单测。

``SNNRegion._bit_triggers(signal)``：算术求值 → bit3 → 置位 S0（45272）。
- 位=1（3+5=8、10+0=10）→ {45272: 10.0}（10.0 穿过 relax quench 0.2 后 2.0 过阈）
- 位=0（3+4=7）→ {}（不置位 → 使能 0.8 不过阈 → 不读出）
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


def test_bit3_zero_no_trigger():
    r = _region()
    assert r._bit_triggers(_sig("3加4等于几")) == {}   # 7 → bit3=0


def test_non_arithmetic_no_trigger():
    r = _region()
    for t in ("报销", "你好", "今天天气怎么样"):
        assert r._bit_triggers(_sig(t)) == {}


def test_missing_payload_no_trigger():
    r = _region()
    assert r._bit_triggers(SimpleNamespace(payload=None)) == {}
    assert r._bit_triggers(SimpleNamespace()) == {}
