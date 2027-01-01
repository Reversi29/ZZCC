# -*- coding: utf-8 -*-
"""ShadowSNNRegion 不应用声明式子网配置（2027-01-01）单测。

背景：ShadowSNNRegion 继承 SNNRegion.__init__，启动时也会调用
`_apply_subnet_config_on_load()`，用的是主网同一份 snn_subnets.json。
但 shadow 是「异质变体」（权重扰动 + 结构扰动），声明式配置钉死精确
权重 → 必然校验失败（线上实测：45272→45270 主网 0.3 / shadow 0.6），
启动日志里那条 `NOT applied` 就是它触发的，与主网无关。

修复：ShadowSNNRegion._SUBNET_CONFIG_DISABLED = True →
`_apply_subnet_config_on_load()` 直接返回 info（skipped="shadow"）。
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn_region import SNNRegion, ShadowSNNRegion  # noqa: E402


def test_flag_only_on_shadow_class():
    """守卫标志只挂在 ShadowSNNRegion 上，主网 SNNRegion 不受影响。"""
    assert ShadowSNNRegion._SUBNET_CONFIG_DISABLED is True
    assert getattr(SNNRegion, "_SUBNET_CONFIG_DISABLED", False) is False


def test_shadow_skips_config_apply():
    """shadow 调 _apply_subnet_config_on_load：不读配置、不报错，info 带 skipped。"""
    r = ShadowSNNRegion.__new__(ShadowSNNRegion)
    info = r._apply_subnet_config_on_load()
    assert info["skipped"] == "shadow"
    assert info["found"] is False
    assert info["applied"] == []
    assert info["errors"] == []
    assert info["path"], "仍应记录配置路径（便于排查）"
    assert r._subnet_config_info is info


def test_shadow_reload_is_noop_too():
    """reload_subnet_config 走同一入口 → 对 shadow 同样跳过。"""
    r = ShadowSNNRegion.__new__(ShadowSNNRegion)
    r._firings_state = ["x"]
    info = r.reload_subnet_config()
    assert info["skipped"] == "shadow"
    assert info["errors"] == []
    assert r._firings_state == []


def test_main_region_not_skipped(tmp_path, monkeypatch):
    """主网 SNNRegion：未设标志 → 走正常路径（配置不存在 → found=False，无 skipped）。"""
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    info = r.reload_subnet_config()
    assert "skipped" not in info
    assert info["found"] is False
    assert info["errors"] == []


# ── 启动期概念补齐不为主网声明式概念扩容（2027-01-01 第七步）──────

class _FakeRegistry:
    def __init__(self, mapping):
        self._m = mapping

    def get(self, concept):
        return self._m.get(concept)


def _light(cls, num_neurons, mapping):
    r = cls.__new__(cls)
    r.concept_registry = _FakeRegistry(mapping)
    r.snn = type("S", (), {"num_neurons": num_neurons})()
    return r


def test_bootstrap_no_grow_flag_only_on_shadow():
    assert ShadowSNNRegion._CONCEPT_BOOTSTRAP_NO_GROW is True
    assert getattr(SNNRegion, "_CONCEPT_BOOTSTRAP_NO_GROW", False) is False


def test_shadow_skips_main_only_concept():
    """shadow(45570) 遇到注册表里的 logic_bit2(45810) → 跳过（不垫默认神经元）。"""
    r = _light(ShadowSNNRegion, 45570, {"logic_bit": 45462, "logic_bit2": 45810})
    assert r._concept_bootstrap_skipped("logic_bit2") is True
    assert r._concept_bootstrap_skipped("logic_bit") is False


def test_main_never_skips_bootstrap():
    """主网：同一份映射，45810 超出 num_neurons 也照常补齐（不跳过）。"""
    r = _light(SNNRegion, 45570, {"logic_bit2": 45810})
    assert r._concept_bootstrap_skipped("logic_bit2") is False
