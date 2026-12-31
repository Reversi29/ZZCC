# -*- coding: utf-8 -*-
"""SNN 子网声明式配置（snn_subnet_config）单测（2026-12-31）。

被测模块：services/brain/snn_subnet_config.py
  load_subnet_config / validate_subnet_config / apply_subnet_config /
  dump_subnet_config / save_subnet_config / config_to_json

覆盖（SNN / SNNVectorized objects / SNNVectorized view 三条路径）：
 1. load：文件不存在 → None；正常文件 → 规范化（默认值补齐、排序去重）；
    version / 字段类型 / 取值 / 未知键 / 重名 / JSON 语法错 → ValueError
 2. apply 正常：时钟环（persist）+ 读出边；subnet_rest / subnet_ahp /
    subnet_out_allow / _persist_ids() 正确；mode="shadow" 被接受但行为与
    live 逐位一致（状态 + 放电序列）
 3. 原子性：一个 persist 子网越权 → strict=True 报错且 snn 零改动；
    strict=False 跳过它、其余照常应用
 4. 重叠 / 未知神经元 / 重名 / 非法 rest_mode / stp / ahp_u / 越权 /
    跨子网改划 / 静默缩容 → validate 报错，且不改 snn
 5. 多 persist 子网互相允许（A→B 与 B→A 都有边，不误报、能应用）；
    persist 与非 persist 混排（cfg 顺序无关）
 6. stp="off"：读出边 _stp_u_dep/_stp_u_fac 置 0、P 内部边不变；开 STP 跑
    2 窗读出放电不衰减（对照 stp="reset" 时读出被 dep 压到几乎哑火）
 7. 幂等：同一 snn 重复 apply 同一 cfg 结果一致
 8. dump：apply 后导出 → 再 apply 到新网结果一致；save → load 往返一致；
    存档 save → load_snn 后 dump 仍一致；stp="off" 导出为 "off"
 9. 可选拓扑声明（neurons / edges）：旧配置（无这两个键）行为逐位不变；
    ensure 语义从零建「新读出神经元 + 种子边 + 子网」；幂等；原子性（拓扑 /
    已存在参数 / 越权边任一错误 → 一个神经元一条边一个子网都不创建）；校验
    把声明拓扑算进虚拟拓扑（persist 读出边不误报 / 白名单外照样报越权）；
    重复声明去重 / 异参报错；load 规范化（排序 / 缺省）

约定：所有用例显式设 ahp_u / rest_mode / rest_leak / rest_quench /
max_rest_ticks / STP 参数——不依赖 env 默认值。
"""
import json
import math
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized, load_snn  # noqa: E402
from services.brain import snn_subnet_config as sc  # noqa: E402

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


def _build(cls, rest_mode="relax", stp=(0.0, 0.0)):
    """主网（留残余迫使沉降）+ 时钟环 + 两个读出 + 种子（不带子网声明）。"""
    net = cls(N_NEURONS)
    _tune(net, rest_mode)
    net.stp_u_dep, net.stp_u_fac = stp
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
    # AHP：主网 0.15（线上默认），时钟环与读出子网由 cfg 设 0（不自熄）
    net.set_ahp(0.15, 15)
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _clock_cfg(stp="reset", mode="live", allow=(READOUT, PHASE_OUT)):
    """时钟（persist）+ 读出（非 persist）声明；clock 写在前面（乱序）。"""
    return {"version": 1, "subnets": [
        {"name": "clock", "neurons": list(RING), "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": list(allow), "stp": stp, "mode": mode},
        {"name": "readout", "neurons": [READOUT, PHASE_OUT], "ahp_u": 0.0},
    ]}


def _state(net):
    """子网相关的完整状态快照（含每条边的 STP 参数）。"""
    edges = tuple(sorted(
        (int(s), int(t), float(c._stp_u_dep), float(c._stp_u_fac))
        for s, d in net.out_edges.items() for t, c in d.items()))
    return {
        "rest": dict(net.subnet_rest),
        "ahp": dict(net.subnet_ahp),
        "allow": {k: frozenset(v) for k, v in net.subnet_out_allow.items()},
        "subnet": [n.subnet for n in net.neurons],
        "ahp_u": [float(n.ahp_u) for n in net.neurons],
        "P": net._persist_ids(),
        "edges": edges,
    }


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


def _seq(net, n_windows=2, inputs_first=(INP, SEED)):
    wins = [_run_window(net, inputs_first)]
    wins += [_run_window(net, (INP,)) for _ in range(n_windows - 1)]
    return [tuple(sorted((t, tuple(sorted(v))) for t, v in w["fires"].items()))
            for w in wins]


def _ticks_of(wins, ids):
    ids = set(ids)
    out = []
    for w in wins:
        for t in sorted(w["fires"]):
            if ids & set(w["fires"][t]):
                out.append(t)
    return out


# ── 1. load：缺文件 / 规范化 / 非法 ─────────────────────────

def test_load_missing_returns_none(tmp_path):
    assert sc.load_subnet_config(str(tmp_path / "nope.json")) is None


def test_load_normalizes_defaults_and_order(tmp_path):
    p = tmp_path / "snn_subnets.json"
    p.write_text(json.dumps({"version": 1, "subnets": [
        {"name": " clock ", "neurons": [5, 1, 5, 3], "rest_mode": "PERSIST",
         "ahp_u": 0, "allow_out_to": [9, 2, 9], "stp": "OFF", "mode": "Shadow"},
        {"name": "bare", "neurons": [7]},
    ]}), encoding="utf-8")
    cfg = sc.load_subnet_config(str(p))
    assert cfg == {"version": 1, "subnets": [
        {"name": "clock", "neurons": [1, 3, 5], "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": [2, 9], "stp": "off", "mode": "shadow"},
        {"name": "bare", "neurons": [7], "rest_mode": None,
         "ahp_u": None, "allow_out_to": [], "stp": "reset", "mode": "live"},
    ]}
    assert isinstance(cfg["subnets"][0]["neurons"], list)
    assert all(isinstance(x, int) for x in cfg["subnets"][0]["neurons"])


@pytest.mark.parametrize("bad,needle", [
    ({"version": 2, "subnets": []}, "version"),
    ({"version": "1", "subnets": []}, "version"),
    ({"subnets": []}, "version"),
    ({"version": 1, "subnets": {}}, "subnets"),
    ({"version": 1, "subnets": ["x"]}, "对象"),
    ({"version": 1, "subnets": [{"name": "", "neurons": [0]}]}, "name"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": "0,1"}]}, "neurons"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": []}]}, "不能为空"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [1.5]}]}, "非整数"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "rest_mode": "sleep"}]},
     "rest_mode"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": -0.5}]}, "ahp_u"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": "0.1"}]}, "ahp_u"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": float("nan")}]},
     "ahp_u"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": float("inf")}]},
     "ahp_u"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "stp": "on"}]}, "stp"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "mode": "ghost"}]}, "mode"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "allow_out_to": "x"}]},
     "allow_out_to"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "allow_out_to": [1.5]}]},
     "allow_out_to"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "restmode": "persist"}]},
     "未知字段"),
    ({"version": 1, "subnets": [{"name": "a", "neurons": [0]},
                               {"name": "a", "neurons": [1]}]}, "重复"),
    ({"version": 1, "subnets": [{"name": "a"}]}, "neurons"),
    ({"version": 1}, "subnets"),
])
def test_load_rejects_invalid(tmp_path, bad, needle):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        sc.load_subnet_config(str(p))
    assert needle in str(ei.value), str(ei.value)


