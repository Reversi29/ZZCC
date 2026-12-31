# -*- coding: utf-8 -*-
"""时钟子网 → 专用读出边（静息期豁免）单测（2026-12-31）。

机制：persist 子网（时钟）默认不得有出边；`set_subnet(..., allow_out_to=[...])`
把「专用读出边」的落点列进白名单（subnet_out_allow）。沉降期（settle_to_rest）
step() 的到达阶段丢弃「源在 P 且目标不在 P」的在途事件——时钟照常放电，但
读出边静音，不污染主网静默判定；窗口内（非沉降）读出边照常传递。

覆盖（SNN 与 SNNVectorized 各跑一遍；向量化另跑 view 边视图路径）：
 1. 无 persist 子网时新机制惰性：沉降期照常投递在途事件、标志复位、存档不写
    subnet_out_allow 键；把标志常开（P 为空）也不改任何放电序列
 2. 时钟读出（case A）：persist 3 节点环 + EXC readout 一条 0→readout 边。
    relax 下每窗沉降 fallback_reset=False；沉降期 readout 不被扰动（读出边
    静音）；窗口内 readout 只在「环节点 0 上一拍放电」的 tick 放电。
    对照：关掉豁免（不带标志的沉降）时 readout 会在沉降拍被扰动
 3. 相位选择性读出（case B）：readout 阈值 1.5、decay=0.2、refractory=0，
    收 0→readout(step=2) 与 1→readout(step=1) 两条边——只有同拍重合才放电；
    单边对照（断开 1→readout）应完全静默
 4. 越权边：persist 子网有指向「非 P 且不在 allow_out_to」的边 → ValueError，
    且原子（不改任何状态）；只列一部分目标同样报错
 5. 持久化：带 allow_out_to 的网络 to_dict → from_dict（及 save/load）后
    隔离语义仍在；旧存档无键 → 空 dict

约定：所有用例显式设 ahp_u / rest_mode / rest_leak / rest_quench / max_rest_ticks，
STP 显式关（stp_u_dep=stp_u_fac=0）——不依赖 env 默认值。
"""
import json
import os
import sys
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized, load_snn  # noqa: E402

# (类, 运行时)：SNN 无向量化运行时；SNNVectorized 跑对象路径与边视图两条
CASES = [(SNN, "objects"), (SNNVectorized, "objects"), (SNNVectorized, "view")]
CLASSES = [SNN, SNNVectorized]

RING = (0, 1, 2)          # 时钟环 0→1→2→0（persist 子网）
SEED = 3                  # INPUT → 0（只在窗口 1 播种）
READOUT = 4               # EXC 阈值 1.0：0 → readout (w=1.2, step=1)
PHASE_OUT = 5             # EXC 阈值 1.5 / decay 0.2 / refr 0：0→(step=2) + 1→(step=1)
INP, MID, SINK, OUTP = 16, 17, 19, 20   # 主网：16→17→{19(高阈值残余), 20(OUTPUT)}
N_NEURONS = 24


# ── 构件 ────────────────────────────────────────────────────

def _tune(net, rest_mode="relax"):
    """显式设运行参数（不依赖 env 默认值）。"""
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0
    net._exploration_rate = 0.0
    net.rest_mode = rest_mode
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.rest_quench = 0.2
    net.max_rest_ticks = 60


