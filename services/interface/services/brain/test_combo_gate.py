"""测试方案 R2：显式 AND 组合门（combo_gate）。

R2 = 在 core 区 5 个空闲槽（40/41/42/43/45）各建一个真 AND 门：
    A → relay  w=0.45；B → relay  w=0.45   （单边 0.45 < 阈值 0.7）
    A+B 同步到达 = 0.9 ≥ 0.7 → 过阈
    relay → 32 / relay → 36  w=1.2

测试项：
1. 默认关：加载后 relay 仍是 thr=99999、零边（加载钩子不触发）
2. 打开：5 个 relay 阈值 → 0.7，各 2 条入边 + 2 条出边，权重符合规格
3. **AND 语义**（最重要）：仅 A 注入 → relay 不放电；仅 B → 不放电；
   A+B → relay 放电（且 slot32 放电）。纯 SNN 与 SNNVectorized 两条路径都测。
4. 幂等：调两次边数不变，第二次全进 edges_existing
5. 不影响已有边：建门前后全图边权重和相等（只增不改）
6. 概念解析：查不到的概念对进 skipped，不建半截门
7. 不改 relay 之外的节点阈值
8. 生产 baseline 实测（skipif 文件不存在）：加门前后 extra_ratio 显著上升

环境坑：必须
    cd /Users/mac/ZZCC/services/interface
    PYTHONPATH=. BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest services/brain/test_combo_gate.py -q
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), ".."))

from services.brain.snn import SNN, NeuronType  # noqa: E402
from services.brain import combo_gate  # noqa: E402
from services.brain.combo_gate import (  # noqa: E402
    RELAY_IDS, RELAY_THRESHOLD, W_IN, W_OUT, TARGET_SLOTS, DEFAULT_PAIRS,
    apply_combo_gates, maybe_apply, enabled,
)

# 合成概念槽（避开生产 nid，测试与生产注册表解耦）
CONCEPT_A = {"danger": 220, "approval": 221, "urgency": 222}
CONCEPT_B = {"query_weather": 244, "query_time": 246,
             "query_meeting": 245, "city:北京": 249, "会议": 237}
SLOTS = {**CONCEPT_A, **CONCEPT_B}


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """每个用例都从干净开关 + 可控概念表开始。"""
    monkeypatch.setenv("BRAIN_COMBO_GATE", "0")
    monkeypatch.setattr(combo_gate, "_load_concept_slots", lambda: dict(SLOTS))
    yield


def _classes():
    from services.brain.snn_vectorized import SNNVectorized
    return [SNN, SNNVectorized]


def make_net(cls=SNN, n=600):
    """小网：只有概念槽 + relay + 决策槽，其余全空。

    概念槽阈值 1.0（注入 1.0 即放电）：AND 语义必须走**真实突触投递**——
    只有源神经元放电才会把 w 投到 relay。若把概念槽设成 99999（不放电），
    边就永远不投递，测不出门的语义。
    """
    net = cls(num_neurons=n)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    for nid in SLOTS.values():
        net.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.0)
    for rid in RELAY_IDS:
        net.add_neuron(rid, NeuronType.EXCITATORY, threshold=99999)
    for slot in TARGET_SLOTS:
        net.add_neuron(slot, NeuronType.OUTPUT, threshold=1.0)
    return net


def _fires(net, ids, steps=3, strength=1.0):
    """注入 ids 后统计各神经元本次窗口内的放电次数（差分 fire_count）。"""
    n = len(net.neurons)
    targets = [i for i in dict.fromkeys(ids) if isinstance(i, int) and 0 <= i < n]
    net.reset()
    base = {x.id: x.fire_count for x in net.neurons}
    for _ in range(steps):
        for nid in targets:
            net.inject_input(nid, float(strength))
        net.step()
    return {x.id: x.fire_count - base.get(x.id, 0) for x in net.neurons
            if x.fire_count - base.get(x.id, 0) > 0}


def _edge_weight_sum(net):
    return sum(c.weight for src in net.out_edges
               for c in net.out_edges[src].values())


# ── 1. 开关 ─────────────────────────────────────────────────

def test_disabled_by_default_keeps_relays_dead(monkeypatch):
    """默认关：relay 仍 thr=99999、零入边零出边（加载钩子零副作用）。"""
    monkeypatch.delenv("BRAIN_COMBO_GATE", raising=False)
    assert enabled() is False
    net = make_net(SNN)
    assert maybe_apply(net) is None, "开关关时 maybe_apply 必须返回 None"
    for rid in RELAY_IDS:
        assert net.neurons[rid].threshold == 99999
        assert len(net.in_edges.get(rid, {})) == 0
        assert len(net.out_edges.get(rid, {})) == 0


def test_enabled_reads_env_each_call(monkeypatch):
    monkeypatch.setenv("BRAIN_COMBO_GATE", "1")
    assert enabled() is True
    monkeypatch.setenv("BRAIN_COMBO_GATE", "0")
    assert enabled() is False
    monkeypatch.setenv("BRAIN_COMBO_GATE", "yes")   # 只认 "1"
    assert enabled() is False


# ── 2. 打开后的连接表 ────────────────────────────────────────

def test_apply_builds_five_gates_with_expected_wiring():
    """打开：5 relay 阈值 0.7，各 2 入 2 出，权重/步长符合规格。"""
    net = make_net(SNN)
    stats = apply_combo_gates(net)
    assert stats["gates_built"] == 5, stats["skipped"]
    assert stats["relays_used"] == RELAY_IDS
    assert stats["total_edges_added"] == 5 * 4 == 20
    for rid in RELAY_IDS:
        assert net.neurons[rid].threshold == RELAY_THRESHOLD
        ins = net.in_edges[rid]
        outs = net.out_edges[rid]
        assert len(ins) == 2 and len(outs) == 2
        for conn in ins.values():
            assert conn.weight == pytest.approx(W_IN)
            assert conn.step == 1
        for conn in outs.values():
            assert conn.weight == pytest.approx(W_OUT)
            assert conn.step == 1
        assert set(outs) == set(TARGET_SLOTS)
    # pairs 结构完整
    for row in stats["pairs"]:
        assert row["relay"] in RELAY_IDS
        assert row["nid_a"] in SLOTS.values()
        assert row["nid_b"] in SLOTS.values()
        assert net.in_edges[row["relay"]].get(row["nid_a"]) is not None
        assert net.in_edges[row["relay"]].get(row["nid_b"]) is not None


def test_pair_to_relay_mapping_matches_default_pairs():
    """默认 5 对按顺序对到 40/41/42/43/45，概念名与 nid 对得上。"""
    net = make_net(SNN)
    stats = apply_combo_gates(net)
    got = [(p["concept_a"], p["nid_a"], p["concept_b"], p["nid_b"], p["relay"])
           for p in stats["pairs"]]
    want = [(a, SLOTS[a], b, SLOTS[b], rid)
            for (a, b), rid in zip(DEFAULT_PAIRS, RELAY_IDS)]
    assert got == want


def test_custom_pairs_override_defaults():
    net = make_net(SNN)
    stats = apply_combo_gates(net, pairs=[("danger", "query_weather")])
    assert stats["gates_built"] == 1
    assert stats["relays_used"] == [RELAY_IDS[0]]
    assert net.in_edges[RELAY_IDS[0]].keys() == {220, 244}


# ── 3. AND 语义（最重要）────────────────────────────────────

@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_and_semantics_single_component_does_not_open_relay(cls):
    """仅 A / 仅 B 都不开 relay；A+B 才开 relay 并点燃 slot32。

    这是「可组合」的定义：单成分 0.45 < 0.7，双成分 0.9 ≥ 0.7。
    """
    net = make_net(cls)
    apply_combo_gates(net, pairs=[("danger", "query_weather")])
    rid, a, b = RELAY_IDS[0], SLOTS["danger"], SLOTS["query_weather"]

    only_a = _fires(net, [a])
    only_b = _fires(net, [b])
    both = _fires(net, [a, b])

    assert only_a.get(rid, 0) == 0, f"{cls.__name__}: 单成分 A 打开了 AND 门 → {only_a}"
    assert only_b.get(rid, 0) == 0, f"{cls.__name__}: 单成分 B 打开了 AND 门 → {only_b}"
    assert both.get(rid, 0) >= 1, f"{cls.__name__}: A+B 没打开 AND 门 → {both}"
    assert both.get(32, 0) >= 1, f"{cls.__name__}: 门开了但 slot32 没点燃 → {both}"
    assert both.get(36, 0) >= 1, f"{cls.__name__}: 门开了但 slot36 没点燃 → {both}"
    # 单成分也不该点燃决策槽（门是唯一通路）
    assert only_a.get(32, 0) == 0 and only_b.get(32, 0) == 0


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_and_semantics_all_five_pairs(cls):
    """5 对全部满足：单成分不开、双成分开。"""
    net = make_net(cls)
    apply_combo_gates(net)
    for row in combo_gate.apply_combo_gates(net)["pairs"]:
        rid, a, b = row["relay"], row["nid_a"], row["nid_b"]
        assert _fires(net, [a]).get(rid, 0) == 0, f"{cls.__name__} {row['concept_a']} 单成分开闸"
        assert _fires(net, [b]).get(rid, 0) == 0, f"{cls.__name__} {row['concept_b']} 单成分开闸"
        assert _fires(net, [a, b]).get(rid, 0) >= 1, f"{cls.__name__} {row} 组合不开闸"


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_and_semantics_threshold_arithmetic(cls):
    """阈值算术：0.45 < 0.7 ≤ 0.9，且 w_out ≥ slot 阈值 1.0。"""
    assert W_IN * 2 >= RELAY_THRESHOLD > W_IN
    net = make_net(cls)
    apply_combo_gates(net, pairs=[("danger", "query_weather")])
    rid = RELAY_IDS[0]
    # 手工只给单边累计 2 次（0.9）→ 等效 A+B 同步到达，应过阈
    net.reset()
    net.inject_input(rid, W_IN * 2)
    net.step()
    assert net.neurons[rid].fire_count == 1
    # 单边 0.45 连注两次 = 0.9 也过阈（膜电位累加语义），但同步到达才是 AND；
    # 这里只验证阈值本身落在 (0.45, 0.9] 区间。
    assert RELAY_THRESHOLD > W_IN


# ── 4. 幂等 ─────────────────────────────────────────────────

def test_apply_is_idempotent():
    net = make_net(SNN)
    apply_combo_gates(net)
    n1 = sum(len(v) for v in net.out_edges.values())
    w1 = _edge_weight_sum(net)
    stats2 = apply_combo_gates(net)
    n2 = sum(len(v) for v in net.out_edges.values())
    w2 = _edge_weight_sum(net)
    assert n2 == n1, f"重复建边：{n1} → {n2}"
    assert w2 == pytest.approx(w1)
    assert stats2["total_edges_added"] == 0
    assert stats2["total_edges_existing"] == 20


# ── 5. 只增不改 ─────────────────────────────────────────────

def test_existing_edges_weights_untouched():
    """建门前后全图边权重和必须相等（不得修改任何已有边）。"""
    net = make_net(SNN)
    # 既有边：概念 → 决策槽 直通线（R2 的 relay 出边会连到同一目标）
    net.connect(SLOTS["danger"], 32, weight=0.87, step=2)
    net.connect(SLOTS["approval"], 32, weight=1.13, step=1)
    net.connect(SLOTS["danger"], SLOTS["approval"], weight=-0.42, step=1)
    net.connect(1, 2, weight=0.33, step=1)

    before = {s: {t: c.weight for t, c in v.items()} for s, v in net.out_edges.items()}
    apply_combo_gates(net)
    after = {s: {t: c.weight for t, c in v.items()} for s, v in net.out_edges.items()}

    for src, row in before.items():
        for tgt, w in row.items():
            assert after[src][tgt] == pytest.approx(w), f"既有边 {src}→{tgt} 权重被改"
    # 新增的 20 条之外没有别的变化
    added = sum(len(after.get(s, {})) - len(before.get(s, {})) for s in after)
    assert added == 20


def test_only_relay_thresholds_changed():
    """除 5 个 relay 外，任何神经元阈值都不动。"""
    net = make_net(SNN)
    before = [n.threshold for n in net.neurons]
    apply_combo_gates(net)
    after = [n.threshold for n in net.neurons]
    for nid, (b, a) in enumerate(zip(before, after)):
        if nid in RELAY_IDS:
            assert a == RELAY_THRESHOLD
        else:
            assert a == b, f"nid={nid} 阈值被意外改动 {b} → {a}"


def test_existing_relay_in_edge_kept_not_overwritten():
    """relay 上已存在的边不得被覆写（只增不改），且计入 edges_existing。"""
    net = make_net(SNN)
    net.connect(SLOTS["danger"], RELAY_IDS[0], weight=0.91, step=3)
    stats = apply_combo_gates(net, pairs=[("danger", "query_weather")])
    conn = net.out_edges[SLOTS["danger"]][RELAY_IDS[0]]
    assert conn.weight == pytest.approx(0.91), "既有入边权重被覆写"
    assert conn.step == 3
    assert stats["pairs"][0]["edges_existing"] == 1
    assert stats["pairs"][0]["edges_added"] == 3


# ── 6. 概念解析失败 ─────────────────────────────────────────

def test_unknown_concept_is_skipped(monkeypatch):
    """查不到 nid 的对进 skipped，不建半截门。"""
    monkeypatch.setattr(combo_gate, "_load_concept_slots",
                        lambda: {"danger": 220})     # 只有一半
    net = make_net(SNN)
    stats = apply_combo_gates(net, pairs=[("danger", "query_weather")])
    assert stats["gates_built"] == 0
    assert stats["skipped"][0]["reason"] == "concept_not_found"
    assert "query_weather" in stats["skipped"][0]["detail"]
    for rid in RELAY_IDS:
        assert len(net.out_edges.get(rid, {})) == 0
        assert net.neurons[rid].threshold == 99999


def test_more_pairs_than_relays_skipped(monkeypatch):
    """对多于空闲 relay：多出来的进 skipped（reason=no_free_relay）。"""
    slots = dict(SLOTS)
    for i in range(10):
        slots[f"c{i}"] = 300 + i
    monkeypatch.setattr(combo_gate, "_load_concept_slots", lambda: dict(slots))
    net = make_net(SNN, n=800)
    pairs = [(f"c{i}", f"c{i + 1}") for i in range(7)]
    stats = apply_combo_gates(net, pairs=pairs)
    assert stats["gates_built"] == 5
    assert len(stats["skipped"]) == 2
    assert all(s["reason"] == "no_free_relay" for s in stats["skipped"])


def test_same_nid_pair_skipped(monkeypatch):
    monkeypatch.setattr(combo_gate, "_load_concept_slots",
                        lambda: {"x": 220, "y": 220})
    net = make_net(SNN)
    stats = apply_combo_gates(net, pairs=[("x", "y")])
    assert stats["gates_built"] == 0
    assert stats["skipped"][0]["reason"] == "same_nid"


def test_no_registry_reports_skip(monkeypatch):
    monkeypatch.setattr(combo_gate, "_load_concept_slots", lambda: {})
    net = make_net(SNN)
    stats = apply_combo_gates(net)
    assert stats["gates_built"] == 0
    assert any(s["reason"] == "no_concept_registry" for s in stats["skipped"])


def test_load_snn_hook_applies_gate(monkeypatch, tmp_path):
    """load_snn 钩子：BRAIN_COMBO_GATE=1 时加载即建门（小网落盘再加载）。"""
    from services.brain.snn_vectorized import load_snn
    net = make_net(SNN)
    path = tmp_path / "small.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(net.to_dict(), f)

    monkeypatch.setenv("BRAIN_COMBO_GATE", "0")
    off = load_snn(str(path))
    assert off.neurons[RELAY_IDS[0]].threshold == 99999

    monkeypatch.setenv("BRAIN_COMBO_GATE", "1")
    on = load_snn(str(path))
    assert on.neurons[RELAY_IDS[0]].threshold == RELAY_THRESHOLD
    assert len(on.in_edges[RELAY_IDS[0]]) == 2


# ── 7. 生产 baseline 实测 ───────────────────────────────────

BASELINE = os.path.join(os.path.dirname(os.path.dirname(_HERE)),
                        "data", "snn_network_baseline.json")
PAIRS_NID = [("danger", "query_weather", 220, 244),
             ("approval", "query_time", 221, 246),
             ("urgency", "query_meeting", 222, 245),
             ("danger", "city:北京", 220, 249),
             ("approval", "会议", 221, 237)]


def _probe_combo(snn, ids, steps=4, strength=1.0):
    n = len(snn.neurons)
    targets = [i for i in dict.fromkeys(ids) if isinstance(i, int) and 0 <= i < n]
    snn.reset()
    base = {x.id: x.fire_count for x in snn.neurons}
    for _ in range(steps):
        for nid in targets:
            snn.inject_input(nid, float(strength))
        snn.step()
    return {x.id for x in snn.neurons
            if x.id >= 32 and x.fire_count - base.get(x.id, 0) > 0}


def _probe_report(make_net):
    rows = []
    for name_a, name_b, na, nb in PAIRS_NID:
        ra = _probe_combo(make_net(), [na])
        rb = _probe_combo(make_net(), [nb])
        rc = _probe_combo(make_net(), [na, nb])
        extra = rc - (ra | rb)
        rows.append({"pair": f"{name_a}+{name_b}", "n_extra": len(extra),
                     "extra_ratio": len(extra) / max(1, len(rc))})
    return {"total_extra": sum(r["n_extra"] for r in rows),
            "mean_ratio": sum(r["extra_ratio"] for r in rows) / len(rows),
            "rows": rows}


@pytest.mark.skipif(not os.path.exists(BASELINE),
                    reason="生产 baseline 不在本机（data/ 已 gitignore）")
def test_production_baseline_extra_ratio_rises(monkeypatch):
    """加门前后：extra 总数与 mean extra_ratio 必须显著上升。

    实测：extra 1 → 11，mean ratio 0.003 → 0.301。
    概念解析用生产注册表；解析不到则跳过（不算失败，但要显式说明）。

    注意：本用例**不走** load_snn（那会读到磁盘上的门，开关语义无法区分），
    而是直接 from_dict 深拷贝 + 手工 apply_combo_gates，把变量收窄成
    「门在不在」。开关值也只在用例内改，必须还原——否则会泄漏给
    同进程后续用例（曾经把 baseline 文件写脏）。
    """
    from services.brain.snn_vectorized import load_snn
    monkeypatch.undo()      # 用真实注册表解析（本用例不打桩）
    slots = combo_gate._load_concept_slots()
    missing = [n for p in PAIRS_NID for n in p[:2] if n not in slots]
    if missing:
        pytest.skip("概念注册表缺 %s（data/ 已 gitignore，探针环境常见）" % missing)

    with open(BASELINE, "r", encoding="utf-8") as f:
        data = json.load(f)
    cls = type(load_snn(BASELINE))

    def make_net(gate_on):
        import copy
        net = cls.from_dict(copy.deepcopy(data))
        net.enable_hebbian = False
        net.enable_structural_plasticity = False
        if gate_on:
            apply_combo_gates(net)
        return net

    # 用 monkeypatch 改开关：用例结束自动还原，绝不泄漏到别的测试文件
    monkeypatch.setenv("BRAIN_COMBO_GATE", "0")
    off = _probe_report(lambda: make_net(False))
    monkeypatch.setenv("BRAIN_COMBO_GATE", "1")
    on = _probe_report(lambda: make_net(True))
    assert on["total_extra"] > off["total_extra"], (off, on)
    assert on["mean_ratio"] > 0.2, on
    assert on["mean_ratio"] > off["mean_ratio"] * 10
