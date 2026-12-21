"""测试兴奋侧权重归一化（relay_clamp）：概念区→隐藏层边权重上限。

根因（2026-12-21）：概念区(220+)→隐藏层(40-199)边被 STDP 失控强化到 2.93
（设计值 0.3），造成隐藏层全响应（85/160 激活、Jaccard 0.98）。
钳制回上限后隐藏层激活降至 12-42、Jaccard 降至 0.83-0.90。

测试项：
1. 默认关闭（enable 标志 False，不影响现有行为）
2. 启用后概念区→隐藏层边 LTP 后钳制到上限
3. 非概念区→隐藏层边不受影响
4. 概念区→非隐藏层边不受影响
5. 权重低于上限不钳（只降不升）
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Neuron, NeuronType


def make_snn(**kwargs):
    snn = SNN(**kwargs)
    # 学习参数
    for k, v in kwargs.items():
        setattr(snn, k, v)
    return snn


def build_network():
    """构造：概念区 220 → 隐藏层 40，权重已强化到 2.5。"""
    snn = SNN()
    # 隐藏层 40（exc）+ 概念区 220（exc）
    snn.add_neuron(40, NeuronType.EXCITATORY, threshold=0.5)
    snn.add_neuron(220, NeuronType.EXCITATORY, threshold=0.5)
    snn.connect(220, 40, weight=2.5, step=1)
    return snn


class TestRelayClamp:
    def test_default_off(self):
        """默认关闭：relay_clamp_enable False，钳制不生效。"""
        snn = SNN()
        assert snn.relay_clamp_enable is False
        assert snn.relay_concept_max_weight == 0.1
        assert snn.relay_concept_start == 220

    def test_clamp_enable_env(self):
        """env 门控：BRAIN_RELAY_CLAMP=1 启用。"""
        os.environ["BRAIN_RELAY_CLAMP"] = "1"
        try:
            snn = SNN()
            assert snn.relay_clamp_enable is True
        finally:
            del os.environ["BRAIN_RELAY_CLAMP"]

    def test_concept_to_hidden_clamped(self):
        """启用后概念区→隐藏层边 LTP 后钳制到上限。"""
        snn = build_network()
        snn.relay_clamp_enable = True
        snn.relay_concept_max_weight = 0.1
        # 源 220 先放电，目标 40 在窗口内放电 → LTP
        snn.neurons[220].last_fire_time = 10
        snn.neurons[40].last_fire_time = 11
        # 强制 LTP（模拟 fired_now 包含 40）
        snn._hebbian_update(11, {40})
        # 钳制：权重应 ≤ 0.1
        assert snn.out_edges[220][40].weight <= 0.1, \
            f"概念区→隐藏层边应钳制到 ≤0.1，实际 {snn.out_edges[220][40].weight}"

    def test_non_concept_edge_untouched(self):
        """非概念区源（<220）→隐藏层边不受钳制影响。"""
        snn = SNN()
        snn.add_neuron(40, NeuronType.EXCITATORY, threshold=0.5)
        snn.add_neuron(100, NeuronType.EXCITATORY, threshold=0.5)
        snn.connect(100, 40, weight=2.5, step=1)
        snn.relay_clamp_enable = True
        snn.neurons[100].last_fire_time = 10
        snn.neurons[40].last_fire_time = 11
        snn._hebbian_update(11, {40})
        # 非概念区源，LTP 应正常强化，不钳制到 0.1
        assert snn.out_edges[100][40].weight > 0.1, \
            f"非概念区边不应钳制，实际 {snn.out_edges[100][40].weight}"

    def test_concept_to_non_hidden_untouched(self):
        """概念区→非隐藏层（如输出 300）边不受钳制影响。

        隐藏层区间是 40-199。目标 300 在其外，钳制不应触发。
        """
        snn = SNN()
        snn.add_neuron(300, NeuronType.OUTPUT, threshold=0.5)
        snn.add_neuron(220, NeuronType.EXCITATORY, threshold=0.5)
        snn.connect(220, 300, weight=2.5, step=1)
        snn.relay_clamp_enable = True
        snn.neurons[220].last_fire_time = 10
        snn.neurons[300].last_fire_time = 11
        snn._hebbian_update(11, {300})
        # LTP 正常强化，不被钳到 0.1
        assert snn.out_edges[220][300].weight > 0.1, \
            f"非隐藏层目标不应钳制，实际 {snn.out_edges[220][300].weight}"

    def test_inhibitory_source_skipped(self):
        """抑制源不参与兴奋 STDP（阶段1 分离），iSTDP 关闭时权重不变。"""
        snn = SNN()
        snn.add_neuron(40, NeuronType.EXCITATORY, threshold=0.5)
        snn.add_neuron(220, NeuronType.INHIBITORY, threshold=0.5)
        snn.connect(220, 40, weight=-0.5, step=1)
        snn.relay_clamp_enable = True
        snn.neurons[220].last_fire_time = 10
        snn.neurons[40].last_fire_time = 11
        snn._hebbian_update(11, {40})
        # 抑制源被跳过，权重完全不变
        assert snn.out_edges[220][40].weight == -0.5

    def test_weight_below_cap_not_raised(self):
        """权重低于上限不钳（只降不升）。"""
        snn = build_network()
        snn.out_edges[220][40].weight = 0.05  # 低于上限 0.1
        snn.relay_clamp_enable = True
        snn.neurons[220].last_fire_time = 10
        snn.neurons[40].last_fire_time = 11
        snn._hebbian_update(11, {40})
        # LTP 会轻微强化，但钳制应限制到 ≤0.1
        assert snn.out_edges[220][40].weight <= 0.1

    def test_disabled_no_clamp(self):
        """默认关闭（relay_clamp_enable=False）时 LTP 正常强化到超过 0.1。"""
        snn = build_network()
        snn.relay_clamp_enable = False
        snn.neurons[220].last_fire_time = 10
        snn.neurons[40].last_fire_time = 11
        snn._hebbian_update(11, {40})
        # 无钳制，权重应 > 0.1（LTP 强化）
        assert snn.out_edges[220][40].weight > 0.1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))