def _build(cls, with_clock=True, rest_mode="relax", allow=True):
    """主网（留残余迫使沉降）+ 时钟环 + 两个读出 + 可选子网声明。"""
    net = cls(N_NEURONS)
    _tune(net, rest_mode)
    net.stp_u_dep = 0.0              # STP 关：相位读出不受 fac/dep 调制
    net.stp_u_fac = 0.0
    # 主网：16(INPUT)→17(EXC)→19(阈值 10：只收不放，窗口末留残余)+20(OUTPUT)
    net.add_neuron(INP, NeuronType.INPUT)
    net.add_neuron(MID, NeuronType.EXCITATORY)
    net.add_neuron(SINK, NeuronType.EXCITATORY, threshold=10.0)
    net.add_neuron(OUTP, NeuronType.OUTPUT)
    net.connect(INP, MID, weight=2.0, step=1)
    net.connect(MID, SINK, weight=2.0, step=1)
    net.connect(MID, OUTP, weight=2.0, step=2)
    # 时钟环 + 种子
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(SEED, NeuronType.INPUT)
    net.connect(SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)
    # case A 读出：单边 0→4（w=1.2 step=1）→ 只在环 0 放电的下一拍放电
    net.add_neuron(READOUT, NeuronType.EXCITATORY)
    net.connect(0, READOUT, weight=1.2, step=1)
    # case B 相位选择性读出：0→5(step=2) 与 1→5(step=1) 同拍到达才过 1.5
    net.add_neuron(PHASE_OUT, NeuronType.EXCITATORY, threshold=1.5, decay=0.2)
    net.neurons[PHASE_OUT].refractory = 0
    net.connect(0, PHASE_OUT, weight=1.2, step=2)
    net.connect(1, PHASE_OUT, weight=1.2, step=1)
    # AHP：主网 0.15（线上默认），时钟环与读出子网 0（不自熄）
    net.set_ahp(0.15, 15)
    if with_clock:
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                       allow_out_to=[READOUT, PHASE_OUT] if allow else None)
        net.set_subnet([READOUT, PHASE_OUT], "readout", ahp_u=0.0)
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _run_window(net, inputs=(), strength=2.0):
    """跑一个推理窗口（一次 step_with_learning），返回逐 tick 放电表 + rest 读数。"""
    t0 = int(net.time)
    log = net._sustained_fire_log
    assert len(log) < net.SUSTAINED_LOG_CAP, "雪崩日志被裁剪，切片不可靠"
    log0 = len(log)
    net.step_with_learning(list(inputs), strength)
    t1 = int(net.time)
    fires = {}
    for t, nid in log[log0:]:
        fires.setdefault(int(t), []).append(int(nid))
    return {"t0": t0, "t1": t1, "fires": fires,
            "rest": dict(net._last_rest_info)}


def _ticks_of(wins, ids):
    """跨窗口的放电 tick 列表（升序）。"""
    ids = set(ids)
    out = []
    for w in wins:
        for t in sorted(w["fires"]):
            if ids & set(w["fires"][t]):
                out.append(t)
    return out


def _settle_ticks(w):
    """本窗沉降段占用的 tick 区间 (t0, t0 + settle_ticks]。"""
    t0 = int(w["t0"])
    return range(t0 + 1, t0 + 1 + int(w["rest"].get("settle_ticks", 0)))


def _fired_in_settle(wins, nid):
    out = []
    for w in wins:
        for t in _settle_ticks(w):
            if nid in w["fires"].get(t, ()):
                out.append(t)
    return out


def _ring_cadence_ok(wins):
    """环逐拍轮转：相邻两次环放电 tick 差 1、id 为 +1 mod 3。"""
    ev = [(t, nid) for w in wins for t in sorted(w["fires"])
          for nid in w["fires"][t] if nid in RING]
    assert ev, "环没有放电"
    return all(b[0] - a[0] == 1 and b[1] == (a[1] + 1) % 3
               for a, b in zip(ev, ev[1:]))


def _seq(net, n_windows=3, inputs_first=(INP, SEED)):
    """若干窗口的放电序列（供「标志常开但 P 为空」的等价性对照）。"""
    wins = [_run_window(net, inputs_first)]
    wins += [_run_window(net, (INP,)) for _ in range(n_windows - 1)]
    return [tuple(sorted((t, tuple(sorted(v))) for t, v in w["fires"].items()))
            for w in wins]


# ── 1. 无 persist 子网：新机制惰性 ───────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_no_subnet_mechanism_inert(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls, with_clock=False)
    assert net.subnet_out_allow == {}
    assert net.subnet_rest == {} and net.subnet_ahp == {}
    assert net._persist_ids() == frozenset()
    assert net._suppress_clock_out is False

    # (1) 沉降期照常投递在途事件（无 P → 一条都不丢）
    assert net.disconnect(INP, MID) is True      # 让 INP 只连 SINK（阈值 10，只收不放）
    net.connect(INP, SINK, weight=2.0, step=1)
    net.inject_input(INP, 2.0)
    net.step()                                   # INP 放电 → 事件 arrive = 2
    assert net.time == 1
    res = net.settle_to_rest(5, 0.01)
    assert res["ticks"] == 5 and res["quiescent"] is False
    # SINK 在沉降第 1 拍收到 2.0：2.0 × (decay 0.95 × leak 0.8)^5
    expect = 2.0 * (0.95 * 0.8) ** 5
    assert float(net.neurons[SINK].membrane) == pytest.approx(expect, rel=1e-4)
    assert net._suppress_clock_out is False      # 沉降结束标志复位

    # (2) 存档不写 subnet_out_allow 键
    d = net.to_dict()
    assert "subnet_out_allow" not in d
    assert "subnet_rest" not in d and "subnet_ahp" not in d
    assert cls.from_dict(d).subnet_out_allow == {}

    # (3) 标志常开但 P 为空 → 放电序列与标志常关逐位一致
    a = _build(cls, with_clock=False)
    seq_a = _seq(a)
    b = _build(cls, with_clock=False)
    b._suppress_clock_out = True                 # 手动常开：P 为空 → 掩码为空
    seq_b = _seq(b)
    assert seq_a == seq_b
    # 窗口 2 起确实走了沉降（否则对照无意义）
    assert a._last_rest_info.get("settle_ticks", 0) > 0


