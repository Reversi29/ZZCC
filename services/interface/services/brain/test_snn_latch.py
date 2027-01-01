# -*- coding: utf-8 -*-
"""采样即清零原语（clear_on）+ 8 神经元最小 latch 单测（2026-12-31）。

原语语义（``set_subnet(..., clear_on=[...])`` → ``SNN.subnet_clear_on``）：
触发神经元在 t 拍放电 → 该子网全部神经元在 **t+1 拍末**（衰减之后）膜电位清零。
等价于一条 step=1 的「清零沿」：先让目标照常判阈/放电（采样），下一拍把残留
清掉（清零）。未声明 → 空 dict → 全路径逐位零变化。

8 神经元 latch（2-bit 寄存器的地基）：
  0,1 时钟环（persist, decay=1.0, 周期 11）→ 2,3 保持（persist, decay=1.0）
  4,5 置位输入（S0→H0 0.6、S1→H1 0.6，单次置位只给到 0.6，低于阈值）
  6   复位输入（只当清零沿的触发者，不连边）  7 读出（H0/H1 → O 1.2）
  读出沿：C0→H0/H1 各 0.6，把「已存 0.6」顶过阈值 → O 放电；拍末清零沿把
  残留（含未读出时被顶到 0.6 的空值）一起清掉 → 每个周期从 0 开始。
  ⇒ 「set 一次 → 跨窗保持 0.6（persist 不被沉降清 + decay=1.0 不衰减）
     → 时钟沿读出一次 → 自动归零」；reset 沿把已置位清掉。

覆盖（SNN / SNNVectorized 对象路径 / SNNVectorized view 路径 三条）：
 1. 未声明 clear_on：存档不写键、set_subnet 空列表会清掉声明、旧存档读回空 dict
 2. 清零沿：门每周期从 0 累加，不清零则第二个周期被顶过阈值（假阳性），
    清零后每周期只累到 0.6、永不放
 3. latch：置位 → 跨窗保持（含 settle_to_rest 之后）→ 时钟沿读出一次 → 归零
 4. latch：reset 沿把已置位清掉，此后读出沿不再放电
 5. 配置 schema：clear_on 规范化（排序去重）、非整数/负 id 报错、apply 生效

约定：显式设 ahp_u / rest_mode / rest_leak / rest_quench / max_rest_ticks，
STP 显式关——不依赖 env 默认值。
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain import snn_subnet_config as sc  # noqa: E402
from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

CASES = [(SNN, "objects"), (SNNVectorized, "objects"), (SNNVectorized, "view")]

# ── latch 编号 ──────────────────────────────────────────────
C0, C1 = 0, 1
H0, H1 = 2, 3
S0, S1 = 4, 5
RST = 6
OUT = 7
N_LATCH = 8
RING_W, RING_S1, RING_S2 = 1.2, 5, 6     # 周期 11
SEED, PULSE = 1.2, 1.2                   # 注入：1.2 直接过阈（阈值 1.0）

# ── 门探针编号（5 神经元）──────────────────────────────────
A, G, GC0, GC1 = 0, 1, 2, 3
N_GATE = 4


# ── 构件 ────────────────────────────────────────────────────

def _tune(net, rest_mode="relax"):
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


def _inject(net, nid, strength=PULSE):
    """注入一个脉冲：数组态（权威）+ 对象态双写。

    不用 net.inject_input()：它置 _needs_sync=True，下一步 _sync_all 会把非 P
    节点的数组值从「滞后一拍」的对象值重读，正在衰减的门会被复活（实测把
    decay=0.95 的接受窗从 8 拉成 21）。见 tools/snn_gate_probe.py 的同名说明。
    """
    if hasattr(net, "_ensure_cache"):
        net._ensure_cache()
        new = float(net._mem[nid]) + float(strength)
        net._mem[nid] = new
        net.neurons[nid].membrane = new
    else:
        net.neurons[nid].membrane += float(strength)


def _mem(net, nid):
    if hasattr(net, "_ensure_cache"):
        return float(net._mem[nid])
    return float(net.neurons[nid].membrane)


def _build_latch(cls, runtime="objects", clear=True):
    """8 神经元 latch：时钟环 + 2 位保持 + 2 路置位 + 复位 + 读出。"""
    net = cls(N_LATCH)
    _tune(net)
    net.set_ahp(0.15, 15)
    net.connect(C0, C1, weight=RING_W, step=RING_S1)
    net.connect(C1, C0, weight=RING_W, step=RING_S2)
    for h in (H0, H1):
        net.neurons[h].decay = 1.0        # 跨拍不衰减
    net.connect(S0, H0, weight=0.6, step=1)
    net.connect(S1, H1, weight=0.6, step=1)
    net.connect(C0, H0, weight=0.6, step=1)
    net.connect(C0, H1, weight=0.6, step=1)
    net.connect(H0, OUT, weight=1.2, step=1)
    net.connect(H1, OUT, weight=1.2, step=1)
    net.set_subnet([C0, C1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[H0, H1])
    net.set_subnet([H0, H1], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[OUT],
                   clear_on=([C0, RST] if clear else None))
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _build_gate(cls, runtime="objects", clear=True):
    """4 神经元：A→G(0.6) 单路 + 时钟环；G 每周期被 A 顶到 0.6。"""
    net = cls(N_GATE)
    _tune(net)
    net.set_ahp(0.15, 15)
    net.connect(A, G, weight=0.6, step=1)
    net.connect(GC0, GC1, weight=RING_W, step=RING_S1)
    net.connect(GC1, GC0, weight=RING_W, step=RING_S2)
    net.neurons[G].decay = 1.0
    net.set_subnet([GC0, GC1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[G])
    net.set_subnet([G], "gate", rest_mode="persist", ahp_u=0.0,
                   clear_on=([GC0] if clear else None))
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _run(net, plan, horizon=30):
    """plan: {tick: [(nid, strength), ...]}；返回逐 tick 放电集合。"""
    fires = {}
    for t in range(1, horizon + 1):
        for nid, s in plan.get(t, ()):
            _inject(net, nid, s)
        net.step()
        f = {n.id for n in net.neurons if n.last_fire_time == t}
        if f:
            fires[t] = f
    return fires


# ── 1. 未声明 → 惰性 ────────────────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_clear_on_inert_when_undeclared(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch(cls, runtime, clear=False)
    assert net.subnet_clear_on == {}
    assert net._clear_map_cache is None
    d = net.to_dict()
    assert "subnet_clear_on" not in d and "clear_due" not in d
    assert cls.from_dict(d).subnet_clear_on == {}
    # 空列表 / None → 清掉该子网的声明
    net.set_subnet([H0, H1], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[OUT], clear_on=[])
    assert net.subnet_clear_on == {}
    # 旧存档（无键）读回 → 空 dict，且不报错
    d2 = {k: v for k, v in d.items() if k != "subnet_clear_on"}
    assert cls.from_dict(d2).subnet_clear_on == {}


# ── 2. 清零沿：每周期从 0 开始 ──────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_clear_on_wipes_accumulator_each_cycle(cls, runtime, monkeypatch):
    """A 在 t=3、t=14 各放一次（相邻周期）：G 每次只累到 0.6。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    plan = {1: [(GC0, SEED)], 3: [(A, PULSE)], 14: [(A, PULSE)]}

    # 不清零：第二个周期 0.6 + 0.6 = 1.2 过阈 → 假阳性
    nocl = _build_gate(cls, runtime, clear=False)
    f_nocl = _run(nocl, plan, horizon=26)
    assert 15 in f_nocl and G in f_nocl[15], "不清零应在第 2 周期被顶过阈值"

    # 清零：每个周期末被清 → 永不放（时钟照走：C0 在 1/12/23 放）
    cl = _build_gate(cls, runtime, clear=True)
    f_cl = _run(cl, plan, horizon=26)
    assert all(G not in s for s in f_cl.values()), "清零后门不该放电"
    assert [t for t, s in f_cl.items() if GC0 in s] == [1, 12, 23]


