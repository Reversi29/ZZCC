"""test_istdp.py — iSTDP（抑制性突触可塑性）测试。

阶段1（用户 2026-12-20 架构提议）：抑制权重可学是「可学习注意力」的前提。
反 Hebbian / 时序对称规则，与兴奋 STDP 严格分离：
- 抑制源放电 + 目标未放电（抑制成功）→ 增强抑制（权重更负）
- 抑制源放电 + 目标放电（抑制失败）→ 减弱抑制（权重向 0）
- 默认关闭（enable_istdp=False），显式启用才改变权重
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn import SNN, NeuronType


def _net_with_inhibitory_edge():
    """构造：抑制神经元 3 → 兴奋目标 4，权重 -0.3。

    神经元 0,1,2,4 是 EXCITATORY，3 是 INHIBITORY。
    """
    n = SNN(num_neurons=5)
    # 把 3 设为抑制神经元
    n.neurons[3].neuron_type = NeuronType.INHIBITORY
    n.connect(3, 4, weight=-0.3, step=1)
    n.enable_istdp = True
    return n


class TestIstdpDefaultOff:
    def test_disabled_by_default(self):
        """默认 enable_istdp=False，不改变现有行为。"""
        n = SNN(num_neurons=5)
        assert n.enable_istdp is False

    def test_no_change_when_disabled(self):
        """禁用时 _istdp_update 不改权重。"""
        n = _net_with_inhibitory_edge()
        n.enable_istdp = False
        before = n.out_edges[3][4].weight
        n._istdp_update(1, {3})
        assert n.out_edges[3][4].weight == before


class TestIstdpInhibition:
    def test_success_strengthens(self):
        """抑制成功（目标未放电）→ 权重更负（增强抑制）。"""
        n = _net_with_inhibitory_edge()
        before = n.out_edges[3][4].weight  # -0.3
        # 抑制源 3 放电，目标 4 未放电
        n._istdp_update(1, {3})
        assert n.out_edges[3][4].weight < before, \
            f"抑制成功应增强抑制: {n.out_edges[3][4].weight} vs {before}"

    def test_failure_weakens(self):
        """抑制失败（目标也放电）→ 权重向 0（去抑制）。"""
        n = _net_with_inhibitory_edge()
        before = n.out_edges[3][4].weight  # -0.3
        # 抑制源 3 放电，目标 4 也放电（抑制失败）
        n._istdp_update(1, {3, 4})
        assert n.out_edges[3][4].weight > before, \
            f"抑制失败应减弱抑制: {n.out_edges[3][4].weight} vs {before}"

    def test_weight_never_positive(self):
        """抑制边保持负（不会越过 0 变正）。"""
        n = _net_with_inhibitory_edge()
        n.out_edges[3][4].weight = -0.01
        # 反复抑制失败
        for i in range(20):
            n._istdp_update(i + 1, {3, 4})
        assert n.out_edges[3][4].weight <= 0.0

    def test_weight_never_exceeds_floor(self):
        """抑制权重不低于 -istdp_max_weight（防过度抑制）。"""
        n = _net_with_inhibitory_edge()
        n.out_edges[3][4].weight = -1.99
        # 反复抑制成功
        for i in range(50):
            n._istdp_update(i + 1, {3})
        assert n.out_edges[3][4].weight >= -n.istdp_max_weight - 1e-9


class TestIstdpSeparation:
    def test_excitatory_edge_untouched(self):
        """兴奋边不受 iSTDP 影响（fired_inh 为空则不处理）。"""
        n = SNN(num_neurons=5)
        n.enable_istdp = True
        n.connect(0, 4, weight=0.5, step=1)
        before = n.out_edges[0][4].weight
        # 只有兴奋源 0 放电
        n._istdp_update(1, {0})
        assert n.out_edges[0][4].weight == before

    def test_hebbian_skips_inhibitory_source(self):
        """_hebbian_update 跳过抑制源（防止兴奋 STDP 混用）。"""
        n = _net_with_inhibitory_edge()
        # 目标 4 放电（fired_now），抑制源 3 先放电（last_fire_time 已设置）
        n.neurons[3].last_fire_time = 0
        n.neurons[4].last_fire_time = 1
        before = n.out_edges[3][4].weight
        n._hebbian_update(1, {4})
        # 抑制边不应被兴奋 STDP 改变（_hebbian_update 已 continue 跳过抑制源）
        assert n.out_edges[3][4].weight == before


class TestIstdpEwc:
    def test_ewc_protects(self):
        """高 EWC 抑制边更新量被缩放（保护固化知识）。"""
        n = _net_with_inhibitory_edge()
        n._ewc_importance[(3, 4)] = 10.0  # 高 EWC
        before = n.out_edges[3][4].weight
        n._istdp_update(1, {3})
        delta_high = abs(n.out_edges[3][4].weight - before)

        # 对照：低 EWC
        n2 = _net_with_inhibitory_edge()
        before2 = n2.out_edges[3][4].weight
        n2._istdp_update(1, {3})
        delta_low = abs(n2.out_edges[3][4].weight - before2)

        assert delta_high < delta_low, \
            f"高 EWC 应减少更新量: {delta_high} vs {delta_low}"


class TestIstdpIntegration:
    def test_istdp_in_step_loop(self):
        """step() 主循环集成：抑制神经元放电后 iSTDP 生效。"""
        n = SNN(num_neurons=5)
        n.enable_istdp = True
        n.neurons[3].neuron_type = NeuronType.INHIBITORY
        n.connect(3, 4, weight=-0.3, step=1)
        # 刺激抑制神经元放电（膜电位超阈值）
        n.neurons[3].membrane = 1.5
        n.neurons[3].threshold = 1.0
        before = n.out_edges[3][4].weight
        n.step()
        # 抑制源放电后目标 4 未放电 → 抑制成功 → 权重更负
        assert n.neurons[3].fire_count > 0, "抑制神经元应放电"
        assert n.out_edges[3][4].weight < before, \
            f"step 集成应增强抑制: {n.out_edges[3][4].weight} vs {before}"

    def test_serialization_roundtrip(self):
        """iSTDP 配置持久化（to_dict/from_dict 不丢）。"""
        n = _net_with_inhibitory_edge()
        n.enable_istdp = True
        n.eta_istdp = 0.05
        n.istdp_max_weight = 1.5
        data = n.to_dict()
        n2 = SNN.from_dict(data)
        assert n2.enable_istdp is True
        assert n2.eta_istdp == 0.05
        assert n2.istdp_max_weight == 1.5

    def test_backward_compat(self):
        """旧文件（无 iSTDP 键）加载用默认，不报错。"""
        n = SNN(num_neurons=5)
        data = n.to_dict()
        # 移除 iSTDP 键模拟旧文件
        for k in ("enable_istdp", "eta_istdp", "istdp_window", "istdp_max_weight"):
            data.pop(k, None)
        n2 = SNN.from_dict(data)
        assert n2.enable_istdp is False
        assert n2.eta_istdp == 0.02
        assert n2.istdp_max_weight == 2.0
