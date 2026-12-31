# -*- coding: utf-8 -*-
"""按子网隔离的静息契约：持久化 + 向量化加固 + STP 豁免 + active 隐藏（2026-12-31）。

覆盖（SNN 与 SNNVectorized 各跑一遍，另有向量化专属用例）：
 1. 子网配置落盘/读回：subnet_rest / subnet_ahp / 神经元 subnet / persist 行为
    （跨窗环不断）；SNN.load / load_snn 末尾 set_ahp(全局值) 不覆盖子网 AHP
 2. 向后兼容：旧格式（无 subnet / subnet_rest / subnet_ahp 键）加载正常
 3. 存档不膨胀：无子网时不写空串键；有子网时只给 subnet 非空的神经元写键
 4. 向量化 _sync_all（inject 触发）与 _build_cache（set_ahp 触发 rebuild）
    不丢 persist 子网（P）的 _mem/_ref/_adp
 5. reset_stp 豁免 persist 子网内部边（对象路径 + 边视图数组路径）
 6. persist_hidden：get_active_neurons 排除 P（开/关各一次）

约定：所有用例显式设 ahp_u / rest_mode / rest_leak / rest_quench，
不依赖 env 默认值（容器 env 与宿主机不同）。
"""
import json
import os
import sys

import numpy as np
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized, load_snn  # noqa: E402

CLASSES = [SNN, SNNVectorized]
RING = (0, 1, 2)          # persist 子网：0→1→2→0
SYM = {0: "0", 1: "1", 2: "2"}


def _build(cls, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0, with_subnet=True):
    """主网（16=INPUT, 17/18 中间, 19=高阈值漏电槽, 20=OUTPUT）+ 可选 clock 环。"""
    net = cls(24)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0          # 关早停：每窗固定 10 tick
    net._exploration_rate = 0.0          # 关探索（否则随机改权重）
    net.rest_mode = rest_mode
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.rest_quench = 0.2
    net.max_rest_ticks = 60

    net.add_neuron(16, NeuronType.INPUT)
    net.add_neuron(17, NeuronType.EXCITATORY)
    net.add_neuron(18, NeuronType.EXCITATORY)
    net.add_neuron(19, NeuronType.EXCITATORY)
    net.add_neuron(20, NeuronType.OUTPUT)
    net.neurons[19].threshold = 10.0     # 只接收不放电 → 窗口结束留有残余膜电位
    net.connect(16, 17, weight=2.0, step=1)
    net.connect(17, 20, weight=2.0, step=2)
    net.connect(17, 19, weight=2.0, step=1)

    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)

    net.set_ahp(ahp_u, 15)               # 先全网 AHP，再由子网覆盖
    if with_subnet:
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=ring_ahp)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _tune_rest(net, rest_mode="relax"):
    """加载后显式设运行参数（不依赖 env 默认值）。"""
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


def _window(net, inputs, strength=2.0):
    """跑一个窗口，返回逐 tick 活动 / 环序列 / 主网活动 / rest 读数。"""
    t0 = net.time
    log = net._sustained_fire_log
    assert len(log) < net.SUSTAINED_LOG_CAP, "雪崩日志被裁剪，切片不可靠"
    log0 = len(log)
    out, boundary, wf, trace = net.step_with_learning(list(inputs), strength)
    span = net.time - t0
    per_tick = {}
    for t, nid in log[log0:]:
        per_tick.setdefault(int(t), []).append(int(nid))
    ring_seq = []
    main_active = []
    for t in range(t0 + 1, net.time + 1):
        act = sorted(per_tick.get(t, []))
        ring_seq.append("".join(SYM[x] for x in act if x in SYM))
        main_active.append(tuple(x for x in act if x not in SYM))
    return {
        "t0": t0, "t1": net.time, "span": span,
        "wf": {int(k): int(v) for k, v in wf.items()},
        "ring_seq": "".join(ring_seq), "main_active": main_active,
        "rest": dict(net._last_rest_info),
    }


