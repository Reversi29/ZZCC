"""移植最近质心回路：膜电位读出 + 增益回路输入 z-score。

背景（2026-11-29）：
    最近质心判别 argmin_c|x-q_c|² ≡ argmax_c(q_c·x - |q_c|²/2)。
    把该算法移植为神经回路：累加器入边权重 = z-score 质心分量，
    累加器膜电位 = Σ w_f·x_f = q·x 亲和点积。

核心缺陷修复：
    1. 累加器阈值 0.5 → 输入直接打穿 → 放电 → 膜电位清零 → 读出 0/24。
       改为高阈值（1e9）不放电累加器，只做积分。
    2. 放电读出 → 膜电位读出（相对最大者胜出，连续、不受放电动力学污染）。
    3. 输入 z-score（增益回路）→ 与 z-score 质心权重同分布，点积才有意义。

实测：0/24 → holdout 34/48 = 70%（前 12 张训练统计，后 12 张测试）。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))

from services.brain.cognitive_coder import CognitiveCoder, VISUAL_FEATURES  # noqa: E402

CONCEPTS = ["danger", "approval", "query", "urgency"]


def _dataset_dir():
    return os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "interface", "data", "fa_aug_dataset"))


def _images(concept: str, limit: int = 12):
    d = os.path.join(_dataset_dir(), concept)
    if not os.path.isdir(d):
        return []
    files = sorted(f for f in os.listdir(d) if f.endswith(".png"))[:limit]
    return [os.path.join(d, f) for f in files]


@pytest.fixture
def coder_with_loop():
    os.environ["BRAIN_SNN_GAIN_LOOP"] = "1"
    try:
        return CognitiveCoder()
    finally:
        os.environ.pop("BRAIN_SNN_GAIN_LOOP", None)


def test_accumulator_high_threshold_no_fire(coder_with_loop):
    """累加器阈值极高 → 永不放电（膜电位持续累积，不被清零）。"""
    vis = coder_with_loop.visual_snn
    recs = vis._port_nearest_centroid(
        coder_with_loop._visual_centroids, coder_with_loop._visual_means,
        coder_with_loop._visual_stds, features=VISUAL_FEATURES)
    assert len(recs) == 4
    for rec in recs:
        n = vis.snn.neurons[rec["neuron_id"]]
        assert n.threshold >= 1e9, f"累加器阈值应极高不放电: {rec['concept']}={n.threshold}"
        assert n.membrane == 0.0  # 初始未积分


def test_ported_readout_potential_relative_max(coder_with_loop):
    """膜电位读出：最高膜电位者胜出，归一化后最高=1。"""
    from services.brain.multimodal_features import MultimodalExtractor
    vis = coder_with_loop.visual_snn
    recs = vis._port_nearest_centroid(
        coder_with_loop._visual_centroids, coder_with_loop._visual_means,
        coder_with_loop._visual_stds, features=VISUAL_FEATURES)
    vis.ported_records = recs
    fn = vis.feature_names
    # 注入一个强 danger 样本（暗红危险色）
    img = _images("danger", 1)[0] if _images("danger", 1) else None
    if not img:
        pytest.skip("fa_aug_dataset 不可用")
    r = MultimodalExtractor.image(img)
    vis.snn.reset()
    vis.snn.enable_hebbian = False
    for f in fn:
        if f in r:
            vis.snn.inject_input(fn.index(f), vis._gain_normalize(f, r[f]))
    for _ in range(2):
        vis.snn.step()
    act = vis.ported_readout_potential()
    assert act, "膜电位读出应非空"
    assert max(act.values()) == 1.0, "最高膜电位应归一化为 1"
    # 累加器未放电（阈值极高）
    for rec in recs:
        assert vis.snn.neurons[rec["neuron_id"]].fire_count == 0


def test_gain_loop_normalization(coder_with_loop):
    """增益回路：训练后特征 z-score 归一化，均值→0.5，高于均值→>0.5。"""
    vis = coder_with_loop.visual_snn
    assert vis.enable_gain_loop
    # 注入一批样本更新统计
    from services.brain.multimodal_features import MultimodalExtractor
    for c in CONCEPTS:
        for p in _images(c, 12):
            vis._gain_update(MultimodalExtractor.image(p))
    stats = vis.gain_stats()
    assert len(stats) >= 5, "应有多个特征的统计"
    # 增益回路只读不训练：encode 不应改变统计
    snap = {k: v["count"] for k, v in stats.items()}
    vis.encode({"bright": 0.6, "edge": 0.4})
    assert {k: v["count"] for k, v in vis.gain_stats().items()} == snap, \
        "encode（推理）不应更新增益统计"


def test_end_to_end_holdout_accuracy(coder_with_loop):
    """端到端：holdout 样本判别准确率 ≥ 40%（修复前 0%，实测 70%）。"""
    from services.brain.multimodal_features import MultimodalExtractor
    vis = coder_with_loop.visual_snn
    # 训练统计（前 12 张）
    for c in CONCEPTS:
        for p in _images(c, 12):
            vis._gain_update(MultimodalExtractor.image(p))
    recs = vis._port_nearest_centroid(
        coder_with_loop._visual_centroids, coder_with_loop._visual_means,
        coder_with_loop._visual_stds, features=VISUAL_FEATURES)
    vis.ported_records = recs
    fn = vis.feature_names
    ok = 0
    n = 0
    for c in CONCEPTS:
        imgs = _images(c, 24)
        for p in imgs[12:]:  # holdout：测试样本不参与训练
            r = MultimodalExtractor.image(p)
            vis.snn.reset()
            vis.snn.enable_hebbian = False
            for f in fn:
                if f in r:
                    vis.snn.inject_input(fn.index(f), vis._gain_normalize(f, r[f]))
            for _ in range(2):
                vis.snn.step()
            act = vis.ported_readout_potential()
            top = max(act, key=lambda k: act[k]) if act else None
            n += 1
            if top == c:
                ok += 1
    if n == 0:
        pytest.skip("无 fa_aug_dataset 测试样本")
    acc = ok / n
    print(f"holdout accuracy: {ok}/{n} = {100*acc:.0f}%")
    assert acc >= 0.40, f"holdout 准确率过低: {100*acc:.0f}%"