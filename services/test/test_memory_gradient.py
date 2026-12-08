"""P5 记忆梯度 fLTP/sLTP/cLTP 测试。

生物对应：fLTP（数小时）→ sLTP（数天）→ cLTP（永久，需基因转录）。
SNN 单一 ewc_importance 标量无法区分「刚学到」vs「持续巩固」vs「反馈固化」。

P5 设计：
- memory_stage：0=fLTP（刚学，低保护）/ 1=sLTP（短时，中保护）/ 2=cLTP（永久，高保护）
- 慢通道（update_fire_reference）：theta_ref 持续饱和 → 升 sLTP
- 快通道（consolidate_now）：反馈确认 + 高位 → 升 cLTP
- _homeostatic_prune 豁免按梯度分级：cLTP 完全豁免 / sLTP 更难剪 / fLTP 现有条件

验证：
1. memory_stage 默认 0（fLTP）
2. 慢通道饱和 → 升 sLTP（theta_ref>=0.5）
3. 快通道固化 → 升 cLTP（level>=0.9）
4. 持久化：memory_stage 序列化/反序列化
5. 修剪豁免：cLTP 不被剪，fLTP 可剪
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn import SNN, Connection, NeuronType  # noqa: E402


def _make_net():
    net = SNN(num_neurons=5)
    net.add_neuron(0, NeuronType.INPUT)
    net.add_neuron(1, NeuronType.INPUT)
    net.add_neuron(2, NeuronType.EXCITATORY)
    net.add_neuron(3, NeuronType.EXCITATORY)
    net.add_neuron(4, NeuronType.OUTPUT)
    return net


def test_memory_stage_default_fltp():
    """默认 memory_stage=0（fLTP，刚学低保护）"""
    c = Connection(source=0, target=1)
    assert c.memory_stage == 0


def test_slow_channel_promotes_sltp():
    """慢通道：theta_ref 持续饱和 → 升 sLTP(1)"""
    c = Connection(source=0, target=1)
    # 模拟多次放电饱和 theta_ref
    for t in range(0, 100, 1):
        c.update_fire_reference(t, firing=True)
    assert c.theta_ref >= 0.5
    assert c.memory_stage == 1  # 升到 sLTP


def test_fast_channel_promotes_cltp():
    """快通道：consolidate_now(0.9) → 升 cLTP(2)"""
    c = Connection(source=0, target=1)
    c.consolidate_now(0.9)
    assert c.memory_stage == 2  # 升到 cLTP


def test_fast_channel_medium_stays_sltp():
    """快通道中等固化(0.6) → 升 sLTP(1) 而非 cLTP"""
    c = Connection(source=0, target=1)
    c.consolidate_now(0.6)
    assert c.memory_stage == 1


def test_persistence_roundtrip():
    """memory_stage 持久化"""
    net = _make_net()
    net.connect(0, 2, weight=1.0, step=1)
    net.out_edges[0][2].memory_stage = 2  # cLTP
    data = net.to_dict()
    net2 = SNN.from_dict(data)
    assert net2.out_edges[0][2].memory_stage == 2


def test_homeostatic_prune_respects_stage():
    """修剪豁免按梯度：cLTP 完全豁免，fLTP 可剪"""
    net = _make_net()
    # 构造低权重边（会被修剪候选）
    net.connect(0, 2, weight=0.01, step=1)
    net.connect(1, 3, weight=0.01, step=1)
    # 一条标 cLTP（豁免），一条 fLTP（可剪）
    net.out_edges[0][2].memory_stage = 2
    net.out_edges[1][3].memory_stage = 0
    # 直接调修剪（homeostatic_prune_threshold 默认 0.3）
    net.homeostatic_prune_threshold = 0.3
    # 禁用核心冻结（目标 2/3 在 <40 核心区，否则被冻结保护跳过）
    net.plasticity_core_freeze = False
    # 手动模拟：区域内低权重边
    net._homeostatic_prune([0, 1], 0, 4, 10.0)
    # fLTP 边被剪，cLTP 边保留
    assert 3 not in net.out_edges.get(1, {})  # fLTP 被剪
    assert 2 in net.out_edges.get(0, {})      # cLTP 豁免保留


def test_sltp_harder_to_prune():
    """sLTP 比 fLTP 更难剪：权重需跌破 threshold*0.5"""
    net = _make_net()
    # 权重 0.2：< threshold(0.3) 但 > threshold*0.5(0.15)
    net.connect(0, 2, weight=0.2, step=1)
    net.out_edges[0][2].memory_stage = 1  # sLTP
    net.homeostatic_prune_threshold = 0.3
    net.plasticity_core_freeze = False
    net._homeostatic_prune([0], 0, 4, 10.0)
    assert 2 in net.out_edges.get(0, {})  # sLTP 不剪（0.2 > 0.15）


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
