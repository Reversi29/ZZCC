# -*- coding: utf-8 -*-
"""逻辑位读出账本（记账型，2027-01-01）单测。

O(45275) 是「这一位 = 1」的单脉冲读出。本文件只测账本：
  - `_record_logic_bit_readout`：**按窗口**记 bit（O 本窗放电 → bit=1），
    写 `_stats["logic_bit_readout_*"]`；
  - `_decode_output` 把账本放进 `memory_updates["logic_bit_readout"]`
    （不改 decision / confidence，与 clock_readout 同模式）；
  - 常量与 latch 线上拓扑一致（O=45275、槽=45462、中继=45463）。

为什么不能看 last_fire_time：它是历史累积（推理前不 reset），O 放过一次后
永远 >= 0，用它判位值会把「这一窗读出的位」和「曾经放过电」混为一谈。
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_region import (  # noqa: E402
    SNNRegion,
    _LOGIC_BIT_OUT_NID,
    _LOGIC_BIT_RELAY_NID,
    _LOGIC_BIT_SLOT_NID,
    _LOGIC_BIT_SLOT_OUT_NID,
)


def _light():
    r = SNNRegion.__new__(SNNRegion)
    r._stats = {}
    r._last_logic_bit_readout = None
    return r


def test_constants_match_latch_topology():
    """常量必须与线上 latch 拓扑一致（O=45275、槽=45462、中继=45463）。"""
    assert _LOGIC_BIT_OUT_NID == 45275
    assert _LOGIC_BIT_SLOT_NID == 45462
    assert _LOGIC_BIT_RELAY_NID == 45463


def test_no_fire_bit_zero():
    """O 本窗没放电：只记窗数，bit=0。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[16, 17], window_fires={16: 1})
    assert info["nid"] == 45275 and info["window"] == 1
    assert info["fired"] is False and info["bit"] == 0
    assert info["fires_in_window"] == 0
    assert r._stats["logic_bit_readout_windows"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 0


def test_fire_in_window_fires_bit_one():
    """window_fires 记到 O：fired=True，bit=1。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[], window_fires={45275: 1})
    assert info["fired"] is True and info["bit"] == 1
    assert info["fires_in_window"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 1
    assert r._stats["logic_bit_readout_last"]["bit"] == 1


def test_fire_in_active_only_also_bit_one():
    """window_fires 缺失但 O 落在 active（最近 10 tick 放电集）→ bit=1。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[45275, 16], window_fires=None)
    assert info["fired"] is True and info["bit"] == 1
    assert info["fires_in_window"] == 0


def test_bit_is_window_scoped_not_cumulative():
    """上一窗放过电，本窗没放 → bit=0（不被历史放电污染）。"""
    r = _light()
    a = r._record_logic_bit_readout(active=[45275], window_fires={45275: 1})
    b = r._record_logic_bit_readout(active=[16], window_fires={16: 1})
    assert a["bit"] == 1 and b["bit"] == 0
    assert r._stats["logic_bit_readout_windows"] == 2
    assert r._stats["logic_bit_readout_fired_windows"] == 1


def test_never_raises():
    """账本内部任何异常都吞掉（返回 {}），不影响解码。"""
    r = _light()
    r._stats = None
    assert r._record_logic_bit_readout(active=[45275]) == {}
    r2 = _light()
    assert r2._record_logic_bit_readout(active=None, window_fires=None)["bit"] == 0


# ── _decode_output 集成：memory_updates["logic_bit_readout"] ─────────

def _fresh_region(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    # 不让线上 data/snn_subnets.json 被应用（避免测试依赖线上配置）
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    return r


def test_decode_output_attaches_logic_bit_readout(tmp_path, monkeypatch):
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = None
    for n in r.snn.neurons:
        if n.neuron_type == NeuronType.OUTPUT and r._decision_for_output(n.id) is not None:
            out_nid = n.id
            break
    assert out_nid is not None, "默认网络里应有带决策名的输出神经元"
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, 45275],
                           window_fires={out_nid: 1, 45275: 1})
    assert res is not None
    br = res.memory_updates["logic_bit_readout"]
    assert br["nid"] == 45275 and br["fired"] is True and br["bit"] == 1
    assert br["fires_in_window"] == 1
    assert r._stats["logic_bit_readout_windows"] == 1
    # 同窗时钟账本照记（两个账本互不干扰）
    assert "clock_readout" in res.memory_updates