def test_load_rejects_bad_json(tmp_path):
    p = tmp_path / "broken.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        sc.load_subnet_config(str(p))
    assert "JSON" in str(ei.value)


# ── 2. apply 正常 + shadow 等价 ──────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_apply_clock_and_shadow(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    res = sc.apply_subnet_config(net, _clock_cfg())
    assert res == {"applied": ["clock", "readout"], "errors": [], "skipped": [],
                   "mode": {"clock": "live", "readout": "live"}, "stp_off_edges": 0,
                   "warnings": [], "neurons_created": [], "edges_created": [],
                   "edges_existing": 0, "edges_dropped": [],
                   "edges_drop_missing": [], "firings": []}
    assert net._persist_ids_cache is None            # P 缓存被置空
    assert net.subnet_rest == {"clock": "persist"}
    assert net.subnet_ahp == {"clock": 0.0, "readout": 0.0}
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)
    assert [net.neurons[i].subnet for i in RING] == ["clock"] * 3
    assert [net.neurons[i].subnet for i in (READOUT, PHASE_OUT)] == ["readout"] * 2
    assert net.neurons[INP].subnet == ""
    assert net.neurons[READOUT].ahp_u == 0.0 and net.neurons[INP].ahp_u == pytest.approx(0.15)

    # shadow：被接受、mode 如实记录，但行为与 live 逐位一致
    net_s = _build(cls)
    res_s = sc.apply_subnet_config(net_s, _clock_cfg(mode="shadow"))
    assert res_s["applied"] == ["clock", "readout"]
    assert res_s["errors"] == [] and res_s["mode"] == {"clock": "shadow", "readout": "live"}
    assert _state(net_s) == _state(net)
    seq_live, seq_shadow = _seq(net), _seq(net_s)
    assert seq_live == seq_shadow
    # 子网声明确实生效：读出跟着环走（环在沉降期也照走），沉降不兜底强清
    wins = [_run_window(net, [INP, SEED])] + [_run_window(net, [INP]) for _ in range(2)]
    for w in wins[1:]:
        assert w["rest"]["fallback_reset"] is False
        assert w["rest"]["settle_ticks"] > 0
        assert w["rest"]["persist_neurons"] == 3
    r0 = _ticks_of(wins, (0,))
    ro = _ticks_of(wins, (READOUT,))
    assert ro and all((t - 1) in r0 for t in ro)


# ── 3. 原子性：strict=True 零改动 / strict=False 跳过 ─────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_atomic_strict_and_nonstrict(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    bad = {"name": "bad", "neurons": [INP, MID], "rest_mode": "persist"}
    cfg = _clock_cfg()
    cfg["subnets"].append(bad)          # 17→19、17→20 两条越权出边

    net = _build(cls)
    snap0 = _state(net)
    res = sc.apply_subnet_config(net, cfg, strict=True)
    assert res["applied"] == [] and res["mode"] == {}
    assert res["skipped"] == ["clock", "readout", "bad"]
    assert res["errors"] and any("越权" in m and "bad" in m for m in res["errors"])
    assert _state(net) == snap0          # snn 零改动（含每条边 STP 参数）

    # strict=False：跳过 bad，其余照常应用
    res2 = sc.apply_subnet_config(net, cfg, strict=False)
    assert res2["applied"] == ["clock", "readout"]
    assert res2["skipped"] == ["bad"]
    assert res2["errors"] and any("bad" in m for m in res2["errors"])
    assert res2["mode"] == {"clock": "live", "readout": "live"}
    assert net.subnet_rest == {"clock": "persist"}
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)
    assert net.neurons[INP].subnet == "" and net.neurons[MID].subnet == ""


@pytest.mark.parametrize("cls", CLASSES)
def test_nonstrict_skips_unknown_neuron_and_cascades(cls, monkeypatch):
    """strict=False：未知神经元的子网被跳过；它的存在不再牵连其余子网。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    cfg = {"version": 1, "subnets": [
        {"name": "ghost", "neurons": [999], "rest_mode": "persist"},
        {"name": "clock", "neurons": list(RING), "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": [READOUT, PHASE_OUT]},
        {"name": "readout", "neurons": [READOUT, PHASE_OUT], "ahp_u": 0.0},
    ]}
    net = _build(cls)
    res = sc.apply_subnet_config(net, cfg, strict=False)
    assert res["applied"] == ["clock", "readout"]
    assert res["skipped"] == ["ghost"]
    assert any("999" in m for m in res["errors"])
    assert net._persist_ids() == frozenset(RING)


@pytest.mark.parametrize("cls", CLASSES)
def test_apply_rejects_bad_schema(cls, monkeypatch):
    """cfg 本身 schema 非法：apply 不抛错、一个子网都不动。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _state(net)
    res = sc.apply_subnet_config(net, {"version": 3, "subnets": [
        {"name": "clock", "neurons": list(RING)}]})
    assert res["applied"] == [] and res["mode"] == {}
    assert res["skipped"] == ["clock"]
    assert any("version" in m for m in res["errors"])
    assert _state(net) == snap0
    assert sc.apply_subnet_config(net, "not-a-dict")["applied"] == []


# ── 4. validate：各类非法输入 ───────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_validate_reports_errors_without_mutation(cls, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _state(net)

    cases = [
        # (cfg, 期望消息片段)
        ({"version": 1, "subnets": [
            {"name": "a", "neurons": [0, 1]}, {"name": "b", "neurons": [1, 2]}]}, "重叠"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0, 999]}]}, "不存在"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0]},
                                    {"name": "a", "neurons": [1]}]}, "重复"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "rest_mode": "sleep"}]},
         "rest_mode"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "stp": "on"}]}, "stp"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": -1.0}]},
         "ahp_u"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": math.nan}]},
         "ahp_u"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "ahp_u": math.inf}]},
         "ahp_u"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "mode": "ghost"}]},
         "mode"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0],
                                     "allow_out_to": [99]}]}, "allow_out_to"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": [0], "rest_mode": "persist"}]},
         "越权"),
        ({"version": 1, "subnets": [{"name": "a", "neurons": list(RING),
                                     "rest_mode": "persist",
                                     "allow_out_to": [READOUT]}]}, "越权"),
        ({"version": 2, "subnets": []}, "version"),
    ]
    for cfg, needle in cases:
        msgs = sc.validate_subnet_config(net, cfg)
        assert msgs, cfg
        assert any(needle in m for m in msgs), (needle, msgs)
    assert _state(net) == snap0          # 校验不改 snn

    # 跨子网改划 / 静默缩容：先合法 apply，再改声明
    assert sc.validate_subnet_config(net, _clock_cfg()) == []
    assert sc.apply_subnet_config(net, _clock_cfg())["applied"] == ["clock", "readout"]
    snap1 = _state(net)
    steal = {"version": 1, "subnets": [{"name": "other", "neurons": [0]}]}
    msgs = sc.validate_subnet_config(net, steal)
    assert any("已属于子网 clock" in m for m in msgs), msgs
    shrink = {"version": 1, "subnets": [
        {"name": "clock", "neurons": [0, 1], "rest_mode": "persist",
         "allow_out_to": [READOUT, PHASE_OUT]}]}
    msgs = sc.validate_subnet_config(net, shrink)
    assert any("未列入本次 neurons" in m for m in msgs), msgs
    assert _state(net) == snap1


