"""测试 V1 top-k 稀疏注入（ZZCC8 候选4：scan_dvs_events 空间表征聚焦）。

候选3/4 实证结论（生产 16830 网络，DVS-Gesture 真实样本）：
- V1/V2 修复后 V2 激活有判别力：top_k=0（全部 >2% 分箱注入）
  KNN 跨用户精度 54.5%（随机基线 9.1%，6×）。
- top-k 稀疏化**不改善判别**（top_k=2/3/5/8 → 54.5/18.2/36.4/18.2），
  V2 激活更稀疏（12.5 vs 31.3/52）但判别下降——丢分箱伤判别信息。
  故默认 top_k=0（全部 >2%），稀疏化开关保留但不启用。
"""
import pytest
import numpy as np


def test_top_k_default_injects_all_sparse_bins(tmp_path, monkeypatch):
    """top_k=0（默认）：所有 >2% 密度分箱都注入 V1（现状行为，零回归）。"""
    monkeypatch.delenv("BRAIN_V1_TOP_K", raising=False)
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    # 构造 DVS 事件（8000×8000，集中在左上角 → 分箱 0 密度高）
    events = np.zeros((4, 4))
    events[0] = (100, 100, 1.0, 1.0)
    events[1] = (110, 110, 2.0, 1.0)
    events[2] = (120, 120, 3.0, 0.0)
    events[3] = (125, 125, 4.0, 1.0)
    res = perc.scan_dvs_events(events, n_frames=2, spatial_route="v1")
    path = res.get("path") or []
    # 应有 V1 直连 int 键
    v1_nids = []
    for wp in path:
        for k in (wp.get("concepts") or {}):
            if isinstance(k, int) and k >= 5000:
                v1_nids.append(k)
    assert v1_nids, "v1 路由应注入 V1 nid"


def test_top_k_limits_injection(tmp_path, monkeypatch):
    """BRAIN_V1_TOP_K>0：只注入 top-k 最强密度分箱（更稀疏）。"""
    monkeypatch.setenv("BRAIN_V1_TOP_K", "1")
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    # 事件分布到多个分箱，top_k=1 只注入最强
    events = np.zeros((6, 4))
    events[0] = (10, 10, 1.0, 1.0)   # 左上分箱
    events[1] = (64, 64, 2.0, 1.0)  # 中心分箱
    events[2] = (120, 120, 3.0, 0.0)  # 右下分箱
    events[3] = (15, 15, 1.5, 1.0)   # 左上分箱（强化）
    events[4] = (66, 66, 2.5, 1.0)
    events[5] = (118, 118, 3.5, 1.0)
    res = perc.scan_dvs_events(events, n_frames=2, spatial_route="v1")
    path = res.get("path") or []
    total_v1 = 0
    for wp in path:
        for k in (wp.get("concepts") or {}):
            if isinstance(k, int) and k >= 5000:
                total_v1 += 1
    # top_k=1 时每帧最多 1 个 V1 nid，2 帧 ≤ 2
    assert total_v1 <= 2, f"top_k=1 应最多注入 2 个（每帧 1 个），实际 {total_v1}"
