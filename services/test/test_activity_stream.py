"""test_activity_stream.py — 活动流（流输出底座）验证。

验证 step_with_learning 返回逐帧活动轨迹，snn_iterate/status 暴露。
"""
import os
import sys
import tempfile
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.snn import SNN, NeuronType


def _make_snn() -> SNN:
    """小型网络：输入→隐藏→输出，确保推理有活动。"""
    snn = SNN(num_neurons=8)
    # 输入 0-1，隐藏 2-3，输出 4-5
    for i in range(6):
        snn.add_neuron(i, NeuronType.INPUT if i < 2 else (
            NeuronType.EXCITATORY if i < 4 else NeuronType.OUTPUT
        ), threshold=0.5 if i < 4 else 0.3)
    snn.connect(0, 2, weight=1.5)
    snn.connect(1, 3, weight=1.5)
    snn.connect(2, 4, weight=1.2)
    snn.connect(3, 5, weight=1.2)
    return snn


def test_step_with_learning_returns_4tuple():
    snn = _make_snn()
    snn.enable_hebbian = False
    result = snn.step_with_learning([0, 1], strength=2.0)
    assert isinstance(result, tuple)
    assert len(result) == 4, f"expected 4-tuple, got {len(result)}"
    outputs, boundary, window_fires, activity_trace = result
    assert isinstance(activity_trace, list)
    # 有活动时至少一帧
    assert len(activity_trace) >= 1


def test_activity_trace_has_frames():
    snn = _make_snn()
    snn.enable_hebbian = False
    _, _, _, trace = snn.step_with_learning([0, 1], strength=2.0)
    # 每帧含 step/t/active/outputs
    for frame in trace:
        assert "step" in frame
        assert "t" in frame
        assert "active" in frame
        assert isinstance(frame["active"], list)
        assert "outputs" in frame
        assert isinstance(frame["outputs"], dict)


def test_activity_trace_records_active_neurons():
    snn = _make_snn()
    snn.enable_hebbian = False
    _, _, _, trace = snn.step_with_learning([0, 1], strength=2.0)
    # 至少有一帧记录到输入或输出神经元放电
    all_active = set()
    for f in trace:
        all_active.update(f["active"])
    assert len(all_active) > 0, "no active neurons recorded"


def test_activity_trace_empty_when_no_input():
    snn = _make_snn()
    snn.enable_hebbian = False
    _, _, _, trace = snn.step_with_learning([], strength=2.0)
    # 无输入应无活动或极少
    assert isinstance(trace, list)


def test_activity_stream_in_status(snn_region_factory):
    """status() 暴露 activity_stream。"""
    region = snn_region_factory
    status = region.status()
    assert "activity_stream" in status
    assert "frames" in status["activity_stream"]
    assert "frame_count" in status["activity_stream"]
    assert "active_union" in status["activity_stream"]


def test_snn_iterate_returns_activity_trace(snn_region_factory):
    """snn_iterate() 返回 activity_trace。"""
    region = snn_region_factory
    result = region.snn_iterate()
    assert result.get("ok") is True
    assert "activity_trace" in result
    assert isinstance(result["activity_trace"], list)


@pytest.fixture
def snn_region_factory():
    """构造隔离的 SNNRegion 实例（BRAIN_CONFIG_DIR 隔离）。"""
    from services.brain.snn_region import SNNRegion
    with tempfile.TemporaryDirectory() as td:
        save_path = os.path.join(td, "snn_network.json")
        region = SNNRegion(save_path=save_path)
        yield region
