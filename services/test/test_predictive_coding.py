"""预测编码（Predictive Coding）回路测试。

背景（2026-11-29）：
    预测编码移植：预测层用 EMA 预测下一特征值，误差=实际-预测。
    误差驱动注意力——可预测（误差≈0）→弱响应（习惯化），
    新奇（误差大）→强响应（注意力/好奇心）。Rao & Ballard 1999。

    与增益回路同构：增量统计、不新增神经元、不动拓扑、向后兼容
    （enable_predictive_coding 默认关闭）。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))

from services.brain.cognitive_coder import CognitiveCoder  # noqa: E402
from services.brain.multimodal_features import MultimodalExtractor  # noqa: E402


def _coder(pred: bool = True) -> CognitiveCoder:
    if pred:
        os.environ["BRAIN_SNN_PREDICTIVE"] = "1"
    else:
        os.environ.pop("BRAIN_SNN_PREDICTIVE", None)
    try:
        return CognitiveCoder()
    finally:
        os.environ.pop("BRAIN_SNN_PREDICTIVE", None)


@pytest.fixture
def coder_pred():
    return _coder(pred=True)


@pytest.fixture
def coder_plain():
    os.environ.pop("BRAIN_SNN_PREDICTIVE", None)
    try:
        return CognitiveCoder()
    finally:
        os.environ.pop("BRAIN_SNN_PREDICTIVE", None)


def test_disabled_by_default(monkeypatch):
    """默认关闭：预测误差不改变注入（向后兼容）。"""
    monkeypatch.delenv("BRAIN_SNN_PREDICTIVE", raising=False)
    vis = CognitiveCoder().visual_snn
    assert not vis.enable_predictive_coding
    # 未启用时 _predictive_error 返回原值
    assert vis._predictive_error("bright", 0.6) == 0.6


def test_cold_start_no_predict(coder_pred):
    """冷启动（样本<min_count）：无预测值，注入实际值（不惩罚首次）。"""
    vis = coder_pred.visual_snn
    assert vis.enable_predictive_coding
    # 首次：无预测 → 返回原值
    v = vis._predictive_error("bright", 0.7)
    assert v == 0.7


def test_predictable_weak_response(coder_pred):
    """可预测（误差≈0）→ 弱响应（注入接近下限，习惯化）。"""
    vis = coder_pred.visual_snn
    # 训练预测器：连续注入相同值 0.6，预测收敛到 0.6
    for _ in range(5):
        vis._predictive_update({"bright": 0.6})
    # 再注入 0.6：误差≈0 → 弱响应
    v = vis._predictive_error("bright", 0.6)
    assert v < 0.3, f"可预测应弱响应，实际 {v:.3f}"


def test_novel_strong_response(coder_pred):
    """新奇（误差大）→ 强响应（注入接近上限，注意力）。"""
    vis = coder_pred.visual_snn
    # 训练预测器到 0.2
    for _ in range(5):
        vis._predictive_update({"bright": 0.2})
    # 注入 0.9：误差大 → 强响应
    v = vis._predictive_error("bright", 0.9)
    assert v > 0.6, f"新奇应强响应，实际 {v:.3f}"


def test_predictive_update_ema(coder_pred):
    """预测层 EMA：逐步收敛到近期均值。"""
    vis = coder_pred.visual_snn
    vis._predictive_update({"bright": 0.5})
    vis._predictive_update({"bright": 0.5})
    vis._predictive_update({"bright": 0.5})
    pred = vis._pred_means["bright"]
    assert abs(pred - 0.5) < 0.01, f"EMA 应收敛到 0.5，实际 {pred:.4f}"
    # 冷启动保护：count 累计
    assert vis._pred_count["bright"] == 3


def test_encode_respects_predictive(coder_pred):
    """encode 推理：预测编码启用时，注入经预测误差调制（推理不更新统计）。"""
    vis = coder_pred.visual_snn
    # 建立预测（多次相同值）
    for _ in range(5):
        vis._predictive_update({"bright": 0.5, "edge": 0.4})
    snap_count = dict(vis._pred_count)
    # encode 推理：不更新预测统计
    vis.encode({"bright": 0.5, "edge": 0.4})
    assert vis._pred_count == snap_count, "encode 推理不应更新预测统计"


def test_distill_updates_predictive(coder_pred):
    """distill 训练：更新预测统计。"""
    vis = coder_pred.visual_snn
    vis.distill_step({"bright": 0.7, "edge": 0.3}, {"apple": 0.8})
    assert vis._pred_count.get("bright", 0) >= 1
    assert vis._pred_count.get("edge", 0) >= 1


def test_predictive_stats_shape(coder_pred):
    """predictive_stats 返回结构。"""
    vis = coder_pred.visual_snn
    vis._predictive_update({"bright": 0.6})
    stats = vis.predictive_stats()
    assert "bright" in stats
    assert set(stats["bright"].keys()) == {"pred", "count"}
    assert abs(stats["bright"]["pred"] - 0.6) < 0.01


def test_gain_and_predictive_compose(coder_pred):
    """增益回路 + 预测编码组合：注入经两者调制（均只读推理）。"""
    vis = coder_pred.visual_snn
    # 建立增益统计
    for _ in range(5):
        vis._gain_update({"bright": 0.5, "edge": 0.4})
    # 建立预测
    for _ in range(5):
        vis._predictive_update({"bright": 0.5, "edge": 0.4})
    # 实际特征 = 预测（可预测）→ 增益后 ≈ 0.5（均值），预测误差小 → 弱
    v = vis._gain_normalize("bright", 0.5)
    v2 = vis._predictive_error("bright", v)
    assert v2 < 0.3, f"组合可预测应弱响应，实际 {v2:.3f}"