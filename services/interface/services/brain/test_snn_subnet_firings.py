# -*- coding: utf-8 -*-
"""声明式触发 firings 单测（2026-12-31）。

背景：线上影子时钟 [22234,22235] 从没放过电（无种子）→ 时钟不响、影子统计
为空。clock-seed 离线实验的结论：种子只能「首窗 / 静默时踢一次」——每窗都踢
会把节拍打乱（窗长不是周期整数倍）。于是把「往哪个神经元注多少强度、什么
条件下注」声明进配置 ``firings``，运行期由 region 在每次开窗前决定：

    SNN.step_with_learning(..., triggers={nid: strength})
      → 注入发生在 _prepare_rest() 沉降之后（relax 沉降不会把种子漏掉）

覆盖：
 1. schema：firings 结构 / 取值 / 未知字段 / 引用不存在的神经元
 2. normalize：默认值补齐、neurons 排序去重、未声明 firings 时结果不含该键
 3. apply / validate：firings 回传、strict 原子（有错什么都不落地）、幂等
 4. SNN.step_with_learning(triggers=...)：静默沉降后注入、gain=1.0、
    triggers=None 零变化、非法输入忽略、_last_triggers 记录
 5. region 判定逻辑（__new__ 轻量桩）：max_total / every_n / if_quiet 跳过
    原因与计数、无 firings → {}、_firings_quiet 无 P 时退回 is_quiescent
 6. 端到端（时钟环 + 种子边 + 读出 + 影子）：首窗踢一次 → 之后各窗时钟
    自由连续、读出相位恒定、影子只记账不放电；不踢 → 时钟全程静默
 7. status()["subnet_config"] 带 firings / firing_state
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
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402
from services.brain import snn_subnet_config as cfgmod  # noqa: E402
from services.brain.snn_subnet_config import (  # noqa: E402
    apply_subnet_config, validate_subnet_config, load_subnet_config,
    _normalize, FIRING_DEFAULTS,
)
from test_snn_clock_readout import (  # noqa: E402
    CASES, RING, SEED, READOUT, PHASE_OUT, INP, N_NEURONS,
    _build, _ticks_of, _tune,
)

SHADOW_ENV = "BRAIN_SNN_SUBNET_SHADOW"


# ── helper ──────────────────────────────────────────────────

def _cfg(firings, subnets=None, neurons=None, edges=None):
    c = {"version": 1, "subnets": subnets or []}
    if neurons is not None:
        c["neurons"] = neurons
    if edges is not None:
        c["edges"] = edges
    if firings is not None:
        c["firings"] = firings
    return c


def _win(net, inputs=(), strength=2.0, triggers=None):
    """跑一窗，返回逐 tick 放电表（与 test_snn_clock_readout._run_window 同口径）。"""
    t0 = int(net.time)
    log = net._sustained_fire_log
    assert len(log) < net.SUSTAINED_LOG_CAP, "雪崩日志被裁剪，切片不可靠"
    log0 = len(log)
    net.step_with_learning(list(inputs), strength, triggers=triggers)
    t1 = int(net.time)
    fires = {}
    for t, nid in log[log0:]:
        fires.setdefault(int(t), []).append(int(nid))
    return {"t0": t0, "t1": t1, "fires": fires,
            "rest": dict(net._last_rest_info)}


def _light_region(net, firings=None):
    """轻量构造 SNNRegion（不加载生产网络）：只挂 firings 判定要用的桩。"""
    from services.brain.snn_region import SNNRegion
    r = SNNRegion.__new__(SNNRegion)
    r.snn = net
    r._stats = {}
    r._firings_state = []
    r._subnet_config_info = {"firings": list(firings or [])}
    r.save_path = "x"
    r.health = lambda: {}
    r._readiness_cached = lambda: {}
    r._emergence_cached = lambda: {}
    r._last_activity_trace_public = lambda: {}
    r._sensory_stream_public = lambda: {}
    r.plan_attractor = types.SimpleNamespace(status=lambda: {})
    return r


def _fires_in(w, nid):
    return sum(1 for t in w["fires"] if nid in w["fires"][t])


# ── 1. schema / normalize / validate / apply ────────────────

def _small_net(cls=SNN):
    """5 个神经元的空网：0..2 EXC、3 INPUT、4 EXC（全部显式登记）。"""
    net = cls(5)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    for i in range(5):
        net.add_neuron(i, NeuronType.INPUT if i == 3 else NeuronType.EXCITATORY)
    return net


def test_schema_errors_for_firings():
    net = _small_net()
    ok = _cfg([{"neurons": [3], "strength": 2.0}])
    assert validate_subnet_config(net, ok) == []

    # 未知字段
    errs = validate_subnet_config(net, _cfg([{"neurons": [3], "strength": 2.0,
                                               "bogus": 1}]))
    assert any("firings[0]: 未知字段" in e for e in errs)
    # neurons 为空 / 非整数 / 负数
    assert any("非空" in e for e in validate_subnet_config(net, _cfg([{"neurons": []}])))
    assert any("非负整数" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3, -1]}])))
    assert any("非负整数" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3, "x"]}])))
    assert any("非空" in e for e in validate_subnet_config(net, _cfg([{"strength": 1.0}])))
    # 取值
    assert any("strength" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3], "strength": 0.0}])))
    assert any("every_n" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3], "every_n": -1}])))
    assert any("max_total" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3], "max_total": -2}])))
    assert any("if_quiet" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3], "if_quiet": 1}])))
    assert any("quiet_ticks" in e for e in validate_subnet_config(
        net, _cfg([{"neurons": [3], "quiet_ticks": 0}])))
    # firings 必须是列表
    assert any("firings 必须是对象列表" in e for e in validate_subnet_config(
        net, _cfg({"neurons": [3]})))
    # 引用不存在的神经元
    errs = validate_subnet_config(net, _cfg([{"neurons": [3, 99]}]))
    assert any("firings[0]" in e and "99" in e for e in errs)


def test_firings_refer_to_declared_neuron_ok():
    """firings 引用的神经元可以来自本次声明的 neurons（虚拟拓扑内）。"""
    net = _small_net()
    cfg = _cfg([{"neurons": [9]}],
               neurons=[{"id": 9, "type": "input"}])
    assert validate_subnet_config(net, cfg) == []
    res = apply_subnet_config(net, cfg)
    assert res["errors"] == [] and res["neurons_created"] == [9]
    assert res["firings"][0]["neurons"] == [9]


def test_normalize_defaults_and_key_absent():
    cfg = _cfg([{"neurons": [5, 3, 5]}])
    norm = _normalize(cfg)
    assert norm["firings"] == [{
        "neurons": [3, 5],
        "strength": FIRING_DEFAULTS["strength"],
        "every_n": FIRING_DEFAULTS["every_n"],
        "max_total": FIRING_DEFAULTS["max_total"],
        "if_quiet": FIRING_DEFAULTS["if_quiet"],
        "quiet_ticks": FIRING_DEFAULTS["quiet_ticks"],
    }]
    # 显式 null 视同缺省
    norm2 = _normalize(_cfg([{"neurons": [3], "strength": None, "every_n": None}]))
    assert norm2["firings"][0]["strength"] == 2.0 and norm2["firings"][0]["every_n"] == 0
    # 未声明 firings → 规范化结果不含该键（与扩展前逐位一致）
    assert "firings" not in _normalize(_cfg(None))
    # load 走同一规范化
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "x.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(_cfg([{"neurons": [3], "if_quiet": True, "max_total": 1}]), f)
        got = load_subnet_config(p)
        assert got["firings"][0]["if_quiet"] is True
        assert got["firings"][0]["max_total"] == 1


def test_apply_evolves_existing_persist_subnet_with_new_readout_edge():
    """线上形态回归：旧 persist 子网已落盘（allow_out_to=[]、无出边），
    新配置补「读出边 + 白名单 + 非 persist 读出子网」→ strict 应用必须成功。

    历史 bug：先应用非 persist 子网时，set_subnet 扫「全部 P」的出边，旧 P 的
    白名单还没被本次配置更新 → 误报「persist 子网有越权出边」。
    """
    net = _small_net()
    r0 = apply_subnet_config(net, _cfg(None, subnets=[
        {"name": "clock", "neurons": [0, 1], "rest_mode": "persist", "ahp_u": 0.0}]))
    assert r0["errors"] == [] and r0["applied"] == ["clock"]
    assert net.subnet_out_allow.get("clock", frozenset()) == frozenset()
    cfg = _cfg(None,
               edges=[{"src": 0, "tgt": 2, "weight": 1.2, "step": 1}],
               subnets=[{"name": "clock", "neurons": [0, 1], "rest_mode": "persist",
                         "ahp_u": 0.0, "allow_out_to": [2]},
                        {"name": "readout", "neurons": [2], "rest_mode": None,
                         "ahp_u": 0.0}])
    r1 = apply_subnet_config(net, cfg, strict=True)
    assert r1["errors"] == [] and r1["applied"] == ["clock", "readout"]
    assert r1["edges_created"] == [[0, 2]]
    assert net.subnet_out_allow["clock"] == frozenset({2})
    assert net.neurons[2].subnet == "readout"
    r2 = apply_subnet_config(net, cfg, strict=True)      # 幂等
    assert r2["errors"] == [] and r2["edges_existing"] == 1


def test_apply_strict_atomic_with_bad_firing():
    net = _small_net()
    cfg = _cfg([{"neurons": [77]}],
               neurons=[{"id": 9, "type": "input"}],
               edges=[{"src": 9, "tgt": 0, "weight": 1.2, "step": 1}],
               subnets=[{"name": "s", "neurons": [0, 1], "rest_mode": "persist",
                         "allow_out_to": [9]}])
    res = apply_subnet_config(net, cfg, strict=True)
    assert res["errors"] and res["applied"] == []
    assert len(net.neurons) == 5 and not (net.out_edges.get(9) or {})
    assert net.subnet_rest == {} and net.subnet_out_allow == {}


def test_apply_returns_firings_and_is_idempotent():
    net = _small_net()
    f = [{"neurons": [3], "strength": 2.0, "if_quiet": True, "quiet_ticks": 20,
          "max_total": 1}]
    cfg = _cfg(f, neurons=[{"id": 9, "type": "input"}],
               edges=[{"src": 9, "tgt": 0, "weight": 1.2, "step": 1}],
               subnets=[{"name": "s", "neurons": [0, 1], "rest_mode": "persist",
                         "allow_out_to": [9]}])
    r1 = apply_subnet_config(net, cfg)
    assert r1["errors"] == [] and r1["applied"] == ["s"]
    assert r1["neurons_created"] == [9]
    assert r1["edges_created"] == [[9, 0]]
    assert r1["firings"] == [{
        "neurons": [3], "strength": 2.0, "every_n": 0, "max_total": 1,
        "if_quiet": True, "quiet_ticks": 20}]
    r2 = apply_subnet_config(net, cfg)
    assert r2["errors"] == [] and r2["neurons_created"] == []
    assert r2["edges_created"] == [] and r2["edges_existing"] == 1
    assert r2["firings"] == r1["firings"]
    # 旧配置（无 firings 键）→ 回传空列表
    r3 = apply_subnet_config(net, _cfg(None, subnets=[
        {"name": "s", "neurons": [0, 1], "rest_mode": "persist",
         "allow_out_to": [9]}]))
    assert r3["errors"] == [] and r3["firings"] == []


# ── 2. SNN.step_with_learning(triggers=...) ─────────────────

@pytest.mark.parametrize("cls", [SNN, SNNVectorized])
@pytest.mark.parametrize("rest_mode", ["relax", "reset"])
def test_triggers_injected_after_rest(cls, rest_mode):
    """种子在静默沉降之后注入：relax 与 reset 下同样能放电（不被漏电吃掉）。"""
    net = cls(6)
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
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    net.set_ahp(0.0, 15)
    for i in range(6):
        net.add_neuron(i, NeuronType.INPUT if i == 0 else NeuronType.EXCITATORY)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.neurons[0].gain = 3.0            # 触发后应被复位为 1.0
    w = _win(net, inputs=(), triggers={0: 2.0})
    fired = {nid for t in w["fires"] for nid in w["fires"][t]}
    assert 0 in fired and 1 in fired and 2 in fired
    assert net.neurons[0].gain == 1.0
    assert net._last_triggers == {0: 2.0}
    # 下一窗不再触发 → 不放电（证明上一窗的放电来自 triggers 而非残留）
    w2 = _win(net, inputs=(), triggers=None)
    assert not any(w2["fires"].values())
    assert net._last_triggers == {}


@pytest.mark.parametrize("cls", [SNN, SNNVectorized])
def test_triggers_none_and_invalid_are_noop(cls):
    net = cls(6)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0
    net._exploration_rate = 0.0
    net.rest_mode = "relax"
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    net.set_ahp(0.0, 15)
    for i in range(6):
        net.add_neuron(i, NeuronType.INPUT if i == 0 else NeuronType.EXCITATORY)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    w = _win(net, inputs=(), triggers=None)
    assert not any(w["fires"].values())
    # 越界 / 非正 / 非法键：全部忽略，不抛异常
    w2 = _win(net, inputs=(), triggers={-1: 2.0, 9999: 2.0, 0: 0.0, 1: -1.0,
                                        "x": 1.0})
    assert not any(w2["fires"].values())
    assert net._last_triggers == {}


# ── 3. region 判定逻辑（轻量桩）─────────────────────────────

def _build_clock_net(cls):
    return _build(cls, rest_mode="relax")


@pytest.mark.parametrize("cls,runtime", CASES)
def test_region_collect_firings_semantics(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_clock_net(cls)
    r0 = _light_region(net, firings=[])
    assert r0._collect_firings() == {}
    assert "subnet_trigger" not in r0._stats

    # if_quiet=True：首窗（时钟从未放电）踢一次；之后时钟在响 → not_quiet
    f = [{"neurons": [SEED], "strength": 2.0, "every_n": 0, "max_total": 0,
          "if_quiet": True, "quiet_ticks": 12}]
    reg = _light_region(net, firings=f)
    assert reg._collect_firings() == {SEED: 2.0}
    _win(net, inputs=(), triggers={SEED: 2.0})
    got = [reg._collect_firings() for _ in range(5)]
    assert got == [{}] * 5
    st = reg._subnet_config_info["firing_state"][0]
    assert st["window"] == 6 and st["fired"] == 1
    assert st["last_skip"] == "not_quiet"
    tr = reg._stats["subnet_trigger"]
    assert tr["windows"] == 6 and tr["triggers"] == 1 and tr["kicks"] == 1
    assert tr["skipped"] == 5 and tr["last_skip"] == "not_quiet"
    assert st["last_fire_snn_time"] == 0       # 触发发生在首窗开窗前（time=0）
    # 触发窗口：首窗后 last_fire_window == 1
    assert st["last_fire_window"] == 1
    json.dumps(reg._subnet_config_info["firing_state"], ensure_ascii=False)


def test_region_every_n_and_max_total(monkeypatch):
    net = _build_clock_net(SNN)
    f = [{"neurons": [SEED], "strength": 2.0, "every_n": 3, "max_total": 0,
          "if_quiet": False, "quiet_ticks": 20}]
    reg = _light_region(net, firings=f)
    # 每 3 窗踢一次：窗 1, 4, 7
    kicks = [reg._collect_firings() for _ in range(9)]
    assert [bool(k) for k in kicks] == [True, False, False, True, False, False,
                                        True, False, False]
    assert reg._subnet_config_info["firing_state"][0]["fired"] == 3

    # max_total=2：踢满 2 次后永久跳过
    f2 = [{"neurons": [SEED], "strength": 2.0, "every_n": 0, "max_total": 2,
           "if_quiet": False, "quiet_ticks": 20}]
    reg2 = _light_region(net, firings=f2)
    kicks2 = [reg2._collect_firings() for _ in range(5)]
    assert [bool(k) for k in kicks2] == [True, True, False, False, False]
    st = reg2._subnet_config_info["firing_state"][0]
    assert st["fired"] == 2 and st["last_skip"] == "max_total"

    # 同一神经元被两条命中 → 强度相加；不同神经元各按自己强度
    f3 = [{"neurons": [SEED, 1], "strength": 2.0},
          {"neurons": [SEED], "strength": 0.5}]
    reg3 = _light_region(net, firings=f3)
    assert reg3._collect_firings() == {SEED: 2.5, 1: 2.0}
    assert reg3._stats["subnet_trigger"]["kicks"] == 2


def test_region_firings_quiet_fallback_without_persist(monkeypatch):
    """没有 persist 子网时 if_quiet 退回全网 is_quiescent()。"""
    net2 = _small_net(SNN)
    net2.rest_mode = "relax"
    net2.rest_eps = 0.01
    net2.rest_leak = 0.8
    net2.max_rest_ticks = 60
    net2.early_stop_stable_n = 0
    net2._exploration_rate = 0.0
    net2.stp_u_dep = 0.0
    net2.stp_u_fac = 0.0
    net2.set_ahp(0.0, 15)
    if hasattr(net2, "invalidate_cache"):
        net2.invalidate_cache(rebuild=True)
    assert net2._persist_ids() == frozenset()
    reg = _light_region(net2)
    assert reg._firings_quiet(20) is True          # 全静默 → 静默
    _win(net2, inputs=(3,), triggers=None)         # 3 号未接线：主网仍静默
    assert reg._firings_quiet(20) is True
    # 3→4 接上高阈值 4 号：窗口末留残余膜电位 → 不静默
    net2.neurons[4].threshold = 10.0
    net2.connect(3, 4, weight=2.0, step=1)
    if hasattr(net2, "invalidate_cache"):
        net2.invalidate_cache(rebuild=True)
    _win(net2, inputs=(3,), triggers=None)
    assert reg._firings_quiet(20) is False


# ── 4. 端到端：种子一次 → 时钟跨窗连续、读出相位恒定 ─────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_end_to_end_seed_once_clock_free_runs(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_clock_net(cls)
    assert net.set_shadow_mode(True) is True
    f = [{"neurons": [SEED], "strength": 2.0, "every_n": 0, "max_total": 0,
          "if_quiet": True, "quiet_ticks": 12}]
    reg = _light_region(net, firings=f)
    wins, kicks = [], []
    for _ in range(6):
        trg = reg._collect_firings()
        kicks.append(bool(trg))
        wins.append(_win(net, inputs=(), triggers=trg or None))
        reg._record_rest_stats()
    assert kicks == [True] + [False] * 5
    # 时钟跨窗连续：每窗都放电；影子下读出神经元全程不放电
    for w in wins:
        assert _fires_in(w, RING[0]) > 0
        assert _fires_in(w, READOUT) == 0
        assert w["rest"].get("fallback_reset", False) is False
    # 时钟节拍：相邻事件间隔恒 1、周期 3（逐 tick 轮转）
    ticks = _ticks_of(wins, RING)
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert gaps and set(gaps) == {1}
    assert all((b - a) == 1 for a, b in zip(ticks, ticks[1:]))
    # 影子统计：只记账不放电、周期 3、相位只有 {1,2}
    # （读出 A 0→4 step1 → 相位 1；相位读出 B 0→5 step2 → 2、1→5 step1 → 1）
    ss = net.shadow_stats()["subnets"]["clock"]
    assert ss["events_dropped"] > 0
    assert ss["readout_fires"] == 0
    assert ss["clock_period"] == 3 and ss["rotating"] is True
    assert set(ss["phase_hist"].keys()) == {"1", "2"}
    assert all(int(v) > 0 for v in ss["phase_hist"].values())
    # region 侧累计
    st = reg._stats
    assert st["shadow_readout_fires"] == 0
    assert st["shadow_events_dropped"] == ss["events_dropped"]
    assert st["shadow_clock_period_ok_windows"] >= 5


@pytest.mark.parametrize("cls,runtime", CASES)
def test_two_node_clock_period_across_windows(cls, runtime, monkeypatch):
    """真实网形态：2 节点环（step=5 → 每节点周期 10、事件间隔 5）、窗长 10。

    同窗内每个 P 神经元只放一次 → 窗内样本为空；跨窗样本（同一神经元上次放电）
    补上后 `clock_period == 10`、`clock_cadence == 5`、相位恒 1、`period_ok_windows`
    逐窗累计（影子只记账不放电）。
    """
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = cls(8)
    _tune(net, "relax")
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    net.add_neuron(0, NeuronType.EXCITATORY)
    net.add_neuron(1, NeuronType.EXCITATORY)
    net.add_neuron(2, NeuronType.INPUT)
    net.add_neuron(3, NeuronType.EXCITATORY)
    net.connect(2, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.0, step=5)
    net.connect(1, 0, weight=1.0, step=5)
    net.connect(0, 3, weight=1.2, step=1)
    net.set_ahp(0.15, 15)
    net.set_subnet([0, 1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[3])
    net.set_subnet([3], "readout", ahp_u=0.0)
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    net.set_shadow_mode(True)
    wins = [_win(net, inputs=(), triggers={2: 2.0} if k == 0 else None)
            for k in range(6)]
    for k, w in enumerate(wins):
        # 首窗：种子 tick1 → 0 tick2 → 1 tick7（各 1 次）；之后每窗各 1 次
        assert _fires_in(w, 0) == 1 and _fires_in(w, 1) == 1, (k, w["fires"])
        assert _fires_in(w, 3) == 0
    ss = net.shadow_stats()["subnets"]["clock"]
    assert ss["clock_period"] == 10
    assert ss["clock_cadence"] == 5
    assert ss["rotating"] is False
    assert ss["period_ok_windows"] >= 5
    assert ss["readout_fires"] == 0
    assert ss["events_dropped"] == 6
    assert list(ss["phase_hist"].keys()) == ["1"]


@pytest.mark.parametrize("cls", [SNN, SNNVectorized])
def test_end_to_end_no_firing_clock_silent(cls, monkeypatch):
    """不踢种子 → 时钟全程静默（证明「种子是必需的」）。"""
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    net = _build_clock_net(cls)
    reg = _light_region(net, firings=[])
    for _ in range(3):
        assert reg._collect_firings() == {}
        w = _win(net, inputs=())
        assert _fires_in(w, RING[0]) == 0
    assert net.shadow_stats()["subnets"] == {} or \
        net.shadow_stats()["subnets"]["clock"]["events_dropped"] == 0


# ── 5. status()["subnet_config"] 带 firings / firing_state ──

def test_status_includes_firings_and_state(monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    net = _build_clock_net(SNN)
    f = [{"neurons": [SEED], "strength": 2.0, "every_n": 0, "max_total": 1,
          "if_quiet": True, "quiet_ticks": 12}]
    reg = _light_region(net, firings=f)
    reg._collect_firings()
    st = reg.status()
    sc = st["subnet_config"]
    assert sc["firings"] == f
    assert sc["firing_state"][0]["fired"] == 1
    assert sc["firing_state"][0]["window"] == 1
    assert st["stats"]["subnet_trigger"]["triggers"] == 1
    json.dumps(sc, ensure_ascii=False)