def test_decode_output_records_window_even_without_output(tmp_path, monkeypatch):
    """没有输出放电（_decode_output 返回 None）也照记一窗账本。"""
    r = _fresh_region(tmp_path, monkeypatch)
    res = r._decode_output({}, active=[16], window_fires=None)
    assert res is None
    assert r._stats["logic_bit_readout_windows"] == 1
    assert r._stats["logic_bit_readout_fired_windows"] == 0


# ── 位专属读出槽（output slot，2027-01-01）─────────────────────────

def test_slot_constants():
    """读出槽 id 与「读出槽动作名」集合固定（参与竞争但不当选）。"""
    from services.brain import snn_region as sr
    assert sr._LOGIC_BIT_SLOT_OUT_NID == 45570
    assert sr._READOUT_ONLY_DECISIONS == frozenset(
        {"logic_bit", "logic_bit2", "logic_bit1", "logic_bit0"})


# ── 每 bit 一条读出（2027-01-01 第七步）────────────────────────────

def test_bit_readouts_table():
    """位读出表：bit3..bit0 各一条，O_i→槽_i→中继_i 且各有读出槽（§8.20 扩 4 位）。"""
    from services.brain import snn_region as sr
    assert set(sr._BIT_READOUTS) == {3, 2, 1, 0}
    b3, b2 = sr._BIT_READOUTS[3], sr._BIT_READOUTS[2]
    b1, b0 = sr._BIT_READOUTS[1], sr._BIT_READOUTS[0]
    assert (b3["set_nid"], b3["hold_nid"], b3["out_nid"]) == (45272, 45270, 45275)
    assert (b2["set_nid"], b2["hold_nid"], b2["out_nid"]) == (45273, 45271, 45809)
    assert (b1["set_nid"], b1["hold_nid"], b1["out_nid"]) == (46183, 46184, 46185)
    assert (b0["set_nid"], b0["hold_nid"], b0["out_nid"]) == (46189, 46190, 46191)
    # 四个读出槽互不相同，且动作名都进「只读不当选」集合
    assert {b3["slot_out_nid"], b2["slot_out_nid"],
            b1["slot_out_nid"], b0["slot_out_nid"]} == {45570, 45812, 46188, 46194}
    assert sr._READOUT_ONLY_DECISIONS == frozenset(
        str(c["concept"]) for c in sr._BIT_READOUTS.values())


def test_per_bit_ledger_reads_value():
    """按位记账：O0 放电 → value=8；O1 → value=4；两个都放 → 12；都不放 → 0。"""
    r = _light()
    a = r._record_logic_bit_readout(active=[45275], window_fires={45275: 1})
    assert a["value"] == 8
    assert a["bits"]["3"]["bit"] == 1 and a["bits"]["2"]["bit"] == 0
    b = r._record_logic_bit_readout(active=[45809], window_fires={45809: 1})
    assert b["value"] == 4
    assert b["bits"]["2"]["bit"] == 1 and b["bits"]["3"]["bit"] == 0
    # 顶层兼容键仍是 bit3
    assert b["fired"] is False and b["bit"] == 0 and b["nid"] == 45275
    c = r._record_logic_bit_readout(active=[45275, 45809],
                                    window_fires={45275: 1, 45809: 1})
    assert c["value"] == 12
    d = r._record_logic_bit_readout(active=[16], window_fires={16: 1})
    assert d["value"] == 0
    assert r._stats["logic_bit_readout_bits"]["3"]["fired_windows"] == 2
    assert r._stats["logic_bit_readout_bits"]["2"]["fired_windows"] == 2
    assert r._stats["logic_bit_readout_values"] == {"8": 1, "4": 1, "12": 1, "0": 1}


