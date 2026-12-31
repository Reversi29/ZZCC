# -*- coding: utf-8 -*-
"""子网影子观测模式（subnet shadow）单测（2026-12-31）。

机制：persist 子网（P，时钟）默认不得有指向子网外的出边；`allow_out_to` 里
列出的目标是「专用读出边」的落点。默认语义下这些读出边只在沉降期静音
（_suppress_clock_out）。影子观测模式（SNN.shadow_mode / set_shadow_mode）
把同一掩码**全时刻**生效：P → 非 P 的到达事件在到达阶段一律丢弃——子网照常
运转、读出边全程静音、主网不受影响；被丢弃的事件按来源子网记账，回答
「如果放行会怎样」。

覆盖（SNN 与 SNNVectorized 各跑一遍；向量化另跑 view 边视图路径）：
 1. 默认关（env 未设）：shadow_mode False、shadow_stats() 空；开关往返零残留
 2. 影子开：读出神经元全程不放电（沉降期与窗口内）；主网/时钟放电序列与
    「把读出边 disconnect 掉」的对照网、以及非影子网逐位一致
 3. 统计对应（persist 模式无沉降）：events_dropped == 读出放电数 + 2×相位读出
    放电数；by_target["4"] == 读出放电数、by_target["5"] == 2×相位读出放电数
 4. 统计对应（relax 模式含沉降）：events_dropped == 读出放电数 + 2×相位读出
    放电数 + 沉降期被丢弃的事件数（按 readout_ticks 落在沉降区间的条数算）
 5. 相位：滞后 = 到达 tick − 源 P 神经元最近一次放电 tick（= 读出边步长），
    相位 = 滞后 mod 时钟周期 → 每条边恒为单一值：0→4 恒 1、0→5 恒 2、1→5 恒 1
 6. 时钟不受影响：环逐拍轮转、周期 3、跨窗连续；每窗 settle_ticks/fallback_reset
    与 _last_rest_info 及非影子网一致；windows 记录 clock_fires>0
 7. 关回去：读出恢复按相位放电；其后各窗与「从未开过影子」的网逐位一致；
    已有统计保留；reset_shadow_stats() 才清
 8. 无 persist 子网时开影子：零变化（零丢弃、序列逐位一致）
 9. env 开关 / set_shadow_mode 返回值 / 不落盘（to_dict 无 shadow 键）
10. region 层：轻量构造 SNNRegion（__new__ + 桩），验证 _stats 的 shadow_* 增量
    累计与 status()["subnet_shadow"] 结构

约定：所有用例显式设 ahp_u / rest_mode / rest_leak / rest_quench / max_rest_ticks，
STP 显式关（stp_u_dep=stp_u_fac=0）——不依赖 env 默认值。复用
test_snn_clock_readout 的 _build/_run_window（同口径）。
"""
import os
import sys
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402
from test_snn_clock_readout import (  # noqa: E402
    CASES, CLASSES, RING, SEED, READOUT, PHASE_OUT, INP, MID, SINK, OUTP,
    _build, _run_window, _ticks_of, _ring_cadence_ok, _fired_in_settle, _seq,
)

SHADOW_ENV = "BRAIN_SNN_SUBNET_SHADOW"
READOUT_EDGES = ((0, READOUT), (0, PHASE_OUT), (1, PHASE_OUT))
TARGET_A = str(READOUT)      # 读出 A：0→4 (step 1)
TARGET_B = str(PHASE_OUT)    # 相位读出 B：0→5 (step 2) + 1→5 (step 1)


# ── helper ──────────────────────────────────────────────────

def _run_windows(net, n, shadow_windows=0):
    """连跑 n 窗：第 1 窗注入 (INP, SEED)，其余只注入 INP（时钟靠 persist 环续走）。

    shadow_windows>0：前 shadow_windows 窗开影子，之后关（开/关只发生一次）。
    """
    wins = []
    for k in range(n):
        if shadow_windows:
            if k == 0:
                net.set_shadow_mode(True)
            elif k == shadow_windows:
                net.set_shadow_mode(False)
        wins.append(_run_window(net, (INP, SEED) if k == 0 else (INP,)))
    return wins


