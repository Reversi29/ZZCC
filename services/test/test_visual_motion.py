"""test_visual_motion.py — 视觉运动检测（第二优先）。

背景（2026-12-18 用户「对比生物脑，SNN 还缺哪些基本感知」）：
- 现有视觉特征全部单帧静态（颜色/形状/边缘/色相），无运动。
- 生物脑 MT/V5 视觉运动区专门检测运动信号（注意、捕食、回避的关键）。
- 扫视路径的多窗口序列天然就是帧序列——相邻窗口差分 = 视觉运动。

设计：
1. motion_from_scan_path(path) → 扫视路径的运动特征。
   - flow：窗口中心位移量（扫视速度，归一化）
   - lum_change：亮度变化率（内容变化强度）
   - edge_change：边缘密度变化（运动边缘强度）
   - color_shift：颜色均值位移（色差运动）
2. flow_features_from_windows 供 passive/active 复用（单帧对差分）。
3. 断言：静止图（窗口间无变化）运动低；位移图运动高；
   单调性（变化越大运动特征越高）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.motion_features import (
    motion_from_scan_path,
    flow_features_from_windows,
)


class TestFlowFeaturesFromWindows:
    """单帧对差分——运动特征核心。"""

    def test_identical_windows_zero_motion(self):
        """完全相同的两个窗口 → 运动特征全 0（静止）。"""
        feats = {"bright": 0.5, "edge": 0.3, "red": 0.4, "green": 0.6, "blue": 0.2}
        m = flow_features_from_windows(feats, feats)
        assert m["lum_change"] == 0.0
        assert m["edge_change"] == 0.0
        assert m["color_shift"] == 0.0

    def test_bright_change_detected(self):
        """亮度变化 → lum_change > 0。"""
        a = {"bright": 0.2, "edge": 0.3, "red": 0.4, "green": 0.6, "blue": 0.2}
        b = {"bright": 0.8, "edge": 0.3, "red": 0.4, "green": 0.6, "blue": 0.2}
        m = flow_features_from_windows(a, b)
        assert m["lum_change"] == pytest.approx(0.6, abs=0.01)

    def test_color_shift_detected(self):
        """颜色变化 → color_shift > 0。"""
        a = {"bright": 0.5, "edge": 0.3, "red": 0.1, "green": 0.1, "blue": 0.1}
        b = {"bright": 0.5, "edge": 0.3, "red": 0.9, "green": 0.1, "blue": 0.1}
        m = flow_features_from_windows(a, b)
        assert m["color_shift"] > 0.05

    def test_edge_change_detected(self):
        """边缘变化 → edge_change > 0。"""
        a = {"bright": 0.5, "edge": 0.1, "red": 0.4, "green": 0.6, "blue": 0.2}
        b = {"bright": 0.5, "edge": 0.7, "red": 0.4, "green": 0.6, "blue": 0.2}
        m = flow_features_from_windows(a, b)
        assert m["edge_change"] == pytest.approx(0.6, abs=0.01)

    def test_empty_features_safe(self):
        """空/缺失特征 → 安全降级零运动，不抛异常。"""
        m = flow_features_from_windows(None, None)
        assert m == {"flow": 0.0, "lum_change": 0.0, "edge_change": 0.0, "color_shift": 0.0}

    def test_monotonic_with_displacement(self):
        """位移越大，flow 越高（单调）。"""
        med = [{"center_x": 0.5, "center_y": 0.5, "features": {}},
               {"center_x": 0.6, "center_y": 0.5, "features": {}}]
        large = [{"center_x": 0.5, "center_y": 0.5, "features": {}},
                 {"center_x": 0.9, "center_y": 0.5, "features": {}}]
        f_med = motion_from_scan_path(med)["flow"]
        f_large = motion_from_scan_path(large)["flow"]
        assert f_large > f_med > 0.0


class TestMotionFromScanPath:
    """扫视路径 → 运动特征聚合。"""

    def test_static_path_low_motion(self):
        """静止扫视（同位置同特征）→ 运动近 0。"""
        feats = {"bright": 0.5, "edge": 0.3, "red": 0.4, "green": 0.6, "blue": 0.2}
        path = [
            {"window": {"center_x": 0.5, "center_y": 0.5}, "features": dict(feats), "concepts": {}, "saliency": 1.0},
            {"window": {"center_x": 0.5, "center_y": 0.5}, "features": dict(feats), "concepts": {}, "saliency": 1.0},
        ]
        m = motion_from_scan_path(path)
        assert m["flow"] == 0.0
        assert m["lum_change"] < 0.01
        assert m["edge_change"] < 0.01

    def test_displacement_path_high_flow(self):
        """扫视位移大 → flow 高。"""
        path = [
            {"window": {"center_x": 0.2, "center_y": 0.2}, "features": {"bright": 0.3}, "concepts": {}, "saliency": 1.0},
            {"window": {"center_x": 0.8, "center_y": 0.8}, "features": {"bright": 0.7}, "concepts": {}, "saliency": 1.0},
        ]
        m = motion_from_scan_path(path)
        assert m["flow"] > 0.3
        assert m["lum_change"] > 0.0

    def test_single_window_motion_zero(self):
        """单窗口（无差分对）→ 全 0。"""
        path = [{"window": {"center_x": 0.5, "center_y": 0.5}, "features": {"bright": 0.5}, "concepts": {}, "saliency": 1.0}]
        m = motion_from_scan_path(path)
        assert m == {"flow": 0.0, "lum_change": 0.0, "edge_change": 0.0, "color_shift": 0.0}

    def test_empty_path_safe(self):
        """空路径 → 全 0，不抛异常。"""
        m = motion_from_scan_path([])
        assert m["flow"] == 0.0


class TestMotionPerception:
    """SNN 感知运动（_encode_signal 读 _visual_motion）。"""

    def _region(self):
        from services.brain.snn_region import SNNRegion
        return SNNRegion()

    def test_high_motion_activates_concept(self):
        """强内容变化 → motion_high 概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(
            type="visual_event", modality="video_stream",
            payload={"_visual_motion": {"flow": 0.0, "lum_change": 0.4, "edge_change": 0.3, "color_shift": 0.2}})
        nids = r._encode_signal(sig)
        hi_nid = r._ensure_concept_channel("motion_high")
        assert hi_nid in nids, f"motion_high 应激活，nids={nids}"

    def test_low_motion_activates_low(self):
        """弱内容变化 → motion_low 概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(
            type="visual_event", modality="video_stream",
            payload={"_visual_motion": {"flow": 0.8, "lum_change": 0.02, "edge_change": 0.01, "color_shift": 0.01}})
        nids = r._encode_signal(sig)
        lo_nid = r._ensure_concept_channel("motion_low")
        assert lo_nid in nids, f"motion_low 应激活，nids={nids}"

    def test_no_motion_no_concept(self):
        """无运动特征 → 无运动概念激活。"""
        from models.brain import NeuralSignal
        r = self._region()
        sig = NeuralSignal(type="visual_event", modality="video_stream", payload={})
        nids = r._encode_signal(sig)
        hi_nid = r._ensure_concept_channel("motion_high")
        lo_nid = r._ensure_concept_channel("motion_low")
        assert hi_nid not in nids, f"motion_high 不应激活，nids={nids}"
        assert lo_nid not in nids, f"motion_low 不应激活，nids={nids}"
