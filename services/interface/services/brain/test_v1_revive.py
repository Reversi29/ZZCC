"""测试 BRAIN_V1_REVIVE：Layer1 感知特征 → V1 感知层（Layer2）放电。

背景（2026-12-25 诊断）：生产推理里 V1 实测 2/999 放电。
根因不是阈值（V1 thr=0.5 比 body/output 主流 1.0 更低），也不是传导
（正确 API 注入后 V1→v2_concept 通），而是**输入通路缺失**：
V1 唯一注入通道是 payload["_visual_scan_temporal"]（图像/DVS 扫视时序），
纯文本信号无该字段 → V1 零注入；_continuous_weights 又显式跳过 int 键。
Layer1 感知层的 28 维 TextPerceptionChannel 特征从未进 V1。

本模块验证：
1. 默认关闭：零回归（不开开关时 _last_perception_temporal 恒 None）
2. 特征→帧映射：对角线 V1 nid、top-k 稀疏、强度 > 阈值/decay
3. 打开开关：纯文本信号 → V1 放电 → v2_concept 传导
4. 图像扫视时序优先（不与感知桥叠加，避免饱和 v2_concept）
"""
import os

import pytest

os.environ.setdefault("BRAIN_CONFIG_DIR", "/tmp/brain_cfg_test")


def _make_region(tmp_path, monkeypatch, revive=False):
    """构造隔离的 SNNRegion（不读生产网络、不写盘）。"""
    if revive:
        monkeypatch.setenv("BRAIN_V1_REVIVE", "1")
        monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    else:
        monkeypatch.delenv("BRAIN_V1_REVIVE", raising=False)
        monkeypatch.delenv("BRAIN_V1_LAYER", raising=False)
    import services.brain.snn_region as sr
    # 重新读取模块级开关（测试隔离：直接构造实例后覆写实例属性）
    r = sr.SNNRegion(save_path=str(tmp_path / "net.json"))
    r.auto_save = False
    r.probe_readonly = True
    r._v1_revive_enable = bool(revive)
    if revive:
        r._v1_enable = True
        r._ensure_v1_layer()
        r._v1_initialized = True
    return r


