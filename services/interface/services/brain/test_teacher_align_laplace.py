"""teacher_aligned Laplace 平滑测试（2026-12-30）。

背景：readiness 的 teacher_aligned 用 1 - dis/(agree+dis)，小样本会「假满分」
（5/5 → 1.0 → readiness 虚高）。改为 Beta(2,2) 先验 (agree+2)/(n+4)；
无对比样本仍显式 0.0；平滑前原值保留在 raw.teacher_align_raw。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

from services.brain.snn_region import SNNRegion, _ALIGN_PRIOR  # noqa: E402


def _ta(region, **stats):
    region._stats.pop("prediction_error", None)
    region._stats.update(stats)
    r = region.readiness_score()
    return r["components"]["teacher_aligned"], r["raw"]["teacher_align_raw"]


def _region(tmp_path):
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r._load_shadow_compare_stats = lambda: (0.0, 0.0, 0.0)
    return r


def test_small_sample_not_inflated(tmp_path):
    region = _region(tmp_path)
    ta, raw = _ta(region, agreement=5, disagreement=0)
    assert raw == 1.0
    assert abs(ta - 7.0 / 9.0) < 1e-3          # (5+2)/(5+4) = 0.7778
    ta1, raw1 = _ta(region, agreement=1, disagreement=0)
    assert abs(ta1 - 0.6) < 1e-3               # (1+2)/(1+4) = 0.6
    ta_mix, raw_mix = _ta(region, agreement=9, disagreement=1)
    assert abs(raw_mix - 0.9) < 1e-6
    assert ta_mix < raw_mix and ta_mix > 0.7


def test_no_samples_still_zero(tmp_path):
    region = _region(tmp_path)
    ta, raw = _ta(region, agreement=0, disagreement=0)
    assert ta == 0.0 and raw == 0.0            # 无证据不算对齐，不走先验


def test_large_sample_converges_to_raw(tmp_path):
    region = _region(tmp_path)
    ta, raw = _ta(region, agreement=42, disagreement=1061)
    assert abs(ta - raw) < 0.002               # 大样本时平滑可忽略
    assert _ALIGN_PRIOR == 2.0