def _ev(wins, skip=()):
    """逐窗放电事件序列（tick → 放电 id 列表），可跳过指定神经元。"""
    skip = set(skip)
    out = []
    for w in wins:
        ev = []
        for t in sorted(w["fires"]):
            ids = [n for n in w["fires"][t] if n not in skip]
            if ids:
                ev.append((t, tuple(sorted(ids))))
        out.append(tuple(ev))
    return out


def _fires_in_win(w, nid):
    """某窗内神经元 nid 的放电次数。"""
    return sum(1 for t in w["fires"] if nid in w["fires"][t])


def _settle_drops(st, wins):
    """被丢弃事件中落在「沉降区间 (t0, t0+settle_ticks]」的条数。"""
    n = 0
    for t in st["readout_ticks"]:
        for w in wins:
            t0 = int(w["t0"])
            if t0 < t <= t0 + int(w["rest"].get("settle_ticks", 0)):
                n += 1
                break
    return n


def _control_no_readout(cls):
    """对照网：把三条读出边断开（读出神经元永远收不到时钟信号）。"""
    ctl = _build(cls)
    for e in READOUT_EDGES:
        assert ctl.disconnect(*e) is True
    ctl.reset_stp()
    if hasattr(ctl, "invalidate_cache"):
        ctl.invalidate_cache(rebuild=True)
    return ctl


def _assert_phase_edge_const(st):
    """每条读出边的相位恒为单一值（滞后 = 边步长 mod 周期 3）。"""
    want = {"0->%d" % READOUT: "1", "0->%d" % PHASE_OUT: "2",
            "1->%d" % PHASE_OUT: "1"}
    by_tgt = {TARGET_A: {"1"}, TARGET_B: {"2", "1"}}
    for w in st["windows"]:
        for edge, pk in want.items():
            assert set(w["phase_by_edge"].get(edge, {}).keys()) == {pk}, (edge, w)
        for tgt, pks in by_tgt.items():
            assert set(w["phase_by_target"][tgt].keys()) == pks, (tgt, w)
    # 累计相位分布：只有 1 与 2 两档（A 恒 1；B 的 0→5 恒 2、1→5 恒 1）
    assert set(st["phase_hist"].keys()) == {"1", "2"}


# ── 1. 默认关：全路径零行为变化 ─────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_default_off_inert(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert net.shadow_mode is False
    assert net.shadow_stats() == {"enabled": False, "events_dropped": 0, "subnets": {}}

    seq_a = _seq(net)
    assert net.shadow_stats()["subnets"] == {}          # 关时零记录

    # 开关往返（开→关）后与基线逐位一致，且不残留任何统计
    net2 = _build(cls)
    assert net2.set_shadow_mode(True) is True
    assert net2.set_shadow_mode(False) is False
    seq_b = _seq(net2)
    assert seq_a == seq_b
    st2 = net2.shadow_stats()
    assert st2["enabled"] is False and st2["subnets"] == {}
    assert net2._shadow_stats == {} and net2._shadow_window_cur is None


# ── 2. 影子开：读出静音、主网与时钟逐位不变 ────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_shadow_silences_readout_keeps_main(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    base = _build(cls)
    w_base = _run_windows(base, 5)
    ctl = _control_no_readout(cls)
    w_ctl = _run_windows(ctl, 5)
    sh = _build(cls)
    w_sh = _run_windows(sh, 5, shadow_windows=5)

    # 非影子 / 对照网里读出确实在放电（对照不是"网络死了"）
    assert _ticks_of(w_base, (READOUT,)) and _ticks_of(w_base, (PHASE_OUT,))
    assert _ticks_of(w_ctl, (READOUT,)) == [] and _ticks_of(w_ctl, (PHASE_OUT,)) == []

    # 影子：读出神经元全程不放电（沉降期与窗口内都不放）
    assert _ticks_of(w_sh, (READOUT,)) == []
    assert _ticks_of(w_sh, (PHASE_OUT,)) == []
    assert _fired_in_settle(w_sh, READOUT) == []
    assert _fired_in_settle(w_sh, PHASE_OUT) == []
    # 主网 16/17/19/20 + 时钟环：与对照网逐位一致（全量，读出都不放电）
    assert _ev(w_sh) == _ev(w_ctl)
    # 与非影子网逐位一致（除读出神经元本身：影子下它们不放电）
    assert _ev(w_sh, skip=(READOUT, PHASE_OUT)) == _ev(w_base, skip=(READOUT, PHASE_OUT))
    # 时钟环仍在走（逐拍轮转、跨窗连续）
    assert _ring_cadence_ok(w_sh)

    # 守卫指标：读出落点实际放电次数恒 0
    st = sh.shadow_stats()
    assert st["enabled"] is True
    assert st["subnets"]["clock"]["readout_fires"] == 0