def test_per_bit_slot_fired_is_independent():
    """每位的读出槽各记各的：O0 放 + 槽0 放，不代表 bit2 的槽放。"""
    r = _light()
    info = r._record_logic_bit_readout(
        active=[45275, 45570], window_fires={45275: 1, 45570: 1})
    assert info["bits"]["3"]["slot_fired"] is True
    assert info["bits"]["2"]["slot_fired"] is False
    info2 = r._record_logic_bit_readout(
        active=[45809, 45812], window_fires={45809: 1, 45812: 1})
    assert info2["bits"]["2"]["slot_fired"] is True
    assert info2["bits"]["3"]["slot_fired"] is False


def test_decode_output_per_bit_slot_scores(tmp_path, monkeypatch):
    """_decode_output 给每位读出槽各补一个 slot_score（不进 decision）。"""
    r = _fresh_region(tmp_path, monkeypatch)
    outs = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.OUTPUT
            and r._decision_for_output(n.id) is not None]
    assert len(outs) >= 3
    slot0, slot1, real = outs[0], outs[1], outs[2]
    orig = r._decision_for_output
    monkeypatch.setattr(r, "_decision_for_output",
                        lambda nid: ("logic_bit" if nid == slot0 else
                                     "logic_bit2" if nid == slot1 else orig(nid)))
    # 把两位读出槽的 id 指到临时网的两个输出神经元上（同 test_readout_only_slot_never_wins）
    from services.brain import snn_region as sr
    monkeypatch.setitem(sr._BIT_READOUTS[3], "slot_out_nid", slot0)
    monkeypatch.setitem(sr._BIT_READOUTS[2], "slot_out_nid", slot1)
    now = int(r.snn.time)
    hid = next(n.id for n in r.snn.neurons
               if n.neuron_type == NeuronType.EXCITATORY and 16 <= n.id < 40)
    for nid, w in ((slot0, 1.2), (slot1, 2.0), (real, 0.8)):
        r.snn.neurons[nid].last_fire_time = now
        r.snn.connect(hid, nid, weight=w, step=1)
    r.snn.neurons[hid].last_fire_time = now
    res = r._decode_output({slot0: True, slot1: True, real: True},
                           active=[slot0, slot1, real, hid])
    assert res is not None and res.decision not in ("logic_bit", "logic_bit2")
    br = res.memory_updates["logic_bit_readout"]
    assert br["bits"]["3"]["slot_score"] > 0
    assert br["bits"]["2"]["slot_score"] > 0


def test_last_nonzero_keeps_last_fired_window():
    """一次 /ask 两窗（使能窗 + 收尾空窗）：last 归 0，last_nonzero 留最近读到位的那窗。"""
    r = _light()
    a = r._record_logic_bit_readout(active=[45809], window_fires={45809: 1})
    b = r._record_logic_bit_readout(active=[16], window_fires={16: 1})
    assert a["value"] == 4 and b["value"] == 0
    assert r._stats["logic_bit_readout_last"]["value"] == 0
    nz = r._stats["logic_bit_readout_last_nonzero"]
    assert nz["value"] == 4 and nz["window"] == a["window"]


def test_status_exposes_logic_bit_readout(tmp_path, monkeypatch):
    """status()["logic_bit_readout"]：窗数 / 各位计数 / 值分布 / 最近一窗。"""
    r = _fresh_region(tmp_path, monkeypatch)
    r._record_logic_bit_readout(active=[45275], window_fires={45275: 1})
    lb = r.status()["logic_bit_readout"]
    assert lb["windows"] == 1
    assert lb["bits"]["3"]["fired_windows"] == 1
    assert lb["bits"]["2"]["fired_windows"] == 0
    assert lb["values"] == {"8": 1}
    assert lb["last"]["value"] == 8
    assert lb["last_nonzero"]["value"] == 8


