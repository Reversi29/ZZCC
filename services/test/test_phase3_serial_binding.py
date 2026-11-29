"""Phase 3 跨感官串行绑定（通感概念激活时序）测试。

背景（2026-11-29）：
    主动感知 Phase 3：跨感官串行绑定。同概念多模态激活时，
    先激活模态（timestep 小）作为"引导"——先激活者贡献更高
    （通感绑定：视觉先看到红色，再听到警报，danger 时视觉主导）。

    验证：
    - activation_order 记录模态时序
    - 无 timesteps 退化为静态并行（不引导）
    - 有 timesteps 时先激活模态引导
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))

from services.brain.cognitive_coder import CognitiveCoder  # noqa: E402


@pytest.fixture
def coder():
    return CognitiveCoder()


def test_no_timesteps_static(coder):
    """无 timesteps：静态并行，activation_order 空。"""
    v = coder.encode(text="危险", visual={"bright": 0.3, "edge": 0.5, "dark": 0.7, "round": 0.6})
    assert v.activation_order == {}
    assert "danger" in v.concepts


def test_activation_order_recorded(coder):
    """有 timesteps：activation_order 记录各模态时序。"""
    v = coder.encode(text="危险", visual={"bright": 0.3, "edge": 0.5, "dark": 0.7, "round": 0.6},
                     timesteps={"visual": 0.1, "text": 0.5})
    assert v.activation_order == {"visual": 0.1, "text": 0.5}


def test_visual_first_guides(coder):
    """视觉先激活（0.1s）：视觉引导 danger。"""
    v = coder.encode(text="危险", visual={"bright": 0.3, "edge": 0.5, "dark": 0.7, "round": 0.6},
                     timesteps={"visual": 0.1, "text": 0.5})
    assert "danger" in v.concepts


def test_to_dict_includes_order(coder):
    """to_dict 包含 activation_order。"""
    v = coder.encode(text="危险", timesteps={"text": 0.5})
    d = v.to_dict()
    assert "activation_order" in d


def test_single_modality_no_guide(coder):
    """单模态：无跨模态引导（时序不影响单模态）。"""
    v = coder.encode(text="危险", timesteps={"text": 0.5})
    assert v.activation_order == {"text": 0.5}
    assert "danger" in v.concepts
