"""测试 V2→隐藏层连接（ZZCC8 方向2：空间概念参与决策归纳）。

验证 BRAIN_V2_TO_HIDDEN=1 时 V2 神经元连到隐藏层 16-27，
且默认关闭（=0）零回归。
"""
import os
import pytest


@pytest.fixture
def region(tmp_path, monkeypatch):
    from services.brain.snn_region import SNNRegion
    # 干净临时配置目录
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    from services.brain import snn_region as sr
    monkeypatch.setattr(sr, "_v1_initialized", False, raising=False)
    return sr


def test_v2_to_hidden_disabled_default(tmp_path, monkeypatch):
    """默认（BRAIN_V2_TO_HIDDEN 未设）不建 V2→隐藏层边。"""
    monkeypatch.setenv("BRAIN_V2_TO_HIDDEN", "0")
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    import services.brain.snn_region as sr
    r = sr.SNNRegion(save_path=str(tmp_path / "net.json"))
    r.auto_save = False
    r.probe_readonly = True
    r._v1_enable = True
    r._ensure_v1_layer()
    # 默认 _V2_TO_HIDDEN=False，无 V2→隐藏层边
    for v2 in range(sr._V2_N):
        outs = r.snn.out_edges.get(sr._V2_BASE + v2, {})
        hid_edges = [t for t in outs if sr._V2_HIDDEN_BASE <= t < sr._V2_HIDDEN_BASE + sr._V2_HIDDEN_N]
        assert not hid_edges, f"默认应无 V2→隐藏层边，V2[{v2}] 有 {hid_edges}"


def test_v2_to_hidden_enabled(tmp_path, monkeypatch):
    """BRAIN_V2_TO_HIDDEN=1 时 V2 每个神经元连到隐藏层 16-27。"""
    monkeypatch.setenv("BRAIN_V2_TO_HIDDEN", "1")
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    import services.brain.snn_region as sr
    # 强制 _V2_TO_HIDDEN=True
    monkeypatch.setattr(sr, "_V2_TO_HIDDEN", True)
    r = sr.SNNRegion(save_path=str(tmp_path / "net.json"))
    r.auto_save = False
    r.probe_readonly = True
    r._v1_enable = True
    r._ensure_v1_layer()
    connected = 0
    for v2 in range(sr._V2_N):
        outs = r.snn.out_edges.get(sr._V2_BASE + v2, {})
        hid_edges = [t for t in outs if sr._V2_HIDDEN_BASE <= t < sr._V2_HIDDEN_BASE + sr._V2_HIDDEN_N]
        if hid_edges:
            connected += 1
            # 每个 V2 应恰好连到 1 个隐藏层，权重 0.8
            assert len(hid_edges) == 1, f"V2[{v2}] 应连 1 个隐藏层，实际 {len(hid_edges)}"
            assert abs(outs[hid_edges[0]].weight - sr._V2_HIDDEN_W) < 1e-6
            h = hid_edges[0]
            assert sr._V2_HIDDEN_BASE <= h < sr._V2_HIDDEN_BASE + sr._V2_HIDDEN_N
    assert connected == sr._V2_N, f"应 {sr._V2_N} 个 V2 连到隐藏层，实际 {connected}"