def test_live_config_declares_bit2_readout():
    """线上配置里 bit2 那条读出的声明一致性（snn_subnets.json + registry）。

    依赖本地 data（gitignored）：不存在则跳过。
    """
    import json
    from services.brain import snn_region as sr
    root = os.path.join(_HERE, "..", "..", "data")
    cfg_p = os.path.join(root, "snn_subnets.json")
    reg_p = os.path.join(root, "neuro_registry.json")
    if not (os.path.exists(cfg_p) and os.path.exists(reg_p)):
        pytest.skip("local data/ not present")
    cfg = json.load(open(cfg_p, encoding="utf-8"))
    reg = json.load(open(reg_p, encoding="utf-8"))
    b2 = sr._BIT_READOUTS[2]
    assert reg["output_actions"].get("logic_bit2") == b2["slot_out_nid"]
    nids = {n["id"]: n for n in cfg["neurons"]}
    assert nids[b2["out_nid"]]["type"] == "exc"
    assert nids[b2["slot_nid"]]["type"] == "input"
    assert nids[b2["slot_out_nid"]]["type"] == "output"
    assert nids[b2["slot_out_nid"]]["threshold"] == 1.0
    edges = {(e["src"], e["tgt"]): e for e in cfg["edges"]}
    assert edges[(b2["hold_nid"], b2["out_nid"])]["weight"] == 1.2
    assert edges[(b2["out_nid"], b2["slot_nid"])]["weight"] == 1.2
    assert edges[(b2["slot_nid"], b2["relay_nid"])]["weight"] == 0.4
    assert edges[(b2["out_nid"], b2["slot_out_nid"])]["weight"] == 1.2
    sn = [s for s in cfg["subnets"] if s["name"] == "logic_bit2"]
    assert sn and sn[0]["neurons"] == [b2["out_nid"], b2["slot_nid"],
                                       b2["relay_nid"], b2["slot_out_nid"]]


def test_config_creates_output_readout_slot():
    """配置可声明 type=output 的读出槽神经元 + O→槽 边（1.2/step1）+ 子网归属。"""
    from services.brain import snn_subnet_config as sc
    from services.brain.snn import SNN

    net = SNN(8)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    raw = {
        "version": 1,
        "neurons": [{"id": 8, "type": "output", "threshold": 1.0}],
        "edges": [{"src": 7, "tgt": 8, "weight": 1.2, "step": 1}],
        "subnets": [{"name": "logic_bit", "neurons": [8], "rest_mode": None,
                     "ahp_u": 0.0, "allow_out_to": [], "stp": "reset",
                     "mode": "live"}],
    }
    res = sc.apply_subnet_config(net, raw)
    assert res["errors"] == [], res["errors"]
    assert net.neurons[8].neuron_type == NeuronType.OUTPUT
    conn = net.out_edges[7][8]
    assert conn.weight == 1.2 and conn.step == 1
    # 子网归属：STDP 冻结（任一端点 subnet != ""）+ 发育器不改 step
    assert net.neurons[8].subnet == "logic_bit"


def test_readout_only_slot_never_wins(tmp_path, monkeypatch):
    """读出槽即使分数更高也不当选（decision 仍是业务输出），但仍在竞争列表里。"""
    from services.brain import snn_region as sr

    r = _fresh_region(tmp_path, monkeypatch)
    outs = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.OUTPUT
            and r._decision_for_output(n.id) is not None]
    assert len(outs) >= 2
    slot, real = outs[0], outs[1]
    orig = r._decision_for_output
    monkeypatch.setattr(r, "_decision_for_output",
                        lambda nid: "logic_bit" if nid == slot else orig(nid))
    monkeypatch.setattr(sr, "_LOGIC_BIT_SLOT_OUT_NID", slot)
    now = int(r.snn.time)
    r.snn.neurons[slot].last_fire_time = now
    r.snn.neurons[real].last_fire_time = now
    hid = next(n.id for n in r.snn.neurons
               if n.neuron_type == NeuronType.EXCITATORY and 16 <= n.id < 40)
    r.snn.neurons[hid].last_fire_time = now
    r.snn.connect(hid, slot, weight=3.0, step=1)
    res = r._decode_output({slot: True, real: True}, active=[slot, real, hid])
    assert res is not None and res.decision != "logic_bit"
    comp = res.memory_updates["snn_competition"]
    assert any(c["decision"] == "logic_bit" for c in comp)
    # 槽有独立竞争分（账本里可见），且比业务输出高 → 证明是「不当选」而非「分数低」
    slot_score = res.memory_updates["logic_bit_readout"]["slot_score"]
    real_score = next(c["score"] for c in comp if c["output_neuron"] == real)
    assert slot_score > real_score


