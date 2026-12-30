# -*- coding: utf-8 -*-
"""SNN 工具层测试（阶段②）：问题账本 + LLM 老师通道 + 交叉验证 + 蒸馏 + 异步调用。

只测纯逻辑（不建 SNNRegion、不连真 LLM，毫秒级）：
- 账本：去重键 / 预算 / 冷却 / 次数上限 / 复习间隔 / 冲突隔离 / 持久化
- 问题生成：来自真实困惑状态（u、候选、结构事实），不是模板
- 老师：prompt 拼装、回答解析、异常吞掉、观察编码只结构/关系
- 交叉验证：agree / conflict / unverified
- 蒸馏：标签 = 老师答案字；冲突/错字/语块库没有 → 不训练
- 注册表：async 工具 invoke_async / call 在事件循环里给报错
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.tools import (QuestionLedger, TeacherTool, ToolRegistry,  # noqa: E402
                                  ToolSpec, formulate, parse_answer)
from services.brain.tools.teacher import build_prompt  # noqa: E402


# ── 假件 ─────────────────────────────────────────────────
class _Lex:
    def __init__(self, ids):
        self.ids = set(ids)

    def text_of(self, lid):
        return lid.split(":", 1)[1] if lid in self.ids else None


class _Region:
    def __init__(self, ids=("lexeme:江", "lexeme:河")):
        self.lexeme = _Lex(ids)
        self.calls = []

    def train_from_lexeme_feedback(self, sig, lexeme_id, **kw):
        self.calls.append({"signal": sig, "lexeme": lexeme_id})
        return {"ok": True}


class _Dict:
    def __init__(self, c=None, feats=None):
        self.c = c or {}
        self.feats = feats or {}

    def query(self, ch):
        return {"ok": True, "text": ch, "chars": [dict(self.c)] if self.c else []}

    def encode(self, obs):
        return dict(self.feats)


_GOOD = ('{"char": "江", "pinyin": "jiang", "gloss": "大河", '
         '"structure": {"radical": "水", "phonetic": "工", "type": "形声"}, '
         '"confidence": 0.9}')


def _async_llm(raw):
    async def _f(prompt):
        return raw
    return _f


# ── 问题账本 ─────────────────────────────────────────────

def test_ledger_key_stable_and_distinct():
    a = QuestionLedger.make_key("江", {"rad:水": 1.0, "shu:形声": 1.0}, "你好")
    b = QuestionLedger.make_key("江", ["shu:形声", "rad:水"], "你好")
    assert a == b, "特征顺序不该影响去重键"
    assert a != QuestionLedger.make_key("河", {"rad:水": 1.0}, "你好")
    assert a != QuestionLedger.make_key("江", {"rad:水": 1.0}, "谢谢")


def test_ledger_confident_never_asks(monkeypatch):
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.5")
    lg = QuestionLedger()
    ok, why = lg.should_ask("k", u=0.2)
    assert ok is False and why == "confident"
    ok, why = lg.should_ask("k", u=0.9)
    assert ok is True and why == "ok"


def test_ledger_budget_and_max_asks(monkeypatch):
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.5")
    monkeypatch.setenv("BRAIN_TEACHER_COOLDOWN_S", "0")
    lg = QuestionLedger(budget=2, max_per_key=1, cooldown_s=0.0)
    assert lg.should_ask("k1", u=0.9, now=1000) == (True, "ok")
    lg.open("k1", "q", "江", {"rad:水": 1.0}, "你好", 0.9, now=1000)
    assert lg.should_ask("k1", u=0.9, now=2000) == (False, "max_asks")
    assert lg.should_ask("k2", u=0.9, now=2000) == (True, "ok")
    lg.open("k2", "q", "河", {}, None, 0.9, now=2000)
    assert lg.should_ask("k3", u=0.9, now=3000) == (False, "budget")
    assert lg.status()["asked"] == 2


def test_ledger_cooldown(monkeypatch):
    lg = QuestionLedger(budget=9, max_per_key=3, cooldown_s=60.0)
    lg.open("k", "q", "江", {}, None, 0.9, now=1000)
    lg.record_answer("k", {"char": "江"}, raw="{}", ok=True, now=1000)
    # answered 后：没到复习时间 → 不问
    assert lg.should_ask("k", u=0.9, now=1010) == (False, "answered")
    # 到点复习 → 可问（冷却期已过）
    lg2 = QuestionLedger(budget=9, max_per_key=3, cooldown_s=60.0)
    lg2.open("k", "q", "江", {}, None, 0.9, now=1000)
    lg2.record_answer("k", {"char": "江"}, raw="{}", ok=True, now=1000)
    due = lg2.due_reviews(now=1000 + 86400 + 1)
    assert len(due) == 1 and due[0]["key"] == "k"
    assert lg2.should_ask("k", u=0.9, now=1000 + 86400 + 1) == (True, "ok")


def test_ledger_review_interval_grows():
    lg = QuestionLedger(review_unit_s=100.0)
    lg.open("k", "q", "江", {}, None, 0.9, now=0)
    lg.record_answer("k", {"char": "江"}, ok=True, now=0)
    e = lg.entries["k"]
    assert e["next_review_ts"] == 100.0
    lg.mark_reviewed("k", now=100)
    assert e["next_review_ts"] == 100 + 300
    lg.mark_reviewed("k", now=400)
    assert e["next_review_ts"] == 400 + 700
    lg.mark_reviewed("k", now=1100)
    assert e["next_review_ts"] == 1100 + 1500
    lg.mark_reviewed("k", now=2600)
    assert e["next_review_ts"] == 2600 + 1500, "最长档 15"


def test_ledger_conflict_is_isolated(monkeypatch):
    lg = QuestionLedger()
    lg.open("k", "q", "江", {}, None, 0.9, now=0)
    lg.record_conflict("k", {"teacher": {"char": "河"}, "dict": {"radical": "水"}})
    assert lg.entries["k"]["status"] == "conflict"
    assert len(lg.conflict_samples) == 1
    assert lg.should_ask("k", u=0.9, now=99999) == (False, "conflict")


def test_ledger_roundtrip():
    lg = QuestionLedger(budget=5)
    lg.open("k", "q", "江", {"rad:水": 1.0}, "你好", 0.9, now=1)
    lg.record_answer("k", {"char": "江"}, ok=True, now=1)
    lg2 = QuestionLedger.from_dict(lg.to_dict())
    assert lg2.asked == 1 and "k" in lg2.entries
    assert lg2.entries["k"]["status"] == "answered"


# ── 问题生成（来自真实困惑状态）────────────────────────────

def test_formulate_uses_real_confusion_state():
    region = _Region()
    region._last_lexeme_comp = {
        "n": 2, "p1": 0.6, "p2": 0.35, "margin": 0.25, "entropy": 0.6,
        "gate": True, "reason": "ok",
        "probs": [("lexeme:你好", 0.6), ("lexeme:河", 0.35)],
    }
    region._stats = {"prediction_error": 0.42}
    q = formulate(region, "江", features={"rad:水": 1.0, "shu:形声": 1.0},
                  dict_tool=_Dict())
    assert q["char"] == "江" and q["guess"] == "你好"
    assert q["guess_id"] == "lexeme:你好"
    assert q["u"] == 0.75                      # 1 - margin
    assert [c["text"] for c in q["candidates"]] == ["你好", "河"]
    assert q["features"] == {"rad:水": 1.0, "shu:形声": 1.0}
    assert "你好(0.60)" in q["text"] and "u=0.75" in q["text"]
    assert "rad:水" in q["text"]
    # 同一状态 → 同一个键；状态变了 → 键变
    q2 = formulate(region, "江", features={"rad:水": 1.0, "shu:形声": 1.0})
    assert q2["key"] == q["key"]
    region._last_lexeme_comp = {"n": 0, "reason": "no_fire", "probs": []}
    q3 = formulate(region, "江", features={"rad:水": 1.0, "shu:形声": 1.0})
    assert q3["u"] == 1.0 and q3["guess"] is None and q3["key"] != q["key"]
    assert "没有任何候选" in q3["text"]


def test_formulate_falls_back_to_dictionary_encode():
    region = _Region()
    region._last_lexeme_comp = None
    q = formulate(region, "江", dict_tool=_Dict(feats={"rad:水": 1.0}))
    assert q["features"] == {"rad:水": 1.0}


def test_prompt_carries_confusion_state():
    q = {"text": "「江」：我的不确定度 u=1.00；我想到的候选是 你好(0.60)", "char": "江"}
    p = build_prompt(q)
    assert "「江」" in p and "你好(0.60)" in p
    assert "confidence" in p and "structure" in p and "JSON" in p


# ── 老师回答解析 ─────────────────────────────────────────

def test_parse_answer_plain_and_fenced():
    a = parse_answer(_GOOD)
    assert a["char"] == "江" and a["pinyin"] == "jiang"
    assert a["structure"]["radical"] == "水" and a["structure"]["type"] == "形声"
    assert a["confidence"] == 0.9
    a2 = parse_answer("好的老师来了：\n```json\n" + _GOOD + "\n```\n希望有帮助")
    assert a2["char"] == "江"


def test_parse_answer_rejects_garbage():
    assert parse_answer("这个字念jiang") is None
    assert parse_answer("") is None
    assert parse_answer('{"pinyin": "jiang"}') is None, "没有汉字 → 解析失败"
    a = parse_answer('{"char": "江江", "confidence": 7}')
    assert a["char"] == "江" and a["confidence"] == 1.0, "多字取首字，把握截断到 1"


def test_teacher_query_async_and_sync():
    t = TeacherTool(llm=_async_llm(_GOOD), model="fake")
    q = {"char": "江", "text": "「江」"}
    obs = asyncio.run(t.query(q))
    assert obs["ok"] and obs["answer"]["char"] == "江"
    assert obs["model"] == "fake"
    # 同步函数也支持
    t2 = TeacherTool(llm=lambda p: _GOOD)
    assert asyncio.run(t2.query(q))["ok"] is True


def test_teacher_query_failures_are_swallowed():
    def boom(p):
        raise RuntimeError("net down")
    obs = asyncio.run(TeacherTool(llm=boom).query({"char": "江", "text": "x"}))
    assert obs["ok"] is False and "net down" in obs["error"]
    obs2 = asyncio.run(TeacherTool(llm=lambda p: "我不知道").query({"char": "江", "text": "x"}))
    assert obs2["ok"] is False and obs2["error"] == "unparsable"
    obs3 = asyncio.run(TeacherTool(llm=None).query("江"))
    assert obs3["ok"] is False and obs3["error"] == "no llm"


def test_teacher_query_timeout_is_enforced_and_swallowed():
    """老师超时：按异常吞掉并计入重试，不拖死后台 worker（2026-12-30）。"""
    async def slow(p):
        await asyncio.sleep(0.5)
        return _GOOD

    t = TeacherTool(llm=slow, timeout=0.05, retries=0)
    obs = asyncio.run(t.query({"char": "江", "text": "x"}))
    assert obs["ok"] is False
    assert "TimeoutError" in obs["error"] or "timeout" in obs["error"].lower()
    assert obs["ms"] < 400          # 没有等到 0.5s
    # 默认超时留足余量（实测真实 LLM 26–31s/次）
    assert TeacherTool(llm=lambda p: _GOOD).timeout >= 60.0
    # env 可调
    os.environ["BRAIN_TOOL_TEACHER_TIMEOUT"] = "45"
    try:
        from services.brain.tools.teacher import _env_timeout
        assert _env_timeout() == 45.0
    finally:
        os.environ.pop("BRAIN_TOOL_TEACHER_TIMEOUT", None)


# ── 观察编码：只结构/关系 ──────────────────────────────────

def test_encode_only_structural_relational():
    t = TeacherTool(llm=lambda p: _GOOD)
    obs = {"ok": True, "question": {"guess": "江河"}, "answer": parse_answer(_GOOD)}
    f = t.encode(obs)
    assert f == {"tea:conf:hi": 1.0, "tea:agree": 1.0}
    assert not any("gloss" in k or "大河" in k or "pinyin" in k or "jiang" in k
                   for k in f), "字义/拼音不能进输入特征"
    obs["question"] = {"guess": "谢谢"}
    obs["answer"]["confidence"] = 0.4
    assert t.encode(obs) == {"tea:conf:lo": 1.0}
    assert t.encode({"ok": False}) == {}


# ── 交叉验证 ─────────────────────────────────────────────

def _teacher():
    d = _Dict(c={"char": "江", "found": True, "radical": "水", "phonetic": "工",
                 "structure": "形声"})
    return TeacherTool(llm=lambda p: _GOOD, dict_tool=d), d


def test_cross_validate_agree_conflict_unverified():
    t, _ = _teacher()
    q = {"char": "江"}
    obs = {"ok": True, "question": q, "answer": parse_answer(_GOOD)}
    cv = t.cross_validate(q, obs)
    assert cv["verdict"] == "agree" and len(cv["checks"]) == 3

    bad = parse_answer(_GOOD)
    bad["structure"]["radical"] = "火"        # 老师把部首说错
    cv2 = t.cross_validate(q, {"ok": True, "question": q, "answer": bad})
    assert cv2["verdict"] == "conflict"
    assert [c for c in cv2["checks"] if not c["ok"]][0]["field"] == "radical"

    t3 = TeacherTool(llm=lambda p: _GOOD, dict_tool=_Dict(c={"char": "江", "found": False}))
    assert t3.cross_validate(q, obs)["verdict"] == "unverified"
    t4 = TeacherTool(llm=lambda p: _GOOD)
    assert t4.cross_validate(q, obs)["verdict"] == "unverified", "没有字典 → 不判"


# ── 蒸馏 ─────────────────────────────────────────────────

def test_distill_trains_with_teacher_label_and_text():
    t, _ = _teacher()
    lg = QuestionLedger()
    region = _Region()
    q = {"key": "k", "char": "江", "text": "「江」", "guess": "江河",
         "features": {"rad:水": 1.0, "shu:形声": 1.0}}
    obs = {"ok": True, "question": q, "answer": parse_answer(_GOOD)}
    lg.open("k", "「江」", "江", q["features"], "江河", 0.9)
    lg.record_answer("k", obs["answer"], ok=True)
    out = t.distill(region, q, obs, epochs=3, ledger=lg)
    assert out["ok"] and out["target"] == "江" and out["epochs"] == 3
    assert len(region.calls) == 3 and region.calls[0]["lexeme"] == "lexeme:江"
    payload = region.calls[0]["signal"].payload
    assert payload["text"] == "江", "训练输入带 SNN 当时看到的字（关工具后才能答）"
    cv = payload["_concept_vector"]
    assert cv.get("rad:水") == 1.0 and cv.get("tea:conf:hi") == 1.0
    assert "tea:agree" in cv
    assert lg.entries["k"]["status"] == "distilled"
    assert lg.entries["k"]["distill"]["target"] == "江"


def test_distill_contrastive_uses_wrong_decision():
    t, _ = _teacher()

    class _R(_Region):
        def train_from_feedback(self, signal, correct_decision, was_correct, wrong_decision=None, **kw):
            self.calls.append({"signal": signal, "correct": correct_decision,
                               "was_correct": was_correct, "wrong": wrong_decision})
            return {"ok": True}

    region = _R()
    q = {"key": "k", "char": "江", "text": "「江」", "guess": "它",
         "guess_id": "lexeme:它", "features": {"rad:水": 1.0}}
    obs = {"ok": True, "question": q, "answer": parse_answer(_GOOD)}
    out = t.distill(region, q, obs, epochs=2, ledger=QuestionLedger())
    assert out["ok"] and out["contrastive"] is True
    assert len(region.calls) == 2
    c = region.calls[0]
    assert c["correct"] == "lexeme:江" and c["was_correct"] is False
    assert c["wrong"] == "lexeme:它"
    # 猜对了（guess_id == target）→ 走常规正反馈，不惩罚
    region2 = _R()
    q2 = dict(q, guess="江", guess_id="lexeme:江")
    out2 = t.distill(region2, q2, {"ok": True, "question": q2, "answer": parse_answer(_GOOD)},
                     epochs=1, ledger=QuestionLedger())
    assert out2["contrastive"] is False and region2.calls[0]["lexeme"] == "lexeme:江"


def test_distill_conflict_is_isolated():
    t, _ = _teacher()
    lg = QuestionLedger()
    region = _Region()
    bad = parse_answer(_GOOD)
    bad["structure"]["radical"] = "火"
    q = {"key": "k", "char": "江", "text": "「江」", "guess": "你好", "features": {}}
    obs = {"ok": True, "question": q, "answer": bad}
    lg.open("k", "「江」", "江", {}, "你好", 0.9)
    out = t.distill(region, q, obs, epochs=3, ledger=lg)
    assert out["ok"] is False and out["reason"] == "conflict"
    assert region.calls == [], "冲突样本不能进训练"
    assert lg.entries["k"]["status"] == "conflict"
    assert lg.conflict_samples and lg.conflict_samples[0]["reason"] == "conflict"


def test_distill_target_mismatch_and_unknown_lexeme():
    t, _ = _teacher()
    lg = QuestionLedger()
    region = _Region()
    q = {"key": "k", "char": "河", "text": "「河」", "guess": None, "features": {}}
    obs = {"ok": True, "question": q, "answer": parse_answer(_GOOD)}   # 老师说「江」
    out = t.distill(region, q, obs, ledger=lg)
    assert out["ok"] is False and out["reason"] == "target_mismatch"
    assert region.calls == []

    region2 = _Region(ids=())          # 语块库里没有「江」
    q2 = {"key": "k2", "char": "江", "text": "「江」", "guess": None, "features": {}}
    out2 = t.distill(region2, q2, {"ok": True, "question": q2, "answer": parse_answer(_GOOD)},
                     ledger=lg)
    assert out2["ok"] is False and out2["reason"] == "not_in_lexeme_kb"
    assert region2.calls == []


# ── 注册表异步通道 ────────────────────────────────────────

def test_invoke_async_returns_features_and_logs():
    reg = ToolRegistry()
    t = TeacherTool(llm=_async_llm(_GOOD), model="fake")
    reg.register(t.spec(llm=_async_llm(_GOOD), model="fake"))
    q = {"char": "江", "text": "「江」", "guess": "你好"}
    out = asyncio.run(reg.invoke_async(reg.get("teacher"), q, reason="u=0.9"))
    assert out["observation"]["ok"] and out["features"]["tea:conf:hi"] == 1.0
    assert reg.log[-1]["tool"] == "teacher" and reg.log[-1]["ok"] is True
    assert reg.get("teacher").calls == 1


def test_spec_call_sync_and_in_loop():
    spec = TeacherTool.spec(llm=lambda p: _GOOD)
    obs = spec.call({"char": "江", "text": "「江」"})       # 同步上下文 → asyncio.run
    assert obs["ok"] is True

    async def _in_loop():
        return spec.call({"char": "江", "text": "「江」"})
    obs2 = asyncio.run(_in_loop())
    assert obs2["ok"] is False and "acall" in obs2["error"]


def test_teacher_spec_kind_and_cost():
    spec = TeacherTool.spec(llm=lambda p: _GOOD)
    assert spec.name == "teacher" and spec.kind == "teacher" and spec.cost == 1.0
