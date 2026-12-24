"""ZZCC8 抑制补齐测试：分区补齐 + 死抑制重连 + 幂等。

测试点：
1. 欠抑制分区被补齐（概念区/兴奋体/输出区）
2. 新抑制连接到缺口区兴奋（zone 偏好生效）
3. 死抑制（零放电）被重连
4. 幂等：二次调用无缺口时不再补
5. 抑制亚型分配正确
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from services.brain.snn import SNN, NeuronType  # noqa: E402
from services.brain.development import DevelopmentDriver  # noqa: E402


def _type_val(n):
    return getattr(n.neuron_type, "value", n.neuron_type)


@pytest.fixture
def driver(tmp_path, monkeypatch):
    """隔离存档：测试不污染生产存档。"""
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    snn = SNN.create_default()
    # 构造分区：概念区(40-199) 160 兴奋、兴奋体(200-4999) 少量兴奋
    # create_default 已有核心区(0-39)与基础网络；手动补分区兴奋
    for nid in range(40, 120):      # 概念区兴奋（80 个）
        snn.add_neuron(nid, NeuronType.EXCITATORY)
    for nid in range(200, 260):     # 兴奋体兴奋（60 个）
        snn.add_neuron(nid, NeuronType.EXCITATORY)
    for nid in range(6000, 6052):   # V2 空间概念层兴奋（52 个，ZZCC9）
        snn.add_neuron(nid, NeuronType.EXCITATORY)
    for nid in range(10000, 10080):  # 输出区兴奋（80 个）
        snn.add_neuron(nid, NeuronType.EXCITATORY)
    dev = DevelopmentDriver(snn)
    return dev, snn


class TestFillInhibitionGaps:
    def test_gap_filled_per_zone(self, driver):
        """欠抑制分区被补齐（概念区/兴奋体新增抑制；输出区只重连不加新）。"""
        dev, snn = driver
        before = sum(1 for n in snn.neurons if _type_val(n) == "inh")
        res = dev._fill_inhibition_gaps()
        after = sum(1 for n in snn.neurons if _type_val(n) == "inh")
        assert res["created"] > 0, f"未补齐抑制: {res}"
        assert after == before + res["created"]
        # 概念区与兴奋体应有补齐（output 区只重连不加新抑制）
        for zname in ("concept", "body"):
            z = res["zones"].get(zname)
            assert z is not None, f"缺少分区 {zname}"
            assert z["created"] > 0, f"分区 {zname} 未补齐: {z}"
        # 输出区不在补齐范围（仅重连）
        assert "output" not in res["zones"]

    def test_new_inhibition_connects_to_gap_zone(self, driver):
        """新抑制出边目标落在缺口区（zone 偏好生效）。"""
        dev, snn = driver
        dev._fill_inhibition_gaps()
        # 新增抑制：ID > 原有最大 ID
        max_orig = 10079
        new_inh = [n for n in snn.neurons
                   if _type_val(n) == "inh" and n.id > max_orig]
        assert new_inh, "未新增抑制神经元"
        # 至少部分新抑制连到概念区或兴奋体
        zone_hits = 0
        for n in new_inh:
            tgts = list(snn.out_edges.get(n.id, {}).keys())
            if any(40 <= t <= 199 or 200 <= t <= 4999 for t in tgts):
                zone_hits += 1
        assert zone_hits > 0, "新抑制未连到缺口区兴奋（zone 偏好失效）"

    def test_new_inhibition_has_in_edges(self, driver):
        """新抑制必须有入边（否则永不放电，死抑制）。"""
        dev, snn = driver
        dev._fill_inhibition_gaps()
        max_orig = 10079
        new_inh = [n for n in snn.neurons
                   if _type_val(n) == "inh" and n.id > max_orig]
        assert new_inh
        for n in new_inh[:20]:
            has_in = any(n.id in snn.out_edges[s]
                         for s in snn.out_edges if snn.out_edges[s])
            assert has_in, f"抑制 {n.id} 无入边（永不放电）"

    def test_dead_inhibition_repaired(self, driver):
        """零放电抑制被重连（入边驱动恢复）。"""
        dev, snn = driver
        # 手动造一个零放电抑制（无入边）
        snn.add_neuron(101, NeuronType.INHIBITORY, threshold=1.0)
        assert 101 not in [n.id for n in snn.neurons
                           if _type_val(n) == "inh" and n.fire_count > 0]
        res = dev._fill_inhibition_gaps()
        # 死抑制应被重连（出边存在）
        assert len(snn.out_edges.get(101, {})) > 0, "零放电抑制未被重连"

    def test_idempotent_when_satisfied(self, driver):
        """缺口补满后二次调用不再补（幂等）。"""
        dev, snn = driver
        r1 = dev._fill_inhibition_gaps()
        created1 = r1["created"]
        r2 = dev._fill_inhibition_gaps()
        assert created1 > 0
        assert r2["created"] == 0, \
            f"二次调用仍补抑制（非幂等）: created={r2['created']}"

    def test_inh_subtype_assigned(self, driver):
        """新抑制分配亚型（pv/sst/vip 之一）。"""
        dev, snn = driver
        dev._fill_inhibition_gaps()
        max_orig = 10079
        new_inh = [n for n in snn.neurons
                   if _type_val(n) == "inh" and n.id > max_orig]
        subs = {getattr(n, "inh_subtype", None) for n in new_inh}
        assert subs <= {"pv", "sst", "vip", None}, f"异常亚型: {subs}"
        assert any(s in {"pv", "sst", "vip"} for s in subs), "无有效亚型"


    def test_v2_zone_filled(self, driver):
        """V2 空间概念层补齐抑制（ZZCC9：V2 抑制覆盖仅 53.3%，需侧抑制锐化）。"""
        dev, snn = driver
        res = dev._fill_inhibition_gaps()
        z = res["zones"].get("v2")
        assert z is not None, f"缺少 v2 分区: {list(res['zones'].keys())}"
        assert z["created"] > 0, f"V2 未补齐: {z}"

    def test_v2_inhibition_targets_v2_zone(self, driver):
        """V2 区新抑制出边目标落在 V2 区（6000-6999，zone 偏好）。"""
        dev, snn = driver
        dev._fill_inhibition_gaps()
        max_orig = 10079
        new_inh = [n for n in snn.neurons
                   if _type_val(n) == "inh" and n.id > max_orig]
        v2_hits = 0
        for n in new_inh:
            tgts = list(snn.out_edges.get(n.id, {}).keys())
            if any(6000 <= t <= 6999 for t in tgts):
                v2_hits += 1
        assert v2_hits > 0, "无 V2 抑制连到 V2 区兴奋（zone 偏好失效）"


class TestPickInhTargetsZone:
    def test_zone_filter(self, driver):
        """_pick_inh_targets zone 参数只返回该区候选。"""
        dev, snn = driver
        for nid in range(500, 520):   # 兴奋体兴奋
            snn.add_neuron(nid, NeuronType.EXCITATORY)
        cands = dev._pick_inh_targets(2000, zone=(200, 4999))
        assert cands, "zone 过滤后无候选"
        assert all(200 <= c <= 4999 for c in cands), \
            f"zone 外候选混入: {cands[:10]}"

    def test_no_zone_returns_all_zones(self, driver):
        """zone=None 时不过滤（返回全网络候选）。"""
        dev, snn = driver
        cands = dev._pick_inh_targets(2000, zone=None)
        assert cands, "zone=None 无候选"