@pytest.mark.parametrize("cls", CLASSES)
def test_validate_catches_existing_persist_violation(cls, monkeypatch):
    """已在线上的 persist 子网被外部改边弄出越权边：validate 要报（set_subnet 同口径）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    assert sc.apply_subnet_config(net, _clock_cfg())["applied"] == ["clock", "readout"]
    assert net.disconnect(0, READOUT) is True
    assert net.connect(0, OUTP, weight=1.0, step=1) is True      # 0→20 越权（不在白名单）
    cfg = {"version": 1, "subnets": [{"name": "x", "neurons": [INP]}]}
    msgs = sc.validate_subnet_config(net, cfg)
    assert any("已有 persist 子网 clock" in m for m in msgs), msgs
    snap = _state(net)
    for strict in (True, False):
        res = sc.apply_subnet_config(net, cfg, strict=strict)
        assert res["applied"] == [] and res["skipped"] == ["x"]
        assert any("已有 persist 子网 clock" in m for m in res["errors"])
        assert _state(net) == snap


# ── 5. 多 persist 互相允许 + 混排 ────────────────────────────

def _build_two_rings(cls):
    """两个环 A={0,1} / B={2,3}，边只在彼此之间（A→B 与 B→A 都有）。"""
    net = cls(8)
    _tune(net)
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    for i in range(4):
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 0, weight=1.2, step=1)
    net.connect(2, 3, weight=1.2, step=1)
    net.connect(3, 2, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)      # A → B
    net.connect(3, 0, weight=1.2, step=1)      # B → A
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    return net


@pytest.mark.parametrize("cls,runtime", CASES)
def test_multi_persist_mutual_allow(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    cfg = {"version": 1, "subnets": [
        {"name": "a", "neurons": [0, 1], "rest_mode": "persist", "ahp_u": 0.0},
        {"name": "b", "neurons": [2, 3], "rest_mode": "persist", "ahp_u": 0.0},
    ]}
    net = _build_two_rings(cls)
    assert sc.validate_subnet_config(net, cfg) == []      # 不误报
    res = sc.apply_subnet_config(net, cfg)
    assert res["applied"] == ["a", "b"] and res["errors"] == []
    assert net.subnet_rest == {"a": "persist", "b": "persist"}
    assert net._persist_ids() == frozenset({0, 1, 2, 3})
    assert net.subnet_out_allow == {}                     # 临时白名单不残留
    assert [net.neurons[i].subnet for i in range(4)] == ["a", "a", "b", "b"]
    # 反向顺序也成立
    net2 = _build_two_rings(cls)
    res2 = sc.apply_subnet_config(net2, {"version": 1, "subnets": list(reversed(cfg["subnets"]))})
    assert res2["applied"] == ["b", "a"]
    assert _state(net2) == _state(net)

    # persist 与非 persist 混排（cfg 顺序无关）：读出子网写在前面
    cfg_mix = {"version": 1, "subnets": list(reversed(_clock_cfg()["subnets"]))}
    net3 = _build(cls)
    assert sc.validate_subnet_config(net3, cfg_mix) == []
    res3 = sc.apply_subnet_config(net3, cfg_mix)
    assert res3["applied"] == ["readout", "clock"]
    net4 = _build(cls)
    sc.apply_subnet_config(net4, _clock_cfg())
    assert _state(net3) == _state(net4)


# ── 6. stp="off"：读出边关 STP ───────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_stp_off_readout_edge(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    # 开 STP：全局 dep=0.5（读出边用），环内边改 0.01 保活（不被 apply 碰）
    def _mk():
        net = _build(cls)
        net.stp_u_dep = 0.5
        net.stp_u_fac = 0.0
        net.stp_tau_dep = 10            # dep 慢衰减（tau=2 时环周期 3 拍会把它衰减光）
        net._sync_stp_params_to_edges()
        for a, b in ((0, 1), (1, 2), (2, 0)):
            net.out_edges[a][b]._stp_u_dep = 0.01
        net.reset_stp()
        return net

    off = _mk()
    res = sc.apply_subnet_config(off, _clock_cfg(stp="off"))
    assert res["applied"] == ["clock", "readout"]
    assert res["stp_off_edges"] == 3            # 0→4、0→5、1→5
    for a, b in ((0, READOUT), (0, PHASE_OUT), (1, PHASE_OUT)):
        c = off.out_edges[a][b]
        assert c._stp_u_dep == 0.0 and c._stp_u_fac == 0.0
    for a, b in ((0, 1), (1, 2), (2, 0)):
        assert off.out_edges[a][b]._stp_u_dep == 0.01     # P 内部边不变

    on = _mk()
    res_on = sc.apply_subnet_config(on, _clock_cfg(stp="reset"))
    assert res_on["stp_off_edges"] == 0
    assert on.out_edges[0][READOUT]._stp_u_dep == 0.5

    if runtime == "view":
        # 已知边界：EdgeView 的 STP 是表级全局参数（取 snn.stp_u_dep），
        # 不支持按边关闭 —— 边级属性已置 0（落盘 / 对象路径生效），但 view
        # 传播本身不变（apply 在 warnings 里如实提示）。行为对照只在对象路径验证。
        assert res["warnings"] and "view" in res["warnings"][0]
        pytest.skip("view 运行时 STP 为表级全局参数，按边关闭不生效（已知边界）")
    assert res["warnings"] == []

    wins_off = [_run_window(off, [INP, SEED])] + [_run_window(off, [INP]) for _ in range(2)]
    wins_on = [_run_window(on, [INP, SEED])] + [_run_window(on, [INP]) for _ in range(2)]
    r0 = _ticks_of(wins_off, (0,))
    assert r0 and _ticks_of(wins_on, (0,))
    ro_off = _ticks_of(wins_off, (READOUT,))
    ro_on = _ticks_of(wins_on, (READOUT,))
    # stp=off：读出边不衰减 → 每个「环 0 上一拍放电」的窗口内 tick 都放电
    exp = []
    for w in wins_off:
        t_s = w["t0"] + int(w["rest"].get("settle_ticks", 0))
        exp += [t for t in range(t_s + 1, w["t1"] + 1) if (t - 1) in r0]
    assert ro_off == exp and len(ro_off) >= 3
    # stp=reset（开 STP）：dep 累积把读出压到明显哑火（实测 2 次/窗 vs 3~4 次/窗）
    assert len(ro_on) < len(ro_off)
    for w in wins_on:
        n_on = len([t for t in ro_on if w["t0"] < t <= w["t1"]])
        n_off = len([t for t in ro_off if w["t0"] < t <= w["t1"]])
        assert n_on <= 2 and n_off >= 3, (w["t0"], n_on, n_off)


# ── 7. 幂等 ─────────────────────────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_apply_idempotent(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    cfg = _clock_cfg()
    r1 = sc.apply_subnet_config(net, cfg)
    s1 = _state(net)
    r2 = sc.apply_subnet_config(net, cfg)
    assert r1 == r2
    assert _state(net) == s1
    # stp=off 的重复应用同样幂等（条数一致）
    net2 = _build(cls)
    c2 = _clock_cfg(stp="off")
    a1 = sc.apply_subnet_config(net2, c2)
    a2 = sc.apply_subnet_config(net2, c2)
    assert a1 == a2 and a1["stp_off_edges"] == 3


# ── 8. dump / save / load 往返 ───────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_dump_roundtrip_and_persistence(cls, runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    monkeypatch.setenv("BRAIN_SNN_BIN", "")
    monkeypatch.setenv("BRAIN_SNN_MODE", "vectorized" if cls is SNNVectorized else "")

    net = _build(cls)
    sc.apply_subnet_config(net, _clock_cfg())
    d = sc.dump_subnet_config(net)
    assert d == {"version": 1, "subnets": [
        {"name": "clock", "neurons": list(RING), "rest_mode": "persist", "ahp_u": 0.0,
         "allow_out_to": [READOUT, PHASE_OUT], "stp": "reset", "mode": "live"},
        {"name": "readout", "neurons": [READOUT, PHASE_OUT], "rest_mode": None,
         "ahp_u": 0.0, "allow_out_to": [], "stp": "reset", "mode": "live"},
    ]}
    # 导出的 cfg 再 apply 到新网 → 状态一致
    net2 = _build(cls)
    assert sc.validate_subnet_config(net2, d) == []
    assert sc.apply_subnet_config(net2, d)["applied"] == ["clock", "readout"]
    assert _state(net2) == _state(net)

    # save → load 往返一致
    p = str(tmp_path / sc.DEFAULT_FILENAME)
    sc.save_subnet_config(p, d)
    with open(p, "r", encoding="utf-8") as f:
        text = f.read()
    assert '"rest_mode": null' in text and "\\u" not in text       # ensure_ascii=False
    assert sc.load_subnet_config(p) == d
    assert [f for f in os.listdir(str(tmp_path)) if f.endswith(".tmp")] == []

    # 存档 save → load_snn 后 dump 仍一致（子网归属 / 三张表都落盘）
    sp = str(tmp_path / "net_with_subnets.json")
    assert net.save(sp, force_json=True) is True
    net3 = load_snn(sp)
    assert net3 is not None
    assert sc.dump_subnet_config(net3) == d

    # stp="off" 的导出：STP 开着（全局 0.25/0.12）时读出边被关成 0 → "off"；
    # 对照：全网 STP 本来就关成 0 → 无法区分，按 "reset"（两者效果相同）
    net4 = _build(cls, stp=(0.25, 0.12))
    sc.apply_subnet_config(net4, _clock_cfg(stp="off"))
    d4 = sc.dump_subnet_config(net4)
    assert {s["name"]: s["stp"] for s in d4["subnets"]} == {"clock": "off", "readout": "reset"}
    net5 = _build(cls)                       # 全局 STP 关（所有边为 0）
    sc.apply_subnet_config(net5, _clock_cfg(stp="off"))
    d5 = sc.dump_subnet_config(net5)
    assert {s["name"]: s["stp"] for s in d5["subnets"]} == {"clock": "reset", "readout": "reset"}

    # config_to_json：规范化后的 JSON 文本
    js = sc.config_to_json(_clock_cfg())
    assert isinstance(js, str) and json.loads(js) == sc.load_subnet_config(p)
    assert json.loads(sc.config_to_json({"bad": 1})) == {"bad": 1}   # 非法也不抛


def test_save_atomic_and_refuses_invalid(tmp_path):
    p = tmp_path / "snn_subnets.json"
    good = {"version": 1, "subnets": [{"name": "a", "neurons": [2, 1]}]}
    sc.save_subnet_config(str(p), good)
    before = p.read_text(encoding="utf-8")
    assert sc.load_subnet_config(str(p)) == {"version": 1, "subnets": [
        {"name": "a", "neurons": [1, 2], "rest_mode": None, "ahp_u": None,
         "allow_out_to": [], "stp": "reset", "mode": "live"}]}
    # 非法 cfg：拒绝写入，旧文件原样保留、不留临时文件
    with pytest.raises(ValueError):
        sc.save_subnet_config(str(p), {"version": 9, "subnets": []})
    assert p.read_text(encoding="utf-8") == before
    assert [f for f in os.listdir(str(tmp_path)) if f.endswith(".tmp")] == []


# ── 9. 可选拓扑声明（neurons / edges）─────────────────────────

NEW_N = 30          # 新读出神经元：N_NEURONS=24 之外 → add_neuron 扩展 list


def _full(net):
    """子网状态 + 拓扑规模 / 神经元参数 / 登记表（原子性对比用）。"""
    return (_state(net), len(net.neurons), int(net.num_neurons),
            [(n.neuron_type, float(n.threshold), float(n.decay)) for n in net.neurons],
            dict(net._registered_at))


def _topo_cfg(allow=None, edges=None, neurons=None, stp="reset"):
    """扩展配置：声明新读出神经元 NEW_N + 两条边（0→NEW_N、NEW_N→1）+ 子网。

    clock（persist）的白名单默认含 NEW_N —— 即「persist 子网的读出边正是本
    次声明的 edge」，用来验证校验先模拟。
    """
    if allow is None:
        allow = [NEW_N, READOUT, PHASE_OUT]
    if edges is None:
        edges = [{"src": 0, "tgt": NEW_N, "weight": 1.2, "step": 1},
                 {"src": NEW_N, "tgt": 1, "weight": 1.2, "step": 1}]
    if neurons is None:
        neurons = [{"id": NEW_N, "type": "exc", "threshold": 0.8}]
    return {"version": 1, "neurons": neurons, "edges": edges, "subnets": [
        {"name": "clock", "neurons": list(RING), "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": list(allow), "stp": stp, "mode": "live"},
        {"name": "readout", "neurons": [NEW_N], "ahp_u": 0.0},
    ]}


def test_load_old_config_has_no_topology_keys(tmp_path):
    """旧配置（无 neurons / edges）：规范化结果与扩展前逐位一致，不含这两个键。"""
    p = tmp_path / "old.json"
    p.write_text(json.dumps({"version": 1, "subnets": [{"name": "a", "neurons": [1]}]}),
                 encoding="utf-8")
    cfg = sc.load_subnet_config(str(p))
    assert cfg == {"version": 1, "subnets": [
        {"name": "a", "neurons": [1], "rest_mode": None, "ahp_u": None,
         "allow_out_to": [], "stp": "reset", "mode": "live"}]}
    assert "neurons" not in cfg and "edges" not in cfg


def test_load_normalizes_topology(tmp_path):
    """neurons 按 id 排序去重（同参）、type 归一为短名；edges 去重 + 排序。"""
    p = tmp_path / "topo.json"
    p.write_text(json.dumps({
        "version": 1,
        "neurons": [{"id": 30, "type": "EXCITATORY", "threshold": 0.8},
                    {"id": 7, "type": "inh"},
                    {"id": 30, "type": "exc", "threshold": 0.8}],
        "edges": [{"src": 30, "tgt": 1, "weight": 1, "step": 2},
                  {"src": 0, "tgt": 30, "weight": 1.2, "step": 1},
                  {"src": 0, "tgt": 30, "weight": 1.2, "step": 1}],
        "subnets": []}), encoding="utf-8")
    cfg = sc.load_subnet_config(str(p))
    assert cfg == {
        "version": 1,
        "neurons": [{"id": 7, "type": "inh", "threshold": None, "decay": None},
                    {"id": 30, "type": "exc", "threshold": 0.8, "decay": None}],
        "edges": [{"src": 0, "tgt": 30, "weight": 1.2, "step": 1},
                  {"src": 30, "tgt": 1, "weight": 1.0, "step": 2}],
        "subnets": []}
    # save → load 往返一致；config_to_json 也输出拓扑
    p2 = tmp_path / "roundtrip.json"
    sc.save_subnet_config(str(p2), cfg)
    assert sc.load_subnet_config(str(p2)) == cfg
    assert json.loads(sc.config_to_json(cfg)) == cfg


@pytest.mark.parametrize("bad,needle", [
    ({"version": 1, "neurons": "x", "subnets": []}, "neurons"),
    ({"version": 1, "neurons": ["x"], "subnets": []}, "对象"),
    ({"version": 1, "neurons": [{"type": "exc"}], "subnets": []}, "id"),
    ({"version": 1, "neurons": [{"id": -1, "type": "exc"}], "subnets": []}, "不能为负"),
    ({"version": 1, "neurons": [{"id": 1, "type": "foo"}], "subnets": []}, "type"),
    ({"version": 1, "neurons": [{"id": 1}], "subnets": []}, "type"),
    ({"version": 1, "neurons": [{"id": 1, "type": "exc", "threshold": 0}], "subnets": []},
     "threshold"),
    ({"version": 1, "neurons": [{"id": 1, "type": "exc", "threshold": "1"}], "subnets": []},
     "threshold"),
    ({"version": 1, "neurons": [{"id": 1, "type": "exc", "decay": 1.5}], "subnets": []},
     "decay"),
    ({"version": 1, "neurons": [{"id": 1, "type": "exc", "bias": 1}], "subnets": []},
     "未知字段"),
    ({"version": 1, "neurons": [{"id": 1, "type": "exc"}, {"id": 1, "type": "inh"}],
      "subnets": []}, "重复"),
    ({"version": 1, "edges": "x", "subnets": []}, "edges"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 1, "weight": 1.0, "step": 1}],
      "subnets": []}, "不能相同"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 0, "step": 1}],
      "subnets": []}, "weight"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "step": 1}], "subnets": []}, "weight"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 7}],
      "subnets": []}, "step"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 0}],
      "subnets": []}, "step"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0}], "subnets": []},
     "step"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 1, "x": 1}],
      "subnets": []}, "未知字段"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 1},
                              {"src": 1, "tgt": 2, "weight": 2.0, "step": 1}],
      "subnets": []}, "重复"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 1},
                              {"src": 1, "tgt": 2, "weight": 1.0, "step": 2}],
      "subnets": []}, "重复"),
    ({"version": 1, "edge": [], "subnets": []}, "未知顶层字段"),
])
def test_load_rejects_invalid_topology(tmp_path, bad, needle):
    p = tmp_path / "bad_topo.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        sc.load_subnet_config(str(p))
    assert needle in str(ei.value), str(ei.value)


@pytest.mark.parametrize("cls,runtime", CASES)
def test_old_config_without_topology_unchanged(cls, runtime, monkeypatch):
    """无 neurons / edges 的旧配置：行为与扩展前一致，新键为 0 / 空。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    res = sc.apply_subnet_config(net, _clock_cfg())
    assert res["applied"] == ["clock", "readout"]
    assert res["neurons_created"] == [] and res["edges_created"] == []
    assert res["edges_existing"] == 0
    assert len(net.neurons) == N_NEURONS and net.num_neurons == N_NEURONS
    assert net.subnet_rest == {"clock": "persist"}
    assert net._persist_ids() == frozenset(RING)