def _expected_cycle(n):
    return ("012" * (n // 3 + 1))[:n]


def _ring_seq_since(net, log0):
    out = []
    for t, nid in net._sustained_fire_log[log0:]:
        if int(nid) in SYM:
            out.append(SYM[int(nid)])
    return "".join(out)


# ── 1. 子网配置持久化 ───────────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_subnet_config_persisted_roundtrip(cls, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_BIN", "")            # 强制走 JSON 存档
    monkeypatch.setenv("BRAIN_SNN_MODE", "vectorized" if cls is SNNVectorized else "")
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")

    net = _build(cls, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0, with_subnet=True)
    w1 = _window(net, [16, 0])
    assert w1["ring_seq"] == _expected_cycle(len(w1["ring_seq"]))

    # 存档形态：只给 P 神经元写 subnet 键；顶层写 subnet_rest / subnet_ahp
    d = net.to_dict()
    assert d["subnet_rest"] == {"clock": "persist"}
    assert d["subnet_ahp"] == {"clock": 0.0}
    nd = {x["id"]: x for x in d["neurons"]}
    assert all(nd[i].get("subnet") == "clock" for i in RING)
    assert all("subnet" not in nd[i] for i in range(24) if i not in RING)

    path = str(tmp_path / "subnet_net.json")
    assert net.save(path, force_json=True) is True
    with open(path, "r", encoding="utf-8") as f:
        blob = json.load(f)
    assert blob["subnet_rest"] == {"clock": "persist"}
    assert blob["subnet_ahp"] == {"clock": 0.0}

    # ── load_snn 读回 ──
    net2 = load_snn(path)
    assert net2 is not None and isinstance(net2, cls)
    assert net2.subnet_rest == {"clock": "persist"}
    assert net2.subnet_ahp == {"clock": 0.0}
    assert all(net2.neurons[i].subnet == "clock" for i in RING)
    assert all(net2.neurons[i].subnet == "" for i in range(24) if i not in RING)
    assert net2._persist_ids() == frozenset(RING)
    # load_snn 末尾 set_ahp(全局值) 不覆盖子网 AHP：环仍是 0，主网是全局值
    assert net2.neurons[0].ahp_u == 0.0
    assert net2.neurons[1].ahp_u == 0.0
    assert net2.neurons[2].ahp_u == 0.0
    assert net2.neurons[17].ahp_u == pytest.approx(net2.ahp_u)
    # 再显式 set_ahp(0.15) 也不覆盖子网值
    net2.set_ahp(0.15, 15)
    assert net2.neurons[0].ahp_u == 0.0
    assert net2.neurons[17].ahp_u == pytest.approx(0.15)

    # persist 行为还在：环跨窗不断、主网照常沉降（不兜底强清）
    _tune_rest(net2)
    if hasattr(net2, "invalidate_cache"):
        net2.invalidate_cache(rebuild=True)
    net2.reset_stp()
    wins = [_window(net2, [16, 0])]
    for _ in range(3):
        wk = _window(net2, [16])
        assert wk["rest"]["mode"] == "relax"
        assert wk["rest"]["fallback_reset"] is False
        assert wk["rest"]["settle_ticks"] > 0
        assert wk["rest"]["persist_neurons"] == 3
        wins.append(wk)
    all_ring = "".join(x["ring_seq"] for x in wins)
    assert all_ring == _expected_cycle(len(all_ring))
    for x in wins:
        assert len(x["ring_seq"]) == x["span"] >= 10

    # ── SNN.load 路径（classmethod）同样恢复 ──
    net3 = cls.load(path)
    assert net3 is not None
    assert net3.subnet_rest == {"clock": "persist"}
    assert net3.subnet_ahp == {"clock": 0.0}
    assert net3._persist_ids() == frozenset(RING)
    assert net3.neurons[0].ahp_u == 0.0
    assert net3.neurons[17].ahp_u == pytest.approx(net3.ahp_u)


@pytest.mark.parametrize("cls", CLASSES)
def test_old_format_without_subnet_keys_loads(cls, tmp_path):
    """旧格式（无 subnet / subnet_rest / subnet_ahp 键）加载正常，行为=无子网。"""
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [16, 0])
    d = net.to_dict()
    for nd in d["neurons"]:
        nd.pop("subnet", None)
    d.pop("subnet_rest", None)
    d.pop("subnet_ahp", None)
    # 2026-12-31：神经元级旁表（bin 定长记录装不下的字段）也一并去掉，
    # 才是真正的「旧格式」（无任何子网信息）。
    d.pop("neuron_meta", None)

    # from_dict 直接加载
    net2 = cls.from_dict(d)
    assert net2.subnet_rest == {}
    assert net2.subnet_ahp == {}
    assert net2._persist_ids() == frozenset()
    assert all(n.subnet == "" for n in net2.neurons)
    # P 为空 → reset_learning_state 清全网（环状态也被清，与旧行为一致）
    net2.neurons[0].membrane = 0.7
    net2.reset_learning_state()
    assert net2.neurons[0].membrane == 0.0

    # 文件加载
    path = str(tmp_path / "old_format.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f)
    net3 = cls.load(path)
    assert net3 is not None
    assert net3.subnet_rest == {} and net3.subnet_ahp == {}
    assert net3._persist_ids() == frozenset()
    assert all(n.subnet == "" for n in net3.neurons)


@pytest.mark.parametrize("cls", CLASSES)
def test_no_subnet_keys_written_when_empty(cls):
    """无子网时不写空串键（45k 神经元不给每个都写 "subnet": ""）。"""
    net = _build(cls, with_subnet=False)
    d = net.to_dict()
    assert "subnet_rest" not in d and "subnet_ahp" not in d
    assert all("subnet" not in nd for nd in d["neurons"])
    # 往返后仍是空
    net2 = cls.from_dict(d)
    assert net2.subnet_rest == {} and net2.subnet_ahp == {}
    assert net2._persist_ids() == frozenset()


# ── 4. 向量化：_sync_all / _build_cache 不丢 P 的数组态 ─────


def _seed_ring(net, n=4):
    """播种环并跑 n 拍（t=1:0, t=2:1, t=3:2, t=4:0）。"""
    net.inject_input(0, 1.5)
    for _ in range(n):
        net.step()


def test_vec_sync_all_keeps_persist_arrays(monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(SNNVectorized, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0)
    _seed_ring(net, 4)
    net._ensure_cache()
    idx = list(RING)
    # P 内残余态（数组是权威态：膜电位 / 适应量探针 + 自然的不应期）
    net._mem[1] = 0.77
    net._adp[2] = 0.25
    mem0 = net._mem[idx].copy()
    ref0 = net._ref[idx].copy()
    adp0 = net._adp[idx].copy()
    assert float(mem0.max()) > 0.0
    assert int(ref0.max()) > 0
    assert float(adp0.max()) > 0.0

    # 对象侧 P 态故意陈旧（模拟长期不 dirty）
    for i in RING:
        net.neurons[i].membrane = 0.0
        net.neurons[i].adapt = 0.0
        net.neurons[i].refractory_until = -1
    net.neurons[17].membrane = 0.0
    net.inject_input(17, 0.5)                   # 触发 _needs_sync
    assert net._needs_sync is True
    net._sync_all()                             # step 开头的同一条路径

    assert np.array_equal(net._mem[idx], mem0)
    assert np.array_equal(net._ref[idx], ref0)
    assert np.array_equal(net._adp[idx], adp0)
    assert float(net._mem[17]) == pytest.approx(0.5)    # 非 P 仍从对象同步

    # 撤掉探针，验证环相位没丢：继续跑，严格 012 轮转
    net._mem[1] = 0.0
    net._adp[2] = 0.0
    log0 = len(net._sustained_fire_log)
    for _ in range(6):
        net.step()
    seq = _ring_seq_since(net, log0)
    # t=4 时 0 刚放完 → 接着必须是 1,2,0,...
    assert seq == ("120" * 3)[:len(seq)]


def test_vec_set_ahp_rebuild_keeps_persist_arrays(monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(SNNVectorized, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0)
    _seed_ring(net, 4)
    net._ensure_cache()
    idx = list(RING)
    # P 内残余态探针（数组权威态）
    net._mem[1] = 0.77
    net._adp[2] = 0.25
    mem0 = net._mem[idx].copy()
    ref0 = net._ref[idx].copy()
    adp0 = net._adp[idx].copy()
    assert float(mem0.max()) > 0.0
    assert int(ref0.max()) > 0
    assert float(adp0.max()) > 0.0

    # 对象侧 P 态故意陈旧
    for i in RING:
        net.neurons[i].membrane = 0.0
        net.neurons[i].adapt = 0.0
        net.neurons[i].refractory_until = -1

    net.set_ahp(0.15, 15)            # → invalidate_cache(rebuild=True) → _build_cache
    assert net._cache_valid is True
    assert np.array_equal(net._mem[idx], mem0)
    assert np.array_equal(net._ref[idx], ref0)
    assert np.array_equal(net._adp[idx], adp0)
    assert net.neurons[0].ahp_u == 0.0                  # 子网 AHP 覆盖仍在
    assert net.neurons[17].ahp_u == pytest.approx(0.15)

    # 撤掉探针，验证相位连续
    net._mem[1] = 0.0
    net._adp[2] = 0.0
    log0 = len(net._sustained_fire_log)
    for _ in range(6):
        net.step()
    seq = _ring_seq_since(net, log0)
    # t=4 时 0 刚放完 → 接着必须是 1,2,0,...
    assert seq == ("120" * 3)[:len(seq)]
    assert np.array_equal(net._adp[idx], np.zeros(3, dtype=np.float32))


def test_vec_inject_into_persist_reaches_array(monkeypatch):
    """外部注入 P 节点：数组是权威态（_sync_all 不从对象读 P），注入不能丢。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(SNNVectorized, rest_mode="relax", ahp_u=0.15, ring_ahp=0.0)
    net._ensure_cache()
    net.inject_input(0, 1.5)
    net.inject_pattern([0], 0.5)
    net.inject_weighted({0: 0.25})
    assert float(net._mem[0]) == pytest.approx(2.25)
    net.step()
    assert net.neurons[0].fire_count == 1
    log0 = len(net._sustained_fire_log)
    for _ in range(3):
        net.step()
    assert _ring_seq_since(net, log0) == "120"   # 0 在上一拍已放 → 接着 1,2,0


# ── 5. reset_stp 豁免 P 内边 ─────────────────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_reset_stp_exempts_persist_edges_objects(cls, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [16, 0])
    ring_conns = [net.out_edges[a][b] for a, b in ((0, 1), (1, 2), (2, 0))]
    main_conn = net.out_edges[16][17]
    for c in ring_conns:
        assert c.st_dep > 0.0 and c.st_fac > 0.0 and c.st_last_fire >= 0
    assert main_conn.st_dep > 0.0

    snap = [(c.st_dep, c.st_fac, c.st_last_fire) for c in ring_conns]
    net.reset_stp()
    for c, s in zip(ring_conns, snap):
        assert (c.st_dep, c.st_fac, c.st_last_fire) == s
    assert main_conn.st_dep == 0.0
    assert main_conn.st_fac == 0.0
    assert main_conn.st_last_fire == -1
    # 再调一次（touched 已空）也不清 P
    net.reset_stp()
    for c, s in zip(ring_conns, snap):
        assert (c.st_dep, c.st_fac, c.st_last_fire) == s


def test_reset_stp_exempts_persist_edges_view(monkeypatch):
    """边视图数组路径（BRAIN_SNN_RUNTIME=view）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "view")
    net = _build(SNNVectorized, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    _window(net, [16, 0])
    v = net._edge_view
    assert v is not None
    pos = {(int(s), int(t)): i
           for i, (s, t) in enumerate(zip(v.src_sorted, v.tgt))}
    ring_pos = [pos[(0, 1)], pos[(1, 2)], pos[(2, 0)]]
    main_pos = pos[(16, 17)]
    for p in ring_pos:
        assert v.st_dep[p] > 0.0 and v.st_fac[p] > 0.0 and v.st_last[p] >= 0
    assert v.st_dep[main_pos] > 0.0

    snap = [(float(v.st_dep[p]), float(v.st_fac[p]), int(v.st_last[p]))
            for p in ring_pos]
    net.reset_stp()
    for p, s in zip(ring_pos, snap):
        assert (float(v.st_dep[p]), float(v.st_fac[p]), int(v.st_last[p])) == s
    assert float(v.st_dep[main_pos]) == 0.0
    assert float(v.st_fac[main_pos]) == 0.0
    assert int(v.st_last[main_pos]) == -1
    # 被豁免的下标留在 touched 里；再调一次仍不清 P
    assert len(v.touched) >= 1
    net.reset_stp()
    for p, s in zip(ring_pos, snap):
        assert (float(v.st_dep[p]), float(v.st_fac[p]), int(v.st_last[p])) == s


# ── 6. persist_hidden：active 读出隐藏 P ────────────────────


@pytest.mark.parametrize("cls", CLASSES)
def test_persist_hidden_toggle(cls, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    net = _build(cls, rest_mode="relax", ahp_u=0.0, with_subnet=True)
    net.persist_hidden = False
    net.inject_input(0, 1.5)            # P（环）
    net.inject_input(16, 2.0)           # 主网 INPUT
    net.step()
    act = set(net.get_active_neurons())
    assert 0 in act and 16 in act

    net.persist_hidden = True
    act2 = set(net.get_active_neurons())
    assert 0 not in act2
    assert act2 == {16}


def test_persist_hidden_env(monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_PERSIST_HIDDEN", "1")
    assert SNN(4).persist_hidden is True
    assert SNNVectorized(4).persist_hidden is True
    monkeypatch.setenv("BRAIN_SNN_PERSIST_HIDDEN", "0")
    assert SNN(4).persist_hidden is False
    monkeypatch.delenv("BRAIN_SNN_PERSIST_HIDDEN", raising=False)
    assert SNN(4).persist_hidden is False
    assert SNNVectorized(4).persist_hidden is False
