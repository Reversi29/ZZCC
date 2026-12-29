"""readiness self_consistent 口径测试（2026-12-30 修复）。

缺陷：`_sig_rep_consistent_ema` 初始 0.5 是「先验」不是测量值。
旧实现 `same - diff` 在「只观测到异输入」时把 0.5 当测量值用：
  · 全不同输入 → 分数恒 ≤ 0.5，diff 高就掉到 0（误判为不自洽）。
修正：只有异输入样本时用判别力 `1 - diff`；只有同输入样本时用 `same`；
两者都有才 `same - diff`；都没有回退旧决策日志熵。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402

from models.brain import NeuralSignal  # noqa: E402


@pytest.fixture
def isolated_env(tmp_path):
    os.environ["BRAIN_CONFIG_DIR"] = str(tmp_path)
    yield tmp_path
    os.environ.pop("BRAIN_CONFIG_DIR", None)


@pytest.fixture
def region(isolated_env):
    from services.brain.snn_region import SNNRegion
    return SNNRegion(save_path=os.path.join(isolated_env, "snn_network.json"))


def test_only_diff_samples_uses_discriminability(region):
    """只观测到异输入 → 1 - diff（不再拿 same 的 0.5 先验相减）"""
    region._sig_rep_consistent_n = 0
    region._sig_rep_inconsistent_n = 3
    region._sig_rep_inconsistent_ema = 0.2
    r = region.readiness_score()
    sc = r["components"]["self_consistent"]
    assert abs(sc - 0.8) < 1e-6


def test_only_same_samples_uses_reproducibility(region):
    """只有同输入样本 → 直接用 same"""
    region._sig_rep_consistent_n = 3
    region._sig_rep_inconsistent_n = 0
    region._sig_rep_consistent_ema = 0.9
    r = region.readiness_score()
    sc = r["components"]["self_consistent"]
    assert abs(sc - 0.9) < 1e-6


def test_both_samples_use_same_minus_diff(region):
    region._sig_rep_consistent_n = 3
    region._sig_rep_inconsistent_n = 3
    region._sig_rep_consistent_ema = 0.9
    region._sig_rep_inconsistent_ema = 0.2
    r = region.readiness_score()
    sc = r["components"]["self_consistent"]
    assert abs(sc - 0.7) < 1e-6


def test_no_samples_falls_back(region):
    region._sig_rep_consistent_n = 0
    region._sig_rep_inconsistent_n = 0
    r = region.readiness_score()
    sc = r["components"]["self_consistent"]
    assert 0.0 <= sc <= 1.0


def test_record_same_input_updates_ema(region):
    """重复同输入 → consistent_n 增长，EMA 首次直接取观测值"""
    for _ in range(2):
        region._update_representation_consistency(
            NeuralSignal(type="text", payload={"text": "你好"}), [1], {2: True})
    assert region._sig_rep_consistent_n >= 1
    assert region._sig_rep_consistent_ema == pytest.approx(1.0)


def test_record_diff_input_updates_inconsistent(region):
    region._update_representation_consistency(
        NeuralSignal(type="text", payload={"text": "甲"}), [1], {2: True})
    region._update_representation_consistency(
        NeuralSignal(type="text", payload={"text": "乙"}), [1], {3: True})
    assert region._sig_rep_inconsistent_n >= 1
