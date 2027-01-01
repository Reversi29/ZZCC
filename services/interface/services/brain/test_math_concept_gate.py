# -*- coding: utf-8 -*-
"""数学概念三态门 `_fired_math_concepts`（2027-01-01，§8.19）。

    None  = 本帧没注入数学感知槽（sig_type != "text"：/snn/reply 的 chat、
            /ask 的 user_request）/ 未启用 / 未训练 → 「SNN 不知道」，
            上层走老路径（规则 solve）
    {}    = 注入了数学槽但没概念放电 → 「SNN 说这不是算式」
    {...} = 概念放电 → 「SNN 认为是这种运算」

为什么 None 不能退化成 {}：chat 的三态门把 {} 读成「不是算式」→ 跳过
算术分支 → 问「3加5等于几」回语块「你好呀」、bits_match=null（§8.18 实调）。
"""
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain import math_perception as mp  # noqa: E402
from services.brain import math_trainer as mt  # noqa: E402

_ADD_NID = mt.CONCEPT_NID["math_add"]
_OP_ADD = mp.OP_BASE + mp.OP_INDEX["+"]


def _fake_region(trained=True, enabled=True, slots=None):
    r = SNNRegion.__new__(SNNRegion)
    r._math_perception_enable = enabled
    r._last_math_slots = list(slots or [])
    r.snn = SimpleNamespace(
        neurons=[SimpleNamespace(id=i) for i in range(250)],
        out_edges={},
    )
    if trained:
        r.snn.out_edges = {_OP_ADD: {_ADD_NID: SimpleNamespace(weight=0.71)}}
    return r


def test_no_math_slots_injected_is_none():
    """chat / user_request 帧没注入数学槽 → None（不是 {}）。"""
    r = _fake_region(slots=[])
    assert r._fired_math_concepts([_ADD_NID, 16]) is None


def test_disabled_is_none():
    """BRAIN_MATH_PERCEPTION 关 → None（上层走规则 solve）。"""
    r = _fake_region(enabled=False)
    assert r._fired_math_concepts([_ADD_NID]) is None


def test_untrained_is_none():
    """未训练（运算符权重没离开初始值）→ None。"""
    r = _fake_region(trained=False, slots=[mp.MATH_BASE, _OP_ADD])
    assert r._fired_math_concepts([_ADD_NID]) is None


def test_slots_injected_and_concept_fired():
    """注入了数学槽且 math_add 放电 → {'math_add': 1.0}。"""
    r = _fake_region(slots=[mp.MATH_BASE, _OP_ADD])
    assert r._fired_math_concepts([_ADD_NID]) == {"math_add": 1.0}


def test_slots_injected_but_no_concept_is_empty():
    """注入了数学槽但没概念放电 → {}（「SNN 说这不是算式」）。"""
    r = _fake_region(slots=[mp.MATH_BASE, _OP_ADD])
    assert r._fired_math_concepts([16, 17]) == {}
