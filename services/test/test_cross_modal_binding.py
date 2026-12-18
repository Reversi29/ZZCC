"""test_cross_modal_binding.py — 跨模态早期融合（结构性缺口）。

背景（2026-12-18 用户「对比生物脑」）：
- 当前 encode 在**决策层**做模态融合：各模态独立编码成概念后合并
  （同概念多模态 +10%/+20% 共识，scan_multi 时序引导）。
- 但这是**结果级融合**，缺生物脑多感觉联合区的**早期融合**：
  1. 无跨模态冲突检测（视觉说 apple、听觉说 danger，无人检测矛盾）
  2. 无跨模态预测（视觉红 + 听觉警报 → 应预测 danger）
  3. 无早期绑定（跨模态一致 → 涌现新融合概念）

设计：_early_bind() 在 encode 概念合并前检测感知特征层的一致/冲突，
产生融合概念（binding concepts）注入模态概念。

跨模态绑定规则（多感觉联合区）：
- 一致性绑定：视觉红 + 听觉警报 → danger（视听一致→威胁绑定）
- 冲突检测：视觉 apple + 听觉 danger → 标记冲突（conflict 概念）
- 时序绑定：先激活模态主导（scan_multi 已有，此处补早期级）
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.cognitive_coder import CognitiveCoder


class TestEarlyBinding:
    """跨模态早期融合。"""

    def _coder(self):
        return CognitiveCoder()

    def test_visual_red_audio_alarm_binds_danger(self):
        """视觉红 + 听觉警报 → danger 融合概念（视听一致→威胁绑定）。"""
        coder = self._coder()
        # 视觉红色高、听觉有警报特征
        visual = {"red": 0.9, "green": 0.1, "blue": 0.1}
        audio = {"alarm": 0.8, "pitch": 0.7, "loudness": 0.6}
        binding = coder._early_bind(visual=visual, audio=audio)
        assert "danger" in binding, f"视听一致应绑定 danger: {binding}"

    def test_visual_apple_audio_danger_conflict(self):
        """视觉 apple + 听觉 danger → conflict 概念（冲突检测）。"""
        coder = self._coder()
        # 视觉像苹果（红圆），听觉是威胁特征
        visual = {"red": 0.9, "round": 0.8, "green": 0.2}
        audio = {"alarm": 0.9, "pitch": 0.8}
        binding = coder._early_bind(visual=visual, audio=audio)
        assert "conflict" in binding, f"视觉apple听觉danger应冲突: {binding}"

    def test_visual_apple_audio_music_no_conflict(self):
        """视觉苹果 + 听觉音乐 → 无冲突（不误报）。"""
        coder = self._coder()
        visual = {"red": 0.9, "round": 0.8}
        audio = {"music": 0.8, "pitch": 0.4}
        binding = coder._early_bind(visual=visual, audio=audio)
        assert "conflict" not in binding, f"苹果+音乐不应冲突: {binding}"

    def test_no_audio_no_binding(self):
        """无音频 → 无视听绑定（只视觉不跨模态）。"""
        coder = self._coder()
        visual = {"red": 0.9, "round": 0.8}
        binding = coder._early_bind(visual=visual, audio=None)
        assert binding == {} or "danger" not in binding

    def test_audio_alone_no_visual_binding(self):
        """无视觉 → 无视听绑定。"""
        coder = self._coder()
        audio = {"alarm": 0.8}
        binding = coder._early_bind(visual=None, audio=audio)
        assert "danger" not in binding or "conflict" not in binding

    def test_encode_injects_binding_concepts(self):
        """encode 应注入早期融合概念（danger/conflict）到概念向量。"""
        coder = self._coder()
        cv = coder.encode(
            text="",
            visual={"red": 0.9, "green": 0.1, "blue": 0.1},
            audio={"alarm": 0.8, "pitch": 0.7, "loudness": 0.6},
        )
        assert "danger" in cv.concepts, f"encode 应含 danger 融合概念: {cv.concepts}"
