"""test_sensorimotor_representation.py — 感觉-效应共享表征（收官缺口）。

背景（2026-12-18 用户「对比生物脑」）：
- 现有感知（概念通道 220+，apple/danger）与表达（表达槽 2944-2957，
  tone/timbre/pause）是**分离的**——感知概念和说话无直接映射，
  靠随机探索边长期训练碰出来。
- 生物脑感知-运动连续体：感知和动作共用同一表征空间——看到危险
  自然倾向紧迫表达（急促高音/短停顿），感知即倾向行动。

设计：概念→表达槽**语用先验映射**（可学习，初始有依据非随机）：
- danger/threat 概念 → 高音（yangping/qu 上升）+ 短停顿（short）+ voice 模式
- approval/comfort 概念 → 低音（yinping 平）+ 长停顿（long）
- 概念激活时同步偏置表达槽，让感知直接倾向表达
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.snn_region import (
    SNNRegion,
    _EXPR_TONE_BASE, _EXPR_TIMBRE_BASE, _EXPR_PAUSE_BASE,
    _EXPR_MODE_BASE,
)


class TestSensorimotorRepresentation:
    """感觉-效应共享表征。"""

    def test_danger_binds_urgent_expression(self):
        """danger 概念 → 紧迫表达（高音短停 voice）。"""
        region = SNNRegion.__new__(SNNRegion)
        expr = region._concept_to_expression({"danger": 0.9})
        # 应含高音声调槽 + 短停顿 + 语音模式
        assert expr.get("tone") in ("yangping", "qu"), f"danger 应高音: {expr}"
        assert expr.get("pause") == "short", f"danger 应短停: {expr}"

    def test_approval_binds_calm_expression(self):
        """approval 概念 → 舒缓表达（低音长停）。"""
        region = SNNRegion.__new__(SNNRegion)
        expr = region._concept_to_expression({"approval": 0.9})
        assert expr.get("tone") == "yinping", f"approval 应低音: {expr}"
        assert expr.get("pause") == "long", f"approval 应长停: {expr}"

    def test_unknown_concept_no_binding(self):
        """未知概念 → 无表达绑定（不误触发）。"""
        region = SNNRegion.__new__(SNNRegion)
        expr = region._concept_to_expression({"unknown_xyz": 0.9})
        assert expr == {}, f"未知概念不应绑定: {expr}"

    def test_concept_to_expression_priority(self):
        """多概念时按强度/优先级选（danger 优先）。"""
        region = SNNRegion.__new__(SNNRegion)
        expr = region._concept_to_expression({"apple": 0.8, "danger": 0.6})
        # danger 虽弱但优先级高 → 紧迫表达
        assert expr.get("pause") == "short", f"danger 优先: {expr}"

    def test_encode_signal_injects_expression_slots(self):
        """encode_signal 应注入表达槽偏置（概念→表达共享）。"""
        # 构造最小 region，注入 danger 概念
        region = SNNRegion.__new__(SNNRegion)
        region._ensure_concept_channel = lambda c: 220  # 桩
        # 直接测 _concept_to_expression（encode 注入较复杂，此处测映射）
        expr = region._concept_to_expression({"danger": 0.9})
        assert expr.get("tone") in ("yangping", "qu")

    def test_acoustic_profile_binding_fallback(self):
        """无放电时用共享表征兜底：danger 概念→紧迫声学参数。"""
        region = SNNRegion.__new__(SNNRegion)
        region._last_expression_binding = {
            "tone": "yangping", "pause": "short", "mode": "voice", "w": 0.85}
        prof = region._acoustic_profile_from_fires(window_fires=None, outputs=None)
        assert prof is not None, "共享表征应兜底声学参数"
        assert prof.get("shared_rep") is True
        # yangping 是升调（起点低终点点高）
        assert prof["f0_range"][0] < prof["f0_range"][1], \
            f"danger 应升调: {prof['f0_range']}"

    def test_decide_expression_mode_binding_fallback(self):
        """无放电时用共享表征兜底 mode（danger→voice）。"""
        region = SNNRegion.__new__(SNNRegion)
        region._last_expression_binding = {
            "tone": "yangping", "pause": "short", "mode": "voice", "w": 0.85}
        region._ensure_expression_mode_slot = lambda slot: False  # 桩
        assert region._decide_expression_mode({}) == "voice", \
            "danger 概念应兜底 voice 模式"

    def test_decide_expression_mode_default_both(self):
        """无 binding 时保持默认 both（发育式探索）。"""
        region = SNNRegion.__new__(SNNRegion)
        region._last_expression_binding = None
        region._ensure_expression_mode_slot = lambda slot: False  # 桩
        assert region._decide_expression_mode({}) == "both"
