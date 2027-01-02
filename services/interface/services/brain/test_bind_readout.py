# -*- coding: utf-8 -*-
"""整合结构账本 / 开关 / 静态输出槽（2027-01-01 §8.20 Phase 1+2）单测。

覆盖：
  - 常量与线上拓扑一致（bit1/bit0 读出链、数字字槽 46195-46204、inh 46205-46208、
    bit_valid 46209 / bind_l 46210 / 结果是 46211 / bind_g 46212 / bind:result 46213）；
  - `_bind_result_enabled()`（BRAIN_BIND_RESULT，默认 on，显式 0 关闭）；
  - `_record_bind_readout` 账本（窗口口径：G 亮 ∧ 数字槽 → text「结果是 X」）；
  - `_decode_output`：off 零回归；on 时 G 亮 ∧ 数字 → decision=bind:result；
  - `_attach_bind_reply` / `_attach_lexeme_reply` 优先走整合整句；
  - `_register_static_output_slots` + `OutputRegistry.register_with_nid`；
  - 内部语块（「结果是」/数字字）不进意图候选；
  - 子网归属与 id 区（id_zones.bind.readout）；
  - 线上 data 声明一致性（依赖本地 data，缺失跳过）。
"""
import os
import sys
from types import SimpleNamespace

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain import snn_region as sr  # noqa: E402
from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.neuro_registry import OutputRegistry  # noqa: E402
from services.brain.lexeme import LexemeKB  # noqa: E402
from services.brain import id_zones  # noqa: E402

_GATE = sr._BIND_RESULT_SLOT_NID      # 46213
_L = sr._BIND_L_NID                    # 46210
_R = sr._BIND_R_SLOT_NID               # 46211
_VALID = sr._BIND_VALID_NID            # 46209
_D8 = 46203                            # 八
_D7 = 46202                            # 七


def _light():
    r = SNNRegion.__new__(SNNRegion)
    r._stats = {}
    r._last_bind_readout = None
    return r