@pytest.mark.parametrize("cls,runtime", CASES)
def test_apply_topology_build_from_scratch(cls, runtime, monkeypatch):
    """扩展配置从零建：新神经元（id 30 在 N=24 的网里不存在）→ 2 条边 → 子网。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert len(net.neurons) == N_NEURONS
    cfg = _topo_cfg()
    assert sc.validate_subnet_config(net, cfg) == []
    res = sc.apply_subnet_config(net, cfg)
    assert res["errors"] == [] and res["applied"] == ["clock", "readout"]
    assert net._persist_ids_cache is None            # P 缓存被置空（先查再读）
    assert res["neurons_created"] == [NEW_N]
    assert res["edges_created"] == [[0, NEW_N], [NEW_N, 1]]
    assert res["edges_existing"] == 0
    assert res["mode"] == {"clock": "live", "readout": "live"}
    # 拓扑真的落地了
    assert len(net.neurons) == NEW_N + 1 and net.num_neurons == NEW_N + 1
    n30 = net.neurons[NEW_N]
    assert n30.id == NEW_N and n30.neuron_type == NeuronType.EXCITATORY
    assert n30.threshold == pytest.approx(0.8) and n30.decay == pytest.approx(0.95)
    c1 = net.out_edges[0][NEW_N]
    c2 = net.out_edges[NEW_N][1]
    assert c1.weight == pytest.approx(1.2) and c1.step == 1
    assert c2.weight == pytest.approx(1.2) and c2.step == 1
    assert net.in_edges[NEW_N][0] is c1 and net.in_edges[1][NEW_N] is c2
    # 子网状态
    assert net.subnet_rest == {"clock": "persist"}
    assert net.subnet_ahp == {"clock": 0.0, "readout": 0.0}
    assert net.subnet_out_allow == {"clock": frozenset({NEW_N, READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)
    assert [net.neurons[i].subnet for i in RING] == ["clock"] * 3
    assert n30.subnet == "readout" and n30.ahp_u == 0.0
    assert net.neurons[INP].subnet == ""
    # 新读出真的参与传播：环 0 放电 → NEW_N（阈值 0.8，w=1.2）下一拍放电
    wins = [_run_window(net, [INP, SEED])] + [_run_window(net, [INP]) for _ in range(2)]
    r0 = _ticks_of(wins, (0,))
    ro = _ticks_of(wins, (NEW_N,))
    assert r0 and ro and all((t - 1) in r0 for t in ro)
    for w in wins[1:]:
        assert w["rest"]["fallback_reset"] is False
        assert w["rest"]["persist_neurons"] == 3


@pytest.mark.parametrize("cls,runtime", CASES)
def test_topology_apply_idempotent(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    cfg = _topo_cfg()
    r1 = sc.apply_subnet_config(net, cfg)
    s1 = _full(net)
    assert r1["neurons_created"] == [NEW_N] and len(r1["edges_created"]) == 2
    assert r1["edges_existing"] == 0
    r2 = sc.apply_subnet_config(net, cfg)
    assert r2["neurons_created"] == [] and r2["edges_created"] == []
    assert r2["edges_existing"] == 2
    assert r2["applied"] == r1["applied"] and r2["errors"] == []
    assert r2["mode"] == r1["mode"] and r2["stp_off_edges"] == r1["stp_off_edges"]
    assert _full(net) == s1
    assert sc.validate_subnet_config(net, cfg) == []      # 校验同样幂等


@pytest.mark.parametrize("cls,runtime", CASES)
def test_topology_errors_are_atomic(cls, runtime, monkeypatch):
    """拓扑 / 已存在参数 / 越权边任一错误：strict 与 non-strict 都零创建。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    snap0 = _full(net)
    cases = [
        # 端点 999 既不在现有网络里，也没在本次声明的 neurons 里
        ({"edges": [{"src": 0, "tgt": NEW_N, "weight": 1.2, "step": 1},
                    {"src": NEW_N, "tgt": 999, "weight": 1.2, "step": 1}]}, "999"),
        # 已存在神经元类型不一致（0 是 EXC）
        ({"neurons": [{"id": NEW_N, "type": "exc"}, {"id": 0, "type": "inh"}]},
         "不一致"),
        # 已存在神经元阈值不一致（PHASE_OUT = 1.5）
        ({"neurons": [{"id": NEW_N, "type": "exc"},
                      {"id": PHASE_OUT, "type": "exc", "threshold": 2.0}]},
         "threshold"),
        # 已存在边权重不一致（0→READOUT 是 1.2）
        ({"edges": [{"src": 0, "tgt": READOUT, "weight": 2.0, "step": 1}]}, "weight"),
        # 已存在边 step 不一致（0→READOUT step=1）
        ({"edges": [{"src": 0, "tgt": READOUT, "weight": 1.2, "step": 2}]}, "step"),
    ]
    for patch, needle in cases:
        cfg = _topo_cfg()
        for key in ("neurons", "edges", "allow"):
            if key in patch:
                if key == "allow":
                    cfg["subnets"][0]["allow_out_to"] = list(patch[key])
                else:
                    cfg[key] = patch[key]
        msgs = sc.validate_subnet_config(net, cfg)
        assert any(needle in m for m in msgs), (needle, msgs)
        for strict in (True, False):
            res = sc.apply_subnet_config(net, cfg, strict=strict)
            assert res["applied"] == [] and res["mode"] == {}
            assert res["errors"] and res["skipped"] == ["clock", "readout"]
            assert res["neurons_created"] == [] and res["edges_created"] == []
            assert res["edges_existing"] == 0
            assert _full(net) == snap0, (needle, strict)

    # 声明了 persist 子网白名单之外的出边（子网级错误）：strict 一样零创建；
    # non-strict 按既有语义跳过 clock、照常应用 readout（拓扑随之落地）
    bad = _topo_cfg(edges=[{"src": 0, "tgt": NEW_N, "weight": 1.2, "step": 1}],
                    allow=[READOUT, PHASE_OUT])
    msgs = sc.validate_subnet_config(net, bad)
    assert any("越权" in m for m in msgs), msgs
    res = sc.apply_subnet_config(net, bad, strict=True)
    assert res["applied"] == [] and res["errors"] and res["skipped"] == ["clock", "readout"]
    assert res["neurons_created"] == [] and res["edges_created"] == []
    assert _full(net) == snap0
    res2 = sc.apply_subnet_config(net, bad, strict=False)
    assert res2["applied"] == ["readout"] and res2["skipped"] == ["clock"]
    assert res2["errors"] and res2["neurons_created"] == [NEW_N]
    assert net.subnet_rest == {} and net.neurons[NEW_N].subnet == "readout"