# ── 3. latch：置位 → 保持 → 读出 → 归零 ─────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_latch_set_hold_readout_clears(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch(cls, runtime)
    assert net.subnet_clear_on == {"latch": frozenset((C0, RST))}

    # t=1 种时钟环（C0 放）→ t=2 的 0.6 在拍末被清零；t=3 置位 S0
    plan = {1: [(C0, SEED)], 3: [(S0, PULSE)]}
    fires = _run(net, plan, horizon=16)

    # 保持：t=4 起到读出沿前，H0 恒 0.6（persist + decay=1.0，不被衰减/清掉）
    assert net.time == 16
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)   # 读出后被清零
    assert 14 in fires and OUT in fires[14]                # 读出沿 → O 放一次
    assert sum(1 for t, s in fires.items() if OUT in s) == 1
    # 时钟环周期 11：C0 在 1 / 12 放（22 起超出 horizon）
    assert [t for t, s in fires.items() if C0 in s] == [1, 12]

    # 逐拍轨迹：t=4..12 H0 恒 0.6（跨窗保持）
    net2 = _build_latch(cls, runtime)
    trace = {}
    for t in range(1, 17):
        for nid, s in plan.get(t, ()):
            _inject(net2, nid, s)
        net2.step()
        trace[t] = _mem(net2, H0)
    for t in range(4, 13):
        assert trace[t] == pytest.approx(0.6, rel=1e-4), "t=%d 被衰减/清掉了" % t
    assert trace[13] == pytest.approx(0.0, abs=1e-6)       # 读出沿拍末清零
    assert trace[2] == pytest.approx(0.0, abs=1e-6)        # 空值也被清零沿清掉


