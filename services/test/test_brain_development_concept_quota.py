# -*- coding: utf-8 -*-
"""test/test_brain_development_concept_quota.py — 概念区独立配额回归测试

生产问题（2026-12-13）：概念区（220+）死端回升 221 个（无出边 516、无入边 555）。
根因：`explore_synapses` 的分区配额循环用 `remaining`（动态区 dev_edges 骨架
预算）统一限制所有功能区，且 `if remaining <= 0: break` 会跳出整个循环。
生产 `dev_edges` 逼近 `max_dev_edges=120` 后，`zone_quota=12` 被 input 区消耗
完 → break → **concept 区永远轮不到**（zones dict 顺序 input/output/concept，
concept 排最后）。概念区边**不计入** `_count_dev_edges`（只数 40-199 内部边），
却被同一闸挡住——错误耦合。

修复：
1. 概念区探索配额独立于 `remaining`，配额 = `min(zone_quota, 死端数)`
   ——以死端清零为目标导向停止（语块动态注册持续产生新概念神经元，
   死端数自然回升；按固定边数导向会让概念区边无限暴涨）。
2. 动态区预算耗尽时 `continue` 而非 `break`，保证 concept 仍能执行。
3. `_concept_dead_end_count()` 带缓存，`explore_synapses` 结束后失效
   （否则下一 tick 用陈旧死端计数，新连边节点仍被视为死端）。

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


def _mk_net(n_dyn=40, n_concept=30, n_dead=10):
    """构造网络：动态区 n_dyn 个 + 概念区 n_concept 个（n_dead 个纯死端）。

    用 `SNN(num_neurons=220)` 避免 220+ 填充槽被算成死端伪影（填充槽与
    激活槽类型无法区分，默认都是 EXCITATORY）。
    """
    net = SNN(num_neurons=220)
    dev = DevelopmentDriver(net)
    for nid in range(40, 40 + n_dyn):
        net.add_neuron(nid, NeuronType.EXCITATORY)
        dev._proliferated_ids.add(nid)
    for k in range(n_concept):
        nid = _CONCEPT_START + k
        net.add_neuron(nid, NeuronType.EXCITATORY)
        if k < n_dead:
            continue  # 死端（不连边）
        net.connect(nid, 32, weight=0.4, step=1)
    return net, dev


def _fill_dyn_budget(net, n_dyn=40):
    """塞满动态区骨架预算（>max_dev_edges=120）。"""
    for src in range(40, 40 + n_dyn):
        for off in (1, 3, 7):
            tgt = 40 + ((src - 40 + off) % n_dyn)
            if src != tgt and tgt not in net.out_edges.get(src, {}):
                net.connect(src, tgt, weight=0.4, step=1)


def test_concept_explores_when_dyn_budget_exhausted():
    """动态区骨架预算耗尽（dev_edges 达上限）时概念区仍能探索、死端减少。"""
    net, dev = _mk_net()
    _fill_dyn_budget(net)
    assert dev._count_dev_edges() >= 120, \
        f"dev_edges 未达上限: {dev._count_dev_edges()}"
    before = dev._concept_dead_end_count()
    assert before > 0, "前提：存在概念区死端"
    created = dev.explore_synapses()
    after = dev._concept_dead_end_count()
    assert created > 0, "概念区应能探索（不再被 remaining 闸住）"
    assert after < before, f"死端应减少 {before}->{after}"


def test_concept_skipped_when_no_deadend():
    """概念区死端清零后跳过探索（防边暴涨的目标导向停止）。"""
    net, dev = _mk_net(n_dead=0)
    _fill_dyn_budget(net)
    assert dev._concept_dead_end_count() == 0, "前提：无概念区死端"
    dev.explore_synapses()
    concept_explored = dev._stats["zone_explored"].get("concept", 0)
    assert concept_explored == 0, \
        f"无死端时概念区应跳过, concept_explored={concept_explored}"


def test_dead_end_cache_invalidated_after_explore():
    """探索后死端缓存必须失效（否则下一 tick 用陈旧计数）。"""
    net, dev = _mk_net()
    _fill_dyn_budget(net)
    d1 = dev._concept_dead_end_count()
    dev.explore_synapses()
    d2 = dev._concept_dead_end_count()
    assert d2 < d1, f"探索后缓存应失效并刷新: {d1}->{d2}"


def test_concept_quota_bounded_by_dead_count():
    """概念区单轮新建边数不超过死端数（目标导向上限，防暴涨）。"""
    net, dev = _mk_net(n_concept=50, n_dead=8)
    _fill_dyn_budget(net)
    assert dev._concept_dead_end_count() == 8, "前提：8 个死端"
    dev.explore_synapses()
    created = dev._stats["zone_explored"].get("concept", 0)
    # 死端数 8 < zone_quota 12 → 配额被死端数封顶（不超过 8）
    assert created <= 8, f"概念区配额应被死端数封顶, created={created}"