def _fresh_region(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_SNN_RUNTIME", "objects")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    r = SNNRegion(save_path=str(tmp_path / "net.json"))
    r.probe_readonly = True
    r.auto_save = False
    return r


# ── 常量 / 表 ──────────────────────────────────────────────────────

def test_bind_constants_match_topology():
    assert sr._BIND_VALID_NID == 46209
    assert sr._BIND_L_NID == 46210
    assert sr._BIND_R_SLOT_NID == 46211
    assert sr._BIND_GATE_NID == 46212
    assert sr._BIND_RESULT_SLOT_NID == 46213
    assert sr._BIND_INH_NIDS == {0: 46205, 1: 46206, 2: 46207, 3: 46208}
    # 0 位抑制只接「该位=0 的位」的 hold：0→H0 46190、1→H1 46184、2→H2 45271、3→H3 45270
    assert sr._BIND_HOLD_NIDS == {0: 46190, 1: 46184, 2: 45271, 3: 45270}
    assert sr._DIGIT_CHARS == "零一二三四五六七八九"
    assert len(sr._DIGIT_SLOTS) == 10
    assert sr._DIGIT_SLOTS[46195] == "零" and sr._DIGIT_SLOTS[46204] == "九"
    assert sr._BIND_DECISION_NAME == "bind:result"
    assert sr._DIGIT_TEXT_PREFIX == "结果是"


def test_static_output_slots_table():
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:八"] == _D8
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:零"] == 46195
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:十"] == 47130
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:十五"] == 47135
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:结果是"] == _R
    assert sr._STATIC_OUTPUT_SLOTS["lexeme:一共"] == 47136
    assert sr._STATIC_OUTPUT_SLOTS["bind:result"] == _GATE
    assert sr._STATIC_OUTPUT_SLOTS["bind:sum"] == 47138
    # 10 数字 + 6 两位数字 + 2 模板引导语 + 2 bind 输出
    assert len(sr._STATIC_OUTPUT_SLOTS) == 20


def test_internal_lexemes_and_structural_decisions():
    assert "lexeme:结果是" in sr._INTERNAL_LEXEMES
    assert "lexeme:一共" in sr._INTERNAL_LEXEMES
    assert "lexeme:八" in sr._INTERNAL_LEXEMES and "lexeme:零" in sr._INTERNAL_LEXEMES
    assert "lexeme:十五" in sr._INTERNAL_LEXEMES
    assert len(sr._INTERNAL_LEXEMES) == 18   # 2 引导语 + 16 数字字
    # 结构化动作名 = 位读出槽 ∪ bind ∪ 内部语块
    assert "bind:result" in sr._STRUCTURAL_DECISIONS
    assert "bind:sum" in sr._STRUCTURAL_DECISIONS
    assert "lexeme:结果是" in sr._STRUCTURAL_DECISIONS
    for c in sr._READOUT_ONLY_DECISIONS:
        assert c in sr._STRUCTURAL_DECISIONS
    # 业务动作名不在其中
    assert "chat" not in sr._STRUCTURAL_DECISIONS
    assert "need_info" not in sr._STRUCTURAL_DECISIONS


# ── §8.21：模板表 / 两位数字字槽 / 线索 ─────────────────────────────

def test_bind_templates_table_and_word_slots():
    assert list(sr._BIND_TEMPLATES) == ["sum", "result"]   # 表序 = 优先级
    assert sr._BIND_TEMPLATES["sum"]["decision"] == "bind:sum"
    assert sr._BIND_TEMPLATES["sum"]["r_nid"] == 47136
    assert sr._BIND_TEMPLATES["sum"]["gate_nid"] == 47137
    assert sr._BIND_TEMPLATES["sum"]["out_nid"] == 47138
    assert sr._BIND_TEMPLATES["result"]["gate_nid"] == sr._BIND_GATE_NID
    assert sr._BIND_TEMPLATES["result"]["out_nid"] == sr._BIND_RESULT_SLOT_NID
    assert sr._BIND_DECISIONS == frozenset({"bind:sum", "bind:result"})
    # 两位数字字槽：十…十五 = 47130..47135，值 10..15
    assert sr._BIND_TEEN_TEXTS == ("十", "十一", "十二", "十三", "十四", "十五")
    assert len(sr._BIND_WORD_SLOTS) == 16
    assert sr._BIND_WORD_SLOTS[47130] == ("十", 10)
    assert sr._BIND_WORD_SLOTS[47135] == ("十五", 15)
    assert sr._BIND_WORD_SLOTS[46204] == ("九", 9)
    for t in ("一共", "总共", "合计", "加总", "求和"):
        assert sr._bind_sum_cue(f"3和5{t}是多少") is True, t
    for t in ("3加5等于几", "你好", "报销 300 元"):
        assert sr._bind_sum_cue(t) is False, t
    assert sr._bind_sum_cue("一共") is True
    assert sr._bind_sum_cue("") is False and sr._bind_sum_cue(None) is False


# ── 开关 ───────────────────────────────────────────────────────────

def test_bind_result_enabled_env(monkeypatch):
    # 2027-01-02 灰度转正：不设环境变量 = 默认 on
    monkeypatch.delenv("BRAIN_BIND_RESULT", raising=False)
    assert sr._bind_result_enabled() is True
    for on in ("1", "true", "YES", " on ", "True"):
        monkeypatch.setenv("BRAIN_BIND_RESULT", on)
        assert sr._bind_result_enabled() is True, on
    for off in ("0", "false", "", "bogus", "2"):
        monkeypatch.setenv("BRAIN_BIND_RESULT", off)
        assert sr._bind_result_enabled() is False, off


# ── 账本 ───────────────────────────────────────────────────────────

def test_ledger_gate_and_digit():
    """G 亮 + 数字槽 八 放电 → digit=八 / value=8 / text=结果是 八。"""
    r = _light()
    info = r._record_bind_readout(
        active=[],
        window_fires={_GATE: 1, _L: 1, _R: 1, _VALID: 1, _D8: 1})
    assert info["window"] == 1
    assert info["gate_fired"] is True and info["gate_fires_in_window"] == 1
    assert info["l_fired"] is True and info["r_fired"] is True
    assert info["valid_fired"] is True
    assert info["template"] == "result" and info["decision"] == "bind:result"
    assert info["digit"] == "八" and info["digit_nid"] == _D8
    assert info["digit_value"] == 8
    assert info["digits_fired"] == ["八"]
    assert info["text"] == "结果是 八"
    # 逐模板明细：result G 亮、sum G 没亮
    assert info["templates"]["result"]["gate_fired"] is True
    assert info["templates"]["result"]["text"] == "结果是 八"
    assert info["templates"]["sum"]["gate_fired"] is False
    assert info["templates"]["sum"]["text"] is None
    st = r._stats
    assert st["bind_readout_windows"] == 1
    assert st["bind_readout_gate_windows"] == 1
    assert st["bind_readout_digit_windows"] == 1
    assert st["bind_readout_digits"] == {"八": 1}
    assert st["bind_readout_values"] == {"8": 1}
    assert st["bind_readout_templates"] == {"result": 1}
    assert r._last_bind_readout["digit"] == "八"


def test_ledger_teen_word_slot():
    """Phase 3：两位数字字槽「十二」(47132) → digit=十二 / value=12 / 整句「结果是 十二」。"""
    r = _light()
    info = r._record_bind_readout(
        active=[], window_fires={_GATE: 1, _L: 1, _R: 1, _VALID: 1, 47132: 1})
    assert info["digit"] == "十二" and info["digit_nid"] == 47132
    assert info["digit_value"] == 12
    assert info["digits_fired"] == ["十二"]
    assert info["text"] == "结果是 十二"
    assert info["template"] == "result"
    assert r._stats["bind_readout_values"] == {"12": 1}


def test_ledger_sum_template_selected_and_priority():
    """bind:sum：sum 的 G(47138) 亮 → template=sum / decision=bind:sum / 「一共 八」。"""
    r = _light()
    info = r._record_bind_readout(
        active=[], window_fires={47138: 1, 47136: 1, 47137: 1, _L: 1, _D8: 1})
    assert info["gate_fired"] is True
    assert info["template"] == "sum" and info["decision"] == "bind:sum"
    assert info["gate_nid"] == 47138 and info["gate_fires_in_window"] == 1
    assert info["r_nid"] == 47136 and info["r_fired"] is True
    assert info["text"] == "一共 八"
    assert info["templates"]["sum"]["gate_fired"] is True
    assert info["templates"]["result"]["gate_fired"] is False
    assert r._stats["bind_readout_templates"] == {"sum": 1}
    # 两个模板 G 同时亮（「3和5一共是多少」实况）→ 表序优先：sum 在前
    r2 = _light()
    info2 = r2._record_bind_readout(
        active=[], window_fires={47138: 1, _GATE: 1, 47136: 1, _R: 1, _L: 1, _D8: 1})
    assert info2["template"] == "sum" and info2["decision"] == "bind:sum"
    assert info2["text"] == "一共 八"
    assert info2["templates"]["result"]["gate_fired"] is True
    assert info2["templates"]["result"]["text"] == "结果是 八"
    assert r2._stats["bind_readout_templates"] == {"sum": 1}
    # sum G 亮但无数字槽 → 不选模板（不凭空说数）
    r3 = _light()
    info3 = r3._record_bind_readout(
        active=[], window_fires={47138: 1, 47136: 1, _L: 1})
    assert info3["gate_fired"] is True
    assert info3["template"] is None and info3["decision"] is None
    assert info3["text"] is None and info3["digits_fired"] == []
    assert r3._stats.get("bind_readout_templates", {}) == {}


def test_ledger_gate_without_r_not_selected():
    """§8.21 线上回归：G_sum 亮但 R_sum 没亮（纯算术题，L 残膜让 G_sum 误放）
    → sum 不算数；result（G 亮 ∧ R 亮）照常选中。"""
    r = _light()
    # 线上 3加5 实况：G_sum 误放（47138 亮、47136 没亮），result 链正常
    info = r._record_bind_readout(
        active=[],
        window_fires={47138: 1, 47137: 1, 47136: 0, _GATE: 1, _R: 1, _L: 1, _D8: 1})
    assert info["gate_fired"] is True          # 任一 G 亮（含误放）
    assert info["template"] == "result" and info["decision"] == "bind:result"
    assert info["text"] == "结果是 八"
    assert info["templates"]["sum"]["gate_fired"] is True
    assert info["templates"]["sum"]["r_fired"] is False
    assert info["templates"]["sum"]["text"] is None
    assert r._stats["bind_readout_templates"] == {"result": 1}
    # 只有 G_sum 误放、result 没亮 → 不选任何模板（不出「一共 八」）
    r2 = _light()
    info2 = r2._record_bind_readout(
        active=[], window_fires={47138: 1, 47137: 1, _L: 1, _D8: 1})
    assert info2["gate_fired"] is True
    assert info2["template"] is None and info2["decision"] is None
    assert info2["text"] is None
    assert r2._stats.get("bind_readout_templates", {}) == {}


def test_ledger_digit_without_gate_has_no_text():
    """数字槽亮但 G 没亮 → 只记 digit，不出整句。"""
    r = _light()
    info = r._record_bind_readout(active=[], window_fires={_D8: 1})
    assert info["gate_fired"] is False and info["digit"] == "八"
    assert info["text"] is None
    assert r._stats["bind_readout_gate_windows"] == 0
    assert r._stats["bind_readout_digit_windows"] == 1


def test_ledger_gate_without_digit():
    """G 亮但没有数字槽 → digit=None、text=None（不凭空说数）。"""
    r = _light()
    info = r._record_bind_readout(active=[], window_fires={_GATE: 1, _L: 1})
    assert info["gate_fired"] is True
    assert info["digit"] is None and info["digit_value"] is None
    assert info["text"] is None
    assert info["digits_fired"] == []


def test_ledger_multiple_digits_picks_most_bits():
    """退化网多个数字槽同时亮：取 popcount 最大者（七=0b111 3 位 > 八=0b1000 1 位）。"""
    r = _light()
    info = r._record_bind_readout(
        active=[], window_fires={_GATE: 1, _R: 1, _D8: 1, _D7: 1})
    assert info["digits_fired"] == ["七", "八"]
    assert info["digit"] == "七" and info["digit_value"] == 7
    assert info["text"] == "结果是 七"


def test_ledger_is_window_scoped():
    """上一窗放过，本窗没放 → gate_fired=False（不被历史污染）。"""
    r = _light()
    a = r._record_bind_readout(active=[], window_fires={_GATE: 1, _R: 1, _D8: 1})
    b = r._record_bind_readout(active=[], window_fires={16: 1})
    assert a["gate_fired"] is True and a["text"] == "结果是 八"
    assert b["gate_fired"] is False and b["digit"] is None and b["text"] is None
    assert r._stats["bind_readout_windows"] == 2
    assert r._stats["bind_readout_gate_windows"] == 1


def test_ledger_active_only_counts_as_fired():
    """window_fires 缺失但 nid 落在 active（最近放电集）→ 也算本窗放电。"""
    r = _light()
    info = r._record_bind_readout(active=[_GATE, _R, _D8], window_fires=None)
    assert info["gate_fired"] is True and info["digit"] == "八"
    assert info["gate_fires_in_window"] == 0


def test_ledger_uses_lexeme_prefix_when_available():
    """前缀文本优先取语块库「结果是」；取不到回退常量。"""
    r = _light()
    r.lexeme = SimpleNamespace(text_of=lambda a: "答案是" if a == "lexeme:结果是" else None)
    info = r._record_bind_readout(active=[], window_fires={_GATE: 1, _R: 1, _D8: 1})
    assert info["text"] == "答案是 八"


def test_ledger_never_raises():
    r = _light()
    r._stats = None
    assert r._record_bind_readout(active=[_GATE], window_fires={_GATE: 1}) == {}
    r2 = _light()
    info = r2._record_bind_readout(active=None, window_fires=None)
    assert info["gate_fired"] is False and info["digit"] is None


# ── _decode_output：off 零回归 / on 写 bind:result ──────────────────

def test_decode_output_off_keeps_decision(tmp_path, monkeypatch):
    """显式 off（BRAIN_BIND_RESULT=0）：G 亮 + 数字槽亮照记账本，但 decision 不变。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "0")
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, _GATE, _R, _D8],
                           window_fires={out_nid: 1, _GATE: 1, _R: 1, _D8: 1})
    assert res is not None
    assert res.decision == r._decision_for_output(out_nid)
    br = res.memory_updates["bind_readout"]
    assert br["gate_fired"] is True and br["digit"] == "八"
    assert br["text"] == "结果是 八" and br["enabled"] is False
    assert res.memory_updates["decision_slot"] is None
    assert r._stats.get("bind_result_overrides", 0) == 0


def test_decode_output_on_writes_bind_decision(tmp_path, monkeypatch):
    """BRAIN_BIND_RESULT=1：G 亮 ∧ 数字 → decision=bind:result，原胜者留档。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, _GATE, _R, _D8],
                           window_fires={out_nid: 1, _GATE: 1, _R: 1, _D8: 1})
    assert res is not None
    assert res.decision == "bind:result"
    assert res.actions[0].type == "bind:result"
    ds = res.memory_updates["decision_slot"]
    assert ds["mode"] == "bind" and ds["source"] == "bind_readout"
    assert ds["template"] == "result"
    assert ds["digit"] == "八" and ds["digit_value"] == 8
    assert ds["text"] == "结果是 八"
    assert ds["decision"] == "bind:result"
    assert ds["overrode"] == r._decision_for_output(out_nid)
    assert ds["overrode_neuron"] == out_nid
    assert r._stats["bind_result_overrides"] == 1
    assert r._stats["bind_template_overrides"] == {"result": 1}
    st = r.status()["bind_readout"]
    assert st["enabled"] is True
    assert st["overrides"] == 1
    assert st["last_override"]["decision"] == "bind:result"
    assert st["last_override"]["template"] == "result"
    assert st["windows"] == 1 and st["gate_windows"] == 1
    assert st["digits"] == {"八": 1} and st["values"] == {"8": 1}
    assert st["templates"] == {"result": 1}
    assert st["template_overrides"] == {"result": 1}


