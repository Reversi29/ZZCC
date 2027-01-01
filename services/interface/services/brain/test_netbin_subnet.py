# -*- coding: utf-8 -*-
"""bin 存档（netbin）保留神经元级 subnet / AHP / adapt 字段的单测（2026-12-31）。

背景：bin 的神经元定长记录（72B）只有 id/type/threshold/…，装不下
subnet / ahp_u / ahp_tau / ahp_max / adapt；write_bin 把 neurons 列表重编码
成定长记录时这些键被静默丢掉（线上实测：clock 子网 2 个神经元读回全是 ""）。
修法：to_dict/_meta_dict 把「偏离派生值」的神经元写进 meta 顶层旁表
"neuron_meta"，from_dict 恢复（记录布局 / 版本号不动）。

覆盖（SNN 与 SNNVectorized 各跑）：
 1. 往返：set_subnet / set_ahp + 逐神经元显式 AHP/adapt 覆盖
    → to_dict → write_bin → read_bin → from_dict：subnet / ahp_u / ahp_tau /
    ahp_max / adapt 与 _persist_ids() / subnet_rest / subnet_ahp /
    subnet_out_allow 全部一致
 2. 旧档兼容：删掉 neuron_meta（= v1 存档）→ from_dict 不报错、字段为默认、
    subnet_rest 仍在
 3. 默认不膨胀：全网默认值 / 只设全局 AHP（全部等于派生值）→ to_dict 不含
    neuron_meta；子网场景旁表只含非派生条目（2 个时钟神经元）
 4. JSON 路径兼容：to_dict → json → from_dict 同样恢复（旁表在 JSON 顶层）
 5. netstore 增量写 / compact：mmap 原地 sync_from_snn 的 write_meta 也带上
    旁表；compact 整体重写后仍在
 6. load_snn（BRAIN_SNN_BIN=read）读 bin：不重放 snn_subnets.json 也能恢复
    subnet / 子网 AHP
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized, load_snn  # noqa: E402
from services.brain import netbin, netstore  # noqa: E402

CLASSES = [SNN, SNNVectorized]


@pytest.fixture(autouse=True)
def _ahp_env(monkeypatch):
    """全局 AHP 是 env 驱动的（不落盘）：往返测试必须把 env 也固定住。

    2027-01-01：此前 14 条往返断言依赖「跑测试的 shell 里恰好有
    BRAIN_SNN_AHP_U=0.15」（与线上 .env 同值）——本机 env 未设时 from_dict
    重建的网络全局 ahp=0，全部神经元 ahp_u 从 0.15 掉到 0.0，断言成对失败。
    """
    monkeypatch.setenv("BRAIN_SNN_AHP_U", "0.15")
    monkeypatch.setenv("BRAIN_SNN_AHP_TAU", "15")
    monkeypatch.setenv("BRAIN_SNN_AHP_MAX", "0.9")

RING = (0, 1, 2)          # 时钟环 0→1→2→0（persist 子网）
SEED = 3                  # INPUT → 0
READOUT = 4               # EXC：0 → readout
PHASE_OUT = 5             # EXC：0→(step=2) + 1→(step=1)
INP, MID, SINK, OUTP = 16, 17, 19, 20
N_NEURONS = 24


# ── 构件 ────────────────────────────────────────────────────

def _build(cls, with_subnet=True, ahp_u=0.15):
    """主网 + 时钟环（persist）+ 两个读出子网（ahp 0）。"""
    net = cls(N_NEURONS)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.rest_mode = "relax"
    net.add_neuron(INP, NeuronType.INPUT)
    net.add_neuron(MID, NeuronType.EXCITATORY)
    net.add_neuron(SINK, NeuronType.EXCITATORY, threshold=10.0)
    net.add_neuron(OUTP, NeuronType.OUTPUT)
    net.connect(INP, MID, weight=2.0, step=1)
    net.connect(MID, SINK, weight=2.0, step=1)
    net.connect(MID, OUTP, weight=2.0, step=2)
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(SEED, NeuronType.INPUT)
    net.connect(SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)
    net.add_neuron(READOUT, NeuronType.EXCITATORY)
    net.connect(0, READOUT, weight=1.2, step=1)
    net.add_neuron(PHASE_OUT, NeuronType.EXCITATORY, threshold=1.5, decay=0.2)
    net.neurons[PHASE_OUT].refractory = 0
    net.connect(0, PHASE_OUT, weight=1.2, step=2)
    net.connect(1, PHASE_OUT, weight=1.2, step=1)
    net.set_ahp(ahp_u, 15)
    if with_subnet:
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                       allow_out_to=[READOUT, PHASE_OUT])
        net.set_subnet([READOUT, PHASE_OUT], "readout", ahp_u=0.0)
    if hasattr(net, "invalidate_cache"):
        net.invalidate_cache(rebuild=True)
    return net


def _fields(net):
    """逐神经元 (subnet, ahp_u, ahp_tau, ahp_max, adapt) 快照。"""
    return {n.id: (n.subnet, n.ahp_u, n.ahp_tau, n.ahp_max, n.adapt)
            for n in net.neurons}


def _assert_fields_equal(a, b, msg=""):
    assert set(a) == set(b)
    for nid in sorted(a):
        sa, ua, ta, ma, aa = a[nid]
        sb, ub, tb, mb, ab = b[nid]
        assert sb == sa, "%s nid=%d subnet %r != %r" % (msg, nid, sb, sa)
        assert ub == pytest.approx(ua), "%s nid=%d ahp_u %r != %r" % (msg, nid, ub, ua)
        assert tb == ta, "%s nid=%d ahp_tau %r != %r" % (msg, nid, tb, ta)
        assert mb == pytest.approx(ma), "%s nid=%d ahp_max %r != %r" % (msg, nid, mb, ma)
        assert ab == pytest.approx(aa), "%s nid=%d adapt %r != %r" % (msg, nid, ab, aa)


def _assert_subnet_state(net):
    assert net.subnet_rest == {"clock": "persist"}
    assert net.subnet_ahp == {"clock": 0.0, "readout": 0.0}
    assert net.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}
    assert net._persist_ids() == frozenset(RING)


# ── 1. 往返 ─────────────────────────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_bin_roundtrip_subnet_ahp_adapt(cls, tmp_path):
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    # 逐神经元显式覆盖（偏离派生值：全局 0.15 / subnet_ahp 0.0）
    net.neurons[MID].ahp_u = 0.3
    net.neurons[MID].ahp_tau = 7
    net.neurons[MID].ahp_max = 0.5
    net.neurons[MID].adapt = 0.25
    net.neurons[INP].adapt = 0.05
    net.neurons[RING[0]].adapt = 0.1          # 子网神经元：派生 ahp_u=0 不再写
    net.neurons[0].ahp_tau = 9

    d = net.to_dict()
    assert "neuron_meta" in d
    nm = d["neuron_meta"]
    assert nm[str(RING[0])] == {"subnet": "clock", "ahp_tau": 9, "adapt": 0.1}
    assert nm[str(RING[1])] == {"subnet": "clock"}
    assert nm[str(READOUT)] == {"subnet": "readout"}
    assert nm[str(MID)] == {"ahp_u": 0.3, "ahp_tau": 7, "ahp_max": 0.5, "adapt": 0.25}
    assert nm[str(INP)] == {"adapt": 0.05}
    assert len(nm) == 7          # 只含非派生神经元（45k 全网默认零条目）

    bp = str(tmp_path / "net.bin")
    info = netbin.write_bin(bp, d)
    assert info["neurons"] == N_NEURONS
    back = netbin.read_bin(bp, verify=True)
    assert back.get("_bin_bad_records", 0) == 0
    assert back["neuron_meta"] == nm
    net2 = cls.from_dict(back)

    _assert_fields_equal(_fields(net), _fields(net2), msg=cls.__name__)
    _assert_subnet_state(net2)
    # 再存一次旁表不变（幂等）
    assert net2.to_dict()["neuron_meta"] == nm


@pytest.mark.parametrize("cls", CLASSES)
def test_bin_roundtrip_without_per_neuron_subnet_key(cls, tmp_path):
    """模拟 bin 读出的形态：neurons 列表里没有 per-neuron "subnet" 键，
    只有 meta 旁表 —— 子网归属仍应恢复。"""
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    bp = str(tmp_path / "net.bin")
    netbin.write_bin(bp, net.to_dict())
    back = netbin.read_bin(bp, verify=True)
    assert all("subnet" not in nd for nd in back["neurons"])   # 定长记录装不下
    net2 = cls.from_dict(back)
    _assert_fields_equal(_fields(net), _fields(net2), msg="bin-only")
    _assert_subnet_state(net2)


# ── 2. 旧档兼容 ─────────────────────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_v1_archive_without_neuron_meta(cls, tmp_path):
    """删掉 neuron_meta（= v1 存档）→ 不报错、字段为默认、subnet_rest 仍在。"""
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    d = net.to_dict()
    d.pop("neuron_meta")
    for nd in d["neurons"]:
        nd.pop("subnet", None)          # v1 bin：per-neuron subnet 也不在
    bp = str(tmp_path / "v1.bin")
    netbin.write_bin(bp, d)
    back = netbin.read_bin(bp, verify=True)
    assert "neuron_meta" not in back
    net2 = cls.from_dict(back)
    assert all(n.subnet == "" for n in net2.neurons)
    assert all(n.adapt == 0.0 for n in net2.neurons)
    # 无子网归属 → subnet_ahp 无处覆盖 → 全体 = 全局值（等价现状）
    assert all(n.ahp_u == pytest.approx(net2.ahp_u) for n in net2.neurons)
    assert net2._persist_ids() == frozenset()
    # 顶层子网配置本身仍在（旁表缺失不影响）
    assert net2.subnet_rest == {"clock": "persist"}
    assert net2.subnet_ahp == {"clock": 0.0, "readout": 0.0}
    assert net2.subnet_out_allow == {"clock": frozenset({READOUT, PHASE_OUT})}


@pytest.mark.parametrize("cls", CLASSES)
def test_neuron_meta_malformed_entries_ignored(cls):
    """脏条目（坏 id / 非 dict / 越界 / 类型错）一律跳过，不抛。"""
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    d = net.to_dict()
    for nd in d["neurons"]:
        nd.pop("subnet", None)          # 只看旁表这一条来源
    d["neuron_meta"] = {
        "not-an-id": {"subnet": "clock"},
        "-1": {"subnet": "clock"},
        str(N_NEURONS + 5): {"subnet": "clock"},
        str(INP): "oops",
        str(MID): {"ahp_u": "bad", "ahp_tau": None, "subnet": 7},
    }
    net2 = cls.from_dict(d)
    assert net2.neurons[INP].subnet == ""
    assert net2.neurons[MID].subnet == "7"
    assert net2.neurons[MID].ahp_u == pytest.approx(0.15)
    assert net2._persist_ids() == frozenset()


# ── 3. 默认不膨胀 ───────────────────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_default_network_has_no_neuron_meta(cls):
    net = cls(N_NEURONS)
    net.set_ahp(0.0, 15, 0.9)
    for n in net.neurons:
        n.ahp_u, n.ahp_tau, n.ahp_max, n.adapt = 0.0, 15, 0.9, 0.0
    d = net.to_dict()
    assert "neuron_meta" not in d
    assert cls.from_dict(d).to_dict().get("neuron_meta") is None


@pytest.mark.parametrize("cls", CLASSES)
def test_global_ahp_only_has_no_neuron_meta(cls):
    """只设全局 AHP（全网一致，全部等于派生值）→ 旁表整键不出现。"""
    net = _build(cls, with_subnet=False, ahp_u=0.15)
    d = net.to_dict()
    assert "neuron_meta" not in d
    net2 = cls.from_dict(d)
    assert all(n.ahp_u == pytest.approx(0.15) for n in net2.neurons)


@pytest.mark.parametrize("cls", CLASSES)
def test_meta_size_stays_small_with_subnets(cls, tmp_path):
    """45k 规模下旁表只含子网/非派生神经元：这里 24 神经元网只 5 条。"""
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    d = net.to_dict()
    nm = d["neuron_meta"]
    assert set(nm) == {str(i) for i in RING + (READOUT, PHASE_OUT)}
    assert len(json.dumps(nm, separators=(",", ":"))) < 200


# ── 4. JSON 路径兼容 ────────────────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_json_path_roundtrip_unchanged(cls):
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    net.neurons[MID].ahp_u = 0.3
    net.neurons[MID].adapt = 0.25
    d = net.to_dict()
    blob = json.loads(json.dumps(d, ensure_ascii=False))
    net2 = cls.from_dict(blob)
    _assert_fields_equal(_fields(net), _fields(net2), msg="json")
    _assert_subnet_state(net2)


# ── 5. netstore 增量写 / compact ────────────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_netstore_incremental_write_keeps_neuron_meta(cls, tmp_path):
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    bp = str(tmp_path / "net.bin")
    netbin.write_bin(bp, net.to_dict(), edge_headroom=64, neuron_headroom=16,
                     meta_reserve=65536)
    # 第一次增量写：无变化，但 meta 区被 _meta_dict() 重写
    st = netstore.NetStore(bp, rw=True)
    try:
        out = netstore.sync_from_snn(st, net)
        assert out["meta_bytes"] > 0
    finally:
        st.close()
    back = netbin.read_bin(bp, verify=True)
    assert "neuron_meta" in back
    _assert_fields_equal(_fields(net), _fields(cls.from_dict(back)), msg="sync1")

    # 改子网/新增一个带 AHP 的神经元 → 第二次增量写
    net.neurons[READOUT].subnet = ""            # 移出 readout 子网
    net.neurons[MID].ahp_u = 0.4
    net.neurons[MID].adapt = 0.3
    st = netstore.NetStore(bp, rw=True)
    try:
        netstore.sync_from_snn(st, net)
    finally:
        st.close()
    back = netbin.read_bin(bp, verify=True)
    # 移出子网后 ahp_u=0.0 不再等于派生值（全局 0.15）→ 显式落盘
    assert back["neuron_meta"][str(READOUT)] == {"ahp_u": 0.0}
    net2 = cls.from_dict(back)
    assert net2.neurons[READOUT].subnet == ""
    assert net2.neurons[MID].ahp_u == pytest.approx(0.4)
    assert net2.neurons[MID].adapt == pytest.approx(0.3)
    _assert_fields_equal(_fields(net), _fields(net2), msg="sync2")


@pytest.mark.parametrize("cls", CLASSES)
def test_netstore_compact_keeps_neuron_meta(cls, tmp_path):
    net = _build(cls, with_subnet=True, ahp_u=0.15)
    net.neurons[MID].ahp_u = 0.3
    bp = str(tmp_path / "net.bin")
    netbin.write_bin(bp, net.to_dict())
    netstore.compact(bp, edge_headroom=16, neuron_headroom=8)
    back = netbin.read_bin(bp, verify=True)
    net2 = cls.from_dict(back)
    _assert_fields_equal(_fields(net), _fields(net2), msg="compact")
    _assert_subnet_state(net2)


# ── 6. load_snn 读 bin（不重放子网配置）──────────────────────

@pytest.mark.parametrize("cls", CLASSES)
def test_load_snn_from_bin_restores_subnet_without_config(cls, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_BIN", "read")
    monkeypatch.setenv("BRAIN_SNN_MODE", "vectorized" if cls is SNNVectorized else "")
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    monkeypatch.setenv("BRAIN_SNN_AHP_U", "0.15")
    monkeypatch.setenv("BRAIN_SNN_AHP_TAU", "15")
    monkeypatch.setenv("BRAIN_SNN_AHP_MAX", "0.9")
    monkeypatch.delenv("BRAIN_INH_CLAMP", raising=False)
    monkeypatch.delenv("BRAIN_COMBO_GATE", raising=False)

    net = _build(cls, with_subnet=True, ahp_u=0.15)
    jp = str(tmp_path / "net.json")
    netbin.write_bin(netbin.bin_path_for(jp), net.to_dict())
    # 只放 bin，不放 json：load_snn 必须走 bin
    net2 = load_snn(jp)
    assert net2 is not None and isinstance(net2, cls)
    _assert_subnet_state(net2)
    assert net2._persist_ids() == frozenset(RING)
    assert all(net2.neurons[i].subnet == "clock" for i in RING)
    assert all(net2.neurons[i].subnet == "readout" for i in (READOUT, PHASE_OUT))
    assert all(net2.neurons[i].subnet == ""
               for i in range(N_NEURONS) if i not in RING + (READOUT, PHASE_OUT))
    # 子网 AHP 覆盖：时钟环 / 读出 0，主网 = 全局 0.15（load_snn 末尾 set_ahp 不盖掉）
    assert net2.neurons[0].ahp_u == 0.0
    assert net2.neurons[READOUT].ahp_u == 0.0
    assert net2.neurons[INP].ahp_u == pytest.approx(0.15)
    assert net2.neurons[INP].ahp_tau == 15
    assert net2.neurons[INP].ahp_max == pytest.approx(0.9)
