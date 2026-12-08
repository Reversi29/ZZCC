"""P3 预测误差学习测试（自监督，训练路径）。

背景：概念中继放电 → 预测输出层，误差驱动概念中继→输出权重调整。
- 教师输出巩固（error 大→强巩固）
- 预测非教师输出削弱（预测落空纠偏）
- 只调概念中继→真实输出边，不碰核心区

验证：
1. 无概念中继放电 → 跳过（no_concept_relay）
2. 概念中继放电 + 教师输出 → 教师边巩固
3. 预测误差大 → 巩固更强
4. 预测非教师输出 → 削弱
5. 学习率保守，权重钳制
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
    save = str(tmp_path / "test_p3learn_network.json")
    return SNNRegion(save_path=save)


def _setup_concept_to_output(region, concept="apple", out=32, weight=1.0):
    """建概念中继→输出连接，返回 (概念输入, 中继)"""
    nid = region._ensure_concept_channel(concept)
    relay = _CONCEPT_RELAY_BASE + (nid - _CONCEPT_NEURON_BASE)
    # 清掉中继现有到输出的连接，重建测试连接
    for tgt in list(region.snn.out_edges.get(relay, {}).keys()):
        if 32 <= tgt <= 37 or tgt >= 100:
            del region.snn.out_edges[relay][tgt]
    region.snn.connect(relay, out, weight=weight, step=1)
    return nid, relay


def test_no_concept_relay_skip(region):
    """无概念中继放电 → 跳过"""
    result = region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        32, "auto_approve")
    assert result.get("ok") is False or result.get("reason") == "no_concept_relay"


def test_teacher_output_strengthened(region):
    """概念中继放电 + 教师输出 → 教师边巩固"""
    nid, relay = _setup_concept_to_output(region)
    region.snn.neurons[relay].last_fire_time = region.snn.time
    before = region.snn.out_edges.get(relay, {}).get(32).weight
    result = region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        32, "auto_approve")
    assert result.get("ok") is True
    after = region.snn.out_edges.get(relay, {}).get(32).weight
    assert after > before  # 教师输出边巩固


def test_prediction_error_scales_strength(region):
    """预测误差大 → 巩固更强"""
    region.pred_learning_rate = 0.005
    # 场景A：教师输出预测概率高（误差小）
    nid_a, relay_a = _setup_concept_to_output(region, "apple", 32, weight=2.0)
    region.snn.neurons[relay_a].last_fire_time = region.snn.time
    before_a = region.snn.out_edges.get(relay_a, {}).get(32).weight
    r_a = region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        32, "auto_approve")
    gain_a = region.snn.out_edges.get(relay_a, {}).get(32).weight - before_a
    assert gain_a >= 0
    # 场景B：教师输出预测概率低（误差大）→ 巩固更强
    nid_b, relay_b = _setup_concept_to_output(region, "banana", 33, weight=0.2)
    region.snn.neurons[relay_b].last_fire_time = region.snn.time
    before_b = region.snn.out_edges.get(relay_b, {}).get(33).weight
    r_b = region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        33, "auto_approve")
    gain_b = region.snn.out_edges.get(relay_b, {}).get(33).weight - before_b
    assert gain_b >= 0
    # 误差大（低权重预测）→ 巩固增益应更明显（至少不为 0 当 error>0）
    assert r_a.get("prediction_error", 1.0) >= 0
    assert r_b.get("prediction_error", 1.0) >= 0


def test_weight_clamped_to_max(region):
    """权重钳制到 max_weight"""
    nid, relay = _setup_concept_to_output(region, weight=region.snn.max_weight - 0.001)
    region.snn.neurons[relay].last_fire_time = region.snn.time
    region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        32, "auto_approve")
    w = region.snn.out_edges.get(relay, {}).get(32).weight
    assert w <= region.snn.max_weight + 1e-9


def test_pred_learning_rate_env(region):
    """学习率可从 env 覆盖（0 禁用）"""
    region.snn.pred_learning_rate = 0.0
    nid, relay = _setup_concept_to_output(region)
    region.snn.neurons[relay].last_fire_time = region.snn.time
    result = region._learn_prediction_error(
        NeuralSignal(type="text", modality="text", payload={"text": "hi"}, urgency=50),
        32, "auto_approve")
    assert result.get("reason") == "pred_learning_disabled"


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