# ── 2. 时钟读出（case A）+ 相位选择性读出（case B）──────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_clock_readout_phase_follows_ring(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)

    wins = [_run_window(net, [INP, SEED])]
    wins += [_run_window(net, [INP]) for _ in range(5)]

    # 每窗 relax 沉降、无兜底强清；窗口 2 起真的沉降了
    for k, w in enumerate(wins):
        r = w["rest"]
        assert r["mode"] == "relax"
        assert r["fallback_reset"] is False
        assert r.get("persist_neurons") == 3
        if k == 0:
            assert r["settle_ticks"] == 0
        else:
            assert r["settle_ticks"] > 0
    # 时钟环：逐拍轮转、周期 3（沉降期也在走）
    assert _ring_cadence_ok(wins)
    r0, r1 = _ticks_of(wins, (0,)), _ticks_of(wins, (1,))
    assert all(b - a == 3 for a, b in zip(r0, r0[1:]))
    assert all(b - a == 3 for a, b in zip(r1, r1[1:]))
    assert abs(len(r0) - len(r1)) <= 1
    assert abs(len(r0) - len(_ticks_of(wins, (2,)))) <= 1

    # (A) readout：只在「环 0 上一拍放电」的 tick 放电，且沉降期完全不被扰动
    ro = _ticks_of(wins, (READOUT,))
    assert ro, "readout 从未放电"
    assert _fired_in_settle(wins, READOUT) == []
    for t in ro:
        assert (t - 1) in r0, "readout 在 t=%d 放电，但环 0 未在 t-1 放电" % t
    # 期望：窗口内「环 0 上一拍放电」的 tick，但沉降段（t0, t0+settle] 到达的事件
    # 按设计被丢弃 → 沉降拍不可能放电；窗口内其余该放的必须一个不少
    for w in wins:
        t_s = w["t0"] + int(w["rest"].get("settle_ticks", 0))
        exp = {t for t in range(t_s + 1, w["t1"] + 1) if (t - 1) in r0}
        got = {t for t in ro if w["t0"] < t <= w["t1"]}
        assert got == exp, (w["t0"], w["t1"], sorted(got), sorted(exp))
    assert len(ro) == sum(len({t for t in range(w["t0"] + int(w["rest"].get("settle_ticks", 0)) + 1,
                               w["t1"] + 1) if (t - 1) in r0}) for w in wins)

    # (B) 相位选择性 readout：只在「环 0 的 t-2 拍 + 环 1 的 t-1 拍」同拍重合时放电
    po = _ticks_of(wins, (PHASE_OUT,))
    assert po, "相位读出从未放电"
    assert _fired_in_settle(wins, PHASE_OUT) == []
    for t in po:
        assert (t - 2) in r0 and (t - 1) in r1, \
            "相位读出在 t=%d 放电，但 0@t-2=%s 1@t-1=%s" % (t, (t - 2) in r0, (t - 1) in r1)
    for w in wins:
        t_s = w["t0"] + int(w["rest"].get("settle_ticks", 0))
        exp = {t for t in range(t_s + 1, w["t1"] + 1)
               if (t - 2) in r0 and (t - 1) in r1}
        got = {t for t in po if w["t0"] < t <= w["t1"]}
        assert got == exp, (w["t0"], w["t1"], sorted(got), sorted(exp))