@pytest.mark.parametrize("cls", CLASSES)
def test_validate_simulates_declared_edges(cls, monkeypatch):
    """校验把声明拓扑算进虚拟拓扑：persist 读出边不误报，白名单外照样报越权。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _full(net)
    # 网上还没有 0→NEW_N 这条边，但本次声明了，且 NEW_N 在 allow_out_to 里 → 合法
    assert sc.validate_subnet_config(net, _topo_cfg()) == []
    # allow_out_to 不含 NEW_N → 声明的那条边就是越权出边
    msgs = sc.validate_subnet_config(net, _topo_cfg(allow=[READOUT, PHASE_OUT]))
    assert any("越权" in m and "(%d, %d)" % (0, NEW_N) in m for m in msgs), msgs
    # 只声明边、不声明神经元 NEW_N → 端点不在现有网络 ∪ 声明的 neurons 里
    msgs2 = sc.validate_subnet_config(net, _topo_cfg(neurons=[]))
    assert any(str(NEW_N) in m for m in msgs2), msgs2
    # 非 persist 子网的出边不受白名单约束：readout(30) → 主网(16) 的声明边合法
    ok2 = _topo_cfg(edges=[{"src": 0, "tgt": NEW_N, "weight": 1.2, "step": 1},
                           {"src": NEW_N, "tgt": INP, "weight": 1.2, "step": 1}])
    assert sc.validate_subnet_config(net, ok2) == []
    assert _full(net) == snap0                      # 校验不改 snn


@pytest.mark.parametrize("cls", CLASSES)
def test_apply_topology_only_no_subnets(cls, monkeypatch):
    """只声明拓扑、subnets 为空：照样落地（applied=[]），再 apply 幂等。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    cfg = {"version": 1,
           "neurons": [{"id": NEW_N, "type": "exc"}],
           "edges": [{"src": 0, "tgt": NEW_N, "weight": 1.2, "step": 1}],
           "subnets": []}
    res = sc.apply_subnet_config(net, cfg)
    assert res["applied"] == [] and res["errors"] == []
    assert res["neurons_created"] == [NEW_N]
    assert res["edges_created"] == [[0, NEW_N]]
    assert net.neurons[NEW_N].threshold == pytest.approx(1.0)      # 缺省 1.0
    assert net.neurons[NEW_N].decay == pytest.approx(0.95)         # 缺省 0.95
    res2 = sc.apply_subnet_config(net, cfg)
    assert res2["neurons_created"] == [] and res2["edges_created"] == []
    assert res2["edges_existing"] == 1