def test_live_config_declares_logic_bit_slot():
    """线上 data/snn_subnets.json + neuro_registry.json 的位槽声明一致性。

    依赖本地 data（gitignored）：不存在则跳过。
    """
    import json
    root = os.path.join(_HERE, "..", "..", "data")
    cfg_p = os.path.join(root, "snn_subnets.json")
    reg_p = os.path.join(root, "neuro_registry.json")
    if not (os.path.exists(cfg_p) and os.path.exists(reg_p)):
        pytest.skip("local data/ not present")
    cfg = json.load(open(cfg_p, encoding="utf-8"))
    reg = json.load(open(reg_p, encoding="utf-8"))
    slot = reg["output_actions"].get("logic_bit")
    assert slot == _LOGIC_BIT_SLOT_OUT_NID
    n = [x for x in cfg["neurons"] if x["id"] == slot]
    assert n and n[0]["type"] == "output" and n[0]["threshold"] == 1.0
    e = [x for x in cfg["edges"] if x["src"] == _LOGIC_BIT_OUT_NID and x["tgt"] == slot]
    assert e and e[0]["weight"] == 1.2 and e[0]["step"] == 1
    sn = [s for s in cfg["subnets"] if s["name"] == "logic_bit"]
    assert sn and sn[0]["neurons"] == [slot]


def test_slot_fired_is_window_scoped():
    """读出槽本窗放电（slot_fired）与位值（bit）分开记：槽分常驻，不能判位。"""
    r = _light()
    info = r._record_logic_bit_readout(active=[45275], window_fires={45275: 1, 45570: 1})
    assert info["bit"] == 1 and info["slot_fired"] is True
    assert info["slot_nid"] == _LOGIC_BIT_SLOT_OUT_NID
    info2 = r._record_logic_bit_readout(active=[16], window_fires={16: 1})
    assert info2["bit"] == 0 and info2["slot_fired"] is False
    # 仅 active 命中槽（window_fires 缺）也算槽放电
    info3 = r._record_logic_bit_readout(active=[45570], window_fires=None)
    assert info3["slot_fired"] is True and info3["bit"] == 0


# ── 竞争分窗口口径开关（BRAIN_COMPETE_WINDOW，默认关）────────────────

def test_compete_window_flag_filters_historical_sources(tmp_path, monkeypatch):
    """BRAIN_COMPETE_WINDOW=1：历史放电源不计竞争分；默认关保持原口径（零回归）。"""
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    r.snn.time = 100          # 让「历史」= 0（>=0 但远在 10 步窗外）
    now = int(r.snn.time)
    hids = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.EXCITATORY and 16 <= n.id < 40][:2]
    old_src, new_src = hids[0], hids[1]
    r.snn.connect(old_src, out_nid, weight=1.0, step=1)
    r.snn.connect(new_src, out_nid, weight=1.0, step=1)
    r.snn.neurons[old_src].last_fire_time = now - 50    # 历史（窗外）
    r.snn.neurons[new_src].last_fire_time = now         # 本窗
    r.snn.neurons[out_nid].last_fire_time = now

    monkeypatch.delenv("BRAIN_COMPETE_WINDOW", raising=False)
    res_legacy = r._decode_output({out_nid: True}, active=[out_nid, new_src],
                                  window_fires={new_src: 1, out_nid: 1})
    monkeypatch.setenv("BRAIN_COMPETE_WINDOW", "1")
    res_win = r._decode_output({out_nid: True}, active=[out_nid, new_src],
                               window_fires={new_src: 1, out_nid: 1})

    def _score(res):
        return next(c["score"] for c in res.memory_updates["snn_competition"]
                    if c["output_neuron"] == out_nid)

    s_legacy, s_win = _score(res_legacy), _score(res_win)
    # old_src 的 1.0×2.0=2.0 在窗口口径下被剔除
    assert abs((s_legacy - s_win) - 2.0) < 1e-6, (s_legacy, s_win)
    # 开关不改变 decision（只改分数口径）
    assert res_legacy.decision == res_win.decision


