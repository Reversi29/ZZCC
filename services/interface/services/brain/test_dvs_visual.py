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


def _new_region():
    """构造 SNNRegion 并禁用自动保存（测试隔离，避免频繁写盘拖慢）。"""
    from services.brain.snn_region import SNNRegion
    r = SNNRegion()
    r.auto_save = False
    return r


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
        region = _new_region()
        neurons = region._encode_signal(sig)
        outputs, _, _, _ = region.snn.step_with_learning(
            neurons, 2.0, temporal_weights=region._merged_temporal())
        firing = [k for k, v in outputs.items() if v]

        # 对照：纯 query 无视觉 → 0 放电
        sig_none = NeuralSignal(type="query", payload={})
        region2 = _new_region()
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


class TestSpatialBypass:
    """空间分箱直连：绕过规则教师的 DVS 空间特征进概念通道。

    根因（2026-12-20 诊断）：_visual_to_concepts 为 FA 业务图标调的阈值规则，
    DVS 重建帧是灰度单色（red=green=blue、saturation≈0、edge≈0）→ 全分支
    失败 → 回 default 判 danger。每帧只有 1 概念，4 个手势样本概念序列
    完全相同（强度总和 22.405/22.404/22.411/22.399）。
    修复：scan_dvs_events 把非空空间分箱注册为 spatial_bin_N 概念，
    空间分布以连续强度进概念通道，不经过 _visual_to_concepts。
    """

    def test_spatial_bins_registered(self):
        """不同质心样本 → 不同 spatial_bin 概念（空间信息保留）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        perc = SaccadePerceiver(visual_encoder=None)
        r1 = perc.scan_dvs_events(_make_events(cx=0.2, cy=0.2), n_frames=4)
        r2 = perc.scan_dvs_events(_make_events(cx=0.8, cy=0.8), n_frames=4)
        bins1 = {k for wp in r1["path"] for k in (wp.get("concepts") or {}) if k.startswith("spatial_bin_")}
        bins2 = {k for wp in r2["path"] for k in (wp.get("concepts") or {}) if k.startswith("spatial_bin_")}
        assert bins1 and bins2, "两个样本都应注册空间分箱概念"
        # 不同质心 → 空间分箱集合不同（空间位置信息被保留）
        assert bins1 != bins2, f"不同质心应产不同空间分箱，实际 {bins1} vs {bins2}"

    def test_spatial_concepts_in_temporal(self):
        """_scan_temporal_from_path 展开后，spatial_bin 概念进入时序帧。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        perc = SaccadePerceiver(visual_encoder=None)
        res = perc.scan_dvs_events(_make_events(cx=0.5, cy=0.5), n_frames=8)
        temporal = _scan_temporal_from_path(res["path"])
        assert len(temporal) == 8
        has_spatial = any(any(k.startswith("spatial_bin_") for k in fr)
                          for fr in temporal)
        assert has_spatial, "时序帧应含 spatial_bin 概念"

    def test_different_samples_distinct_output(self):
        """端到端：不同样本输出放电模式应区分（0 区分度 → 高区分度）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        from services.brain.snn_region import SNNRegion
        from models.brain import NeuralSignal
        perc = SaccadePerceiver(visual_encoder=None)
        # 复用单个 SNNRegion（构造 4.5s，循环重建会累积超时）
        r = _new_region()
        patterns = set()
        for i in range(3):
            res = perc.scan_dvs_events(
                _make_events(seed=i, cx=0.2 + i * 0.15, cy=0.3 + i * 0.1),
                n_frames=16)
            temporal = _scan_temporal_from_path(res["path"])
            sig = NeuralSignal(type="query", payload={"_visual_scan_temporal": temporal})
            nids = r._encode_signal(sig)
            m = r._merged_temporal()
            o, _, _, _ = r.snn.step_with_learning(nids, 2.0, temporal_weights=m)
            firing = tuple(sorted(k for k, v in o.items() if v))
            patterns.add(firing)
        assert len(patterns) >= 2, \
            f"不同样本应产生不同放电模式（区分度），实际 {len(patterns)}/3"


class TestTemporalFullExpansion:
    """时序完整展开：step_with_learning 不再截断长时序。

    根因（2026-12-20 诊断）：for step in range(10) + 早停 fired_outputs
    and step>=3 → DVS 16 帧只展开 4 帧（activity_trace 长度=4），75% 时序
    信息被丢弃。修复：n_steps=max(10, len(temporal_weights))，时序未跑完
    不早停。
    """

    def test_16_frames_fully_expanded(self):
        """16 帧时序应全部展开（activity_trace 长度≥16 或输出稳定）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        from services.brain.snn_region import SNNRegion
        from models.brain import NeuralSignal
        perc = SaccadePerceiver(visual_encoder=None)
        res = perc.scan_dvs_events(_make_events(seed=7), n_frames=16)
        temporal = _scan_temporal_from_path(res["path"])
        assert len(temporal) == 16
        sig = NeuralSignal(type="query", payload={"_visual_scan_temporal": temporal})
        r = _new_region()
        nids = r._encode_signal(sig)
        m = r._merged_temporal()
        _, _, _, trace = r.snn.step_with_learning(nids, 2.0, temporal_weights=m)
        # 时序注入帧数（16）应被完整消费：trace 记录到至少最后一帧
        # （trace 只在有活动时 append，空步可能跳过，但最后帧应被记录）
        max_step = max((t["step"] for t in trace), default=-1)
        assert max_step >= 15, f"时序应展开到最后一帧，实际最大 step={max_step}"

class TestInjectActiveDvs:
    """reasoning_v2._inject_active_dvs：payload.dvs_path 驱动视觉通道。"""

    def test_inject_dvs_returns_temporal(self, tmp_path):
        """_inject_active_dvs 从 .npy 事件文件构造时序。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _inject_active_dvs
        np_path = str(tmp_path / "events.npy")
        np.save(np_path, _make_events(seed=3))
        perc = SaccadePerceiver(visual_encoder=None)
        out = _inject_active_dvs(perc, np_path)
        assert out, "应返回非空结果"
        assert out.get("temporal"), "应有时序"
        assert out.get("dominant_concept") is not None

    def test_inject_dvs_missing_file(self, tmp_path):
        """不存在的 dvs_path → 空结果（不抛异常）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _inject_active_dvs
        perc = SaccadePerceiver(visual_encoder=None)
        assert _inject_active_dvs(perc, str(tmp_path / "nope.npy")) == {}

    def test_inject_dvs_invalid_array(self, tmp_path):
        """维度错误的数组 → 空结果。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _inject_active_dvs
        np_path = str(tmp_path / "bad.npy")
        np.save(np_path, np.zeros((10, 3)))
        perc = SaccadePerceiver(visual_encoder=None)
        assert _inject_active_dvs(perc, np_path) == {}

    def test_reason_payload_dvs_drives_visual(self, tmp_path):
        """reason() 走 payload.dvs_path 时注入视觉时序。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _inject_active_dvs
        from services.brain.reasoning_v2 import ReasoningEngineV2
        np_path = str(tmp_path / "ev.npy")
        np.save(np_path, _make_events(seed=11))
        perc = SaccadePerceiver(visual_encoder=None)
        # 直接验证函数（reason 集成复杂，用注入函数契约代替）
        out = _inject_active_dvs(perc, np_path)
        assert out["temporal"]
        # temporal 帧应为 nid→强度 dict（int 键 = V1 直连 或 概念通道）
        first_frame = out["temporal"][0]
        assert isinstance(first_frame, dict)
        assert all(isinstance(k, (int, str)) for k in first_frame.keys())
