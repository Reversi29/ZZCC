"""test_homeostatic_inh.py — 抑制神经元纳入动态丰度调控（阶段2）测试。

用户 2026-12-20 架构提议：抑制神经元纳入动态丰度调控（PV/SST/VIP 丰度自适应）。
现有 _homeostatic_ratio_control 只管理兴奋区，抑制分散在扩展区被当兴奋处理。
本阶段：抑制神经元按亚型独立调控突触:神经元比例，排除于兴奋区之外。
默认关闭（homeostatic_inh_enable=False），显式启用才生效。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn import SNN, NeuronType


def _net_with_inh_groups():
    """构造：抑制神经元 40（PV）、41（SST）、42（VIP）+ 兴奋 43-47。

    动态区（40+）抑制才受调控——核心区 28-31 固定拓扑不动（保护 12/12）。
    """
    n = SNN(num_neurons=48)
    for nid, sub in ((40, "pv"), (41, "sst"), (42, "vip")):
        n.neurons[nid].neuron_type = NeuronType.INHIBITORY
        n.neurons[nid].inh_subtype = sub
    n.homeostatic_inh_enable = True
    n.enable_homeostatic_ratio = True
    n._last_homeostatic_check = -10000  # 强制首次检测
    return n


class TestInhHomeostaticDefaultOff:
    def test_disabled_by_default(self):
        """默认 homeostatic_inh_enable=False。"""
        n = SNN(num_neurons=5)
        assert n.homeostatic_inh_enable is False

    def test_no_change_when_disabled(self):
        """禁用时抑制丰度调控不改边。"""
        n = _net_with_inh_groups()
        n.homeostatic_inh_enable = False
        before = dict(n.out_edges)
        n._homeostatic_inhibitory_control(1)
        assert dict(n.out_edges) == before


class TestInhHomeostaticGrow:
    def test_grow_connects_inhibitory_to_excitatory(self):
        """抑制神经元出边稀疏 → 生长（连到兴奋目标，负权重）。"""
        n = _net_with_inh_groups()
        # PV 抑制 40 当前 0 出边 → 稀疏 → 应生长
        n.homeostatic_inh_target_ratio = 3.0
        n._homeostatic_inhibitory_control(1)
        out40 = n.out_edges.get(40, {})
        assert len(out40) > 0, "抑制 40 应生长出边"
        for tgt, conn in out40.items():
            assert n.neurons[tgt].neuron_type == NeuronType.EXCITATORY, \
                f"抑制生长应连兴奋目标, 实际连 {tgt}"
            assert conn.weight < 0, f"抑制边应为负权重, 实际 {conn.weight}"

    def test_grow_respects_local_window(self):
        """生长目标限制在 ID 局部窗口内。"""
        n = _net_with_inh_groups()
        n.homeostatic_inh_target_ratio = 5.0
        n.homeostatic_inh_local_window = 1  # 窗口 1：40 只连 39 或 41
        n._homeostatic_inhibitory_control(1)
        for tgt in n.out_edges.get(40, {}):
            assert abs(tgt - 40) <= 1, f"目标 {tgt} 超出局部窗口"


class TestInhHomeostaticPrune:
    def test_prune_weak_inhibitory(self):
        """抑制群过密 → 修剪弱抑制（接近 0 的边）。"""
        n = _net_with_inh_groups()
        # 给 PV 抑制 40 连 3 条弱边（密度 > hi）→ 应修剪
        n.homeostatic_inh_target_ratio = 1.0
        n.homeostatic_interval_hi = 1.5
        n.connect(40, 43, weight=-0.05, step=1)  # 弱
        n.connect(40, 44, weight=-0.05, step=1)
        n.connect(40, 45, weight=-0.05, step=1)
        before = len(n.out_edges.get(40, {}))
        n._homeostatic_inhibitory_control(1)
        assert len(n.out_edges.get(40, {})) < before, "弱抑制边应被修剪"

    def test_prune_protects_strong(self):
        """强抑制（更负）保留，不被修剪。"""
        n = _net_with_inh_groups()
        n.homeostatic_inh_target_ratio = 1.0
        n.homeostatic_interval_hi = 1.5
        n.connect(40, 43, weight=-0.30, step=1)  # 强抑制（-0.3）
        n.connect(40, 44, weight=-0.30, step=1)
        n.connect(40, 45, weight=-0.30, step=1)
        n._homeostatic_inhibitory_control(1)
        # 强抑制应保留（不满足可剪判据 weight > -threshold）
        assert len(n.out_edges.get(40, {})) == 3, "强抑制边应保留"

    def test_prune_protects_ewc(self):
        """EWC 高的抑制边受保护。"""
        n = _net_with_inh_groups()
        n.homeostatic_inh_target_ratio = 1.0
        n.homeostatic_interval_hi = 1.5
        n.connect(40, 43, weight=-0.05, step=1)
        n.connect(40, 44, weight=-0.05, step=1)
        n.connect(40, 45, weight=-0.05, step=1)
        n._ewc_importance[(40, 43)] = 1.0  # EWC 保护边 40→43
        n._homeostatic_inhibitory_control(1)
        assert 43 in n.out_edges.get(40, {}), "EWC 高的边应保留"


class TestInhHomeostaticExclusion:
    def test_excitatory_region_excludes_inhibitory(self):
        """兴奋区丰度调控排除抑制神经元（不重复处理）。"""
        n = _net_with_inh_groups()
        # 让兴奋区 region 同时覆盖抑制（40-42）和兴奋（43-47）
        n.homeostatic_regions = [(40, 48, 2.0)]
        n.homeostatic_inh_enable = False  # 关闭抑制调控，只看兴奋区是否排除抑制
        n.enable_homeostatic_ratio = True
        n._last_homeostatic_check = -10000
        # 兴奋 43 有入边（有边的节点才能作生长源，零度留给回收）
        n.connect(44, 43, weight=0.1, step=1)
        n._homeostatic_ratio_control(1)
        # 兴奋调控应确实运行：兴奋 43 出边稀疏 → 生长（连到同群兴奋 44-47）
        assert len(n.out_edges.get(43, {})) > 0, \
            "兴奋区调控应运行并为兴奋神经元生长"
        # 抑制 40 被排除出 region_neurons → 兴奋调控不会为其建边
        assert len(n.out_edges.get(40, {})) == 0, \
            f"兴奋调控不应为抑制神经元建边: {n.out_edges.get(40, {})}"


class TestInhHomeostaticSerialization:
    def test_serialization_roundtrip(self):
        """抑制丰度调控配置持久化。"""
        n = _net_with_inh_groups()
        n.homeostatic_inh_target_ratio = 4.0
        n.homeostatic_inh_new_weight = -0.2
        data = n.to_dict()
        n2 = SNN.from_dict(data)
        assert n2.homeostatic_inh_enable is True
        assert n2.homeostatic_inh_target_ratio == 4.0
        assert n2.homeostatic_inh_new_weight == -0.2

    def test_backward_compat(self):
        """旧文件（无抑制丰度键）加载用默认。"""
        n = SNN(num_neurons=5)
        data = n.to_dict()
        for k in ("homeostatic_inh_enable", "homeostatic_inh_target_ratio",
                  "homeostatic_inh_new_weight", "homeostatic_inh_local_window"):
            data.pop(k, None)
        n2 = SNN.from_dict(data)
        assert n2.homeostatic_inh_enable is False
        assert n2.homeostatic_inh_target_ratio == 2.0