# ── 位值进决策（BRAIN_BIT_DECISION，默认 off）────────────────────────

def test_bit_decision_mode_env(monkeypatch):
    """off（默认）/ win / write；非法值按 off；每次重读 env。"""
    from services.brain import snn_region as sr
    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    assert sr._bit_decision_mode() == "off"
    monkeypatch.setenv("BRAIN_BIT_DECISION", "win")
    assert sr._bit_decision_mode() == "win"
    monkeypatch.setenv("BRAIN_BIT_DECISION", " WRITE ")
    assert sr._bit_decision_mode() == "write"
    monkeypatch.setenv("BRAIN_BIT_DECISION", "bogus")
    assert sr._bit_decision_mode() == "off"


def test_bit_decision_default_off_no_regression(tmp_path, monkeypatch):
    """默认 off：decision 不变、decision_slot 为 None（零回归）。"""
    r = _fresh_region(tmp_path, monkeypatch)
    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, 45275],
                           window_fires={out_nid: 1, 45275: 1})
    assert res is not None
    assert res.decision == r._decision_for_output(out_nid)
    assert res.memory_updates["decision_slot"] is None
    assert res.memory_updates["logic_bit_readout"]["value"] == 8


def test_bit_decision_win_lets_readout_slot_win(tmp_path, monkeypatch):
    """win：取消读出槽过滤 → 槽分最高时 decision=logic_bit；off 时同帧不当选。"""
    from services.brain import snn_region as sr

    r = _fresh_region(tmp_path, monkeypatch)
    outs = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.OUTPUT
            and r._decision_for_output(n.id) is not None]
    assert len(outs) >= 2
    slot, real = outs[0], outs[1]
    orig = r._decision_for_output
    monkeypatch.setattr(r, "_decision_for_output",
                        lambda nid: "logic_bit" if nid == slot else orig(nid))
    monkeypatch.setattr(sr, "_LOGIC_BIT_SLOT_OUT_NID", slot)
    now = int(r.snn.time)
    for nid in (slot, real):
        r.snn.neurons[nid].last_fire_time = now
    hid = next(n.id for n in r.snn.neurons
               if n.neuron_type == NeuronType.EXCITATORY and 16 <= n.id < 40)
    r.snn.neurons[hid].last_fire_time = now
    r.snn.connect(hid, slot, weight=3.0, step=1)   # 槽分 3.0×2.0=6.0 远高于 real

    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    res_off = r._decode_output({slot: True, real: True}, active=[slot, real, hid])
    assert res_off is not None and res_off.decision != "logic_bit"

    monkeypatch.setenv("BRAIN_BIT_DECISION", "win")
    res_win = r._decode_output({slot: True, real: True}, active=[slot, real, hid])
    assert res_win is not None and res_win.decision == "logic_bit"
    assert res_win.actions[0].type == "logic_bit"
    # win 不动 write 留档
    assert res_win.memory_updates["decision_slot"] is None
    # 槽仍在竞争列表里，且分数高于业务输出（证明当选是过滤解除，不是分数变化）
    comp = res_win.memory_updates["snn_competition"]
    s_slot = next(c["score"] for c in comp if c["output_neuron"] == slot)
    s_real = next(c["score"] for c in comp if c["output_neuron"] == real)
    assert s_slot > s_real


