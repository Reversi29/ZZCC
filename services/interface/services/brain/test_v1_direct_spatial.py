"""V1 直连 spatial_bin 路由测试（ZZCC7，2026-12-22）。

背景：
- 概念槽 320 上限被 99 个概念占满，高分辨率 spatial_bin 回退哈希碰撞。
- WTA 扩到概念区全量生成 10 万条相互抑制边（边暴涨 7.5 倍）。
- 解法：spatial_bin 走 V1 层直连（int nid 键），绕开概念槽/WTA/规则教师。

覆盖：
- _ensure_v1_layer 对已存在神经元强制设置阈值/类型（生产 9212 神经元
  V1 nid 5000+ 已存在，此前保留 threshold=1.0/type=None → V1 死代码）。
- scan_dvs_events spatial_route="v1" 生成 int nid 键（非 spatial_bin 概念名）。
- _scan_temporal_from_path 保留 int 键（不 str() 强转）。
- _encode_signal 对 int 键走 V1 直连分支（cname >= _V1_BASE）。
- V2 空间区分度：不同样本激活不同 V2 子集（Jaccard 有区分）。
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


def _new_region():
    from services.brain.snn_region import SNNRegion
    r = SNNRegion()
    r.auto_save = False
    return r


class TestV1ThresholdFix:
    """_ensure_v1_layer 对已存在神经元强制设置阈值/类型（生产死代码修复）。"""

    def test_v1_existing_neuron_threshold_set(self):
        from services.brain.snn_region import SNNRegion, _V1_BASE, NeuronType
        r = SNNRegion()
        r.auto_save = False
        r._v1_enable = True
        r._ensure_v1_layer()
        n = r.snn.neurons[_V1_BASE + 100]
        assert n.threshold == 0.5, f"V1 阈值应为 0.5，实际 {n.threshold}"
        # type 应为 EXCITATORY（生产默认 None）
        assert n.neuron_type == NeuronType.EXCITATORY, \
            f"V1 类型应为 EXCITATORY，实际 {n.neuron_type}"


class TestSpatialRouteV1:
    """spatial_route='v1' 生成 int nid 键 + V1 直连注入。"""

    def test_v1_route_int_keys(self):
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        perc = SaccadePerceiver(visual_encoder=None)
        res = perc.scan_dvs_events(
            _make_events(seed=0, cx=0.25, cy=0.25), n_frames=4,
            spatial_route="v1")
        temporal = _scan_temporal_from_path(res["path"])
        assert temporal, "v1 路由应产生时序帧"
        f0 = temporal[0]
        assert f0, "首帧应有键"
        int_keys = [k for k in f0.keys() if isinstance(k, int)]
        assert int_keys, "v1 路由首帧应含 int nid 键（V1 直连）"
        # 键应在 V1 范围（5000+）
        from services.brain.snn_region import _V1_BASE, _V2_BASE
        assert all(_V1_BASE <= k < _V2_BASE for k in int_keys), \
            f"int 键应在 V1 范围 [{_V1_BASE},{_V2_BASE})，实际 {int_keys}"

    def test_v1_route_no_danger_pollution(self):
        """v1 路由应移除 danger 污染（DVS 灰度帧规则教师误判）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        perc = SaccadePerceiver(visual_encoder=None)
        res = perc.scan_dvs_events(
            _make_events(seed=1, cx=0.3, cy=0.4), n_frames=4,
            spatial_route="v1")
        temporal = _scan_temporal_from_path(res["path"])
        for frame in temporal:
            assert "danger" not in frame, "v1 路由应移除 danger 污染"
            assert "novelty" not in frame, "v1 路由应移除 novelty 污染"

    def test_v1_route_v2_distinct(self):
        """不同样本 V2 激活子集应有区分（Jaccard < 1）。"""
        from services.brain.cognitive_coder import SaccadePerceiver
        from services.brain.reasoning_v2 import _scan_temporal_from_path
        from services.brain.snn_region import SNNRegion, _V2_BASE
        from models.brain import NeuralSignal
        perc = SaccadePerceiver(visual_encoder=None)
        r = _new_region()
        r._v1_enable = True
        r._ensure_v1_layer()
        acts = []
        for i in range(3):
            res = perc.scan_dvs_events(
                _make_events(seed=i, cx=0.2 + i * 0.15, cy=0.3 + i * 0.1),
                n_frames=8, spatial_route="v1", spatial_grid=16)
            temporal = _scan_temporal_from_path(res["path"])
            sig = NeuralSignal(type="query",
                               payload={"_visual_scan_temporal": temporal})
            nids = r._encode_signal(sig)
            m = r._merged_temporal()
            r.snn.reset()
            r.snn.step_with_learning(nids, 2.0, temporal_weights=m)
            v2 = {n for n in range(_V2_BASE, _V2_BASE + 52)
                  if r.snn.neurons[n].last_fire_time > 0}
            acts.append(v2)
        # 非对角平均 Jaccard < 0.9（有区分）
        offs = []
        for a in range(3):
            for b in range(3):
                if a < b:
                    ia, ib = acts[a], acts[b]
                    offs.append(len(ia & ib) / len(ia | ib) if ia and ib else 0.0)
        avg = sum(offs) / len(offs)
        assert avg < 0.9, f"V2 空间区分度不足，平均 Jaccard={avg:.4f}"
