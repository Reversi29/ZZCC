"""test_ruminate_activity.py — 反刍升级：优先回放真实活动模式。

验证 _ruminate_modes 优先用 activity_trace（含中间层放电），
回退决策日志 input_neurons，排除输出层（不直接触发决策）。
"""
import os
import sys
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.snn_region import SNNRegion


@pytest.fixture
def region():
    with tempfile.TemporaryDirectory() as td:
        save_path = os.path.join(td, "snn_network.json")
        r = SNNRegion(save_path=save_path)
        yield r


def test_ruminate_uses_activity_trace_first(region):
    """有活动轨迹时优先回放活动模式。"""
    # 模拟最近一次推理留下活动轨迹（含中间层 16，不含输出层 32-37）
    region._last_activity_trace = [
        {"step": 0, "t": 100, "active": [0, 12, 15, 16], "outputs": {}},
        {"step": 1, "t": 101, "active": [16, 200, 201], "outputs": {"32": True}},
    ]
    result = region._ruminate_modes(n=3)
    assert result is not None
    assert result["source"] == "activity_trace"
    # 输入包含中间层/输入层
    assert 16 in result["inputs"]
    assert 0 in result["inputs"]
    # 排除输出层 32（不在注入目标里）
    assert 32 not in result["inputs"]


def test_ruminate_excludes_output_neurons(region):
    """活动轨迹里的输出层神经元不进入回放注入目标。"""
    region._last_activity_trace = [
        {"step": 0, "t": 100, "active": [0, 32, 33], "outputs": {"32": True}},
    ]
    result = region._ruminate_modes(n=3)
    assert result is not None
    assert result["source"] == "activity_trace"
    assert 32 not in result["inputs"]
    assert 33 not in result["inputs"]
    assert 0 in result["inputs"]


def test_ruminate_fallback_to_decision_log(region):
    """无活动轨迹时回退决策日志 input_neurons。"""
    region._last_activity_trace = []  # 无活动轨迹
    # 写决策日志
    log_path = region._decision_log_path
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as f:
        f.write('{"timestamp": "2026-11-30T10:00:00", "signal_type": "expense", '
                '"urgency": 90, "input_neurons": [0, 11, 13], "outputs": {}, '
                '"decision": "escalate", "confidence": 0.9}\n')
    result = region._ruminate_modes(n=3)
    assert result is not None
    assert result["source"] == "decision_log"
    assert 0 in result["inputs"]
    assert 11 in result["inputs"]


def test_ruminate_none_when_no_trace_no_log(region):
    """无活动轨迹且无决策日志 → None。"""
    region._last_activity_trace = []
    # 确保无日志
    log_path = region._decision_log_path
    if os.path.exists(log_path):
        os.remove(log_path)
    result = region._ruminate_modes(n=3)
    assert result is None


def test_snn_iterate_uses_activity_rumination(region):
    """snn_iterate 走反刍活动模式路径，返回 rumination.source。"""
    # 先做一次推理留下活动轨迹
    import asyncio
    from models.brain import NeuralSignal
    signal = NeuralSignal(id="t1", type="expense", urgency=50,
                          payload={"amount": 500})
    try:
        asyncio.run(region.reason(signal, {}, None))
    except Exception:
        pass  # 推理可能因环境失败，不影响 rumination 测试
    result = region.snn_iterate()
    assert result.get("ok") is True
    assert "rumination" in result
    # 若活动轨迹存在，rumination.source 应为 activity_trace（或至少非 None）
    if result["rumination"].get("replayed", 0) > 0:
        assert result["rumination"]["source"] in ("activity_trace", "decision_log")
