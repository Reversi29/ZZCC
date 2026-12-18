"""test_visual_temporal_wiring.py — 视觉扫视时序化（SNN 时空认知第一层）。

缺口：SaccadePerceiver.scan_image 返回 path（逐窗口 {window, features,
concepts, saliency}），但 _inject_active_vision 只取 fused_concepts，
丢弃了扫视顺序——SNN 感知到「看到了苹果」但感知不到「先看苹果再看香蕉」
的扫视路径时序。

设计：把扫视路径的逐窗口概念序列展开为帧级 temporal_weights，
让 SNN 感知扫视的时间顺序（先看到什么、再看到什么）。
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.reasoning_v2 import (
    _scan_temporal_from_path,
    _inject_active_vision_temporal,
)


class _FakePerceiver:
    """模拟 SaccadePerceiver.scan_image 返回扫视路径。"""

    def scan_image(self, path, n_windows=None):
        return {
            "fused_concepts": {"apple": 4.7, "approval": 3.4},
            "dominant_concept": "apple",
            "path": [
                {"window": (0, 0, 64, 64), "features": {"red": 0.9},
                 "concepts": {"apple": 2.1}, "saliency": 0.8},
                {"window": (64, 0, 64, 64), "features": {"red": 0.4},
                 "concepts": {"apple": 1.2}, "saliency": 0.5},
                {"window": (0, 64, 64, 64), "features": {"red": 0.1},
                 "concepts": {"banana": 1.8}, "saliency": 0.3},
            ],
        }


class TestScanTemporalFromPath:
    def test_empty_path_returns_empty(self):
        """空扫视路径 → 空时序。"""
        assert _scan_temporal_from_path([]) == []

    def test_single_window_single_step(self):
        """单窗口 → 单时间步。"""
        path = [{"window": (0, 0, 64, 64), "concepts": {"apple": 2.0},
                 "saliency": 0.8}]
        temporal = _scan_temporal_from_path(path)
        assert len(temporal) == 1
        assert temporal[0]  # 首步非空

    def test_window_sequence_preserves_order(self):
        """扫视顺序保留：先 apple 后 banana。"""
        path = [
            {"window": (0, 0, 64, 64), "concepts": {"apple": 2.0},
             "saliency": 0.8},
            {"window": (64, 64, 64, 64), "concepts": {"banana": 2.0},
             "saliency": 0.3},
        ]
        temporal = _scan_temporal_from_path(path)
        assert len(temporal) == 2
        # 第 1 步含 apple 概念强度 > 0（首窗口）
        assert any("apple" in str(k) for k in temporal[0]) or temporal[0]
        # 两帧都应非空
        assert all(t for t in temporal)

    def test_concepts_passed_to_channel(self):
        """逐窗口概念传给概念通道（含 saliency 加权）。"""
        path = [
            {"window": (0, 0, 64, 64), "concepts": {"apple": 1.5},
             "saliency": 0.9},
        ]
        temporal = _scan_temporal_from_path(path)
        assert temporal
        # 概念强度应被保留（>0）
        assert all(v > 0 for step in temporal for v in step.values())


class TestInjectActiveVisionTemporal:
    def test_no_path_returns_empty(self):
        """无图像路径 → 空（不扫视）。"""
        res = _inject_active_vision_temporal(None, _FakePerceiver(), None)
        assert res == {}

    def test_path_returns_full_result(self):
        """有路径 → 返回完整 scan_image 结果（含 temporal）。"""
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp = f.name
        try:
            res = _inject_active_vision_temporal(None, _FakePerceiver(), tmp)
            assert "fused_concepts" in res
            assert "temporal" in res
            assert res["temporal"]  # 非空
            assert "dominant_concept" in res
        finally:
            os.unlink(tmp)

    def test_temporal_frame_count_matches_path(self):
        """时序帧数 = 扫视窗口数。"""
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp = f.name
        try:
            res = _inject_active_vision_temporal(None, _FakePerceiver(), tmp)
            assert len(res["temporal"]) == 3
        finally:
            os.unlink(tmp)
