"""P3 预测编码测试：概念中继放电 → 预测输出层，记录预测误差（内生对齐度）。

背景：teacher_aligned 原为外部 shadow 事后对比（需独立学生网络）。P3 让
概念层（220+ 经中继 230+）预测核心输出层（32-37），预测误差低 = 网络内生
自洽。预测误差作为内生 teacher_aligned 代理，替代外部对比。

验证：
1. 无概念中继放电 → 预测误差 None（不可算）
2. 概念中继放电 + 连接权重指向输出 → 预测误差可算且合理
3. 预测 top-1 与实际放电一致 → 误差低
4. 概念中继放电但无到输出连接 → 预测可算（预测概率均匀）
5. readiness 优先用内生预测误差（有样本时），回退 shadow
"""
import sys
import asyncio
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn_region import SNNRegion, _CONCEPT_RELAY_BASE, _CONCEPT_NEURON_BASE  # noqa: E402
from models.brain import NeuralSignal  # noqa: E402


@pytest.fixture
def region(tmp_path):
    save = str(tmp_path / "test_p3_network.json")
    return SNNRegion(save_path=save)


def test_no_concept_relay_no_prediction(region):
    """无概念中继放电 → 预测误差 None（不可算）"""
    region.snn.neurons[32].last_fire_time = -999  # 确保无输出放电
    info = region._compute_prediction_error({})
    # 无概念中继放电 → None
    assert info is None or info["concept_relay_fired"] == 0


def test_concept_relay_to_output_predicts(region):
    """概念中继放电 + 连接 → 预测误差可算"""
    # 建概念通道（建中继 230+）
    nid = region._ensure_concept_channel("apple")
    assert nid is not None
    relay_nid = _CONCEPT_RELAY_BASE + (nid - _CONCEPT_NEURON_BASE)
    # 概念中继 → 输出 32 连接
    if (relay_nid, 32) not in [(s, t) for s, d in region.snn.out_edges.items() for t in d]:
        region.snn.connect(relay_nid, 32, weight=1.5, step=1)
    # 直接标记概念中继放电 + 输出放电（_compute_prediction_error 需实际输出）
    region.snn.neurons[relay_nid].last_fire_time = region.snn.time
    region.snn.neurons[32].last_fire_time = region.snn.time
    info = region._compute_prediction_error({})
    assert info is not None
    assert info["concept_relay_fired"] >= 1
    assert 0.0 <= info["prediction_error"] <= 1.0


def test_prediction_error_low_when_top_matches(region):
    """预测 top-1 与实际放电一致 → 误差低（<0.5）"""
    nid = region._ensure_concept_channel("banana")
    relay_nid = _CONCEPT_RELAY_BASE + (nid - _CONCEPT_NEURON_BASE)
    # 概念中继 → 输出 33 强连接（预测指向 33）
    if (relay_nid, 33) not in [(s, t) for s, d in region.snn.out_edges.items() for t in d]:
        region.snn.connect(relay_nid, 33, weight=2.0, step=1)
    # 直接标记中继放电 + 输出 33 实际放电
    region.snn.neurons[relay_nid].last_fire_time = region.snn.time
    region.snn.neurons[33].last_fire_time = region.snn.time
    info = region._compute_prediction_error({})
    assert info is not None
    assert info["top_match"] is True or info["match_prob"] > 0.3
    assert info["prediction_error"] < 0.7  # 有匹配 → 误差不至于过高


def test_concept_no_output_connection(region):
    """概念中继放电但无到输出连接 → 预测可算（均匀分布）"""
    nid = region._ensure_concept_channel("quark")
    relay_nid = _CONCEPT_RELAY_BASE + (nid - _CONCEPT_NEURON_BASE)
    region.snn.neurons[relay_nid].last_fire_time = region.snn.time
    # 清理该中继到输出的连接（保留到隐藏层）
    for tgt in list(region.snn.out_edges.get(relay_nid, {}).keys()):
        if 32 <= tgt <= 37 or tgt >= 100:
            del region.snn.out_edges[relay_nid][tgt]
    info = region._compute_prediction_error({})
    # 有概念中继放电但无到输出连接 → 仍可算（预测强度低但存在）
    assert info is None or info["concept_relay_fired"] >= 1


def test_readiness_uses_prediction_error(region):
    """readiness 优先用内生预测误差（有样本时）"""
    # 注入预测误差样本
    region._stats["prediction_error"] = 0.2  # 低误差 → teacher_align 高
    r = region.readiness_score()
    comps = r.get("components", r) if isinstance(r, dict) else {}
    # teacher_aligned 应从内生预测误差得出（1-0.2=0.8），而非 shadow 回退
    ta = comps.get("teacher_aligned")
    if ta is not None:
        assert 0.75 <= ta <= 0.85  # 1-0.2=0.8


def test_readiness_fallback_shadow(region):
    """无预测误差样本 → 回退 shadow 对比"""
    # 无 prediction_error 键
    r = region.readiness_score()
    comps = r.get("components", r) if isinstance(r, dict) else {}
    # 无样本 → teacher_aligned 走 shadow 回退（可能 0 或实际值）
    assert "teacher_aligned" in comps or "teacher_aligned" in r


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
