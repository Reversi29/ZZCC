"""死抑制修复的「只加不删」行为测试（2026-12-26）。

背景：`development.py::_repair_dormant_inhibitory` 旧实现对每个
「零放电（fire_count==0）的抑制神经元」无条件 disconnect 全部入边+出边，
再 `_connect_inhibitory_outputs` 重建。生产实测每次加载 SNNRegion 删
11568 条边（58841 → 58505），且删后重建与原边**重合 0 条**（0.0%），
96% 的被删入边源 fire_count>0（最高 643）——这是在**丢弃已学通路**，
而不是清理死边。

修法：加开关 BRAIN_DORMANT_INH_PRUNE（默认 "0" = 只加不删；显式 "1"
才回到旧删边行为），并给删边加 EWC 保护（_ewc_importance / conn.ewc
>= _DORMANT_INH_EWC_GUARD 的边永不被删）。

本测试只用小网，不加载 34MB 生产快照。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__)))

from services.brain.snn import SNN, Neuron, NeuronType  # noqa: E402
from services.brain import development  # noqa: E402
from services.brain.development import DevelopmentDriver  # noqa: E402


# ── 构造工具 ────────────────────────────────────────────────────

def _make_net():
    """最小网络：一个死抑制 + 若干兴奋。"""
    n = SNN(num_neurons=400)
    n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
    n.add_neuron(100, NeuronType.EXCITATORY, threshold=1.0)
    n.add_neuron(101, NeuronType.EXCITATORY, threshold=1.0)
    n.add_neuron(102, NeuronType.EXCITATORY, threshold=1.0)
    return n


def _make_net_with_dead_inh_edges():
    """死抑制（fire_count=0）**已有入边+出边**（模拟生产快照状态）。"""
    n = _make_net()
    # 死抑制 300 已有两条入边（源 100/101）和一条出边（目标 102）
    n.connect(100, 300, weight=1.2, step=1)
    n.connect(101, 300, weight=1.2, step=1)
    n.connect(300, 102, weight=-0.3, step=1)
    n.neurons[300].fire_count = 0      # 零放电
    n.neurons[100].fire_count = 500    # 高活动源
    n.neurons[101].fire_count = 400
    n.neurons[102].fire_count = 300
    return n


def _dev(n):
    """构造 driver（会触发一次 _repair_dormant_inhibitory）。"""
    return DevelopmentDriver(n)


# ── 1. 默认不删边 ──────────────────────────────────────────────

class TestDefaultNoPrune:
    def test_dead_inh_with_in_edges_keeps_old_edges(self, monkeypatch):
        """默认（BRAIN_DORMANT_INH_PRUNE 未开）：死抑制的旧入边应保留。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        dev = _dev(n)
        ins = set(n.in_edges.get(300, {}).keys())
        assert 100 in ins and 101 in ins, \
            f"默认模式不应删死抑制的旧入边，实际 {sorted(ins)}"
        # 出边也应保留
        outs = set(n.out_edges.get(300, {}).keys())
        assert 102 in outs, f"默认模式不应删死抑制的旧出边，实际 {sorted(outs)}"

    def test_default_mode_does_not_disconnect(self, monkeypatch):
        """默认模式：对已有入边的死抑制不调用 disconnect。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert calls == [], f"默认模式不应删边，实际 disconnect {calls}"

    def test_default_mode_keeps_edge_count_non_decreasing(self, monkeypatch):
        """默认模式：加载/修复后边数只增不减。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        before = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        _dev(n)
        after = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        assert before <= after, \
            f"默认模式不应丢边：lost={sorted(before - after)}"
        assert len(after) >= len(before)


# ── 2. 开关打开 → 旧行为（删边）─────────────────────────────────

class TestPruneSwitchOn:
    def test_prune_on_deletes_old_in_edges(self, monkeypatch):
        """开关打开：死抑制的旧入边被删（用 disconnect trace 精确断言）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert (100, 300) in calls, f"开关打开应删除旧入边，实际 disconnect {calls}"
        assert (101, 300) in calls, f"开关打开应删除旧入边，实际 disconnect {calls}"

    def test_prune_on_deletes_old_out_edges(self, monkeypatch):
        """开关打开：死抑制的旧出边被删。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert (300, 102) in calls, \
            f"开关打开应删除旧出边，实际 disconnect {calls}"


# ── 3. 死抑制无入边 → 只加不删模式下补入边 ────────────────────────