@pytest.mark.parametrize("cls,runtime", CASES)
def test_latch_holds_across_settle(cls, runtime, monkeypatch):
    """跨窗保持：settle_to_rest 之后 H0 仍是 0.6（persist 豁免沉降）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch(cls, runtime)
    _inject(net, S0, PULSE)
    net.step()                                             # t=1 S0 放
    net.step()                                             # t=2 到达 → H0=0.6
    assert _mem(net, H0) == pytest.approx(0.6, rel=1e-4)
    res = net.settle_to_rest(5, 0.01)
    assert 1 <= res["ticks"] <= 5 and res["quiescent"] is True
    assert _mem(net, H0) == pytest.approx(0.6, rel=1e-4)


# ── 4. latch：reset 沿 ──────────────────────────────────────

@pytest.mark.parametrize("cls,runtime", CASES)
def test_latch_reset_clears_stored_bit(cls, runtime, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch(cls, runtime)
    plan = {1: [(C0, SEED)], 3: [(S0, PULSE)], 6: [(RST, PULSE)]}
    fires = _run(net, plan, horizon=26)
    # RST 在 t=6 放 → t=7 拍末清零；此后读出沿（t=13/24）不再顶出 O
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)
    assert all(OUT not in s for s in fires.values())
    # 对照：不给 reset → O 在 t=14 放
    net2 = _build_latch(cls, runtime)
    f2 = _run(net2, {1: [(C0, SEED)], 3: [(S0, PULSE)]}, horizon=26)
    assert 14 in f2 and OUT in f2[14]


# ── 4b. latch：使能 E 门控读出 ───────────────────────────────

def _build_latch_enable(cls, runtime="objects", bit_w=0.6):
    """使能门版 latch：时钟只做节拍，读出必须由 RST（使能）沿驱动。"""
    net = cls(N_LATCH)
    _tune(net)
    net.set_ahp(0.15, 15)
    net.connect(C0, C1, weight=RING_W, step=RING_S1)
    net.connect(C1, C0, weight=RING_W, step=RING_S2)
    for h in (H0, H1):
        net.neurons[h].decay = 1.0
    net.connect(S0, H0, weight=bit_w, step=1)
    net.connect(S1, H1, weight=0.6, step=1)
    # 使能沿：RST → 保持位（读出）；时钟不再直连保持位
    net.connect(RST, H0, weight=0.8, step=1)
    net.connect(RST, H1, weight=0.8, step=1)
    net.connect(H0, OUT, weight=1.2, step=1)
    net.connect(H1, OUT, weight=1.2, step=1)
    net.set_subnet([C0, C1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[C1])
    net.set_subnet([H0, H1], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[OUT], clear_on=[RST])
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


@pytest.mark.parametrize("cls,runtime", CASES)
def test_latch_enable_gates_readout(cls, runtime, monkeypatch):
    """使能 E：无使能时保持位不放（O 不放、位不丢）；使能帧才读出一次。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch_enable(cls, runtime)
    # 置位（t=1）后一直不给使能：O 一次都不放，H0 仍保持 0.6
    fires = _run(net, {1: [(S0, PULSE)]}, horizon=8)
    assert all(OUT not in s for s in fires.values())
    assert _mem(net, H0) == pytest.approx(0.6, rel=1e-4)
    # 给使能（t=9 放）→ t=10 H0 被 0.6+0.8 顶过阈值 → t=11 O 放一次
    _inject(net, RST, PULSE)
    fires2 = _run(net, {}, horizon=12)
    assert 11 in fires2 and OUT in fires2[11]
    assert sum(1 for t, s in fires2.items() if OUT in s) == 1
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("cls,runtime", CASES)
def test_latch_enable_bit3_margin(cls, runtime, monkeypatch):
    """线上权重边距（第三步验证的电路原型）：S0→H0 0.3 + E→H0 0.8 = 1.1。

    无位时使能只到 0.8 < 1.0 不过阈（O 不放，拍末清零）；
    有位时 1.1 ≥ 1.0 过阈 → H0 放一次 → O 放一次 → 拍末清零。
    单次连续 _run（plan 的 tick 即 net.time）避免多次 _run 的 tick 重号。
    """
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch_enable(cls, runtime, bit_w=0.3)
    fires = _run(net, {
        1: [(RST, PULSE)],    # 无位使能：H0 只到 0.8 → 不放，O 不放
        8: [(S0, PULSE)],     # 置位：H0 = 0.3，低于阈值，跨拍保持
        14: [(RST, PULSE)],   # 使能：0.3 + 0.8 = 1.1 → H0 放 → O 放一次
    }, horizon=22)
    out_ticks = [t for t, s in fires.items() if OUT in s]
    assert len(out_ticks) == 1
    assert out_ticks[0] == 16
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("cls,runtime", CASES)
@pytest.mark.parametrize("s0,s1", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_latch_truth_table(cls, runtime, s0, s1, monkeypatch):
    """真值表全枚举（线上权重 0.3 / 0.6 / 0.8 / 1.2）：O = H0 ∨ H1，读后清零。

    (S0,S1) ∈ {0,1}²：t=1 置位（可选）→ t=8 使能 → t=20 再使能（应无读出）。
    线上实测 4/4 与这里一致（docs §8.14）。
    """
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch_enable(cls, runtime, bit_w=0.3)
    plan = {}
    sets = []
    if s0:
        sets.append((S0, PULSE))
    if s1:
        sets.append((S1, PULSE))
    if sets:
        plan[1] = sets
    plan[8] = [(RST, PULSE)]     # 使能：有位 → 读出；无位 → 只到 0.8 不放
    plan[20] = [(RST, PULSE)]    # 读后清零：再使能不应再读出
    fires = _run(net, plan, horizon=30)
    h0 = [t for t, s in fires.items() if H0 in s]
    h1 = [t for t, s in fires.items() if H1 in s]
    out = [t for t, s in fires.items() if OUT in s]
    assert len(h0) == (1 if s0 else 0), "H0 fires=%s" % h0
    assert len(h1) == (1 if s1 else 0), "H1 fires=%s" % h1
    assert len(out) == (1 if (s0 or s1) else 0), "OUT fires=%s" % out
    if s0 or s1:
        # 使能 t=8 → H 在 t=9 放 → O 在 t=10 放；t=20 那次使能不读出
        assert out == [10], "OUT fires=%s" % out
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)
    assert _mem(net, H1) == pytest.approx(0.0, abs=1e-6)