def test_perception_frames_diagonal_and_sparse():
    """28 维特征 → 对角线 V1 nid，top-k 稀疏，强度超阈值/decay。"""
    import services.brain.snn_region as sr
    feats = {
        "lexical": [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "sentiment": [0.4, 0.8, 0.0, 0.0, 0.0, 0.0],
        "formality": [0.0, 0.0, 0.0, 0.0],
        "numeric": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "structure": [0.2, 0.0, 0.0, 0.0],
    }
    frames = sr._v1_perception_frames_from_features(feats)
    assert frames, "应有激活帧"
    assert len(frames) <= sr._V1_REVIVE_TOP
    # 每帧一个 V1 nid，且落在 28×28 对角线上
    nids = [next(iter(f)) for f in frames]
    for nid in nids:
        pos = nid - sr._V1_BASE
        assert 0 <= pos < sr._V1_GRID * sr._V1_GRID, f"{nid} 越出 V1 网格"
        assert pos % (sr._V1_GRID + 1) == 0, f"{nid} 不在对角线（pos={pos}）"
    # 强度必须 > 阈值/decay（0.5/0.95≈0.526），否则衰减后不放电
    thr = sr._V1_THRESHOLD / 0.95
    for f in frames:
        for v in f.values():
            assert v > thr, f"注入 {v} 经 decay 后低于阈值 {thr}"


def test_perception_frames_empty_when_no_signal():
    """全零 / 非 dict 输入 → 空帧（不注入噪声）。"""
    import services.brain.snn_region as sr
    zero = {k: [0.0] * d for k, d in
            (("lexical", 8), ("sentiment", 6), ("formality", 4),
             ("numeric", 6), ("structure", 4))}
    assert sr._v1_perception_frames_from_features(zero) == []
    assert sr._v1_perception_frames_from_features(None) == []
    assert sr._v1_perception_frames_from_features({}) == []


def test_default_off_no_perception_temporal(tmp_path, monkeypatch):
    """默认关闭：不开 BRAIN_V1_REVIVE，_last_perception_temporal 恒 None。"""
    from models.brain import NeuralSignal
    r = _make_region(tmp_path, monkeypatch, revive=False)
    sig = NeuralSignal(type="chat", urgency=30, payload={"text": "你好"})
    sig.payload["_perception_features"] = {"lexical": [0.5] * 8}
    r._encode_signal(sig)
    assert r._last_perception_temporal is None
    assert r._merged_temporal() is None


def test_revive_bridges_text_features_to_v1(tmp_path, monkeypatch):
    """打开开关：纯文本信号的 28 维特征 → V1 帧序列进入 temporal。"""
    from models.brain import NeuralSignal
    r = _make_region(tmp_path, monkeypatch, revive=True)
    sig = NeuralSignal(type="chat", urgency=30, payload={
        "text": "紧急！系统出错了，请立即处理",
        "_perception_features": {
            "lexical": [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "sentiment": [0.4, 0.8, 0.6, 0.2, 0.0, 0.0],
            "formality": [0.0, 0.0, 0.9, 0.0],
            "numeric": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "structure": [0.2, 0.0, 0.0, 0.0],
        },
    })
    r._encode_signal(sig)
    assert r._last_perception_temporal, "感知桥应产出 V1 帧"
    merged = r._merged_temporal()
    assert merged, "_merged_temporal 应包含感知桥帧"
    v1_nids = [nid for f in merged for nid in f
               if 5000 <= nid <= 5999]
    assert v1_nids, "合并后的 temporal 应含 V1 nid"


def test_revive_v1_fires_and_reaches_v2(tmp_path, monkeypatch):
    """端到端：感知桥注入 → V1 放电 → v2_concept 传导（fire_count 差分）。"""
    from models.brain import NeuralSignal
    r = _make_region(tmp_path, monkeypatch, revive=True)
    sig = NeuralSignal(type="chat", urgency=30, payload={
        "text": "紧急！系统出错了",
        "_perception_features": {
            "lexical": [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "sentiment": [0.4, 0.8, 0.6, 0.2, 0.0, 0.0],
            "formality": [0.0, 0.0, 0.9, 0.0],
            "numeric": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "structure": [0.2, 0.0, 0.0, 0.0],
        },
    })
    r._encode_signal(sig)
    tw = r._merged_temporal()
    assert tw
    before = {n.id: n.fire_count for n in r.snn.neurons}
    r.snn.step_with_learning([], 0.0, temporal_weights=tw)
    fired = {n.id for n in r.snn.neurons
             if n.fire_count > before.get(n.id, 0)}
    v1 = {i for i in fired if 5000 <= i <= 5999}
    v2c = {i for i in fired if 6000 <= i <= 6051}
    assert v1, "V1 应放电（修复前 2/999，且文本信号 0）"
    assert v2c, "V1→v2_concept 传导应打通"


def test_revive_visual_temporal_takes_priority(tmp_path, monkeypatch):
    """图像扫视时序存在时优先扫视，感知桥不叠加（避免饱和 v2_concept）。"""
    from models.brain import NeuralSignal
    r = _make_region(tmp_path, monkeypatch, revive=True)
    frames = [{5100: 0.6, 5300: 0.6}, {5500: 0.6}]
    sig = NeuralSignal(type="chat", urgency=30, payload={
        "text": "看图",
        "_visual_scan_temporal": frames,
        "_perception_features": {"lexical": [0.5] * 8},
    })
    r._encode_signal(sig)
    assert r._last_perception_temporal is None, "有扫视时序时感知桥应让位"
    merged = r._merged_temporal()
    assert merged == frames
