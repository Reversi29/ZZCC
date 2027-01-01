# -*- coding: utf-8 -*-
"""声明式拓扑 ↔ 活网 diff（2027-01-01，§8.17）单测。

被测：snn_subnet_config.dump_subnet_config(include_topology=True) /
      snn_subnet_config.topology_diff / SNNRegion._apply_subnet_config_on_load
      info["topology_diff"]。
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType, SNN  # noqa: E402
from services.brain import snn_subnet_config as sc  # noqa: E402


def _net():
    net = SNN(8)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.add_neuron(0, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(1, NeuronType.EXCITATORY, threshold=1.2, decay=0.9)
    net.add_neuron(2, NeuronType.INPUT)
    net.connect(2, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=0.3, step=2)
    net.neurons[0].subnet = "a"
    net.neurons[1].subnet = "a"
    return net


def _cfg():
    return {
        "version": 1,
        "neurons": [
            {"id": 0, "type": "exc", "threshold": 1.0},
            {"id": 1, "type": "exc", "threshold": 1.2, "decay": 0.9},
            {"id": 2, "type": "input"},
        ],
        "edges": [
            {"src": 2, "tgt": 0, "weight": 1.2, "step": 1},
            {"src": 0, "tgt": 1, "weight": 0.3, "step": 2},
        ],
        "subnets": [{"name": "a", "neurons": [0, 1], "ahp_u": 0.0}],
    }


def test_topology_diff_ok_when_matching():
    d = sc.topology_diff(_net(), _cfg())
    assert d["ok"] is True
    for k in ("neurons_missing", "neuron_mismatch", "edges_missing",
              "edge_mismatch", "edges_undeclared"):
        assert d[k] == []


def test_topology_diff_detects_step_drift():
    """step 被发育器改掉（5 vs 声明 2）→ edge_mismatch 报 step。"""
    net = _net()
    net.out_edges[0][1].step = 5
    d = sc.topology_diff(net, _cfg())
    assert d["ok"] is False
    assert {"src": 0, "tgt": 1, "field": "step", "declared": 2, "live": 5} \
        in d["edge_mismatch"]


def test_topology_diff_detects_weight_drift():
    net = _net()
    net.out_edges[2][0].weight = 0.9
    d = sc.topology_diff(net, _cfg())
    assert d["ok"] is False
    assert d["edge_mismatch"] == [
        {"src": 2, "tgt": 0, "field": "weight", "declared": 1.2, "live": 0.9}]


def test_topology_diff_detects_missing_and_undeclared_edges():
    net = _net()
    del net.out_edges[0][1]                 # 声明边缺失
    net.connect(1, 3, weight=0.25, step=1)  # 子网节点的未声明出边（旧边残留类）
    d = sc.topology_diff(net, _cfg())
    assert d["ok"] is False
    assert d["edges_missing"] == [[0, 1]]
    assert d["edges_undeclared"] == [[1, 3]]


def test_topology_diff_declared_drop_is_not_undeclared():
    """edges_drop 里声明过的边（网上还在）不算 undeclared，但也不要求存在。"""
    net = _net()
    cfg = _cfg()
    cfg["edges_drop"] = [{"src": 0, "tgt": 1}]
    cfg["edges"] = [e for e in cfg["edges"] if (e["src"], e["tgt"]) != (0, 1)]
    d = sc.topology_diff(net, cfg)
    assert d["edges_undeclared"] == []


def test_topology_diff_neuron_mismatch_and_missing():
    net = _net()
    net.neurons[1].threshold = 0.5
    cfg = _cfg()
    cfg["neurons"].append({"id": 999, "type": "exc"})
    d = sc.topology_diff(net, cfg)
    assert d["ok"] is False
    assert d["neurons_missing"] == [999]
    assert {"id": 1, "field": "threshold", "declared": 1.2, "live": 0.5} \
        in d["neuron_mismatch"]


def test_topology_diff_never_raises():
    bad = sc.topology_diff(_net(), {"subnets": "oops"})
    assert bad["ok"] is False and "error" in bad
    assert sc.topology_diff(None, {})["ok"] is True     # 无声明 → 无可比
    assert sc.topology_diff(_net(), {})["ok"] is True


def test_dump_include_topology_off_by_default():
    net = _net()
    d = sc.dump_subnet_config(net)
    assert set(d.keys()) == {"version", "subnets"}
    d2 = sc.dump_subnet_config(net, include_topology=True)
    assert set(d2.keys()) == {"version", "subnets", "neurons", "edges"}
    assert d2["subnets"] == d["subnets"]
    assert d2["neurons"] == [
        {"id": 0, "type": "exc", "threshold": 1.0, "decay": 0.95},
        {"id": 1, "type": "exc", "threshold": 1.2, "decay": 0.9},
    ]
    assert d2["edges"] == [
        {"src": 0, "tgt": 1, "weight": 0.3, "step": 2},
    ]


def test_dump_topology_self_diff_is_ok():
    net = _net()
    d = sc.dump_subnet_config(net, include_topology=True)
    assert sc.topology_diff(net, d)["ok"] is True


def test_region_info_exposes_topology_diff(tmp_path, monkeypatch):
    """启动期应用配置后 status 里能读到 topology_diff。"""
    from services.brain.snn_region import SNNRegion

    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    cfg_path = tmp_path / "subnets.json"
    cfg_path.write_text(json.dumps({
        "version": 1,
        "subnets": [{"name": "t", "neurons": [16], "ahp_u": 0.0}],
    }), encoding="utf-8")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(cfg_path))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    info = r.reload_subnet_config()
    assert info["errors"] == []
    td = info.get("topology_diff")
    assert isinstance(td, dict) and "ok" in td


def test_in_subnet_zone_helper():
    """通用接线守卫用的 _in_subnet_zone：声明子网区 True，普通节点 False。"""
    from services.brain.snn_region import _in_subnet_zone

    assert _in_subnet_zone(45811) is True     # latch.readout（logic_bit2 中继）
    assert _in_subnet_zone(45272) is True     # latch.subnet（S0）
    assert _in_subnet_zone(45210) is True     # clock.subnet
    assert _in_subnet_zone(17) is False