def test_decode_output_on_writes_bind_sum_decision(tmp_path, monkeypatch):
    """on 且 sum 的 G(47138) 亮 → decision=bind:sum，模板计数分开记。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    monkeypatch.delenv("BRAIN_BIT_DECISION", raising=False)
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, 47138, _D8],
                           window_fires={out_nid: 1, 47138: 1, 47136: 1, _L: 1, _D8: 1})
    assert res is not None
    assert res.decision == "bind:sum"
    assert res.actions[0].type == "bind:sum"
    ds = res.memory_updates["decision_slot"]
    assert ds["template"] == "sum" and ds["decision"] == "bind:sum"
    assert ds["text"] == "一共 八"
    assert r._stats["bind_template_overrides"] == {"sum": 1}
    st = r.status()["bind_readout"]
    assert st["templates"] == {"sum": 1}
    assert st["template_overrides"] == {"sum": 1}


def test_decode_output_on_gate_only_keeps_decision(tmp_path, monkeypatch):
    """on 但只有 G 亮没有数字槽 → 不改 decision（不产出无数字的整句）。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, _GATE],
                           window_fires={out_nid: 1, _GATE: 1})
    assert res.decision == r._decision_for_output(out_nid)
    assert res.memory_updates["decision_slot"] is None


def test_decode_output_on_digit_only_keeps_decision(tmp_path, monkeypatch):
    """on 但只有数字槽亮、G 没亮 → 不改 decision。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _fresh_region(tmp_path, monkeypatch)
    out_nid = next(n.id for n in r.snn.neurons
                   if n.neuron_type == NeuronType.OUTPUT
                   and r._decision_for_output(n.id) is not None)
    now = int(r.snn.time)
    r.snn.neurons[out_nid].last_fire_time = now
    res = r._decode_output({out_nid: True}, active=[out_nid, _D8],
                           window_fires={out_nid: 1, _D8: 1})
    assert res.decision == r._decision_for_output(out_nid)
    assert res.memory_updates["decision_slot"] is None


# ── _attach_bind_reply / _attach_lexeme_reply ───────────────────────

def _bind_ledger(**kw):
    base = {"gate_fired": True, "template": "result", "decision": "bind:result",
            "digit": "八", "digit_value": 8,
            "text": "结果是 八", "window": 3, "digits_fired": ["八"]}
    base.update(kw)
    return base


def test_attach_bind_reply_off_returns_false(monkeypatch):
    monkeypatch.setenv("BRAIN_BIND_RESULT", "0")
    r = _light()
    r._last_bind_readout = _bind_ledger()
    res = SimpleNamespace(decision="chat", actions=[])
    assert r._attach_bind_reply(res, {}) is False
    assert res.decision == "chat" and res.actions == []


def test_attach_bind_reply_default_on(monkeypatch):
    """灰度转正（2027-01-02）：不设 BRAIN_BIND_RESULT 即开启整合整句。"""
    monkeypatch.delenv("BRAIN_BIND_RESULT", raising=False)
    r = _light()
    r._last_bind_readout = _bind_ledger()
    res = SimpleNamespace(decision="chat", actions=[])
    assert r._attach_bind_reply(res, {}) is True
    assert res.decision == "bind:result"
    assert res.actions[-1].params["reply_text"] == "结果是 八"


def test_attach_bind_reply_on_appends_chat_reply(monkeypatch):
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _light()
    r._last_bind_readout = _bind_ledger()
    res = SimpleNamespace(decision="chat", actions=[])
    assert r._attach_bind_reply(res, {}) is True
    assert res.decision == "bind:result"
    assert len(res.actions) == 1
    a = res.actions[0]
    assert a.type == "chat_reply"
    assert a.params["reply_text"] == "结果是 八"
    assert a.params["bind"] is True
    assert a.params["bind_template"] == "result"
    assert a.params["bind_digit"] == "八"
    assert a.params["bind_digit_value"] == 8
    assert a.params["bind_window"] == 3
    assert r._stats["bind_replies"] == 1


def test_attach_bind_reply_sum_template(monkeypatch):
    """账本选中 sum 模板 → decision=bind:sum + 整句「一共 八」+ bind_template=sum。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _light()
    r._last_bind_readout = _bind_ledger(
        template="sum", decision="bind:sum", text="一共 八")
    res = SimpleNamespace(decision="chat", actions=[])
    assert r._attach_bind_reply(res, {}) is True
    assert res.decision == "bind:sum"
    a = res.actions[-1]
    assert a.type == "chat_reply"
    assert a.params["reply_text"] == "一共 八"
    assert a.params["bind_template"] == "sum"
    assert a.params["bind_digit"] == "八"


