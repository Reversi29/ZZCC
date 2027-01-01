# -*- coding: utf-8 -*-
"""业务侧消费 SNN 位读出（2027-01-01，§8.15）：routers/chat.py 的两个纯函数。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from routers.chat import _snn_bit_readout, _snn_bits_match  # noqa: E402


def _rd(value, b3, b2, window=7):
    return {"value": value, "window": window,
            "bits": {"3": {"bit": b3}, "2": {"bit": b2}}}


def test_readout_from_v2_nested():
    mu = {"snn": {"logic_bit_readout": _rd(8, 1, 0)}}
    assert _snn_bit_readout(mu) == {"value": 8, "bits": {"3": 1, "2": 0},
                                    "window": 7}


def test_readout_from_v1_flat():
    mu = {"logic_bit_readout": _rd(12, 1, 1)}
    assert _snn_bit_readout(mu) == {"value": 12, "bits": {"3": 1, "2": 1},
                                    "window": 7}


def test_readout_missing_or_bad_returns_none():
    assert _snn_bit_readout(None) is None
    assert _snn_bit_readout({}) is None
    assert _snn_bit_readout({"snn": {}}) is None
    assert _snn_bit_readout({"logic_bit_readout": "oops"}) is None


@pytest.mark.parametrize("bits_value,result,expect", [
    (8, "8", True),      # 3+5=8  → 8 & 0b1100 = 8
    (4, "7", True),      # 3+4=7  → 4
    (12, "12", True),    # 6+6=12 → 12
    (0, "1", True),      # 1+0=1  → 0
    (8, "12", False),    # 错位 → 不一致
    (0, "8", False),
    (8, "abc", None),    # 非整数 → 不比较
    (8, "-8", None),     # 负数 → 不比较
])
def test_bits_match(bits_value, result, expect):
    assert _snn_bits_match(bits_value, result) is expect
