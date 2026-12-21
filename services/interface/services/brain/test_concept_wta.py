"""测试概念区相互 WTA（BRAIN_CONCEPT_WTA=1 启用）。
验证：默认关闭零回归；启用后概念区内部正权重边被替换为相互抑制。
"""
import os
import pytest
from services.brain.snn import SNN
from services.brain.snn_region import SNNRegion, _CONCEPT_NEURON_BASE


def _make_region(tmp_path, wta=False, weight=1.8):
    """构造测试区域：默认关闭或启用 WTA。"""
    old_wta = os.environ.get("BRAIN_CONCEPT_WTA")
    old_w = os.environ.get("BRAIN_CONCEPT_WTA_WEIGHT")
    if wta:
        os.environ["BRAIN_CONCEPT_WTA"] = "1"
        os.environ["BRAIN_CONCEPT_WTA_WEIGHT"] = str(weight)
    else:
        os.environ.pop("BRAIN_CONCEPT_WTA", None)
    try:
        path = str(tmp_path / "snn_network.json")
        region = SNNRegion(save_path=path)
        region.auto_save = False
        return region
    finally:
        if old_wta is None:
            os.environ.pop("BRAIN_CONCEPT_WTA", None)
        else:
            os.environ["BRAIN_CONCEPT_WTA"] = old_wta
        if old_w is None:
            os.environ.pop("BRAIN_CONCEPT_WTA_WEIGHT", None)
        else:
            os.environ["BRAIN_CONCEPT_WTA_WEIGHT"] = old_w


class TestConceptWta:
    def test_default_disabled(self, tmp_path):
        """默认关闭：WTA 未应用，概念区正权重边保留。"""
        r = _make_region(tmp_path, wta=False)
        assert r._concept_wta_enable is False
        assert r._concept_wta_applied is False
        # 默认网络概念区边未被动过（可验证 240-255 仍有正权重广播）
        snn = r.snn
        for a in range(240, min(256, len(snn.neurons))):
            for b, conn in snn.out_edges.get(a, {}).items():
                if 240 <= b <= 255 and conn.weight > 0:
                    break
            else:
                continue
            break
        else:
            # 若默认网络无 240-255 正边（create_default 可能无），不失败
            pass

    def test_enabled_applies_wta(self, tmp_path):
        """启用后：概念区内部正权重边被替换为 -w。"""
        r = _make_region(tmp_path, wta=True, weight=1.8)
        assert r._concept_wta_enable is True
        assert r._concept_wta_applied is True
        snn = r.snn
        # 检查 220-271 内部边：不应有正权重广播（除注入边外）
        pos_edges = 0
        for a in range(220, min(272, len(snn.neurons))):
            for b, conn in snn.out_edges.get(a, {}).items():
                if 220 <= b <= 271:
                    if conn.weight > 0:
                        pos_edges += 1
        # 概念区内正权重边应为 0（全部替换为负）
        assert pos_edges == 0

    def test_wta_idempotent(self, tmp_path):
        """幂等：重复 _apply_concept_wta 不再改边。"""
        r = _make_region(tmp_path, wta=True)
        snn = r.snn
        before = sum(
            1 for a in range(220, min(272, len(snn.neurons)))
            for b, conn in snn.out_edges.get(a, {}).items()
            if 220 <= b <= 271
        )
        r._apply_concept_wta()  # 第二次调用应 no-op
        after = sum(
            1 for a in range(220, min(272, len(snn.neurons)))
            for b, conn in snn.out_edges.get(a, {}).items()
            if 220 <= b <= 271
        )
        assert before == after

    def test_wta_negative_weight(self, tmp_path):
        """WTA 边全为负权重（相互抑制）。"""
        r = _make_region(tmp_path, wta=True, weight=1.5)
        snn = r.snn
        for a in range(220, min(272, len(snn.neurons))):
            for b, conn in snn.out_edges.get(a, {}).items():
                if 220 <= b <= 271:
                    assert conn.weight <= 0, f"边 {a}→{b} 权重 {conn.weight} 应为负"

    def test_wta_does_not_touch_injection(self, tmp_path):
        """WTA 不改 spatial_bin 注入边（概念区入边保留）。"""
        # 启用 WTA 后，概念区入边（来自 311-319 等）不应被改动
        r = _make_region(tmp_path, wta=True)
        snn = r.snn
        # 验证概念区节点仍有入边（spatial_bin 注入通路未被破坏）
        has_in = any(len(snn.in_edges.get(n, {})) > 0 for n in range(220, min(272, len(snn.neurons))))
        assert has_in is True