@pytest.mark.parametrize("cls", CLASSES)
def test_apply_creates_unused_placeholder_slot(cls, monkeypatch):
    """id 在 neurons 列表里但从未用过的占位槽：视为不存在 → add_neuron 创建。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    assert len(net.neurons) == N_NEURONS
    assert 10 not in net._registered_at
    assert not (net.out_edges.get(10) or {}) and not (net.in_edges.get(10) or {})
    cfg = {"version": 1,
           "neurons": [{"id": 10, "type": "inh"}],
           "edges": [{"src": 10, "tgt": INP, "weight": 1.0, "step": 1}],
           "subnets": [{"name": "inh", "neurons": [10], "ahp_u": 0.0}]}
    assert sc.validate_subnet_config(net, cfg) == []
    r1 = sc.apply_subnet_config(net, cfg)
    assert r1["errors"] == [] and r1["applied"] == ["inh"]
    assert r1["neurons_created"] == [10] and r1["edges_created"] == [[10, INP]]
    assert net.neurons[10].neuron_type == NeuronType.INHIBITORY
    assert net.neurons[10].subnet == "inh" and net.neurons[10].ahp_u == 0.0
    assert 10 in net._registered_at
    r2 = sc.apply_subnet_config(net, cfg)            # 第二次：占位已被登记 → 幂等
    assert r2["neurons_created"] == [] and r2["edges_created"] == []
    assert r2["edges_existing"] == 1
    # 已登记的非占位神经元不能改类型：把 10 声明成 exc → 报错且不改
    bad = {"version": 1, "neurons": [{"id": 10, "type": "exc"}], "subnets": []}
    msgs = sc.validate_subnet_config(net, bad)
    assert any("不一致" in m for m in msgs), msgs
    res = sc.apply_subnet_config(net, bad)
    assert res["errors"] and res["neurons_created"] == []
    assert net.neurons[10].neuron_type == NeuronType.INHIBITORY


@pytest.mark.parametrize("cls", CLASSES)
def test_topology_rollback_on_unexpected_error(cls, monkeypatch):
    """应用途中 set_subnet 意外抛错：本次新建的边 / 神经元 / 登记表一并回滚。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _full(net)

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(cls, "set_subnet", _boom)
    with pytest.raises(RuntimeError):
        sc.apply_subnet_config(net, _topo_cfg())
    monkeypatch.undo()
    assert _full(net) == snap0
    assert len(net.neurons) == N_NEURONS and NEW_N not in net.out_edges
    assert NEW_N not in net._registered_at