# ── 3. 统计对应（persist 模式：无沉降，精确等式）─────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_shadow_counts_identity_persist_mode(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    base = _build(cls, rest_mode="persist")
    w_base = _run_windows(base, 5)
    sh = _build(cls, rest_mode="persist")
    w_sh = _run_windows(sh, 5, shadow_windows=5)

    ro = _ticks_of(w_base, (READOUT,))          # 非影子：读出 A 实际放电 tick
    po = _ticks_of(w_base, (PHASE_OUT,))        # 非影子：相位读出 B 实际放电 tick
    assert ro and po
    st = sh.shadow_stats()["subnets"]["clock"]

    # 每条被丢弃事件：0→4 一事件一放（A 阈值 1.0）；B 要 0→5 与 1→5 同拍才放
    # （两事件一放）→ 丢弃数 == A 放电数 + 2 × B 放电数
    assert st["events_dropped"] == st["by_target"][TARGET_A] + st["by_target"][TARGET_B]
    assert st["by_target"][TARGET_A] == len(ro)
    assert st["by_target"][TARGET_B] == 2 * len(po)
    assert st["events_dropped"] == len(ro) + 2 * len(po)
    assert st["readout_fires"] == 0
    assert sh.shadow_stats()["events_dropped"] == st["events_dropped"]

    # 逐窗对应：shadow 窗口记录的 targets 与非影子网同窗的读出放电数一一对上
    assert len(st["windows"]) == 5
    for k, w in enumerate(st["windows"]):
        assert w["t0"] == w_base[k]["t0"] and w["t1"] == w_base[k]["t1"]
        assert w["targets"][TARGET_A] == _fires_in_win(w_base[k], READOUT)
        assert w["targets"][TARGET_B] == 2 * _fires_in_win(w_base[k], PHASE_OUT)
        assert w["readout_events"] == sum(w["targets"].values())

    # 相位：每条边恒单一值（A=1；B 的 0→5=2、1→5=1）
    _assert_phase_edge_const(st)
    # 累计：phase 1 = A 事件 + 1→5 事件；phase 2 = 0→5 事件
    assert st["phase_hist"]["2"] == len(po)
    assert st["phase_hist"]["1"] == len(ro) + len(po)


# ── 4. 统计对应（relax 模式：含沉降拍）───────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_shadow_relax_identity_with_settle(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    base = _build(cls)                          # relax
    w_base = _run_windows(base, 5)
    sh = _build(cls)
    w_sh = _run_windows(sh, 5, shadow_windows=5)
    ro = _ticks_of(w_base, (READOUT,))
    po = _ticks_of(w_base, (PHASE_OUT,))
    assert ro and po
    st = sh.shadow_stats()["subnets"]["clock"]

    # 影子开时沉降拍也记账：丢弃数 == 读出放电数 + 2×相位读出放电数 + 沉降期事件
    sd = _settle_drops(st, w_sh)
    assert sd > 0, "窗口 2 起应真的沉降了（否则本对照无意义）"
    assert st["events_dropped"] == len(ro) + 2 * len(po) + sd
    assert st["by_target"][TARGET_A] >= len(ro)
    assert st["by_target"][TARGET_B] >= 2 * len(po)
    # 非影子网在沉降期同样不投递读出事件 → 沉降期只贡献「静默丢弃」，不贡献放电
    assert _fired_in_settle(w_base, READOUT) == []
    assert _fired_in_settle(w_base, PHASE_OUT) == []
    # 逐窗：影子窗的丢弃数 ≥ 同窗非影子读出事件数（多出的是沉降期事件）
    for k, w in enumerate(st["windows"]):
        assert w["targets"][TARGET_A] >= _fires_in_win(w_base[k], READOUT)
        assert w["targets"][TARGET_B] >= 2 * _fires_in_win(w_base[k], PHASE_OUT)