def test_bit_decision_write_writes_value_into_decision_slot(tmp_path, monkeypatch):
    """write：本窗位读出 value=8 → decision 直写为 bit:8，原胜者留档。"""
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    monkeypatch.setenv("BRAIN_BIT_DECISION", "write")
    res = r._decode_output({out_nid: True}, active=[out_nid, 45275],
                           window_fires={out_nid: 1, 45275: 1})
    assert res is not None
    assert res.decision == "bit:8"
    assert res.actions[0].type == "bit:8"
    ds = res.memory_updates["decision_slot"]
    assert ds["mode"] == "write" and ds["value"] == 8
    assert ds["decision"] == "bit:8"
    assert ds["overrode"] == r._decision_for_output(out_nid)
    assert ds["overrode_neuron"] == out_nid
    assert r._stats["bit_decision_overrides"] == 1
    assert r.status()["bit_decision"]["overrides"] == 1
    assert r.status()["bit_decision"]["last"]["decision"] == "bit:8"


def test_bit_decision_write_value_zero_keeps_decision(tmp_path, monkeypatch):
    """write 但本窗位值=0：不写决策槽（无位可写），decision 照常。"""
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    monkeypatch.setenv("BRAIN_BIT_DECISION", "write")
    res = r._decode_output({out_nid: True}, active=[out_nid],
                           window_fires={out_nid: 1})
    assert res is not None
    assert res.decision == r._decision_for_output(out_nid)
    assert res.memory_updates["decision_slot"] is None
    assert r._stats.get("bit_decision_overrides", 0) == 0


def test_bit_decision_write_both_bits_value_12(tmp_path, monkeypatch):
    """write：bit3+bit2 同窗放电 → value=12 → decision=bit:12。"""
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    monkeypatch.setenv("BRAIN_BIT_DECISION", "write")
    res = r._decode_output({out_nid: True}, active=[out_nid, 45275, 45809],
                           window_fires={out_nid: 1, 45275: 1, 45809: 1})
    assert res is not None and res.decision == "bit:12"
    assert res.memory_updates["decision_slot"]["value"] == 12


def test_bit_decision_names_never_become_dynamic_output_slots(tmp_path, monkeypatch):
    """"bit:*" 不是动作槽：_ensure_dynamic_output_slot 拒绝注册（不污染 registry）。"""
    r = _fresh_region(tmp_path, monkeypatch)
    assert r._ensure_dynamic_output_slot("bit:8") is None
    actions = r.output_registry.all_actions() or {}
    assert "bit:8" not in actions


def test_penalty_target_skips_readout_and_bit_decisions(tmp_path, monkeypatch):
    """错误反馈惩罚目标：读出槽/logic_bit* 与 bit:* → None；业务决策照常。"""
    r = _fresh_region(tmp_path, monkeypatch)
    assert r._penalty_target("logic_bit") is None
    assert r._penalty_target("logic_bit2") is None
    assert r._penalty_target("bit:8") is None
    assert r._penalty_target("bit:0") is None
    real = r._decision_to_output_neuron("reject")
    assert real is not None and r._penalty_target("reject") == real


def test_is_bit_decision_helper():
    """表达层判定：logic_bit/logic_bit2 与 bit:N 是位值决策；其它不是。"""
    from services.brain import snn_region as sr
    assert sr._is_bit_decision("logic_bit") and sr._is_bit_decision("logic_bit2")
    assert sr._is_bit_decision("bit:4") and sr._is_bit_decision("bit:8")
    assert sr._is_bit_decision("bit:12")
    assert not sr._is_bit_decision("chat")
    assert not sr._is_bit_decision("need_info")
    assert not sr._is_bit_decision(None) and not sr._is_bit_decision("")
    assert not sr._is_bit_decision("bit") and not sr._is_bit_decision("bitx:8")


# ── win 档量级补齐（§8.19）：读出槽本窗放电 → 分数抬到业务最高分×margin ──

