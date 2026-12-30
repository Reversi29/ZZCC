"""P3 预测误差 F1 口径测试（2026-12-30 修正）。

缺陷：旧 match_prob = Σ pred_probs[o] for o in actual_fired 只测「覆盖度」
—— predicted 候选全放电就是 1.0（error 0 → teacher_aligned 1.0），
「预测了但没放电」不被惩罚（实测「你好」predicted 12 个全中，但 actual
17 个里有 5 个没被预测到，误差仍为 0.0）。

修正：match_prob = precision × recall 的 F1：
    precision = Σ pred_probs[o] for o in actual_fired（实际放电输出在预测分布里的概率质量）
    recall    = |actual ∩ predicted| / |actual|（预测命中的实际放电输出占比）
BRAIN_PRED_F1=0 可回退旧口径（诊断用）。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402


@pytest.fixture
def isolated_env(tmp_path):
    os.environ["BRAIN_CONFIG_DIR"] = str(tmp_path)
    os.environ.pop("BRAIN_PRED_F1", None)
    yield tmp_path
    os.environ.pop("BRAIN_CONFIG_DIR", None)
    os.environ.pop("BRAIN_PRED_F1", None)


@pytest.fixture
def region(isolated_env):
    from services.brain.snn_region import SNNRegion
    return SNNRegion(save_path=os.path.join(isolated_env, "snn_network.json"))


def _setup(region, concept, edges, fired):
    """建概念通道 → 清掉默认中继→输出边 → 指定预测边 → 标记本轮放电。"""
    nid = region._ensure_concept_channel(concept)
    relay = region._concept_relay_nid(nid)
    # 输出全集（固定 32-37 + 动态注册槽）——与 _compute_prediction_error 同口径
    outs = set(region._OUTPUT_NEURONS)
    outs.update(region.output_registry.all_actions().values())
    # 清掉默认中继→输出边，保证 predicted 集合完全由 edges 决定
    for t in list(region.snn.out_edges.get(relay, {}).keys()):
        if t in outs:
            del region.snn.out_edges[relay][t]
    for tgt, w in edges.items():
        region.snn.connect(relay, tgt, weight=w, step=1)
    # 所有输出与所有中继先复位为「本窗口没放过电」
    for o in outs:
        if 0 <= o < region.snn.num_neurons:
            region.snn.neurons[o].last_fire_time = -999
    for r in region._concept_relay_ids:
        if 0 <= r < region.snn.num_neurons:
            region.snn.neurons[r].last_fire_time = -999
    region.snn.neurons[relay].last_fire_time = region.snn.time
    for o in fired:
        region.snn.neurons[o].last_fire_time = region.snn.time
    return relay


def test_f1_penalizes_missed_prediction(region):
    """precision=1.0（预测质量全落在实际输出上）但 recall=0.5 → F1=0.667。"""
    _setup(region, "apple", {32: 1.0}, [32, 34])
    info = region._compute_prediction_error({})
    assert info is not None
    assert abs(info["precision"] - 1.0) < 1e-6
    assert abs(info["recall"] - 0.5) < 1e-6
    assert abs(info["match_prob"] - 0.6667) < 1e-3
    assert abs(info["prediction_error"] - 0.3333) < 1e-3


def test_f1_penalizes_over_prediction(region):
    """predicted 两个输出、actual 只中一个 → P=0.5 R=0.5 F1=0.5。"""
    _setup(region, "banana", {32: 1.0, 33: 1.0}, [32, 34])
    info = region._compute_prediction_error({})
    assert info is not None
    assert abs(info["precision"] - 0.5) < 1e-6
    assert abs(info["recall"] - 0.5) < 1e-6
    assert abs(info["match_prob"] - 0.5) < 1e-6
    assert abs(info["prediction_error"] - 0.5) < 1e-6


def test_f1_perfect_match(region):
    """predicted 全中且 actual 全被预测 → F1=1.0 误差 0。"""
    _setup(region, "cherry", {32: 1.0, 33: 1.0}, [32, 33])
    info = region._compute_prediction_error({})
    assert info is not None
    assert abs(info["precision"] - 1.0) < 1e-6
    assert abs(info["recall"] - 1.0) < 1e-6
    assert abs(info["match_prob"] - 1.0) < 1e-6
    assert info["prediction_error"] == 0.0


def test_legacy_coverage_mode_when_env_off(region, monkeypatch):
    """BRAIN_PRED_F1=0 回退旧口径（只测覆盖度）：P=1.0 R=0.5 → match=1.0。"""
    monkeypatch.setenv("BRAIN_PRED_F1", "0")
    _setup(region, "durian", {32: 1.0}, [32, 34])
    info = region._compute_prediction_error({})
    assert info is not None
    assert abs(info["precision"] - 1.0) < 1e-6
    assert abs(info["recall"] - 0.5) < 1e-6
    assert abs(info["match_prob"] - 1.0) < 1e-6
    assert info["prediction_error"] == 0.0


def test_load_stats_drops_f1_diag_keys(isolated_env):
    """重启时旧的 precision/recall 诊断字段也一并清掉（与 prediction_error 同源）。"""
    from services.brain.snn_region import SNNRegion
    save = str(isolated_env / "snn_network.json")
    sp = save.replace(".json", "_stats.json")
    with open(sp, "w", encoding="utf-8") as f:
        json.dump({"prediction_precision": 0.9, "prediction_recall": 0.8,
                   "inner_calls": 3}, f)
    r = SNNRegion(save_path=save)
    assert "prediction_precision" not in r._stats
    assert "prediction_recall" not in r._stats
    assert r._stats.get("inner_calls") == 3
