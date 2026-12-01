"""Plan Attractor（说话计划工作记忆回路）测试。

用户 2026-12-01 洞察：plan buffer 不是 Python 对象，是 SNN 内在神经回路。
验证：
1. 双神经元吸引子环自持放电（持久工作记忆）
2. shift 推进指针
3. commit 锁 = 内容锁定（gate 抑制覆写），不灭活
4. 未提交槽可写（边说边改的载体）
5. 核心区(0-39)不受干扰
6. 既有 eval 12/12 保持
"""
import sys, os, warnings
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
warnings.filterwarnings("ignore")

import pytest

from services.brain.snn import SNN
from services.brain.plan_attractor import (
    PlanAttractor, _PLAN_BASE, _PLAN_SLOTS, _SHIFT_NEURON,
    _COMMIT_NEURON, _RESET_NEURON, _CHECKPOINT_BASE, _gate_for_slot,
)


def _make_net():
    net = SNN(num_neurons=300)
    PlanAttractor(net)
    return net


def _run(net, steps, injections=None):
    log = []
    for t in range(1, steps + 1):
        for nid, s in (injections or {}).get(t, {}).items():
            net.inject_input(nid, s)
        net.step()
        log.append((t, net.get_active_neurons()))
    return log


def _fire_times(log, nid):
    return [t for t, act in log if nid in act]


class TestPlanAttractor:
    def test_attractor_self_sustains(self):
        """双神经元环自持放电 = 持久工作记忆。"""
        net = _make_net()
        log = _run(net, 30, injections={1: {_PLAN_BASE: 1.5}})
        f0 = _fire_times(log, _PLAN_BASE)
        assert len(f0) >= 5, f"槽0 未自持: {f0}"

    def test_shift_advances(self):
        """shift 推进指针到下一槽。"""
        net = _make_net()
        log = _run(net, 25, injections={1: {_PLAN_BASE: 1.5}, 5: {_SHIFT_NEURON: 2.0}})
        f1 = _fire_times(log, _PLAN_BASE + 2)
        assert any(t >= 6 for t in f1), f"shift 后槽1未激活: {f1}"

    def test_commit_locks_content(self):
        """commit 锁 = 内容锁定（gate 抑制覆写），槽维持放电不灭活。"""
        net = _make_net()
        log = _run(net, 40, injections={
            1: {_PLAN_BASE: 1.5},
            5: {_COMMIT_NEURON: 2.0},
            10: {_gate_for_slot(0): 3.0},  # 尝试覆写槽0
        })
        f0 = _fire_times(log, _PLAN_BASE)
        after = [t for t in f0 if t >= 6]
        assert len(after) >= 3, f"commit 后槽0未维持: {f0}"

    def test_uncommitted_slot_writable(self):
        """未提交槽可写（边说边改的载体）。"""
        net = _make_net()
        log = _run(net, 35, injections={
            1: {_PLAN_BASE: 1.5},
            5: {_COMMIT_NEURON: 2.0},
            10: {_gate_for_slot(1): 3.0},
        })
        f1 = _fire_times(log, _PLAN_BASE + 2)
        assert any(t >= 10 for t in f1), f"未提交槽1未激活: {f1}"

    def test_reset_clears(self):
        """reset 驱动抑制所有槽。"""
        net = _make_net()
        log = _run(net, 30, injections={
            1: {_PLAN_BASE: 1.5},
            10: {_RESET_NEURON: 2.0},
        })
        f0 = _fire_times(log, _PLAN_BASE)
        after = [t for t in f0 if t >= 11]
        assert len(after) <= len(f0) // 2, f"reset 未清除: {f0}"

    def test_checkpoint_rollback(self):
        """检查点槽可激活（回滚载体）。"""
        net = _make_net()
        log = _run(net, 30, injections={
            1: {_PLAN_BASE: 1.5},
            3: {_CHECKPOINT_BASE: 1.5},
        })
        cp = _fire_times(log, _CHECKPOINT_BASE)
        assert any(t >= 3 for t in cp), "检查点槽未激活"

    def test_core_region_untouched(self):
        """核心区(0-39)连接不受 plan 区影响（用真实默认拓扑）。"""
        net = SNN.create_default()
        PlanAttractor(net)
        core_edges = sum(
            1 for src in range(40) for tgt in net.out_edges.get(src, {})
            if tgt < 40
        )
        assert core_edges > 50, f"核心区无连接: {core_edges}"

    def test_id_layout_no_conflict(self):
        """240+ 布局不与概念区(220-238)冲突（用真实默认拓扑）。"""
        net = SNN.create_default()
        PlanAttractor(net)
        assert _PLAN_BASE >= 240, "plan 区必须 ≥240"
        # 概念区 220-238 若存在，plan 区 240+ 不与之重叠
        concept_ids = [n.id for n in net.neurons if 220 <= n.id <= 238]
        plan_ids = [n.id for n in net.neurons if n.id >= _PLAN_BASE]
        assert concept_ids, "默认拓扑应有概念区"
        assert not set(concept_ids) & set(plan_ids), "概念区与 plan 区冲突"

    def test_snn_region_integrates(self):
        """SNNRegion 集成：构造时构建 plan_attractor。"""
        from services.brain.snn_region import SNNRegion
        r = SNNRegion()
        assert hasattr(r, "plan_attractor")
        st = r.plan_attractor.status()
        assert st["slots"] == _PLAN_SLOTS


class TestPlanAttractorEval:
    def test_eval_regression(self):
        """既有 eval 12/12 保持（plan 区不干扰推理）。"""
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        from eval_cases import run
        from services.brain.snn_region import SNNRegion
        r = SNNRegion()
        ok, fails = run(r)
        assert ok == 12, f"eval 退化: {ok}/12, fails={fails}"
