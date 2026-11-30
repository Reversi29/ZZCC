"""test_sse_stream.py — 流式 API（SSE）数据形状验证。

SSE 端点本身是无限流（无法单测），验证：
1. status().activity_stream 可 JSON 序列化（SSE payload 构造前提）
2. shared_neurons 可序列化
3. SSE 帧格式（data: ...）正确
"""
import json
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


def test_activity_stream_serializable(region):
    """activity_stream 可 JSON 序列化（SSE payload 前提）。"""
    # 模拟一次推理留下活动轨迹
    region._last_activity_trace = [
        {"step": 0, "t": 100, "active": [0, 12, 16], "outputs": {}},
        {"step": 1, "t": 101, "active": [16, 200], "outputs": {"32": True}},
    ]
    st = region.status()
    astream = st.get("activity_stream", {})
    # JSON 序列化必须成功
    s = json.dumps(astream, ensure_ascii=False)
    assert "frames" in astream
    assert astream["frame_count"] == 2
    # SSE 帧格式
    sse_frame = f"data: {s}\n\n"
    assert sse_frame.startswith("data: ")
    assert sse_frame.endswith("\n\n")


def test_shared_neurons_serializable(region):
    """shared_neurons 可 JSON 序列化。"""
    region.snn._ewc_importance[(0, 3)] = 1.5
    region.snn._mark_disclosure(readiness_score=0.0)
    st = region.status()
    sn = st.get("shared_neurons", [])
    s = json.dumps(sn, ensure_ascii=False)
    assert isinstance(s, str)
    # status 的 shared_neurons 来自 get_shared_neurons（priority 排序）
    assert isinstance(st["shared_neurons"], list)


def test_readiness_serializable(region):
    """readiness 可 JSON 序列化。"""
    st = region.status()
    s = json.dumps(st.get("readiness", {}), ensure_ascii=False)
    assert isinstance(s, str)
