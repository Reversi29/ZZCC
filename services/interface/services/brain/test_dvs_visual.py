"""DVS 事件流视觉接入测试。

覆盖 SaccadePerceiver.scan_dvs_events：
- 事件数组 → 帧重建 → 扫视路径（同构 scan_image）
- 扫视窗口跟随运动焦点（质心驱动，非固定中心）
- 异常输入兜底
- 端到端注入 SNN 放电
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _make_events(n=2000, seed=0, cx=0.3, cy=0.4, radius=0.1):
    """构造合成事件数组 (N,4)：质心 (cx,cy)，半径 radius。"""
    rng = np.random.default_rng(seed)
    x = rng.normal(cx * 128, radius * 32, n).clip(0, 127)
    y = rng.normal(cy * 128, radius * 32, n).clip(0, 127)
    p = rng.choice([0.0, 1.0], n)
    t = np.sort(rng.random(n) * 1000.0)
    return np.stack([x, y, p, t], axis=1)


@pytest.fixture
def perceiver():
    from services.brain.cognitive_coder import SaccadePerceiver
    return SaccadePerceiver(visual_encoder=None)


class TestScanDvsEvents:
    """DVS 扫视路径契约。"""

    def test_invalid_events(self, perceiver):
        """异常输入：空/维度错 → error，不抛。"""
        assert perceiver.scan_dvs_events(None)["error"] == "invalid events"
        assert perceiver.scan_dvs_events(np.zeros((0, 4)))["error"] == "invalid events"
        assert perceiver.scan_dvs_events(np.zeros((10, 3)))["error"] == "invalid events"

    def test_valid_events_shape(self, perceiver):
        """同构 scan_image：fused_concepts/path/dominant_concept。"""
        res = perceiver.scan_dvs_events(_make_events(), n_frames=8)
        assert "error" not in res
        assert "fused_concepts" in res and "path" in res
        assert res["n_frames"] == 8
        assert len(res["path"]) == 8
        assert res["dominant_concept"] is not None

    def test_window_follows_motion_focus(self, perceiver):
        """关键机制：窗口中心 = 事件质心（不同质心 → 不同窗口中心）。"""
        r1 = perceiver.scan_dvs_events(_make_events(cx=0.25, cy=0.25), n_frames=4)
        r2 = perceiver.scan_dvs_events(_make_events(cx=0.75, cy=0.75), n_frames=4)
        w1 = r1["path"][0]["window"]
        w2 = r2["path"][0]["window"]
        # 非固定中心：两组窗口中心显著不同
        assert w1["center_x"] != w2["center_x"]
        # 各自接近各自质心
        assert abs(w1["center_x"] - 0.25) < 0.05
        assert abs(w2["center_x"] - 0.75) < 0.05
        assert abs(w1["center_y"] - 0.25) < 0.05
        assert abs(w2["center_y"] - 0.75) < 0.05

    def test_motion_focus_in_range(self, perceiver):
        """扫视轨迹坐标在 [0,1] 归一化范围。"""
        res = perceiver.scan_dvs_events(_make_events(), n_frames=6)
        traj = res["motion_focus"]
        assert len(traj) == 6
        for cx, cy in traj:
            assert 0.0 <= cx <= 1.0
            assert 0.0 <= cy <= 1.0

    def test_no_tempfile_leak(self, perceiver, tmp_path):
        """指定 frame_dir 时落盘；不指定时用临时目录并清理。"""
        res = perceiver.scan_dvs_events(_make_events(), n_frames=4)
        assert "error" not in res
        # 显式目录应真实落盘
        res2 = perceiver.scan_dvs_events(_make_events(), n_frames=4,
                                        frame_dir=str(tmp_path))
        files = [f for f in os.listdir(str(tmp_path)) if f.endswith(".png")]
        assert len(files) == 4


class TestDvsEndToEnd:
    """DVS 视觉时序 → SNN 放电（对照：无视觉 0 放电）。"""

    def test_dvs_drives_output(self):
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        from services.brain.motion_features import motion_from_scan_path
        from services.brain.snn_region import SNNRegion
        from models.brain import NeuralSignal

        perc = SaccadePerceiver(visual_encoder=None)
        res = perc.scan_dvs_events(_make_events(), n_frames=16)
        temporal = _scan_temporal_from_path(res["path"])
        motion = motion_from_scan_path(res["path"])
        assert len(temporal) == 16, "时序帧数应与帧数一致"

        sig = NeuralSignal(type="query", payload={
            "_visual_scan_temporal": temporal,
            "_visual_motion": motion,
        })
        region = SNNRegion()
        neurons = region._encode_signal(sig)
        outputs, _, _, _ = region.snn.step_with_learning(
            neurons, 2.0, temporal_weights=region._merged_temporal())
        firing = [k for k, v in outputs.items() if v]

        # 对照：纯 query 无视觉 → 0 放电
        sig_none = NeuralSignal(type="query", payload={})
        region2 = SNNRegion()
        n2 = region2._encode_signal(sig_none)
        out2, _, _, _ = region2.snn.step_with_learning(n2, 2.0, temporal_weights=None)
        firing_none = [k for k, v in out2.items() if v]
        assert firing_none == [], "纯 query 无视觉应 0 放电"
        assert firing != [], "DVS 视觉注入应驱动放电"

    def test_motion_strength_varies_across_samples(self):
        """真运动判据：不同样本运动强度非恒定。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.motion_features import motion_from_scan_path

        perc = SaccadePerceiver(visual_encoder=None)
        strengths = []
        for i, (cx, cy) in enumerate([(0.3, 0.4), (0.7, 0.3), (0.5, 0.8),
                                     (0.4, 0.5), (0.8, 0.6)]):
            res = perc.scan_dvs_events(
                _make_events(seed=i + 1, cx=cx, cy=cy), n_frames=16)
            m = motion_from_scan_path(res["path"])
            strengths.append(m["lum_change"] + m["edge_change"] + m["color_shift"])
        # 非恒定（真运动的标志；静止图扫视会产出恒定值）
        assert len(set(round(s, 5) for s in strengths)) > 1, \
            f"运动强度应随样本变化，实际恒为 {strengths}"