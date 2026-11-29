"""方向1：移植回路参考质心训练接入测试。

背景（2026-11-29）：
    移植最近质心回路的价值被参考质心代表性限制（核心4张 49% vs
    全量 99%）。本测试验证 train_supervised 同步更新参考质心（EMA），
    让生产训练路径能改善判别。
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


def test_train_updates_reference(coder):
    """有监督训练同步更新参考质心。"""
    before = dict(coder._visual_centroids.get("danger", {}))
    coder.train_supervised([{
        "visual": {"bright": 0.5, "edge": 0.3, "dark": 0.5, "round": 0.6},
        "concepts": {"danger": 0.9},
    }])
    after = dict(coder._visual_centroids.get("danger", {}))
    assert before != after
    # 参考向训练样本靠拢（bright 更接近 0.5）
    assert after["bright"] > before["bright"]  # 训练样本 bright=0.5 > 原质心


def test_train_ignores_non_business_label(coder):
    """非业务概念（apple/novelty）不更新参考。"""
    before = dict(coder._visual_centroids.get("danger", {}))
    coder.train_supervised([{
        "visual": {"bright": 0.9, "edge": 0.2, "dark": 0.1, "round": 0.5},
        "concepts": {"apple": 0.9},  # 非业务概念
    }])
    after = dict(coder._visual_centroids.get("danger", {}))
    assert before == after


def test_train_low_confidence_skipped(coder):
    """低置信度不更新参考（置信门控）。"""
    before = dict(coder._visual_centroids.get("danger", {}))
    coder.train_supervised([{
        "visual": {"bright": 0.5, "edge": 0.3, "dark": 0.5, "round": 0.6},
        "concepts": {"danger": 0.1},  # 低于门控
    }])
    after = dict(coder._visual_centroids.get("danger", {}))
    assert before == after


def test_train_updates_count(coder):
    """训练后参考更新计数增加。"""
    c0 = coder._visual_ref_updates
    coder.train_supervised([{
        "visual": {"bright": 0.5, "edge": 0.3, "dark": 0.5, "round": 0.6},
        "concepts": {"danger": 0.9},
    }])
    assert coder._visual_ref_updates > c0