@pytest.mark.parametrize("cls,runtime", CASES)
def test_phase_readout_single_edge_is_silent(cls, runtime, monkeypatch):
    """单边对照：断开 1→5 后相位读出（阈值 1.5）应完全静默（残值不累加）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert net.disconnect(1, PHASE_OUT) is True
    net.reset_stp()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    wins = [_run_window(net, [INP, SEED])]
    wins += [_run_window(net, [INP]) for _ in range(5)]
    assert _ticks_of(wins, (PHASE_OUT,)) == []
    # 环仍在走（对照不是"网络死了"）
    assert _ring_cadence_ok(wins)
    assert len(_ticks_of(wins, (0,))) >= 15


@pytest.mark.parametrize("cls,runtime", CASES)
def test_without_suppression_settle_disturbs_readout(cls, runtime, monkeypatch):
    """对照：沉降不置标志（旧语义）时 readout 会在沉降拍被扰动。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)

    def _plain_settle(self, max_ticks=None, eps=None):
        max_ticks = self.max_rest_ticks if max_ticks is None else int(max_ticks)
        eps = self.rest_eps if eps is None else float(eps)
        leak = float(getattr(self, "rest_leak", 1.0) or 1.0)
        ok, info = self.is_quiescent(eps)
        ticks = 0
        while not ok and ticks < max_ticks:
            self.step()
            if leak < 1.0:
                self._scale_membranes(leak)
            ticks += 1
            ok, info = self.is_quiescent(eps)
        out = dict(info)
        out.update({"ticks": ticks, "quiescent": bool(ok)})
        return out

    monkeypatch.setattr(net, "settle_to_rest", types.MethodType(_plain_settle, net))
    wins = [_run_window(net, [INP, SEED])]
    wins += [_run_window(net, [INP]) for _ in range(5)]
    assert len(_fired_in_settle(wins, READOUT)) >= 1
    assert len(_fired_in_settle(wins, PHASE_OUT)) >= 1


# ── 3. 越权边：ValueError 且原子 ──────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_persist_out_edge_requires_allow(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls, with_clock=False)
    assert net.subnet_out_allow == {}

    def _snapshot():
        return (dict(net.subnet_rest), dict(net.subnet_ahp), dict(net.subnet_out_allow),
                [n.subnet for n in net.neurons],
                [n.ahp_u for n in net.neurons],
                net._persist_ids())

    snap0 = _snapshot()
    # (1) 不列 allow：两条时钟出边都越权
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    assert _snapshot() == snap0
    # (2) 只列一部分目标：仍越权（PHASE_OUT 不在白名单）
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                       allow_out_to=[READOUT])
    assert _snapshot() == snap0
    # (3) 白名单含非法值 → ValueError，同样不留半成品
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                       allow_out_to=["not-an-id"])
    assert _snapshot() == snap0
    # (4) 全列 → 成功；再划其它子网（无 rest_mode）不影响时钟白名单
    r = net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                       allow_out_to=[READOUT, PHASE_OUT])
    assert r["allow_out_to"] == [READOUT, PHASE_OUT]
    assert r["persist_neurons"] == 3
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)
    r2 = net.set_subnet([READOUT, PHASE_OUT], "readout", ahp_u=0.0)
    assert r2["allow_out_to"] == [] and r2["persist_neurons"] == 3
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    # (5) 已有合法白名单后再以「不带 allow」重划 → 报错且白名单不变
    snap1 = _snapshot()
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    assert _snapshot() == snap1
    # (6) 白名单里指向 P 内部的边也永远允许；非 persist 子网不触发校验
    assert net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                          allow_out_to=[READOUT, PHASE_OUT, 0]).get("persist_neurons") == 3


