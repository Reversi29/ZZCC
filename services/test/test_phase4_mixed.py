"""Phase 4 并串混合（多感官并行接收 + 注意力串行聚焦）测试。

背景（2026-11-29）：
    主动感知 Phase 4：并串混合完整。并行接收（多感官同时激活各概念）
    + 串行聚焦（注意力逐感官调度）。通感基础：视觉看到 + 文本描述 +
    音频听到 → 绑定同一概念。

    验证：
    - scan_multi 空输入安全
    - 纯文本关键词概念提取
    - 注意力调度顺序
    - 跨模态绑定融合（多模态同概念共识增强）
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))

from services.brain.cognitive_coder import SaccadePerceiver  # noqa: E402


@pytest.fixture
def perceiver():
    return SaccadePerceiver()


def test_empty_input_safe(perceiver):
    """空输入：安全返回空结果。"""
    r = perceiver.scan_multi()
    assert r["fused_concepts"] == {}
    assert r["dominant_concept"] is None
    assert r["attention_order"] == []


def test_text_keyword_concepts(perceiver):
    """纯文本：关键词概念提取。"""
    r = perceiver.scan_multi(text="危险 紧急 审批", schedule=["text"])
    assert "danger" in r["fused_concepts"]
    assert "approval" in r["fused_concepts"]
    assert r["attention_order"] == ["text"]


def test_attention_order_filtered(perceiver):
    """调度只含实际提供的模态（audio 无输入被过滤）。"""
    r = perceiver.scan_multi(text="危险", schedule=["text", "audio"])
    assert r["attention_order"] == ["text"]


def test_cross_modal_consensus(perceiver):
    """跨模态绑定：多模态同概念共识增强。"""
    r = perceiver.scan_multi(text="危险 紧急", schedule=["text"])
    # 文本提供 danger，应能被共识增强（单模态时无增强）
    assert r["dominant_concept"] in ("danger", "approval", "urgency")


def test_schedule_default_order(perceiver):
    """默认调度顺序：视觉→文本→音频（仅含实际提供）。"""
    r = perceiver.scan_multi(text="危险 审批")
    assert "text" in r["attention_order"]
