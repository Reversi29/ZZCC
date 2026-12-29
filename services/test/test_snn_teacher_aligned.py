"""readiness teacher_aligned 口径测试（2026-12-30 修复）。

缺陷：重启后 `_stats` 从磁盘加载了上次运行的 `prediction_error`（实测旧值
0.0）→ `teacher_aligned = 1 - 0.0 = 1.0` 假满分。0.0 是「完美预测」的
合法值，但它是旧样本；重启后应视为无样本，回退 shadow 对比。

修正：
- `_load_stats` 加载后清掉 prediction_error 系列键（重启视为无新样本）
- readiness 不再回退读磁盘（_stats 启动时已加载磁盘，回退只会拿回旧值）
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
    yield tmp_path
    os.environ.pop("BRAIN_CONFIG_DIR", None)


@pytest.fixture
def region(isolated_env):
    from services.brain.snn_region import SNNRegion
    return SNNRegion(save_path=os.path.join(isolated_env, "snn_network.json"))


def test_load_stats_drops_stale_prediction_error(isolated_env):
    from services.brain.snn_region import SNNRegion
    save = str(isolated_env / "snn_network.json")
    sp = save.replace(".json", "_stats.json")
    with open(sp, "w", encoding="utf-8") as f:
        json.dump({"prediction_error": 0.0, "prediction_match_prob": 1.0,
                   "prediction_top_match": True, "inner_calls": 7}, f)
    r = SNNRegion(save_path=save)
    assert "prediction_error" not in r._stats
    assert "prediction_match_prob" not in r._stats
    assert "prediction_top_match" not in r._stats
    assert r._stats.get("inner_calls") == 7


def test_teacher_aligned_from_prediction_error(region):
    region._stats["prediction_error"] = 0.3
    r = region.readiness_score()
    assert abs(r["components"]["teacher_aligned"] - 0.7) < 1e-6


def test_teacher_aligned_no_stale_disk_value(region):
    """内存无 prediction_error 时，磁盘旧值（0.0）不应被采纳为 1.0"""
    region._stats.pop("prediction_error", None)
    sp = region._stats_path
    with open(sp, "w", encoding="utf-8") as f:
        json.dump({"prediction_error": 0.0}, f)
    r = region.readiness_score()
    assert r["components"]["teacher_aligned"] != 1.0


def test_teacher_aligned_no_samples_is_zero(region):
    region._stats.pop("prediction_error", None)
    r = region.readiness_score()
    # 无预测误差样本 + 无 shadow 对比样本 → 视为未对齐
    assert r["components"]["teacher_aligned"] == 0.0
