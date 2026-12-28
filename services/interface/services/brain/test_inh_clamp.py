"""测试方案 E4：抑制入边权重钳制（inh_clamp）。

E4 = 只把 body→inh + v2_free→inh 且 w>0.35 的边钳到 0.35。
**明确不做 C1（output→inh）**：实测 σ 反升到 5.69（output 自环是闸门）。

测试项：
1. 默认关：加载后权重不变（加载钩子不触发）
2. 打开：body→inh / v2_free→inh 被钳到 CAP
3. **output→inh 边不受影响**（防误改成 C1）
4. 非 inh 目标（body→exc、body→决策槽、v2_free→exc）不受影响
5. 只降不升：w < CAP 的边不动
6. 幂等：调两次结果一致
7. 分区判定与 _analyze_cutplan.py 一致
8. 生产 baseline 实测（skipif 文件不存在）：3920 条命中、σ 显著下降

环境坑：必须
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest interface/services/brain/test_inh_clamp.py -q
加载 18MB baseline 约 5-15s，用 module 级 fixture 只加载一次。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Connection, Neuron, NeuronType  # noqa: E402
from services.brain import inh_clamp  # noqa: E402
from services.brain.inh_clamp import (  # noqa: E402
    apply_e4_clamp, zone_of, _E4_CLAMP_CAP,
)

CAP = 0.35


# ── 小合成网络 ───────────────────────────────────────────────

BODY_SRC = 1022          # body 区「抑制点火器」
BODY_SRC2 = 3000
V2FREE_SRC = 6100        # v2_free 发育区
OUT_SRC = 7005           # output 区
INH_TGT = 7001           # output 区 inh
INH_TGT2 = 7010
EXC_TGT = 7100           # output 区 exc（决策/普通兴奋）
SLOT_TGT = 32            # 决策槽（< 7000）
CORE_SRC = 28


def make_net():
    """最小网络：只放测试需要的节点，权重手工设定。"""
    net = SNN(18504)
    # 目标侧类型
    for nid, ty in ((INH_TGT, NeuronType.INHIBITORY),
                    (INH_TGT2, NeuronType.INHIBITORY),
                    (EXC_TGT, NeuronType.EXCITATORY),
                    (OUT_SRC, NeuronType.EXCITATORY),
                    (BODY_SRC, NeuronType.EXCITATORY),
                    (BODY_SRC2, NeuronType.EXCITATORY),
                    (V2FREE_SRC, NeuronType.EXCITATORY),
                    (CORE_SRC, NeuronType.EXCITATORY)):
        net.neurons[nid] = Neuron(id=nid, neuron_type=ty)
    # 命中 E4：body→inh、v2_free→inh（w > CAP）
    net.connect(BODY_SRC, INH_TGT, 1.2)
    net.connect(BODY_SRC, INH_TGT2, 2.0)
    net.connect(BODY_SRC2, INH_TGT, 1.5)
    net.connect(V2FREE_SRC, INH_TGT, 1.2)
    net.connect(V2FREE_SRC, INH_TGT2, 0.9)
    # 不该动：output→inh（C1 目标，禁止钳）
    net.connect(OUT_SRC, INH_TGT, 1.028)
    net.connect(OUT_SRC, INH_TGT2, 1.5)
    # 注：生产里还有 output→inh 的 4680 条自环，但 connect() 拒绝自环且
    # from_dict 不还原它，会破坏本文件的存档往返用例 —— 自环单独在
    # test_output_to_inh_untouched 里手工构造。
    # 不该动：目标非 inh
    net.connect(BODY_SRC, EXC_TGT, 1.4)
    net.connect(BODY_SRC, SLOT_TGT, 1.3)
    net.connect(V2FREE_SRC, EXC_TGT, 1.2)
    net.connect(V2FREE_SRC, SLOT_TGT, 1.1)
    # 不该动：源区不对（core）
    net.connect(CORE_SRC, INH_TGT, 1.2)
    # 只降不升：已在 CAP 以下的 body→inh
    net.connect(BODY_SRC2, INH_TGT2, 0.2)
    return net


def w(net, s, t):
    return net.out_edges[s][t].weight


# ── 1. 分区判定 ──────────────────────────────────────────────

def test_zone_boundaries_match_analyze_cutplan():
    """与 _analyze_cutplan.py:9-11 的 z() 完全一致。"""
    cases = [(0, "core"), (199, "core"), (200, "body"), (4999, "body"),
             (5000, "v1"), (5999, "v1"), (6000, "v2_concept"), (6051, "v2_concept"),
             (6052, "v2_free"), (6999, "v2_free"), (7000, "output"),
             (18503, "output")]
    for nid, want in cases:
        assert zone_of(nid) == want, nid


def test_default_cap_is_035(monkeypatch):
    monkeypatch.delenv("BRAIN_INH_CLAMP_CAP", raising=False)
    assert inh_clamp.clamp_cap() == pytest.approx(0.35)
    monkeypatch.setenv("BRAIN_INH_CLAMP_CAP", "0.5")
    assert inh_clamp.clamp_cap() == pytest.approx(0.5)


# ── 2. 默认关：不改变任何权重 ─────────────────────────────────

def test_switch_off_by_default(monkeypatch):
    monkeypatch.delenv("BRAIN_INH_CLAMP", raising=False)
    assert inh_clamp.enabled() is False
    net = make_net()
    before = {(s, t): c.weight for s, d in net.out_edges.items()
              for t, c in d.items()}
    # maybe_apply 在开关关时不做事
    assert inh_clamp.maybe_apply(net) is None
    after = {(s, t): c.weight for s, d in net.out_edges.items()
             for t, c in d.items()}
    assert before == after


def test_switch_off_load_path_keeps_weights(tmp_path, monkeypatch):
    """走真实 load_snn 路径：开关关 → 权重原样。"""
    monkeypatch.delenv("BRAIN_INH_CLAMP", raising=False)
    monkeypatch.delenv("BRAIN_SNN_MODE", raising=False)
    net = make_net()
    path = str(tmp_path / "net.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(net.to_dict(), f)
    from services.brain.snn_vectorized import load_snn
    loaded = load_snn(path)
    assert loaded is not None
    assert w(loaded, BODY_SRC, INH_TGT) == pytest.approx(1.2)
    assert w(loaded, V2FREE_SRC, INH_TGT2) == pytest.approx(0.9)


def test_switch_on_load_path_clamps(tmp_path, monkeypatch):
    """走真实 load_snn 路径：开关开 → 自动钳制一次。"""
    monkeypatch.setenv("BRAIN_INH_CLAMP", "1")
    monkeypatch.delenv("BRAIN_SNN_MODE", raising=False)
    net = make_net()
    path = str(tmp_path / "net.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(net.to_dict(), f)
    from services.brain.snn_vectorized import load_snn
    loaded = load_snn(path)
    assert loaded is not None
    assert w(loaded, BODY_SRC, INH_TGT) == pytest.approx(CAP)
    assert w(loaded, V2FREE_SRC, INH_TGT) == pytest.approx(CAP)
    # output→inh 依然原值（钩子只做 E4，不做 C1）
    assert w(loaded, OUT_SRC, INH_TGT) == pytest.approx(1.028)


# ── 3. 打开：命中边被钳到 CAP ─────────────────────────────────

def test_clamps_body_and_v2free_to_inh():
    net = make_net()
    stats = apply_e4_clamp(net, cap=CAP)
    assert w(net, BODY_SRC, INH_TGT) == pytest.approx(CAP)
    assert w(net, BODY_SRC, INH_TGT2) == pytest.approx(CAP)
    assert w(net, BODY_SRC2, INH_TGT) == pytest.approx(CAP)
    assert w(net, V2FREE_SRC, INH_TGT) == pytest.approx(CAP)
    assert w(net, V2FREE_SRC, INH_TGT2) == pytest.approx(CAP)
    assert stats["clamped_edges"] == 5
    assert stats["total_matched"] == 6      # 含已在 CAP 以下的 1 条
    assert stats["pairs"] == {"body->inh": 4, "v2_free->inh": 2}


def test_output_to_inh_untouched():
    """最重要：output→inh 必须原封不动（防有人误改成 C1）。"""
    net = make_net()
    # output 区 inh 自环（生产 4680 条，mean w +1.028）：手工建，connect() 拒绝自环
    loop = Connection(source=INH_TGT2, target=INH_TGT2, weight=1.028)
    net.out_edges[INH_TGT2][INH_TGT2] = loop
    net.in_edges[INH_TGT2][INH_TGT2] = loop
    apply_e4_clamp(net, cap=CAP)
    assert w(net, OUT_SRC, INH_TGT) == pytest.approx(1.028)
    assert w(net, OUT_SRC, INH_TGT2) == pytest.approx(1.5)
    assert w(net, INH_TGT2, INH_TGT2) == pytest.approx(1.028)
    # 自环没被当成 body/v2_free 源，也没被钳
    assert loop.weight == pytest.approx(1.028)


def test_non_inh_targets_untouched():
    net = make_net()
    apply_e4_clamp(net, cap=CAP)
    # 目标 exc / 决策槽
    assert w(net, BODY_SRC, EXC_TGT) == pytest.approx(1.4)
    assert w(net, BODY_SRC, SLOT_TGT) == pytest.approx(1.3)
    assert w(net, V2FREE_SRC, EXC_TGT) == pytest.approx(1.2)
    assert w(net, V2FREE_SRC, SLOT_TGT) == pytest.approx(1.1)


def test_other_sources_untouched():
    net = make_net()
    apply_e4_clamp(net, cap=CAP)
    # core→inh 不在 E4 目标集
    assert w(net, CORE_SRC, INH_TGT) == pytest.approx(1.2)


def test_only_lowers_never_raises():
    net = make_net()
    apply_e4_clamp(net, cap=CAP)
    # w=0.2 < CAP 的 body→inh 不动（钳制只降不升）
    assert w(net, BODY_SRC2, INH_TGT2) == pytest.approx(0.2)


def test_custom_cap():
    net = make_net()
    apply_e4_clamp(net, cap=0.6)
    assert w(net, BODY_SRC, INH_TGT) == pytest.approx(0.6)
    assert w(net, V2FREE_SRC, INH_TGT2) == pytest.approx(0.6)
    # 0.2 仍低于 0.6，不动
    assert w(net, BODY_SRC2, INH_TGT2) == pytest.approx(0.2)


def test_in_edges_share_same_object():
    """out_edges/in_edges 是同一 Connection 对象，改一边双向生效。"""
    net = make_net()
    apply_e4_clamp(net, cap=CAP)
    assert net.in_edges[INH_TGT][BODY_SRC].weight == pytest.approx(CAP)
    assert net.in_edges[INH_TGT][BODY_SRC] is net.out_edges[BODY_SRC][INH_TGT]


# ── 4. 幂等 ──────────────────────────────────────────────────

def test_idempotent():
    net = make_net()
    r1 = apply_e4_clamp(net, cap=CAP)
    snap1 = {(s, t): c.weight for s, d in net.out_edges.items()
             for t, c in d.items()}
    r2 = apply_e4_clamp(net, cap=CAP)
    snap2 = {(s, t): c.weight for s, d in net.out_edges.items()
             for t, c in d.items()}
    assert snap1 == snap2
    assert r1["clamped_edges"] == 5
    assert r2["clamped_edges"] == 0          # 第二次无可改
    assert r1["total_matched"] == r2["total_matched"] == 6
    assert r2["weight_after_sum"] == pytest.approx(r1["weight_after_sum"])


def test_stats_shape():
    net = make_net()
    r = apply_e4_clamp(net, cap=CAP)
    for k in ("enabled", "cap", "clamped_edges", "total_matched",
              "already_clamped", "pairs", "weight_before_sum",
              "weight_after_sum", "weight_sum_delta", "sigma_before",
              "sigma_after", "sigma_delta"):
        assert k in r, k
    assert r["weight_sum_delta"] < 0
    assert r["sigma_before"] is None and r["sigma_after"] is None


def test_none_snn_is_safe():
    r = apply_e4_clamp(None)
    assert r["clamped_edges"] == 0
    assert r["error"] == "no snn"


# ── 5. 生产 baseline 实测 ────────────────────────────────────

BASELINE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "snn_network_baseline.json")
DECISION_LOG = os.path.join(os.path.dirname(BASELINE),
                            "snn_network_decision_log.jsonl")


@pytest.fixture(scope="module")
def baseline_net():
    """生产 baseline（18MB，约 5-15s）。module 级只加载一次。"""
    if not os.path.exists(BASELINE):
        pytest.skip("production baseline not found: %s" % BASELINE)
    net = SNN.load(BASELINE)
    if net is None:
        pytest.skip("production baseline failed to load")
    return net


def _sigma_on(net, signals):
    """复刻 _analyze_dynamics.py 的 σ 口径：per-inference 相邻步放电比均值。"""
    net.enable_hebbian = False
    net._inference_ltp = False
    net.enable_structural_plasticity = False
    net._exploration_rate = 0.0
    per = []
    hits = {d: 0 for d in range(32, 38)}
    for inputs in signals:
        l0 = len(net._sustained_fire_log)
        net.step_with_learning(list(inputs), 3.5)
        ev = net._sustained_fire_log[l0:]
        steps = {}
        for _t, n in ev:
            steps[_t] = steps.get(_t, 0) + 1
        ts = sorted(steps)
        sizes = [steps[t] for t in ts]
        ratios = [sizes[i + 1] / sizes[i]
                  for i in range(len(sizes) - 1) if sizes[i] > 0]
        fired = {n for _t, n in ev}
        for d in hits:
            if d in fired:
                hits[d] += 1
        per.append({"total": sum(sizes),
                    "sigma": sum(ratios) / len(ratios) if ratios else 0.0,
                    "out": sum(1 for _t, n in ev if n >= 7000)})
    n = len(per)
    return {"sigma": sum(x["sigma"] for x in per) / n,
            "fires": sum(x["total"] for x in per) / n,
            "out_fire": sum(x["out"] for x in per) / n,
            "dec": {d: 100.0 * hits[d] / n for d in hits}}


@pytest.mark.timeout(300)  # 300 条信号 × 钳前钳后两轮全网步进，实测 >30s（pytest.ini 全局值）
def test_production_baseline_e4(baseline_net):
    """生产 baseline：3920 条命中，σ/放电显著下降，决策槽不塌。

    注意：本用例会就地钳制 module 级 fixture 的边权重（不落盘）。
    它是该 fixture 的唯一消费者；后续若新增依赖 baseline 的用例，
    需自行深拷贝或换独立 fixture。
    """
    if not os.path.exists(DECISION_LOG):
        pytest.skip("decision log not found: %s" % DECISION_LOG)
    recs = [json.loads(l) for l in
            open(DECISION_LOG, encoding="utf-8").read().strip().split("\n")][-300:]
    signals = [list(r["input_neurons"]) for r in recs if r["input_neurons"]]
    if not signals:
        pytest.skip("no input_neurons in decision log")

    net = baseline_net
    before = _sigma_on(net, signals)

    # 期望值必须在**钳制之前**算：E4 的判据含 `w > cap`，钳完所有命中边都
    # 恰好等于 cap，再扫一遍只会得到 0（这是我先前版本的 bug）。
    # 命中数也不写死：生产 baseline 在并行开发中会漂移（实测 37683 边时
    # 3920、39493 边时 3935），写死绝对数会让这条测试在任何一次正常的网络
    # 演化后都失败。判据本身由 test_cap_and_matching 等用例覆盖，这里只验
    # 「跑全量时命中多少、钳完是否等于现算的期望」。
    # 期望值必须**复用被测模块自己的判据**（_is_inh + _e4_match，其中已含
    # target >= Z_OUTPUT_MIN(7000)），不能在本文件重写分区逻辑。
    _pairs = {"body->inh": 0, "v2_free->inh": 0}
    for _src, _outs in net.out_edges.items():
        for _tgt, _conn in _outs.items():
            _label = inh_clamp._e4_match(_src, _tgt, float(_conn.weight),
                                         inh_clamp._is_inh(net.neurons[_tgt]), CAP)
            if _label is not None:
                _pairs[_label] += 1
    _expect = sum(_pairs.values())
    assert _expect > 0, "当前 baseline 里没有可钳制的抑制边，fixture 可能有问题"

    stats = apply_e4_clamp(net, cap=CAP)
    after = _sigma_on(net, signals)

    assert stats["clamped_edges"] == _expect, (stats["clamped_edges"], _expect)
    assert stats["pairs"] == _pairs
    # 钳后每边恰好 CAP：权重和 = 命中数 * 0.35
    assert stats["weight_after_sum"] == pytest.approx(_expect * CAP, rel=1e-6)

    # σ 显著下降（报告：5.42 → 3.88，−28%）
    assert before["sigma"] > 4.5
    assert after["sigma"] < before["sigma"] * 0.85
    # 放电显著下降（报告：175.5 → 53.4，−69.6%）
    assert after["fires"] < before["fires"] * 0.6
    # 决策槽 32-37 不被削瘫（报告：钳后 ≥ 1.3%）
    for d in range(32, 38):
        assert after["dec"][d] >= 1.0, (d, after["dec"][d])