# ── 5. 时钟不受影响 + 窗口级记录 ─────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_clock_unaffected_and_window_records(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    base = _build(cls)
    w_base = _run_windows(base, 5)
    sh = _build(cls)
    w_sh = _run_windows(sh, 5, shadow_windows=5)
    st = sh.shadow_stats()["subnets"]["clock"]

    # 环逐拍轮转（相邻两次环放电 tick 差 1、id +1 mod 3，跨窗连续）
    assert _ring_cadence_ok(w_sh)
    r0 = _ticks_of(w_sh, (0,))
    r1 = _ticks_of(w_sh, (1,))
    r2 = _ticks_of(w_sh, (2,))
    for r in (r0, r1, r2):
        assert all(b - a == 3 for a, b in zip(r, r[1:]))     # 周期 3
    assert abs(len(r0) - len(r1)) <= 1 and abs(len(r0) - len(r2)) <= 1

    # 窗口级记录：每窗 clock_fires>0、周期 3、逐拍轮转、settle/fallback 与 rest 一致
    assert len(st["windows"]) == 5 and st["windows_total"] == 5
    for k, w in enumerate(st["windows"]):
        info = w_sh[k]["rest"]
        assert w["clock_fires"] > 0
        assert w["clock_period"] == 3
        assert w["clock_cadence"] == 1
        assert w["rotating"] is True
        assert w["settle_ticks"] == int(info.get("settle_ticks", 0))
        assert w["fallback_reset"] == bool(info.get("fallback_reset", False)) is False
        # 与非影子网同窗的静息读数一致（影子不扰动主网静息）
        assert w["settle_ticks"] == int(w_base[k]["rest"].get("settle_ticks", 0))
        assert w["fallback_reset"] == bool(w_base[k]["rest"].get("fallback_reset", False))
        assert w["t0"] == w_sh[k]["t0"] and w["t1"] == w_sh[k]["t1"]
    assert st["clock_period"] == 3 and st["clock_cadence"] == 1
    assert st["rotating"] is True
    assert st["period_ok_windows"] == 5 and st["fallback_windows"] == 0
    assert st["readout_events_total"] == st["events_dropped"]
    # 窗口 2 起真的沉降了（settle_ticks 与 rest 读数同源）
    assert w_sh[0]["rest"]["settle_ticks"] == 0
    assert all(w_sh[k]["rest"]["settle_ticks"] > 0 for k in range(1, 5))


# ── 6. 关回去：读出恢复、状态无残留 ─────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_toggle_off_restores(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    base = _build(cls)
    w_base = _run_windows(base, 5)
    sh = _build(cls)
    w_sh = _run_windows(sh, 5, shadow_windows=2)

    # 前 2 窗影子：读出静音
    assert _ticks_of(w_sh[:2], (READOUT,)) == []
    assert _ticks_of(w_sh[:2], (PHASE_OUT,)) == []
    # 关回去后读出恢复：按相位放电（A 在环 0 上一拍、B 在环 0 前两拍 + 环 1 前一拍）
    ro = _ticks_of(w_sh[2:], (READOUT,))
    po = _ticks_of(w_sh[2:], (PHASE_OUT,))
    assert ro and po
    r0 = _ticks_of(w_sh, (0,))
    assert all((t - 1) in r0 for t in ro)
    assert all((t - 2) in r0 for t in po)
    # 关掉之后的各窗与「从未开过影子」的基线逐位一致（影子不改任何网络状态）
    assert _ev(w_sh)[2:] == _ev(w_base)[2:]
    # 统计保留（不清零），但 enabled 已为 False
    st = sh.shadow_stats()
    assert st["enabled"] is False
    assert st["subnets"]["clock"]["events_dropped"] > 0
    assert st["subnets"]["clock"]["windows_total"] == 2
    # reset_shadow_stats 才清（开关不变）
    sh.reset_shadow_stats()
    st2 = sh.shadow_stats()
    assert st2["subnets"] == {} and st2["events_dropped"] == 0
    assert sh.shadow_mode is False


# ── 7. 无 persist 子网时开影子：零变化 ───────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_no_persist_subnet_inert(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    a = _build(cls, with_clock=False)
    seq_a = _seq(a)
    b = _build(cls, with_clock=False)
    b.set_shadow_mode(True)
    seq_b = _seq(b)
    assert seq_a == seq_b
    st = b.shadow_stats()
    assert st["enabled"] is True
    assert st["events_dropped"] == 0 and st["subnets"] == {}
    assert b._shadow_stats == {} and b._shadow_window_cur is None
    # 窗口 2 起确实走了沉降（对照不是"没跑"）
    assert a._last_rest_info.get("settle_ticks", 0) > 0