def _win_boost_setup(tmp_path, monkeypatch):
    from services.brain import snn_region as sr
    r = _fresh_region(tmp_path, monkeypatch)
    outs = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.OUTPUT
            and r._decision_for_output(n.id) is not None]
    assert len(outs) >= 2
    slot, real = outs[0], outs[1]
    orig = r._decision_for_output
    monkeypatch.setattr(r, "_decision_for_output",
                        lambda nid: "logic_bit" if nid == slot else orig(nid))
    monkeypatch.setitem(sr._BIT_READOUTS[3], "slot_out_nid", slot)
    now = int(r.snn.time)
    hids = [n.id for n in r.snn.neurons
            if n.neuron_type == NeuronType.EXCITATORY and 16 <= n.id < 40][:3]
    assert len(hids) == 3
    for nid in [slot, real] + hids:
        r.snn.neurons[nid].last_fire_time = now
    r.snn.connect(hids[0], slot, weight=1.2, step=1)   # 槽原分 0.1 + 1.2×2.0 = 2.5
    r.snn.connect(hids[1], real, weight=4.0, step=1)   # 业务 8.0
    r.snn.connect(hids[2], real, weight=3.0, step=1)   # 业务 6.0 → 14.0
    return r, slot, real, hids


def test_bit_decision_win_boosts_fired_slot_above_business(tmp_path, monkeypatch):
    """win + 读出槽本窗放电（位=1）：原分 0.1+2.4=2.5 抬到 14.0×1.05=14.7 → 当选 logic_bit。"""
    r, slot, real, hids = _win_boost_setup(tmp_path, monkeypatch)
    active = [45275, slot, real] + hids      # 45275=O0 本窗放电 → bit3=1
    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    res_off = r._decode_output({slot: True, real: True}, active=active)
    assert res_off.decision == r._decision_for_output(real)

    monkeypatch.setenv("BRAIN_BIT_DECISION", "win")
    res_win = r._decode_output({slot: True, real: True}, active=active)
    assert res_win.decision == "logic_bit"
    b3 = res_win.memory_updates["logic_bit_readout"]["bits"]["3"]
    assert b3["bit"] == 1 and b3["slot_fired"] is True
    assert abs(b3["slot_score_raw"] - 2.5) < 1e-6
    assert abs(b3["slot_score"] - 14.1 * 1.05) < 1e-3   # 业务最高 0.1+14.0=14.1
    comp = res_win.memory_updates["snn_competition"]
    assert next(c["score"] for c in comp if c["output_neuron"] == slot) > \
        next(c["score"] for c in comp if c["output_neuron"] == real)


def test_bit_decision_win_no_boost_when_slot_not_fired_this_window(tmp_path, monkeypatch):
    """win 但读出槽本窗没放电（位=0）：不抬分，业务照常赢（不误伤）。"""
    r, slot, real, hids = _win_boost_setup(tmp_path, monkeypatch)
    active = [real] + hids                   # 不含 O0 45275、不含读出槽
    monkeypatch.setenv("BRAIN_BIT_DECISION", "win")
    res = r._decode_output({slot: True, real: True}, active=active)
    assert res.decision == r._decision_for_output(real)
    b3 = res.memory_updates["logic_bit_readout"]["bits"]["3"]
    assert b3["slot_fired"] is False
    assert "slot_score_raw" not in b3


def test_bit_decision_margin_env(monkeypatch):
    from services.brain import snn_region as sr
    monkeypatch.delenv("BRAIN_BIT_DECISION_MARGIN", raising=False)
    assert sr._bit_decision_margin() == 1.05
    monkeypatch.setenv("BRAIN_BIT_DECISION_MARGIN", "1.5")
    assert sr._bit_decision_margin() == 1.5
    for bad in ("abc", "0", "-1", ""):
        monkeypatch.setenv("BRAIN_BIT_DECISION_MARGIN", bad)
        assert sr._bit_decision_margin() == 1.05