# ── 4. 持久化：subnet_out_allow 往返 ─────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_allow_out_persisted_roundtrip(cls, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_BIN", "")            # 强制走 JSON 存档
    monkeypatch.setenv("BRAIN_SNN_MODE", "vectorized" if cls is SNNVectorized else "")
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")

    net = _build(cls)
    _run_window(net, [INP, SEED])
    d = net.to_dict()
    assert d["subnet_rest"] == {"clock": "persist"}
    assert d["subnet_ahp"]["clock"] == 0.0
    assert d["subnet_out_allow"] == {"clock": [READOUT, PHASE_OUT]}
    nd = {x["id"]: x for x in d["neurons"]}
    assert all(nd[i].get("subnet") == "clock" for i in RING)
    assert nd[READOUT].get("subnet") == "readout" and nd[PHASE_OUT].get("subnet") == "readout"

    net2 = cls.from_dict(d)
    assert net2.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net2.subnet_rest == {"clock": "persist"}
    assert net2._persist_ids() == frozenset(RING)
    assert net2._persist_ids_cache == frozenset(RING)

    # 隔离语义仍在：沉降不污染 readout、readout 仍按环相位放电
    _tune(net2)
    net2.stp_u_dep = 0.0
    net2.stp_u_fac = 0.0
    net2._sync_stp_params_to_edges()
    if hasattr(net2, "invalidate_cache"):
        net2.invalidate_cache(rebuild=True)
    net2.reset_stp()
    wins = [_run_window(net2, [INP, SEED])]
    wins += [_run_window(net2, [INP]) for _ in range(2)]
    for w in wins[1:]:
        assert w["rest"]["fallback_reset"] is False
        assert w["rest"]["settle_ticks"] > 0
    r0 = _ticks_of(wins, (0,))
    ro = _ticks_of(wins, (READOUT,))
    po = _ticks_of(wins, (PHASE_OUT,))
    assert ro and po
    assert all((t - 1) in r0 for t in ro)
    assert all((t - 2) in r0 for t in po)
    assert _fired_in_settle(wins, READOUT) == []
    assert _fired_in_settle(wins, PHASE_OUT) == []

    # 文件存档 → load_snn
    path = str(tmp_path / "clock_readout.json")
    assert net.save(path, force_json=True) is True
    with open(path, "r", encoding="utf-8") as f:
        blob = json.load(f)
    assert blob["subnet_out_allow"] == {"clock": [READOUT, PHASE_OUT]}
    net3 = load_snn(path)
    assert net3 is not None and isinstance(net3, cls)
    assert net3.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net3._persist_ids() == frozenset(RING)
    assert net3.neurons[READOUT].ahp_u == 0.0        # 读出子网 AHP 覆盖仍在
    assert net3.neurons[INP].ahp_u == pytest.approx(net3.ahp_u)

    # 旧存档（无 subnet_out_allow 键）→ 空 dict；读边事件仍按 P 静音（安全）
    d_old = net.to_dict()
    d_old.pop("subnet_out_allow")
    net4 = cls.from_dict(d_old)
    assert net4.subnet_out_allow == {}
    assert net4._persist_ids() == frozenset(RING)


# ── 5. reset_stp 豁免只限 P 内部边（读出边按普通边重置）──────

@pytest.mark.parametrize("cls", CLASSES)
def test_reset_stp_keeps_internal_only_objects(cls, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    net.stp_u_dep = 0.25
    net.stp_u_fac = 0.12
    net._sync_stp_params_to_edges()
    _run_window(net, [INP, SEED])
    ring_conns = [net.out_edges[a][b] for a, b in ((0, 1), (1, 2), (2, 0))]
    out_conns = [net.out_edges[0][READOUT], net.out_edges[0][PHASE_OUT],
                 net.out_edges[1][PHASE_OUT]]
    for c in ring_conns + out_conns:
        assert c.st_dep > 0.0 and c.st_fac > 0.0 and c.st_last_fire >= 0
    snap = [(c.st_dep, c.st_fac, c.st_last_fire) for c in ring_conns]
    net.reset_stp()
    for c, s in zip(ring_conns, snap):
        assert (c.st_dep, c.st_fac, c.st_last_fire) == s       # P 内部边豁免
    for c in out_conns:
        assert c.st_dep == 0.0 and c.st_fac == 0.0 and c.st_last_fire == -1


def test_reset_stp_keeps_internal_only_view(monkeypatch):
    """边视图数组路径（BRAIN_SNN_RUNTIME=view）：P 内部边保留、读出边清零。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "view")
    net = _build(SNNVectorized)
    net.stp_u_dep = 0.25
    net.stp_u_fac = 0.12
    net._sync_stp_params_to_edges()
    _run_window(net, [INP, SEED])
    v = net._edge_view
    assert v is not None
    pos = {(int(s), int(t)): i for i, (s, t) in enumerate(zip(v.src_sorted, v.tgt))}
    ring_pos = [pos[(0, 1)], pos[(1, 2)], pos[(2, 0)]]
    out_pos = [pos[(0, READOUT)], pos[(0, PHASE_OUT)], pos[(1, PHASE_OUT)]]
    for p in ring_pos + out_pos:
        assert v.st_dep[p] > 0.0 and v.st_fac[p] > 0.0 and v.st_last[p] >= 0
    snap = [(float(v.st_dep[p]), float(v.st_fac[p]), int(v.st_last[p])) for p in ring_pos]
    net.reset_stp()
    for p, s in zip(ring_pos, snap):
        assert (float(v.st_dep[p]), float(v.st_fac[p]), int(v.st_last[p])) == s
    for p in out_pos:
        assert float(v.st_dep[p]) == 0.0
        assert float(v.st_fac[p]) == 0.0
        assert int(v.st_last[p]) == -1
