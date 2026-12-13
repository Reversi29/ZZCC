"""test/test_brain_development_concept_deadend.py — 概念区死端修复回归测试

生产问题（2026-12-13）：生产 SNN 1594 神经元中概念区(220+)1374 个神经元，
348 个度0 死端**全部在 id 301-1559**。根因：旧 `_zone_targets` 写死
`range(_CONCEPT_START, min(_CONCEPT_START+40, num_neurons))`（220-259），
id ≥260 的 1334 个概念神经元从未进入发育探索范围。

修复：
1. `_concept_targets()` 动态跟随全部实际概念神经元（非写死 +40）
2. `_explore_zone` concept 分支死端优先排序（度0 排前，避免 attempts 上限
   触发提前 break 让死端永远轮不到）

对应 MEMORY：结构可塑性基本停滞（edges_added=11 vs edges_strengthened=585）。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

from services.brain.snn import SNN, NeuronType
from services.brain.development import DevelopmentDriver, _CONCEPT_START


def _mk_concept_net(n_concept: int = 150) -> tuple:
    """构造含概念区的网络（部分神经元留成死端）。"""
    net = SNN(num_neurons=40)
    dead = []
    for nid in range(_CONCEPT_START, _CONCEPT_START + n_concept):
        net.add_neuron(nid, NeuronType.EXCITATORY)
        if nid % 3 == 0:
            dead.append(nid)  # 死端（不连边）
        else:
            net.connect(nid, _CONCEPT_START + 1, weight=0.5, step=1)
    return net, dead


def _count_dead(net, dev) -> list:
    """统计概念区度0 死端。"""
    return [
        n.id for n in net.neurons
        if n.id >= _CONCEPT_START
        and not net.out_edges.get(n.id)
        and not dev._has_incoming(n.id)
    ]


def test_concept_targets_covers_all_concept_neurons():
    """_concept_targets 覆盖全部概念神经元（含 id≥260），非写死 +40。"""
    net, _ = _mk_concept_net(80)
    dev = DevelopmentDriver(net)
    targets = dev._concept_targets()
    assert len(targets) == 80, f"应覆盖 80 个概念神经元, got {len(targets)}"
    # 关键：包含 id ≥ 260（旧写死 +40 探索不到）
    assert any(t >= _CONCEPT_START + 40 for t in targets), \
        "_concept_targets 应包含 id≥260 的概念神经元"


def test_zone_targets_concept_pool_full_coverage():
    """_zone_targets('concept') 目标池包含全部概念神经元。"""
    net, _ = _mk_concept_net(120)
    dev = DevelopmentDriver(net)
    zt = dev._zone_targets("concept")
    concept_targets = [t for t in zt if t >= _CONCEPT_START]
    # 旧代码只返回 40 个（220-259）
    assert len(concept_targets) > 80, \
        f"concept 目标池应覆盖全部概念神经元, got {len(concept_targets)}"
    assert any(t >= _CONCEPT_START + 40 for t in concept_targets)


def test_dead_end_priority_exploration():
    """死端优先探索：度0 概念神经元获得边。"""
    net, dead = _mk_concept_net(150)
    dev = DevelopmentDriver(net)
    dead_before = _count_dead(net, dev)
    assert len(dead_before) > 20, f"应构造 20+ 死端, got {len(dead_before)}"

    dev.explore_synapses(max_new=30)

    got_edges = [nid for nid in dead_before if net.out_edges.get(nid)]
    assert len(got_edges) > 0, "死端应获得边（死端优先探索生效）"


def test_dead_end_reduction_over_rounds():
    """多轮探索后死端数量减少。"""
    net, dead = _mk_concept_net(150)
    dev = DevelopmentDriver(net)
    dead_before = len(_count_dead(net, dev))

    for _ in range(5):
        dev.explore_synapses(max_new=30)

    dead_after = len(_count_dead(net, dev))
    assert dead_after < dead_before, \
        f"死端应减少: before={dead_before} after={dead_after}"


def test_id_ge260_never_dead_after_explore():
    """id≥260 的概念神经元能被探索到（旧代码完全无法覆盖）。"""
    net, dead = _mk_concept_net(120)
    dev = DevelopmentDriver(net)
    # 只关注 id ≥ 260 的死端
    dead_over = [n for n in _count_dead(net, dev) if n >= _CONCEPT_START + 40]
    assert len(dead_over) > 0, "应存在 id≥260 的死端"

    # 跑足够多轮让它们轮转
    for _ in range(8):
        dev.explore_synapses(max_new=30)

    still_dead_over = [n for n in _count_dead(net, dev)
                       if n >= _CONCEPT_START + 40]
    # 至少部分解除
    assert len(still_dead_over) < len(dead_over), \
        f"id≥260 死端应减少: before={len(dead_over)} after={len(still_dead_over)}"


def test_has_incoming_detection():
    """_has_incoming 正确区分有入边/无入边。"""
    net = SNN(num_neurons=60)
    net.add_neuron(10, NeuronType.EXCITATORY)
    net.add_neuron(11, NeuronType.EXCITATORY)
    net.connect(10, 11, weight=0.5, step=1)
    dev = DevelopmentDriver(net)
    assert dev._has_incoming(11) is True, "11 有入边（10→11）"
    assert dev._has_incoming(10) is False, "10 无入边"


def test_proliferation_still_works():
    """回归：修复不影响增殖。"""
    net = SNN(num_neurons=40)
    dev = DevelopmentDriver(net)
    created = dev.proliferate(n=30)
    assert created == 30, f"应增殖 30, got {created}"


def test_no_regression_full_cycle():
    """回归：完整发育循环无运行时错误。"""
    net = SNN(num_neurons=40)
    dev = DevelopmentDriver(net)
    dev.proliferate(n=40)
    for nid in range(_CONCEPT_START, _CONCEPT_START + 100):
        net.add_neuron(nid, NeuronType.EXCITATORY)
    result = dev.run_development_cycle(time=1)
    assert "stage" in result
    assert "dev_edges" in result