# ── 10. 声明式删边 edges_drop（2026-12-31）────────────────────

@pytest.mark.parametrize("bad,needle", [
    ({"version": 1, "edges_drop": "x", "subnets": []}, "edges_drop"),
    ({"version": 1, "edges_drop": ["x"], "subnets": []}, "对象"),
    ({"version": 1, "edges_drop": [{"tgt": 2}], "subnets": []}, "src"),
    ({"version": 1, "edges_drop": [{"src": 1}], "subnets": []}, "tgt"),
    ({"version": 1, "edges_drop": [{"src": -1, "tgt": 2}], "subnets": []}, "非负"),
    ({"version": 1, "edges_drop": [{"src": 1, "tgt": 1}], "subnets": []}, "不能相同"),
    ({"version": 1, "edges_drop": [{"src": 1, "tgt": 2, "weight": 1.0}], "subnets": []},
     "未知字段"),
    ({"version": 1, "edges": [{"src": 1, "tgt": 2, "weight": 1.0, "step": 1}],
      "edges_drop": [{"src": 1, "tgt": 2}], "subnets": []}, "同时出现"),
])
def test_load_rejects_invalid_edges_drop(tmp_path, bad, needle):
    p = tmp_path / "bad_drop.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        sc.load_subnet_config(str(p))
    assert needle in str(ei.value), str(ei.value)


def test_load_normalizes_edges_drop(tmp_path):
    """edges_drop 排序去重；未声明该键时规范化结果不含它（旧配置逐位一致）。"""
    p = tmp_path / "drop.json"
    p.write_text(json.dumps({
        "version": 1,
        "edges_drop": [{"src": 9, "tgt": 3}, {"src": 2, "tgt": 5},
                       {"src": 9, "tgt": 3}],
        "subnets": []}), encoding="utf-8")
    cfg = sc.load_subnet_config(str(p))
    assert cfg["edges_drop"] == [{"src": 2, "tgt": 5}, {"src": 9, "tgt": 3}]
    p2 = tmp_path / "nodrop.json"
    p2.write_text(json.dumps({"version": 1, "subnets": []}), encoding="utf-8")
    assert "edges_drop" not in sc.load_subnet_config(str(p2))


