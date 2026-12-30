# -*- coding: utf-8 -*-
"""SNN 工具层测试（阶段①）：工具注册表 + 字源字典工具 + 不确定度探针。

只测纯逻辑（不需要构建 SNNRegion，毫秒级）：
- 注册表：注册/重名/按不确定度挑工具/成本优先/预算/调用审计
- 字典工具：结构事实查询、观察编码（只结构、无 语义标签）、未知字退化
- 不确定度探针：语块竞争 → u；无数据 → u=1；阈值判定；region 探针
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.tools import DictionaryTool, ToolRegistry, ToolSpec, default_registry  # noqa: E402
from services.brain import uncertainty as U  # noqa: E402


# ── 注册表 ───────────────────────────────────────────────

def _echo_tool(name, kind="dictionary", cost=0.0):
    return ToolSpec(name=name, description="echo", kind=kind, cost=cost,
                    fn=lambda q: {"ok": True, "echo": q},
                    encode=lambda o: {"echo": 1.0})


def test_registry_register_and_get():
    reg = ToolRegistry()
    spec = reg.register(_echo_tool("t1"))
    assert reg.get("t1") is spec
    assert reg.names() == ["t1"]
    assert reg.get("nope") is None


def test_registry_duplicate_rejected():
    reg = ToolRegistry()
    reg.register(_echo_tool("t1"))
    try:
        reg.register(_echo_tool("t1"))
        raise AssertionError("重复注册应报错")
    except ValueError:
        pass


def test_choose_respects_threshold(monkeypatch):
    reg = ToolRegistry()
    reg.register(_echo_tool("t1"))
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.5")
    assert reg.choose(0.2) is None, "u 低于阈值不该查工具"
    assert reg.choose(0.5).name == "t1", "u 等于阈值应触发"
    assert reg.choose(0.9).name == "t1"


def test_choose_prefers_free_and_respects_budget(monkeypatch):
    reg = ToolRegistry()
    reg.register(_echo_tool("teacher", kind="teacher", cost=1.0))
    reg.register(_echo_tool("dict", kind="dictionary", cost=0.0))
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.5")
    assert reg.choose(0.9).name == "dict", "本地免费工具优先于 LLM 老师"
    assert reg.choose(0.9, kind="teacher").name == "teacher"
    assert reg.choose(0.9, kind="teacher", budget=0.5) is None, "预算不够不该调老师"
    assert reg.choose(0.9, kind="dictionary", budget=0.0).name == "dict"


def test_invoke_returns_features_and_logs():
    reg = ToolRegistry()
    reg.register(_echo_tool("t1"))
    out = reg.invoke(reg.get("t1"), "江", reason="u=0.8")
    assert out["observation"]["echo"] == "江"
    assert out["features"] == {"echo": 1.0}
    assert len(reg.log) == 1 and reg.log[0]["tool"] == "t1"
    assert reg.log[0]["reason"] == "u=0.8"


def test_invoke_tool_exception_is_swallowed():
    reg = ToolRegistry()

    def boom(q):
        raise RuntimeError("boom")

    reg.register(ToolSpec(name="bad", description="", kind="dictionary", fn=boom))
    out = reg.invoke(reg.get("bad"), "x")
    assert out["observation"]["ok"] is False
    assert out["features"] == {}
    assert reg.log[-1]["ok"] is False


# ── 字典工具 ─────────────────────────────────────────────

def test_default_registry_has_dictionary():
    reg = default_registry()
    assert "dictionary" in reg.names()
    assert reg.get("dictionary").cost == 0.0


def test_dictionary_query_known_char():
    d = DictionaryTool()
    obs = d.query("江")
    assert obs["ok"] and len(obs["chars"]) == 1
    c = obs["chars"][0]
    assert c["found"] and c["radical"] == "水" and c["phonetic"] == "工"
    assert c["structure"] == "形声"
    assert c["family_size"] >= 5
    assert "radical_semantic" not in c, "不应暴露语义标签字段"


def test_dictionary_encode_only_structural_features():
    d = DictionaryTool()
    feats = d.encode(d.query("江"))
    assert feats.get("rad:水") == 1.0
    assert feats.get("sheng:工") == 1.0
    assert feats.get("shu:形声") == 1.0
    # 语义标签绝不能出现在编码里（radical_semantic 水→water）
    assert not any("water" in k or "radical_semantic" in k for k in feats)


def test_dictionary_unknown_char_degrades():
    d = DictionaryTool()
    obs = d.query("𠀀")   # 极生僻字，字源库大概率没有
    c = obs["chars"][0]
    if not c["found"]:
        assert d.encode(obs) == {}
    # 不存在的字不应抛异常
    assert d.query("")["chars"] == []


def test_dictionary_multi_char():
    d = DictionaryTool()
    obs = d.query("江河")
    assert len(obs["chars"]) == 2
    feats = d.encode(obs)
    assert feats.get("rad:水") == 1.0
    assert "sheng:工" in feats


# ── 不确定度探针 ─────────────────────────────────────────

def test_uncertainty_no_data_is_max():
    out = U.from_competition(None)
    assert out["u"] == 1.0 and out["n"] == 0
    assert U.need_tool(out["u"]) is True


def test_uncertainty_no_fire_is_max():
    out = U.from_competition({"n": 0, "reason": "no_fire"})
    assert out["u"] == 1.0 and out["reason"] == "no_fire"


def test_uncertainty_high_margin_is_confident():
    comp = {"n": 1, "p1": 1.0, "p2": 0.0, "margin": 1.0, "entropy": 0.0,
            "gate": True, "reason": ""}
    out = U.from_competition(comp)
    assert out["u"] == 0.0
    assert U.need_tool(out["u"]) is False


def test_uncertainty_low_margin_is_uncertain():
    comp = {"n": 2, "p1": 0.5, "p2": 0.45, "margin": 0.05, "entropy": 0.69,
            "gate": False, "reason": "low_margin"}
    out = U.from_competition(comp)
    assert abs(out["u"] - 0.95) < 1e-6
    assert out["gate"] is False
    assert U.need_tool(out["u"]) is True


def test_probe_reads_region_competition():
    class _R:
        _last_lexeme_comp = {"n": 3, "p1": 0.4, "p2": 0.35, "margin": 0.05,
                             "entropy": 1.05, "gate": False, "reason": "low_prob"}
        _stats = {"prediction_error": 0.3}

    p = U.probe(_R())
    assert p["need_tool"] is True and p["level"] == "高"
    assert p["prediction_error"] == 0.3
    # 没跑过推理的 region（无 _last_lexeme_comp）→ 当作不懂
    p2 = U.probe(object())
    assert p2["u"] == 1.0 and p2["need_tool"] is True


def test_threshold_env_override(monkeypatch):
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.9")
    assert U.need_tool(0.6) is False
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.1")
    assert U.need_tool(0.6) is True
