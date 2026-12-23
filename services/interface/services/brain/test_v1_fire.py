"""测试 V1/V2 放电（ZZCC8 候选2：修复 V1 层失效根因）。

V1 注入 0.5 经 decay 0.95 → 0.475 < 阈值 0.5 不放电（V1=2/784 根因）。
修复：_V1_STRENGTH=0.6（衰减后 0.57 > 0.5）+ V1→V2 权重增强。
"""
import pytest


def test_v1_injection_fires(tmp_path, monkeypatch):
    """V1 注入 0.6 经衰减仍超阈值 0.5 → 放电。"""
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    import services.brain.snn_region as sr
    # 强制 V1 强度 0.6
    monkeypatch.setattr(sr, "_V1_STRENGTH", 0.6)
    r = sr.SNNRegion(save_path=str(tmp_path / "net.json"))
    r.auto_save = False
    r.probe_readonly = True
    r._v1_enable = True
    r._ensure_v1_layer()
    nid = sr._V1_BASE + 100
    n = r.snn.neurons[nid]
    # 模拟注入 + step（衰减）+ update_firing
    r.snn.reset()
    n.membrane += 0.6
    n.step(0)  # decay 0.95 → 0.57
    n.update_firing(0)
    assert n.is_firing, f"V1 注入 0.6 应放电，membrane={n.membrane:.3f}"


def test_v1_to_v2_weight_enhanced(tmp_path, monkeypatch):
    """V1→V2 权重增强：中心 0.5、邻域 0.3。"""
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    import services.brain.snn_region as sr
    monkeypatch.setattr(sr, "_V2_CENTER_W", 0.5)
    monkeypatch.setattr(sr, "_V2_NEIGHBOR_W", 0.3)
    r = sr.SNNRegion(save_path=str(tmp_path / "net.json"))
    r.auto_save = False
    r.probe_readonly = True
    r._v1_enable = True
    r._ensure_v1_layer()
    # 找一个 V1→V2 边验证权重
    found = False
    for v1 in range(sr._V1_BASE, sr._V1_BASE + sr._V1_GRID * sr._V1_GRID):
        outs = r.snn.out_edges.get(v1, {})
        for t in outs:
            if sr._V2_BASE <= t < sr._V2_BASE + sr._V2_N:
                assert outs[t].weight in (0.5, 0.3), f"V1→V2 权重应为 0.5/0.3，实际 {outs[t].weight}"
                found = True
                break
        if found:
            break
    assert found, "应存在 V1→V2 边"