def test_attach_bind_reply_on_no_digit_returns_false(monkeypatch):
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _light()
    r._last_bind_readout = _bind_ledger(digit=None, digit_value=None, text=None)
    res = SimpleNamespace(decision="chat", actions=[])
    assert r._attach_bind_reply(res, {}) is False
    assert res.actions == []


def test_attach_bind_reply_keeps_bit_decision(monkeypatch):
    """已有位值决策（bit:8 / logic_bit）不被覆盖成 bind:result（位值决策优先）。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _light()
    r._last_bind_readout = _bind_ledger()
    res = SimpleNamespace(decision="bit:8", actions=[])
    assert r._attach_bind_reply(res, {}) is True
    assert res.decision == "bit:8"


def test_attach_lexeme_reply_prefers_bind(monkeypatch):
    """_attach_lexeme_reply：开关开 + 账本就绪 → 走整合整句，不进语块竞争。"""
    monkeypatch.setenv("BRAIN_BIND_RESULT", "1")
    r = _light()
    r.lexeme = SimpleNamespace()          # 只要非 None，绑定分支即 return
    r._last_bind_readout = _bind_ledger()
    res = SimpleNamespace(decision="chat", actions=[])
    r._attach_lexeme_reply(res, {})
    assert res.decision == "bind:result"
    assert res.actions and res.actions[-1].type == "chat_reply"
    assert res.actions[-1].params["reply_text"] == "结果是 八"


# ── 静态输出槽登记 ─────────────────────────────────────────────────

def test_output_registry_register_with_nid(tmp_path):
    reg = OutputRegistry(str(tmp_path / "nr.json"))
    n0 = reg._next_slot
    assert reg.register_with_nid("lexeme:八", 46203) == 46203
    assert reg.get("lexeme:八") == 46203
    assert reg.get_action(46203) == "lexeme:八"
    # 幂等：同 action 再登记 → 返回现值，不挪 _next_slot
    assert reg.register_with_nid("lexeme:八", 99999) == 46203
    assert reg._next_slot == n0
    # nid 被别的动作占用 → ValueError（不静默覆盖）
    with pytest.raises(ValueError):
        reg.register_with_nid("lexeme:九", 46203)
    # 重新加载仍在（已落盘）
    reg2 = OutputRegistry(str(tmp_path / "nr.json"))
    assert reg2.get("lexeme:八") == 46203


def test_register_static_slots_skips_when_neurons_absent(tmp_path, monkeypatch):
    """配置未加载（nid >= num_neurons）不登记，避免污染注册表。"""
    r = _fresh_region(tmp_path, monkeypatch)
    assert r._register_static_output_slots() == 0
    assert r.output_registry.get("lexeme:八") is None
    assert r.output_registry.get("bind:result") is None


def test_register_static_slots_registers_when_neurons_exist(tmp_path, monkeypatch):
    """神经元存在（num_neurons ≥ 47140）→ 20 个静态槽全部登记；再调幂等。"""
    r = _fresh_region(tmp_path, monkeypatch)
    r.snn.num_neurons = 47140
    assert r._register_static_output_slots() == 20
    assert r.output_registry.get("lexeme:八") == _D8
    assert r.output_registry.get("lexeme:十五") == 47135
    assert r.output_registry.get("lexeme:结果是") == _R
    assert r.output_registry.get("lexeme:一共") == 47136
    assert r.output_registry.get("bind:result") == _GATE
    assert r.output_registry.get("bind:sum") == 47138
    assert r._decision_for_output(_D8) == "lexeme:八"
    assert r._decision_for_output(_GATE) == "bind:result"
    assert r._decision_for_output(47138) == "bind:sum"
    assert r._register_static_output_slots() == 0
    # Phase 3 之前的 num_neurons（46214）只登记 result 链的 12 条
    sub = tmp_path / "pre_phase3"
    sub.mkdir()
    r2 = _fresh_region(sub, monkeypatch)
    r2.snn.num_neurons = 46214
    assert r2._register_static_output_slots() == 12
    assert r2.output_registry.get("lexeme:十五") is None
    assert r2.output_registry.get("bind:sum") is None


# ── 内部语块 / 惩罚 / 决策名判定 ───────────────────────────────────

def test_seed_structural_lexemes_not_intent_candidates():
    kb = LexemeKB()
    assert kb.seed_structural_lexemes() == 18
    for t in ("结果是", "一共", "零", "八", "九", "十", "十五"):
        assert kb.text_of(f"lexeme:{t}") == t
    # 不进意图候选（不会变动态输出槽）
    assert kb._intent_lexemes == {}


def test_is_bit_decision_and_penalty_target_for_bind(tmp_path, monkeypatch):
    assert sr._is_bit_decision("bind:result") is True
    assert sr._is_bit_decision("bind:sum") is True
    assert sr._is_bit_decision("chat") is False
    r = _fresh_region(tmp_path, monkeypatch)
    assert r._penalty_target("bind:result") is None
    assert r._penalty_target("bind:sum") is None
    # 业务决策不是读出链，照常可被惩罚
    assert r._penalty_target("reject") is not None


# ── id 区与子网归属 ────────────────────────────────────────────────

def test_bind_zone_declared_and_in_subnet_zones():
    assert "bind.readout" in id_zones.ZONES
    lo, hi, _ = id_zones.ZONES["bind.readout"]
    assert (lo, hi) == (46183, 46214)
    assert "bind.readout" in id_zones.SUBNET_ZONES
    ids = id_zones.subnet_zone_ids()
    for nid in range(46183, 46214):
        assert nid in ids, nid
    assert 46214 not in ids and 46182 not in ids


def test_bind_templates_zone_declared():
    """§8.21 新 id 区 bind.templates = 47130-47139（并入 SUBNET_ZONES）。"""
    assert "bind.templates" in id_zones.ZONES
    lo, hi, _ = id_zones.ZONES["bind.templates"]
    assert (lo, hi) == (47130, 47140)
    assert "bind.templates" in id_zones.SUBNET_ZONES
    ids = id_zones.subnet_zone_ids()
    for nid in range(47130, 47140):
        assert nid in ids, nid
    assert 47129 not in ids and 47140 not in ids


def test_encode_signal_injects_sum_cue_slot(tmp_path, monkeypatch):
    """线索「一共/总共/…」→ 注入输入槽 47139；无题词不注入。"""
    from models.brain import NeuralSignal
    r = _fresh_region(tmp_path, monkeypatch)
    # 无神经元时（47139 不存在）不注入、不抛异常
    sig = NeuralSignal(type="chat", payload={"question": "3和5一共是多少", "text": "3和5一共是多少"})
    r._encode_signal(sig)
    assert r._last_bind_cue == []
    # 放一个占位 input 神经元在 47139（数量对齐到 47140）
    from services.brain.snn import Neuron, NeuronType as _NT
    while len(r.snn.neurons) < 47140:
        r.snn.neurons.append(Neuron(id=len(r.snn.neurons), neuron_type=_NT.EXCITATORY))
    r.snn.neurons[47139] = Neuron(id=47139, neuron_type=_NT.INPUT)
    r._encode_signal(sig)
    assert r._last_bind_cue == [47139]
    assert 47139 in r._last_text_neurons
    r._encode_signal(NeuralSignal(type="chat", payload={"question": "3加5等于几", "text": "3加5等于几"}))
    assert r._last_bind_cue == [] and 47139 not in r._last_text_neurons


def test_sum_cue_concept_tagged_arithmetic():
    """「3和5一共是多少」→ 概念层标 arithmetic + math_add（数-和-数 + 线索词）。"""
    from services.brain.cognitive_coder import _text_to_concepts
    for q in ("3和5一共是多少", "2和3总共多少", "4与4合计多少", "2和3的和是多少"):
        c = _text_to_concepts(q)
        assert c.get("arithmetic") == 0.85, (q, c)
        assert c.get("math_add") == 0.85, (q, c)
    # 不误伤：「我和同事一共 3 人」不是算术；「3和5哪个大」没有线索词
    for q in ("我和同事一共 3 人", "3和5哪个大"):
        c = _text_to_concepts(q)
        assert "arithmetic" not in c, (q, c)


# ── 线上 data 声明一致性（依赖本地 data，缺失跳过）──────────────────

def test_live_config_declares_bind_readout():
    import json
    root = os.path.join(_HERE, "..", "..", "data")
    cfg_p = os.path.join(root, "snn_subnets.json")
    reg_p = os.path.join(root, "neuro_registry.json")
    if not (os.path.exists(cfg_p) and os.path.exists(reg_p)):
        pytest.skip("local data/ not present")
    cfg = json.load(open(cfg_p, encoding="utf-8"))
    reg = json.load(open(reg_p, encoding="utf-8"))
    nids = {n["id"]: n for n in cfg["neurons"]}
    # bit1/bit0 读出链
    for b in (sr._BIT_READOUTS[1], sr._BIT_READOUTS[0]):
        assert nids[b["out_nid"]]["type"] == "exc"
        assert nids[b["slot_nid"]]["type"] == "input"
        assert nids[b["slot_out_nid"]]["type"] == "output"
        assert reg["output_actions"].get(b["concept"]) == b["slot_out_nid"]
    # 数字字槽：output + 阈值 = 2.5×(popcount-0.6)，零=0.5
    for v, ch in enumerate(sr._DIGIT_CHARS):
        nid = sr._DIGIT_SLOTS and (46195 + v)
        assert nids[nid]["type"] == "output"
        want = 0.5 if v == 0 else round(2.5 * (bin(v).count("1") - 0.6), 4)
        assert nids[nid]["threshold"] == want, (v, ch, nids[nid])
        assert reg["output_actions"].get(f"lexeme:{ch}") == nid
    # 0 位抑制神经元
    for b, nid in sr._BIND_INH_NIDS.items():
        assert nids[nid]["type"] == "inh", (b, nid)
    assert nids[sr._BIND_VALID_NID]["type"] == "exc"
    assert nids[sr._BIND_L_NID]["type"] == "exc"
    assert nids[sr._BIND_R_SLOT_NID]["type"] == "output"
    assert nids[sr._BIND_GATE_NID]["type"] == "exc"
    assert nids[sr._BIND_GATE_NID]["decay"] == 1.0
    assert nids[sr._BIND_RESULT_SLOT_NID]["type"] == "output"
    assert reg["output_actions"].get("lexeme:结果是") == sr._BIND_R_SLOT_NID
    assert reg["output_actions"].get("bind:result") == sr._BIND_RESULT_SLOT_NID
    edges = {(e["src"], e["tgt"]): e for e in cfg["edges"]}
    # 真 AND 门：L 0.6 + R 0.6 → G；G → bind:result
    assert edges[(sr._BIND_L_NID, sr._BIND_GATE_NID)]["weight"] == 0.6
    assert edges[(sr._BIND_R_SLOT_NID, sr._BIND_GATE_NID)]["weight"] == 0.6
    assert edges[(sr._BIND_GATE_NID, sr._BIND_RESULT_SLOT_NID)]["weight"] == 1.2
    # bit_valid 驱动 L（1.2）与「零」（1.0/step5，与抑制同拍）
    assert edges[(sr._BIND_VALID_NID, sr._BIND_L_NID)]["weight"] == 1.2
    assert edges[(sr._BIND_VALID_NID, 46195)]["weight"] == 1.0
    assert edges[(sr._BIND_VALID_NID, 46195)]["step"] == 5
    # 数字槽：bit=1 → hold 2.5/step2；bit=0 → inh 10.0/step1
    # 八 = 0b1000：只有 bit3 的 hold(45270) 兴奋，bit0..2 的 inh 抑制
    assert edges[(45270, _D8)]["weight"] == 2.5 and edges[(45270, _D8)]["step"] == 2
    for _b in (0, 1, 2):
        assert edges[(sr._BIND_INH_NIDS[_b], _D8)]["weight"] == 10.0
        assert edges[(sr._BIND_INH_NIDS[_b], _D8)]["step"] == 1
    assert (sr._BIND_INH_NIDS[3], _D8) not in edges
    # 七 = 0b0111：bit0..2 的 hold 兴奋、bit3 的 inh 抑制
    for _b in (0, 1, 2):
        assert edges[(sr._BIND_HOLD_NIDS[_b], _D7)]["weight"] == 2.5
    assert edges[(sr._BIND_INH_NIDS[3], _D7)]["weight"] == 10.0
    # 子网 bind_readout 覆盖 31 个新节点中的 29 个（hold 两位归 latch persist）
    sn = [s for s in cfg["subnets"] if s["name"] == "bind_readout"]
    assert sn and len(sn[0]["neurons"]) == 29
    assert 46184 not in sn[0]["neurons"] and 46190 not in sn[0]["neurons"]
    assert sr._BIND_RESULT_SLOT_NID in sn[0]["neurons"]
    # ── §8.21：两位数字字槽 十…十五 + bind:sum 模板 ──
    for i, t in enumerate(sr._BIND_TEEN_TEXTS):
        nid = 47130 + i
        assert nids[nid]["type"] == "output", (nid, nids.get(nid))
        want = round(2.5 * (bin(10 + i).count("1") - 0.6), 4)
        assert nids[nid]["threshold"] == want, (t, nids[nid])
        assert reg["output_actions"].get(f"lexeme:{t}") == nid
        for b in range(4):
            if ((10 + i) >> b) & 1:
                assert edges[(sr._BIND_HOLD_NIDS[b], nid)]["weight"] == 2.5
                assert edges[(sr._BIND_HOLD_NIDS[b], nid)]["step"] == 2
            else:
                assert edges[(sr._BIND_INH_NIDS[b], nid)]["weight"] == 10.0
                assert edges[(sr._BIND_INH_NIDS[b], nid)]["step"] == 1
        assert edges[(nid, sr._BIND_L_NID)]["weight"] == 0.5
    # bind:sum 模板链：cue(47139) 1.2 → R(47136) → G(47137) 0.6 + L 0.6 → 47138 1.2
    assert nids[47139]["type"] == "input" and nids[47139]["threshold"] == 0.5
    assert nids[47136]["type"] == "output"
    assert nids[47137]["type"] == "exc" and nids[47137]["threshold"] == 1.0
    # G_sum 衰减 0.85：hold 0.6 一步（L 先亮、R 后一步 → 0.51+0.6 ≥ 1.0），
    # 又不至于让「L 二次放电」的 0.6 残膜累积成假 G（0.6×0.85⁵+0.6 < 1.0）
    assert nids[47137]["decay"] == 0.85
    assert nids[47138]["type"] == "output"
    assert reg["output_actions"].get("lexeme:一共") == 47136
    assert reg["output_actions"].get("bind:sum") == 47138
    assert edges[(47139, 47136)]["weight"] == 1.2
    assert edges[(47136, 47137)]["weight"] == 0.6
    assert edges[(sr._BIND_L_NID, 47137)]["weight"] == 0.6
    assert edges[(47137, 47138)]["weight"] == 1.2
    # 子网 bind_templates 覆盖 47130-47139（10 个）
    st = [s for s in cfg["subnets"] if s["name"] == "bind_templates"]
    assert st and st[0]["neurons"] == list(range(47130, 47140))
    # latch 的 allow_out_to 放行到 6 个两位数字字槽（hold 兴奋 → 字槽）
    latch = [s for s in cfg["subnets"] if s["name"] == "latch"]
    assert latch and set(range(47130, 47136)) <= set(latch[0].get("allow_out_to") or [])


def test_live_config_drops_spurious_inh_edges():
    """§8.20 上线事故回归：inh_0..3 被发育器重连出的越界边已声明删除。

    现场：4 个 0 位抑制神经元 fire_count==0 → 被当死抑制重连，pop 掉声明边后
    随机接到活跃兴奋（weight=-0.3）。共观察到两轮（旧代码每次重连目标随机）：
      第 1 轮（20:26 存档）：46205/6/7/8 → 149/705/6792/613/158/7175/7173/6482
      第 2 轮（20:36 存档）：46205/6/7 → 6182/6186/45147/253/252
    修复：代码守卫（发育器不碰声明式子网）+ 存档离线清洗（阈值回 0.5、删 12 条边）
    + 配置 `edges_drop` 声明全部 21 条边（加载时删除 + connect 拒绝重建）。
    并且 inh 的声明出边只允许连数字字槽（0-9 的 46195-46204 + 两位数字字
    47130-47135，§8.21）。
    """
    import json
    cfg_p = os.path.join(_HERE, "..", "..", "data", "snn_subnets.json")
    if not os.path.exists(cfg_p):
        pytest.skip("local data/ not present")
    cfg = json.load(open(cfg_p, encoding="utf-8"))
    drop = {(int(e["src"]), int(e["tgt"])) for e in cfg.get("edges_drop", [])}
    spurious = {
        # 第 1 轮
        (46205, 149), (46205, 6792), (46205, 705),
        (46206, 6792), (46206, 705), (46206, 613),
        (46207, 705), (46207, 613), (46207, 158),
        (46208, 7175), (46208, 7173), (46208, 6482),
        # 第 2 轮
        (46205, 6182), (46205, 6186), (46205, 45147),
        (46206, 253), (46206, 6182), (46206, 45147),
        (46207, 252), (46207, 253), (46207, 45147),
    }
    assert spurious <= drop, spurious - drop
    edges = {(int(e["src"]), int(e["tgt"])) for e in cfg["edges"]}
    digit_slots = set(range(46195, 46205)) | set(range(47130, 47136))
    for b, nid in sr._BIND_INH_NIDS.items():
        tgts = {t for (s, t) in edges if s == nid}
        assert tgts, "inh_%d 没有声明出边" % b
        assert tgts <= digit_slots, (b, tgts - digit_slots)
    # 声明删除的越界边恰好就是这两轮观察到的 21 条（没有误删别的）
    assert {p for p in drop if p[0] in sr._BIND_INH_NIDS.values()} == spurious


# ── §8.20 上线回归：v2 chat 帧（带 _concept_vector）不注入数学槽 ──────

def test_chat_math_slots_only_without_concept_vector(tmp_path, monkeypatch):
    """chat 帧带 `_concept_vector`（v2 coordinator 路径）不注入数学感知槽。

    原因：v2 的数学概念由向量通道驱动（cArith233/cAdd234），`CONCEPT_NID`
    那批概念神经元不放电 → `_fired_math_concepts` 返回 {} → chat.py 读成
    「SNN 说这不是算式」→ 算术题回落成语块「你好呀」（上线实测回归）。
    有概念向量时保持 None → 规则 solve（§8.19 行为）；纯文本 chat 才注入。
    """
    from models.brain import NeuralSignal
    from services.brain import math_trainer as _mt
    r = _fresh_region(tmp_path, monkeypatch)
    monkeypatch.setattr(r, "_math_perception_enable", True, raising=False)
    monkeypatch.setattr(r, "_ensure_math_circuit", lambda: True)
    monkeypatch.setattr(r, "_math_perception_neurons", lambda text: [24003, 24004])
    monkeypatch.setattr(_mt, "op_weights", lambda snn: {"add": 0.5})  # 已训练

    sig_cv = NeuralSignal(type="chat", payload={
        "question": "3加5等于几", "text": "3加5等于几",
        "_concept_vector": {"arithmetic": 0.85, "math_add": 0.85}})
    r._encode_signal(sig_cv)
    assert r._last_math_slots == []
    assert r._fired_math_concepts([]) is None        # 没参与 → 上层走规则 solve

    sig_plain = NeuralSignal(type="chat", payload={
        "question": "3加5等于几", "text": "3加5等于几"})
    r._encode_signal(sig_plain)
    assert r._last_math_slots == [24003, 24004]
    assert r._fired_math_concepts([]) == {}          # 注入了但没概念放电 → SNN 说不是算式