@pytest.mark.parametrize("cls,runtime", CASES)
def test_apply_edges_drop_removes_edges_and_is_idempotent(cls, runtime, monkeypatch):
    """edges_drop 真删边（out/in 两侧），重复 apply 幂等（第二次记 missing）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert 2 in net.out_edges[1] and SEED in net.in_edges[0]
    cfg = {"version": 1, "edges_drop": [{"src": 1, "tgt": 2}, {"src": SEED, "tgt": 0}],
           "subnets": []}
    assert sc.validate_subnet_config(net, cfg) == []
    res = sc.apply_subnet_config(net, cfg)
    assert res["errors"] == [] and res["applied"] == []
    assert res["edges_dropped"] == [[1, 2], [SEED, 0]]     # 按声明顺序（规范化已排序）
    assert res["edges_drop_missing"] == []
    assert 2 not in net.out_edges[1] and SEED not in net.in_edges[0]
    assert 1 not in net.in_edges[2] and 0 not in net.out_edges[SEED]
    # 环断了：1→2 与 种子→0 都没了（1→5 相位读出边是另一条，不受影响）
    assert 2 not in net.out_edges[1] and 5 in net.out_edges[1]
    assert not net.out_edges[SEED]
    st = _full(net)
    # 幂等：第二次同配置 → 不再删（记 missing），状态不变、校验仍通过
    res2 = sc.apply_subnet_config(net, cfg)
    assert res2["errors"] == [] and res2["edges_dropped"] == []
    assert res2["edges_drop_missing"] == [[1, 2], [SEED, 0]]
    assert _full(net) == st
    assert sc.validate_subnet_config(net, cfg) == []


@pytest.mark.parametrize("cls,runtime", CASES)
def test_connect_refuses_declared_dropped_edges(cls, runtime, monkeypatch):
    """edges_drop 声明删除的边不允许被任何路径重新 connect 回来（防复活）。

    线上实测（2026-12-31 live）：旧实验入边 22250/22251/22252/22254/22262→22234
    在 live 下复活，把时钟环周期从 11 拉成 5–6 → 声明删除的边必须钉死。
    """
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    assert 2 in net.out_edges[1]
    cfg = {"version": 1, "edges_drop": [{"src": 1, "tgt": 2}], "subnets": []}
    res = sc.apply_subnet_config(net, cfg)
    assert res["errors"] == [] and res["edges_dropped"] == [[1, 2]]
    # 再连同一对 → 拒绝，out/in 两侧都不出现
    assert net.connect(1, 2, weight=1.0, step=1) is False
    assert 2 not in net.out_edges[1] and 1 not in net.in_edges[2]
    # 未声明删除的边照常可连
    assert net.connect(1, SINK, weight=1.0, step=1) is True
    assert SINK in net.out_edges[1]
    # 幂等重放：仍然报 missing，不复活
    res2 = sc.apply_subnet_config(net, cfg)
    assert res2["edges_dropped"] == [] and res2["edges_drop_missing"] == [[1, 2]]
    assert 2 not in net.out_edges[1]


@pytest.mark.parametrize("cls", CLASSES)
def test_edges_drop_missing_edge_is_noop(cls, monkeypatch):
    """要删的边本来就不存在（如 16→19）→ 不算错，记 edges_drop_missing。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    st0 = _full(net)
    cfg = {"version": 1, "edges_drop": [{"src": INP, "tgt": SINK}], "subnets": []}
    assert sc.validate_subnet_config(net, cfg) == []
    res = sc.apply_subnet_config(net, cfg)
    assert res["errors"] == [] and res["edges_dropped"] == []
    assert res["edges_drop_missing"] == [[INP, SINK]]
    assert _full(net) == st0


@pytest.mark.parametrize("cls", CLASSES)
def test_edges_drop_unknown_endpoint_is_atomic(cls, monkeypatch):
    """edges_drop 端点不存在（999）→ 拓扑错误，strict 下什么都不动。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _full(net)
    cfg = {"version": 1, "edges_drop": [{"src": 0, "tgt": 999}], "subnets": []}
    msgs = sc.validate_subnet_config(net, cfg)
    assert any("edges_drop" in m and "999" in m for m in msgs), msgs
    res = sc.apply_subnet_config(net, cfg)
    assert res["errors"] == msgs and res["applied"] == []
    assert _full(net) == snap0


@pytest.mark.parametrize("cls,runtime", CASES)
def test_edges_drop_runs_before_subnet_validation(cls, runtime, monkeypatch):
    """P 有一条越权出边 0→16：不删 → 校验报越权；同一配置用 edges_drop 删掉 → 通过并真删。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build(cls)
    net.connect(0, INP, weight=1.0, step=1)         # 环 0 指向主网 INPUT（不在白名单）
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    bad = _clock_cfg()
    msgs = sc.validate_subnet_config(net, bad)
    assert any("越权" in m for m in msgs), msgs
    good = dict(bad)
    good["edges_drop"] = [{"src": 0, "tgt": INP}]
    assert sc.validate_subnet_config(net, good) == []
    res = sc.apply_subnet_config(net, good)
    assert res["errors"] == [] and res["applied"] == ["clock", "readout"]
    assert res["edges_dropped"] == [[0, INP]]
    assert INP not in net.out_edges[0] and 0 not in net.in_edges[INP]
    assert net._persist_ids() == frozenset(RING)
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}


@pytest.mark.parametrize("cls", CLASSES)
def test_edges_drop_rollback_on_unexpected_error(cls, monkeypatch):
    """删边后应用途中 set_subnet 抛错：删掉的边（原 Connection 对象）一并还原。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls)
    snap0 = _full(net)
    conn_before = net.out_edges[1][2]
    cfg = _topo_cfg()
    cfg["edges_drop"] = [{"src": 1, "tgt": 2}]

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(cls, "set_subnet", _boom)
    with pytest.raises(RuntimeError):
        sc.apply_subnet_config(net, cfg)
    monkeypatch.undo()
    assert _full(net) == snap0
    assert net.out_edges[1][2] is conn_before
    assert net.in_edges[2][1] is conn_before
    assert NEW_N not in net.out_edges and NEW_N not in net._registered_at


# ── 11. 发育器不碰 persist 子网的边（2026-12-31）──────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_development_step_evolution_skips_persist_edges(cls, monkeypatch):
    """_evolve_steps 的候选排除「任一端点在 P」的边：环边 / 种子边 / 读出边 step 不被改。"""
    from services.brain.development import DevelopmentDriver
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = cls(64)
    _tune(net)
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(SEED, NeuronType.INPUT)
    net.connect(SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=2)
    net.connect(1, 2, weight=1.2, step=3)
    net.connect(2, 0, weight=1.2, step=1)
    net.add_neuron(READOUT, NeuronType.EXCITATORY)
    net.connect(0, READOUT, weight=1.2, step=1)
    # P 外的对照边（id >= 40 才在发育器的演化区里）
    for nid in (40, 41):
        net.add_neuron(nid, NeuronType.EXCITATORY)
    net.connect(40, 41, weight=1.0, step=1)
    net.connect(41, 40, weight=1.0, step=1)
    net.set_ahp(0.15, 15)
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    sc.apply_subnet_config(net, {"version": 1, "subnets": [
        {"name": "clock", "neurons": list(RING), "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": [READOUT]}]})
    P = net._persist_ids()
    assert P == frozenset(RING)
    steps0 = {(s, t): c.step for s, d in net.out_edges.items() for t, c in d.items()}
    drv = DevelopmentDriver(net, {"step_evolve_rate": 1.0, "step_evolve_cooldown": 0})
    # 「最近邻时延」证据：40→41 lag 4（会被分位映射改步长）；环上也有证据
    net._recent_fire = {0: [1, 11, 21], 1: [3, 13, 23], 2: [6, 16, 26],
                        40: [1, 11, 21], 41: [5, 15, 25]}
    calls = []

    def _rec(s, t_, st):
        calls.append((int(s), int(t_), int(st)))
        return True

    monkeypatch.setattr(net, "set_step", _rec)
    drv._evolve_steps(time=60)
    monkeypatch.undo()
    assert calls, "P 外的对照边应仍在演化候选里（证明演化真的跑了）"
    assert all(s not in P and t_ not in P for s, t_, _ in calls), calls
    steps1 = {(s, t): c.step for s, d in net.out_edges.items() for t, c in d.items()}
    assert steps1 == steps0                 # 真实 step 一个都没变（_rec 未落值）