class TestAddOnlyFillsInEdges:
    def test_dead_inh_without_in_edges_gets_edges(self, monkeypatch):
        """死抑制无入边 → 只加不删模式应补入边（抑制能被激活）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = SNN(num_neurons=400)
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(100, NeuronType.EXCITATORY, threshold=1.0)
        n.add_neuron(101, NeuronType.EXCITATORY, threshold=1.0)
        n.neurons[100].fire_count = 500
        _dev(n)
        assert n.in_edges.get(300), "无入边死抑制应被补入边"

    def test_dead_inh_without_in_edges_gets_out_edges(self, monkeypatch):
        """死抑制无入边 → 只加不删模式应补出边。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = SNN(num_neurons=400)
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(100, NeuronType.EXCITATORY, threshold=1.0)
        n.add_neuron(101, NeuronType.EXCITATORY, threshold=1.0)
        n.neurons[100].fire_count = 500
        _dev(n)
        assert n.out_edges.get(300), "无入边死抑制应被补出边"

    def test_add_only_connect_overwrites_no_duplicate(self, monkeypatch):
        """只加不删：connect 对已存在边是覆盖，不产生重复边。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        before = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        _dev(n)
        after = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        # 无重复（集合天然去重，这里断言边数增量 = 新增边数）
        assert len(after) == len(before) + len(after - before)


# ── 4. EWC 保护的边永不被删 ─────────────────────────────────────

class TestEwcProtection:
    def test_ewc_table_protected_in_edge_never_deleted(self, monkeypatch):
        """EWC 表保护的入边（开关打开也不删）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n._ewc_importance[(100, 300)] = 1.0   # 高保护
        dev = _dev(n)
        ins = set(n.in_edges.get(300, {}).keys())
        assert 100 in ins, f"EWC 保护边 100->300 不应被删，实际 {sorted(ins)}"

    def test_ewc_table_protected_out_edge_never_deleted(self, monkeypatch):
        """EWC 表保护的出边（开关打开也不删）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n._ewc_importance[(300, 102)] = 1.0
        dev = _dev(n)
        outs = set(n.out_edges.get(300, {}).keys())
        assert 102 in outs, f"EWC 保护边 300->102 不应被删，实际 {sorted(outs)}"

    def test_conn_ewc_field_protected_edge_never_deleted(self, monkeypatch):
        """突触字段 conn.ewc 保护的边（开关打开也不删）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n.out_edges[100][300].ewc = 1.0
        dev = _dev(n)
        ins = set(n.in_edges.get(300, {}).keys())
        assert 100 in ins, f"conn.ewc 保护边不应被删，实际 {sorted(ins)}"

    def test_ewc_protected_edge_survives_prune(self, monkeypatch):
        """开关打开时，高保护边确实被保留（对照：低保护边被删）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n._ewc_importance[(100, 300)] = 1.0   # 保护
        n._ewc_importance[(101, 300)] = 0.0   # 不保护
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert (100, 300) not in calls, "高保护边不应出现在 disconnect 调用中"
        assert (101, 300) in calls, "低保护边应被删除"


# ── 5. 幂等：连调两次结果一致 ────────────────────────────────────

class TestIdempotent:
    def test_add_only_idempotent(self, monkeypatch):
        """只加不删模式：连调两次边集一致。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        dev = _dev(n)
        first = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        dev._repair_dormant_inhibitory()
        second = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        assert first == second, \
            f"只加不删模式应幂等：first={len(first)} second={len(second)}"

    def test_prune_mode_idempotent_after_converge(self, monkeypatch):
        """旧删边模式：连调两次边集收敛一致。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        dev = _dev(n)
        first = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        dev._repair_dormant_inhibitory()
        second = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        assert first == second, \
            f"删边模式应幂等：first={len(first)} second={len(second)}"


# ── 6. 核心区（id < 40）抑制永不被碰 ──────────────────────────────

class TestCoreProtected:
    def test_core_inhibitory_untouched(self, monkeypatch):
        """id<40 的抑制（核心区）永不被碰。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = SNN(num_neurons=400)
        # 核心区抑制 28，已有入边，零放电
        n.add_neuron(28, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(0, NeuronType.INPUT, threshold=0.5)
        n.connect(0, 28, weight=1.2)
        n.neurons[28].fire_count = 0
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert (0, 28) not in calls, "核心区抑制的边不应被删"

    def test_core_inhibitory_without_in_edges_not_touched(self, monkeypatch):
        """id<40 的抑制无入边也不应被补边（核心区不动）。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = SNN(num_neurons=400)
        n.add_neuron(28, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(100, NeuronType.EXCITATORY, threshold=1.0)
        n.neurons[100].fire_count = 500
        _dev(n)
        # 核心区抑制不应被接边（已有入边由 _ensure_inhibitory_connected 处理）
        assert not n.in_edges.get(28), \
            f"核心区抑制不应被 _repair_dormant_inhibitory 接边，实际 {n.in_edges.get(28)}"


# ── 7. fire_count > 0 的抑制永不被碰 ─────────────────────────────

class TestActiveInhibitoryUntouched:
    def test_active_inhibitory_edges_preserved(self, monkeypatch):
        """fire_count>0 的抑制：边完全不动。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n.neurons[300].fire_count = 100   # 活跃
        before = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        after = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        assert calls == [], f"活跃抑制不应被删边，实际 {calls}"
        assert before == after, "活跃抑制边集应完全不变"

    def test_active_inhibitory_not_reconnected(self, monkeypatch):
        """fire_count>0 的抑制不应被重建/补边。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        n.neurons[300].fire_count = 100
        before_ins = set(n.in_edges.get(300, {}).keys())
        _dev(n)
        after_ins = set(n.in_edges.get(300, {}).keys())
        assert before_ins == after_ins, \
            f"活跃抑制入边应不变：{sorted(before_ins)} vs {sorted(after_ins)}"


# ── 8. 修复后边数稳定（加载快照不减少）────────────────────────────

class TestEdgeCountStability:
    def test_load_like_repair_no_edge_loss(self, monkeypatch):
        """模拟加载：构造 driver 后边数不减少。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", False)
        n = _make_net_with_dead_inh_edges()
        before = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        _dev(n)
        after = {(s, t) for s in n.out_edges for t in n.out_edges[s]}
        assert len(after) >= len(before), \
            f"修复后边数不应减少：{len(before)} -> {len(after)}"
        assert before <= after, "所有旧边应保留"

    def test_repair_does_not_touch_ewc_protected_edges_on_load(self, monkeypatch):
        """加载路径：EWC 保护边在整个修复过程中不被删。"""
        monkeypatch.setattr(development, "_DORMANT_INH_PRUNE", True)
        n = _make_net_with_dead_inh_edges()
        n._ewc_importance[(100, 300)] = 1.0
        n._ewc_importance[(300, 102)] = 1.0
        calls = []
        orig = n.disconnect

        def traced(s, t):
            calls.append((s, t))
            return orig(s, t)

        n.disconnect = traced
        _dev(n)
        assert (100, 300) not in calls
        assert (300, 102) not in calls