# ── 4c. 每 bit 一条读出（2027-01-01 第七步）───────────────────

O0, O1 = 7, 8
N_PAIR = 9


def _build_latch_pair(cls, runtime="objects", bit_w=0.3):
    """双读出对：H0 → O0、H1 → O1（每 bit 一条读出，不再共用 OR 读出）。"""
    net = cls(N_PAIR)
    _tune(net)
    net.set_ahp(0.15, 15)
    net.connect(C0, C1, weight=RING_W, step=RING_S1)
    net.connect(C1, C0, weight=RING_W, step=RING_S2)
    for h in (H0, H1):
        net.neurons[h].decay = 1.0
    net.connect(S0, H0, weight=bit_w, step=1)
    net.connect(S1, H1, weight=0.6, step=1)
    net.connect(RST, H0, weight=0.8, step=1)
    net.connect(RST, H1, weight=0.8, step=1)
    net.connect(H0, O0, weight=1.2, step=1)
    net.connect(H1, O1, weight=1.2, step=1)
    net.set_subnet([C0, C1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[C1])
    net.set_subnet([H0, H1], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[O0, O1], clear_on=[RST])
    net._sync_stp_params_to_edges()
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


@pytest.mark.parametrize("cls,runtime", CASES)
@pytest.mark.parametrize("s0,s1", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_latch_per_bit_readout(cls, runtime, s0, s1, monkeypatch):
    """真值表逐位读出：O0 放 iff s0、O1 放 iff s1（不再 OR 成一路）。

    同一套置位/使能权重（S0→H0 0.3、S1→H1 0.6、E→H 0.8、H→O 1.2）。
    """
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", runtime)
    net = _build_latch_pair(cls, runtime)
    plan = {}
    sets = []
    if s0:
        sets.append((S0, PULSE))
    if s1:
        sets.append((S1, PULSE))
    if sets:
        plan[1] = sets
    plan[8] = [(RST, PULSE)]     # 使能：读出
    plan[20] = [(RST, PULSE)]    # 读后清零：再使能不再读出
    fires = _run(net, plan, horizon=30)
    o0 = [t for t, s in fires.items() if O0 in s]
    o1 = [t for t, s in fires.items() if O1 in s]
    assert len(o0) == (1 if s0 else 0), "O0 fires=%s" % o0
    assert len(o1) == (1 if s1 else 0), "O1 fires=%s" % o1
    if s0:
        assert o0 == [10], "O0 fires=%s" % o0
    if s1:
        assert o1 == [10], "O1 fires=%s" % o1
    assert _mem(net, H0) == pytest.approx(0.0, abs=1e-6)
    assert _mem(net, H1) == pytest.approx(0.0, abs=1e-6)


def test_apply_updates_persist_whitelist_with_new_readout_edge():
    """同一份配置给已有 persist 子网新增读出边 + 更新白名单 → 不误报越权。

    回归（2027-01-01）：apply 先应用 clock，此时 latch 的白名单还是**旧**的
    （不含新落点 6）→ 扫到 latch 神经元 3 的新边 3→6 误报「越权出边」。
    修：把本批要更新的 persist 白名单先并集进 subnet_out_allow 当校验通行证。
    """
    net = SNN(6)
    _tune(net)
    net.set_ahp(0.15, 15)
    net.connect(0, 2, weight=1.2, step=1)
    net.connect(2, 4, weight=1.2, step=1)
    net.set_subnet([0, 1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[2])
    net.set_subnet([2, 3], "latch", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[4])
    cfg = {
        "version": 1,
        "neurons": [{"id": 6, "type": "output", "threshold": 1.0}],
        "edges": [{"src": 3, "tgt": 6, "weight": 1.2, "step": 1}],
        "subnets": [
            {"name": "clock", "neurons": [0, 1], "rest_mode": "persist",
             "ahp_u": 0.0, "allow_out_to": [2]},
            {"name": "latch", "neurons": [2, 3], "rest_mode": "persist",
             "ahp_u": 0.0, "allow_out_to": [4, 6]},
        ],
    }
    res = sc.apply_subnet_config(net, cfg, strict=True)
    assert res["errors"] == [], res["errors"]
    assert res["applied"] == ["clock", "latch"]
    assert net.out_edges[3][6].weight == 1.2
    assert net.subnet_out_allow["latch"] == frozenset({4, 6})


# ── 5. 配置 schema ──────────────────────────────────────────

def test_subnet_config_clear_on_schema_and_apply():
    raw = {"version": 1, "subnets": [
        {"name": "latch", "neurons": [2, 3], "rest_mode": "persist",
         "ahp_u": 0.0, "allow_out_to": [7], "clear_on": [6, 0, 6], "stp": "reset",
         "mode": "live"}]}
    norm = sc._normalize(raw)
    assert norm["subnets"][0]["clear_on"] == [0, 6]
    errs = sc._schema_errors({"version": 1, "subnets": [
        {"name": "a", "neurons": [0], "clear_on": "x"}]})
    assert any("clear_on" in e for e in errs)
    errs = sc._schema_errors({"version": 1, "subnets": [
        {"name": "a", "neurons": [0], "clear_on": [1.5]}]})
    assert any("clear_on" in e for e in errs)

    net = SNN(N_LATCH)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.set_ahp(0.15, 15)
    net.connect(C0, C1, weight=RING_W, step=RING_S1)
    net.connect(C1, C0, weight=RING_W, step=RING_S2)
    net.connect(C0, H0, weight=0.6, step=1)
    net.connect(H0, OUT, weight=1.2, step=1)
    net.set_subnet([C0, C1], "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[H0])
    res = sc.apply_subnet_config(net, raw)
    assert res["errors"] == [] and res["applied"] == ["latch"]
    assert net.subnet_clear_on == {"latch": frozenset((C0, RST))}
    # 导出 → 再导入：clear_on 保留
    dumped = sc.dump_subnet_config(net)
    latch = [s for s in dumped["subnets"] if s["name"] == "latch"][0]
    assert latch["clear_on"] == [C0, RST]