# ── 8. env 开关 / API / 不落盘 ───────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_env_flag_and_api(cls, monkeypatch):
    monkeypatch.setenv(SHADOW_ENV, "1")
    assert cls(4).shadow_mode is True
    monkeypatch.setenv(SHADOW_ENV, "0")
    assert cls(4).shadow_mode is False
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    n = cls(4)
    assert n.shadow_mode is False
    assert n.set_shadow_mode(True) is True and n.shadow_mode is True
    assert n.set_shadow_mode(False) is False and n.shadow_mode is False

    # 影子状态不落盘（运行期观测，非网络结构）
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    net.set_shadow_mode(True)
    _run_window(net, [INP, SEED])
    assert net.shadow_stats()["events_dropped"] > 0
    d = net.to_dict()
    assert not any("shadow" in str(k).lower() for k in d.keys())
    net2 = cls.from_dict(d)
    assert net2.shadow_mode is False
    assert net2.shadow_stats()["subnets"] == {}


# ── 9. region 层：_stats 累计 + status()["subnet_shadow"] ────

def _light_region(net):
    """轻量构造 SNNRegion（不加载生产网络）：只挂 status() 需要的桩。"""
    from services.brain.snn_region import SNNRegion
    r = SNNRegion.__new__(SNNRegion)
    r.snn = net
    r._stats = {}
    r.save_path = "x"
    r.health = lambda: {}
    r._readiness_cached = lambda: {}
    r._emergence_cached = lambda: {}
    r._last_activity_trace_public = lambda: {}
    r._sensory_stream_public = lambda: {}
    r.plan_attractor = types.SimpleNamespace(status=lambda: {})
    return r


@pytest.mark.parametrize("cls,runtime", CASES)
def test_region_shadow_stats_and_status(cls, runtime, monkeypatch):
    monkeypatch.delenv(SHADOW_ENV, raising=False)
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    reg = _light_region(net)
    _run_window(net, [INP, SEED])
    reg._record_shadow_stats(False)                     # 影子关 → 零累计
    assert not any(k.startswith("shadow") for k in reg._stats)
    st0 = reg.status()
    assert st0["subnet_shadow"] == {"enabled": False, "subnets": {}}

    assert net.set_shadow_mode(True) is True
    _run_window(net, [INP])
    reg._record_shadow_stats(False)
    _run_window(net, [INP])
    reg._record_shadow_stats(False)
    s = reg._stats
    sn = net.shadow_stats()["subnets"]["clock"]
    assert s["shadow_enabled"] is True
    assert s["shadow_windows"] == 2
    assert s["shadow_fallback_windows"] == 0
    assert s["shadow_events_dropped"] == sn["events_dropped"]        # 增量累计不重复
    assert s["shadow_readout_events"] == sn["readout_events_total"]
    assert s["shadow_readout_fires"] == 0
    assert s["shadow_clock_period_ok_windows"] == 2
    # 再记一次：读数不变 → 不重复计数（只 windows 计数 +1）
    reg._record_shadow_stats(False)
    assert s["shadow_events_dropped"] == sn["events_dropped"]
    assert s["shadow_windows"] == 3

    st = reg.status()
    ss = st["subnet_shadow"]
    assert ss["enabled"] is True
    sub = ss["subnets"]["clock"]
    assert sub["events_dropped"] == sn["events_dropped"]
    assert sub["clock_period"] == 3 and sub["rotating"] is True
    assert sub["phase_hist"] == sn["phase_hist"]
    assert len(sub["windows"]) == min(8, len(sn["windows"]))
    assert set(sub["windows"][0].keys()) >= {
        "settle_ticks", "fallback_reset", "clock_fires", "clock_period",
        "readout_events", "phase_hist"}
    assert st["stats"]["shadow_enabled"] is True
    # 运行期开关（无 HTTP 路由，供运维脚本调用）
    r2 = reg.set_subnet_shadow(False)
    assert r2 == {"ok": True, "enabled": False}
    assert net.shadow_mode is False and reg._stats["shadow_enabled"] is False
    # status() 输出可 JSON 序列化（看板经 /brain/snn/status 取数）
    import json
    json.dumps(ss, ensure_ascii=False)
