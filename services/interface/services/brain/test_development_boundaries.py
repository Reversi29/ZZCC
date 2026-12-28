"""P1 + P2 边界修复测试（2026-12-26）。

P1 — output 区增殖边界：
    生产实测 42522 神经元里 output 区(7000+) 35522 个（83.5%），其中抑制
    3524 个、1968 从未放电（fire_count==0）。但每个发育周期仍按
    `max_id + 1` 新建 20+4 个抑制 → ID 落在 output 区 → 2h +823 无界膨胀。

    根因：`_refill_inhibitory` / `_fill_inhibition_gaps` 都按 `max_id + 1`
    分配，从不看已有死抑制。

    修复：优先复用死抑制（复活 + 重连），池空才新建；且每周期重连死抑制
    受 `_DEAD_INH_RECONNECT_BUDGET` 限制（全量重连 2007 个要 157s）。

P2 — 输出槽耗尽后的正确分配：
    `OutputRegistry.register` 槽耗尽时 `return 32 + _stable_hash(action, 6)`
    把新动作映射到 32-37（六个业务决策神经元），`_ensure_dynamic_output_neuron`
    会把它们的类型改成 OUTPUT、阈值改成 1.0 → 业务决策被正面污染。

    修复：从 `_output_floor`（region 设为 num_neurons）起分配新 ID，
    不再受 `_MAX_OUTPUT_SLOTS` 卡死，32-37 永不被改写。

环境坑：必须
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/p1p2_test \\
        python3 -m pytest interface/services/brain/test_development_boundaries.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Neuron, NeuronType  # noqa: E402
from services.brain import development as dev_mod  # noqa: E402
from services.brain.development import DevelopmentDriver  # noqa: E402
from services.brain.neuro_registry import (  # noqa: E402
    OutputRegistry, _MAX_OUTPUT_SLOTS, _NEW_OUTPUT_START,
)


def _make_net(n=3000):
    net = SNN()
    for i in range(n):
        nt = NeuronType.INPUT if i < 200 else NeuronType.EXCITATORY
        net.neurons.append(Neuron(id=i, neuron_type=nt, threshold=1.0))
        net.out_edges[i] = {}
    net.num_neurons = n
    return net


# ── P1: 死抑制池 ─────────────────────────────────────────────

def test_dead_inh_pool_collects_never_fired():
    """死抑制池 = 类型 inh 且 fire_count==0 且不在 _recycled。"""
    net = _make_net(400)
    net.neurons[300] = Neuron(id=300, neuron_type=NeuronType.INHIBITORY,
                                      threshold=1.0)
    net.neurons[301] = Neuron(id=301, neuron_type=NeuronType.INHIBITORY,
                                      threshold=1.0)
    net.neurons[301].fire_count = 7          # 活抑制，不在池里
    net._recycled.add(300)
    d = DevelopmentDriver(net)
    pool = d._dead_inh_pool()
    assert 301 not in pool, "活跃抑制不该进池"
    assert 300 not in pool, "_recycled 里的不该进池"
    # 清掉 recycled 后 300 应进池
    net._recycled.discard(300)
    d._dead_inh_cache = None
    d._dead_inh_cache_ts = 0.0
    assert 300 in d._dead_inh_pool()


def test_dead_inh_pool_does_not_filter_by_zone():
    """复用池不按 ID 区过滤。

    生产死抑制全在 output 区(7891+)，而 `_fill_inhibition_gaps` 的 zones
    是 concept/body/v2 —— 按 ID 过滤会恒空，复用永不生效。功能归属由
    连接拓扑决定，不靠 ID。
    """
    net = _make_net(400)
    net.neurons[350] = Neuron(id=350, neuron_type=NeuronType.INHIBITORY,
                                      threshold=1.0)
    d = DevelopmentDriver(net)
    pool = d._dead_inh_pool(zone=(200, 499))   # 350 不在这个区
    assert 350 in pool, "复用池必须忽略 zone 过滤"


def test_next_inh_id_reuses_before_creating():
    """有死抑制时 _next_inh_id 返回 reused=True，不新建。"""
    net = _make_net(400)
    net.neurons[350] = Neuron(id=350, neuron_type=NeuronType.INHIBITORY,
                                      threshold=1.0)
    d = DevelopmentDriver(net)
    nid, reused = d._next_inh_id(created_so_far=0)
    assert reused is True, "有死抑制必须复用"
    assert nid == 350
    # 同一个 ID 不该被复用两次
    nid2, reused2 = d._next_inh_id(created_so_far=0)
    assert nid2 != nid or reused2 is False


def test_next_inh_id_creates_when_pool_empty():
    """池空时才新建（reused=False），且受 _INH_NEW_ID_CAP 限制。"""
    net = _make_net(400)
    d = DevelopmentDriver(net)
    nid, reused = d._next_inh_id(created_so_far=0)
    assert reused is False
    assert nid >= net.num_neurons, "新建 ID 应在尾部"
    # 超过上限 → None
    cap = dev_mod._INH_NEW_ID_CAP
    nid2, reused2 = d._next_inh_id(created_so_far=cap)
    assert nid2 is None and reused2 is False


def test_revive_dead_inh_resets_threshold_and_fire():
    """复活：阈值放回 1.0、fire_count 归零、重连成功。"""
    net = _make_net(400)
    net.neurons[350] = Neuron(id=350, neuron_type=NeuronType.INHIBITORY,
                                      threshold=99999)
    net.neurons[350].fire_count = 5
    d = DevelopmentDriver(net)
    connected = d._revive_dead_inh(350)
    assert connected > 0, "复活后应至少接一条边"
    n = net.neurons[350]
    assert n.threshold == 1.0, "阈值必须放回 1.0"
    assert n.fire_count == 0, "fire_count 必须归零"


def test_reconnect_budget_caps_work_per_cycle():
    """每周期重连死抑制数受预算限制（防 O(N²) 卡死）。"""
    net = _make_net(400)
    # 造 60 个死抑制
    for i in range(300, 360):
        net.neurons[i] = Neuron(id=i, neuron_type=NeuronType.INHIBITORY,
                                        threshold=1.0)
    d = DevelopmentDriver(net)
    budget = dev_mod._DEAD_INH_RECONNECT_BUDGET
    res = d._fill_inhibition_gaps()
    assert res["repaired"] <= budget, (
        f"重连数 {res['repaired']} 超过预算 {budget}")


def test_dead_inh_reuse_disabled_restores_old_behavior(monkeypatch):
    """_DEAD_INH_REUSE=False 时回到旧行为（池恒空，一律新建）。"""
    net = _make_net(400)
    net.neurons[350] = Neuron(id=350, neuron_type=NeuronType.INHIBITORY,
                                      threshold=1.0)
    d = DevelopmentDriver(net)
    monkeypatch.setattr(dev_mod, "_DEAD_INH_REUSE", False)
    assert d._dead_inh_pool() == [], "开关关闭时池必须为空"
    nid, reused = d._next_inh_id(created_so_far=0)
    assert reused is False


def test_cycle_reuses_dead_inh_instead_of_creating():
    """端到端：死抑制先被复用，新建数量远小于纯新建路径。

    注意：一个周期内每个死抑制只会被复用一次（_dead_inh_used 标记），
    若缺口大于池容量仍会新建剩余部分——这是设计（缺口必须补齐）。
    所以断言不是「零增长」，而是「复用确实发生 + 新建被大幅削减」。
    """
    net = _make_net(400)
    dead_ids = list(range(300, 320))
    for i in dead_ids:
        net.neurons[i] = Neuron(id=i, neuron_type=NeuronType.INHIBITORY,
                                threshold=1.0)
    d = DevelopmentDriver(net)
    before = net.num_neurons
    d.run_development_cycle(time=100, pressure=0.0)
    grown = net.num_neurons - before
    revived = sum(1 for i in dead_ids if i not in net._recycled
                  and len(net.out_edges.get(i, {})) > 0)
    assert revived > 0, "一个死抑制都没被复用（复用逻辑未生效）"
    # 纯新建路径下本周期会造 24 个；复用后应明显更少
    assert grown < 20, f"新建 {grown} 个，复用没起作用"


# ── P2: 输出槽耗尽后的分配 ────────────────────────────────────

def _write_exhausted_registry(path):
    import json
    json.dump(
        {"output_actions": {f"a{i}": _NEW_OUTPUT_START + i for i in range(96)},
         "next_output_slot": _MAX_OUTPUT_SLOTS},
        open(path, "w"))


def test_exhausted_registry_does_not_land_in_business_zone(tmp_path):
    """槽耗尽后新动作的 nid 不能落在 32-37（业务决策区）。"""
    path = str(tmp_path / "neuro_registry.json")
    _write_exhausted_registry(path)
    reg = OutputRegistry(path)
    assert reg._next_slot == _MAX_OUTPUT_SLOTS
    reg._output_floor = 30000
    nid = reg.register("brand_new_action")
    assert not (32 <= nid <= 37), f"nid={nid} 污染业务决策区 32-37"
    assert nid >= 30000, f"nid={nid} 应从 floor 起分配"


def test_exhausted_registry_without_floor_still_avoids_business_zone(tmp_path):
    """未设 floor 时也不落到 32-37（退化到 _MAX_OUTPUT_SLOTS 起）。"""
    path = str(tmp_path / "neuro_registry.json")
    _write_exhausted_registry(path)
    reg = OutputRegistry(path)
    nid = reg.register("brand_new_action")
    assert not (32 <= nid <= 37), f"nid={nid} 污染业务决策区 32-37"
    assert nid >= _MAX_OUTPUT_SLOTS


def test_registry_skips_occupied_ids(tmp_path):
    """floor 与已注册动作的 nid 重合时，跳过已占用的。"""
    path = str(tmp_path / "neuro_registry.json")
    _write_exhausted_registry(path)
    reg = OutputRegistry(path)
    reg._output_floor = 30000
    first = reg.register("act_one")
    second = reg.register("act_two")
    assert first != second
    assert second >= first


def test_business_zone_neurons_never_retyped(tmp_path):
    """32-37 的神经元类型/阈值永不被改写成 OUTPUT。"""
    path = str(tmp_path / "neuro_registry.json")
    _write_exhausted_registry(path)
    reg = OutputRegistry(path)
    reg._output_floor = 30000
    for i in range(5):
        nid = reg.register(f"act_{i}")
        assert not (32 <= nid <= 37), f"act_{i} → nid={nid} 落在业务区"
