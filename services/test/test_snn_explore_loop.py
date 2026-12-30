# -*- coding: utf-8 -*-
"""SNN 自主探索循环测试（阶段③）：ExploreLoop 把 探针 → 字典 → 老师 → 账本 → 蒸馏 → 复习 串成闭环。

只测纯逻辑（不建 SNNRegion、不连真 LLM，毫秒级），全部用假件 + 可控时间：
- u 低（确定）→ 什么都不做（不查字典、不问老师）
- u 高 → 查字典（经注册表记审计）→ 特征
- 查完字典问老师 → 老师答 → 蒸馏 → 账本 distilled；老师失败 → failed
- teacher=None → 只查字典，reason=no_teacher
- 账本预算用完 → 不问；答过未到复习点 → 不重复问；到点可再问
- review 到点 → 用存下的 answer 重新蒸馏并 mark_reviewed
- run 汇总计数；status 计数
- 冲突样本隔离（不蒸馏）
"""
import asyncio
import json
import os
import re
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.tools import (ExploreLoop, QuestionLedger, TeacherTool,  # noqa: E402
                                  ToolRegistry)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BRAIN_TOOL_MIN_U", "0.5")
    monkeypatch.setenv("BRAIN_TEACHER_BUDGET", "20")
    monkeypatch.setenv("BRAIN_TEACHER_COOLDOWN_S", "60")
    monkeypatch.setenv("BRAIN_TEACHER_MAX_PER_KEY", "2")


# ── 假件 ─────────────────────────────────────────────────
class _Lex:
    def __init__(self, ids):
        self.ids = set(ids)

    def text_of(self, lid):
        return lid.split(":", 1)[1] if lid in self.ids else None


class _Region:
    """假 SNNRegion：reason 只更新读出状态并返回带 result.actions 的对象。"""

    def __init__(self, ids=("lexeme:江", "lexeme:河", "lexeme:你好"), mode="unsure"):
        self.lexeme = _Lex(ids)
        self.mode = mode                      # "sure" | "unsure"
        self.reason_calls = []
        self.calls = []                       # 反馈训练调用
        self._last_lexeme_comp = None
        self._stats = {}

    async def reason(self, signal, context, budget=None):
        self.reason_calls.append({"type": signal.type,
                                  "payload": dict(signal.payload),
                                  "urgency": signal.urgency})
        if self.mode == "sure":
            self._last_lexeme_comp = {
                "n": 2, "p1": 0.95, "p2": 0.05, "margin": 0.90, "entropy": 0.2,
                "gate": True, "reason": "ok",
                "probs": [("lexeme:江", 0.95), ("lexeme:河", 0.05)]}
        else:
            self._last_lexeme_comp = {
                "n": 2, "p1": 0.60, "p2": 0.35, "margin": 0.25, "entropy": 0.6,
                "gate": True, "reason": "ok",
                "probs": [("lexeme:你好", 0.60), ("lexeme:河", 0.35)]}
        self._stats = {"prediction_error": 0.4}
        res = SimpleNamespace(actions=[SimpleNamespace(type="chat_reply", reason="...")])
        return SimpleNamespace(region="snn", ok=True, result=res, context={}, elapsed_ms=0.0)

    def train_from_lexeme_feedback(self, sig, lexeme_id, **kw):
        self.calls.append({"kind": "lexeme", "signal": sig, "lexeme": lexeme_id})
        return {"ok": True}

    def train_from_feedback(self, signal, correct_decision, was_correct=False,
                            wrong_decision=None, **kw):
        self.calls.append({"kind": "feedback", "signal": signal,
                           "correct": correct_decision, "was_correct": was_correct,
                           "wrong": wrong_decision})
        return {"ok": True}


class _Dict:
    """假字源字典：query 返回结构事实，encode 返回固定结构特征。"""

    KIND = "dictionary"

    def __init__(self, feats=None, c=None):
        self.feats = feats if feats is not None else {
            "rad:水": 1.0, "sheng:工": 1.0, "shu:形声": 1.0}
        self.c = c if c is not None else {
            "found": True, "radical": "水", "phonetic": "工", "structure": "形声"}
        self.queries = []

    def query(self, ch):
        self.queries.append(ch)
        if not self.c:
            return {"ok": True, "text": ch, "chars": [{"char": ch, "found": False}]}
        return {"ok": True, "text": ch, "chars": [dict(self.c, char=ch)]}

    def encode(self, obs):
        return dict(self.feats)


_GOOD = ('{"char": "江", "pinyin": "jiang", "gloss": "大河", '
         '"structure": {"radical": "水", "phonetic": "工", "type": "形声"}, '
         '"confidence": 0.9}')


def _fixed_llm(raw=_GOOD, calls=None):
    async def _f(prompt):
        if calls is not None:
            calls.append(prompt)
        return raw
    return _f


def _char_llm(calls=None):
    """按问题里的字回答（「X」取第一个），结构固定与假字典一致。"""
    async def _f(prompt):
        if calls is not None:
            calls.append(prompt)
        m = re.search(r"「(.)」", prompt or "")
        ch = m.group(1) if m else "江"
        return json.dumps({"char": ch, "pinyin": "x", "gloss": "大河",
                           "structure": {"radical": "水", "phonetic": "工", "type": "形声"},
                           "confidence": 0.9}, ensure_ascii=False)
    return _f


def _make(region=None, d=None, teacher=None, ledger=None, registry=None,
          epochs=3, now=None, llm=None):
    region = region if region is not None else _Region()
    d = d if d is not None else _Dict()
    if teacher is None and llm is not None:
        teacher = TeacherTool(llm=llm, ledger=ledger, dict_tool=d, model="fake")
    loop = ExploreLoop(region, d, teacher=teacher, ledger=ledger, registry=registry,
                       epochs=epochs, now=now)
    return loop, region, d


# ── u 低：确定 → 什么都不做 ─────────────────────────────────
def test_sure_region_does_nothing():
    calls = []
    loop, region, d = _make(_Region(mode="sure"), _Dict(), ledger=QuestionLedger(),
                            llm=_fixed_llm(calls=calls))
    r = asyncio.run(loop.step("江"))
    assert r["action"] == "none" and r["reason"] == "confident"
    assert r["need_tool"] is False and r["n_features"] == 0
    assert r["distilled"] is False and r["verdict"] is None
    assert d.queries == [] and calls == [], "确定时不查字典、不问老师"
    assert region.calls == [], "不蒸馏"
    assert loop.registry.log == [], "没有工具调用审计"
    assert loop.ledger.asked == 0 and loop.asked == 0
    assert loop.steps == 1 and loop.actions == {"none": 1}
    # 读信号是标准 chat 信号
    rc = region.reason_calls[0]
    assert rc == {"type": "chat", "payload": {"text": "江"}, "urgency": 10}


# ── teacher=None：只查字典 ────────────────────────────────
def test_unsure_without_teacher_only_looks_up_dictionary():
    loop, region, d = _make(_Region(), _Dict(), ledger=QuestionLedger())
    r = asyncio.run(loop.step("江"))
    assert r["need_tool"] is True and r["u"] == 0.75
    assert r["action"] == "dictionary" and r["reason"] == "no_teacher"
    assert r["n_features"] == 3 and r["distilled"] is False
    assert d.queries == ["江"]
    assert len(loop.registry.log) == 1
    lg = loop.registry.log[0]
    assert lg["tool"] == "dictionary" and lg["kind"] == "dictionary" and lg["ok"] is True
    assert loop.ledger.asked == 0 and loop.ledger.entries == {}
    assert region.calls == []
    assert loop.status()["has_teacher"] is False


# ── 完整闭环：查字典 → 问老师 → 蒸馏 → 账本 ────────────────
def test_unsure_asks_teacher_distills_and_records_ledger():
    calls = []
    lg = QuestionLedger(review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, epochs=3,
                            llm=_fixed_llm(calls=calls))
    r = asyncio.run(loop.step("江", now=0))
    assert r["action"] == "teacher" and r["reason"] == "ok"
    assert r["distilled"] is True and r["verdict"] == "agree"
    assert r["n_features"] == 3 and r["key"] and r["ms"] >= 0
    # 老师只被问一次，问题带当次困惑状态
    assert len(calls) == 1
    assert "「江」" in calls[0] and "u=0.75" in calls[0]
    # 蒸馏：epochs 次，对比式（原本猜「你好」，老师答「江」）
    assert len(region.calls) == 3
    c0 = region.calls[0]
    assert c0["kind"] == "feedback" and c0["correct"] == "lexeme:江"
    assert c0["wrong"] == "lexeme:你好" and c0["was_correct"] is False
    payload = c0["signal"].payload
    assert payload["text"] == "江"
    cv = payload["_concept_vector"]
    assert cv.get("rad:水") == 1.0 and cv.get("tea:conf:hi") == 1.0
    assert "tea:agree" not in cv
    # 账本：答过 → 蒸馏 → distilled，排好复习时间
    e = lg.entries[r["key"]]
    assert e["status"] == "distilled" and e["char"] == "江"
    assert e["distill"]["target"] == "江" and e["distill"]["ok"] is True
    assert e["next_review_ts"] == 100.0
    assert lg.asked == 1
    # 注册表审计：先字典后老师
    assert [x["tool"] for x in loop.registry.log] == ["dictionary", "teacher"]
    assert all(x["ok"] for x in loop.registry.log)
    assert loop.registry.get("dictionary").calls == 1
    assert loop.registry.get("teacher").calls == 1
    st = loop.status()
    assert st["steps"] == 1 and st["asked"] == 1 and st["distilled"] == 1
    assert st["actions"] == {"teacher": 1}
    assert st["ledger"]["by_status"] == {"distilled": 1}
    assert st["has_teacher"] is True


def test_teacher_failure_is_recorded_as_failed():
    calls = []
    lg = QuestionLedger(review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg,
                            llm=_fixed_llm("我不知道", calls=calls))
    r = asyncio.run(loop.step("江", now=0))
    assert r["action"] == "teacher" and r["reason"] == "teacher_failed"
    assert r["distilled"] is False and r["verdict"] is None
    assert region.calls == [], "老师没答 → 不训练"
    e = lg.entries[r["key"]]
    assert e["status"] == "failed" and e["answer"] is None
    assert lg.asked == 1 and loop.asked == 1 and loop.distilled == 0
    assert loop.registry.log[-1]["tool"] == "teacher"


def test_conflict_is_isolated_and_not_distilled():
    lg = QuestionLedger(review_unit_s=100.0)
    bad = _GOOD.replace('"radical": "水"', '"radical": "火"')   # 老师把部首说错
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, llm=_fixed_llm(bad))
    r = asyncio.run(loop.step("江", now=0))
    assert r["action"] == "teacher" and r["distilled"] is False
    assert r["verdict"] == "conflict" and r["reason"] == "conflict"
    assert region.calls == [], "冲突样本不能进训练"
    assert lg.entries[r["key"]]["status"] == "conflict"
    assert len(lg.conflict_samples) == 1 and loop.distilled == 0


# ── 账本约束：预算 / 去重 / 到点可再问 ─────────────────────
def test_ledger_budget_exhausted_blocks_teacher():
    calls = []
    lg = QuestionLedger(budget=1, max_per_key=5, cooldown_s=0.0, review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, llm=_fixed_llm(calls=calls))
    r1 = asyncio.run(loop.step("江", now=0))
    assert r1["action"] == "teacher" and r1["distilled"] is True
    r2 = asyncio.run(loop.step("河", now=1))
    assert r2["action"] == "dictionary" and r2["reason"] == "budget"
    assert r2["distilled"] is False and r2["n_features"] == 3
    assert len(calls) == 1, "预算用完不再问老师"
    assert lg.asked == 1 and loop.asked == 1
    assert loop.actions == {"teacher": 1, "dictionary": 1}


def test_answered_entry_not_reasked_until_due():
    calls = []
    lg = QuestionLedger(budget=5, max_per_key=5, cooldown_s=0.0, review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, epochs=2,
                            llm=_fixed_llm(calls=calls))
    r1 = asyncio.run(loop.step("江", now=0))
    assert r1["action"] == "teacher" and r1["distilled"] is True
    # 没过复习点 → 不重复问
    r2 = asyncio.run(loop.step("江", now=50))
    assert r2["action"] == "dictionary" and r2["reason"] == "answered"
    assert len(calls) == 1 and lg.asked == 1
    # 到点（next_review_ts=100）→ 可以再问
    r3 = asyncio.run(loop.step("江", now=100))
    assert r3["action"] == "teacher" and r3["reason"] == "ok"
    assert len(calls) == 2 and lg.asked == 2 and r3["key"] == r1["key"]


# ── 复习：到点重新蒸馏 ────────────────────────────────────
def test_review_redistills_due_entries():
    lg = QuestionLedger(budget=5, max_per_key=5, cooldown_s=0.0, review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, epochs=2, now=0,
                            llm=_fixed_llm())
    r = asyncio.run(loop.step("江"))
    key = r["key"]
    assert r["distilled"] is True and len(region.calls) == 2
    # 没到点 → 不处理
    assert asyncio.run(loop.review(now=50)) == 0
    assert len(region.calls) == 2
    # 到点 → 用存下的 answer 重新蒸馏 + mark_reviewed
    assert asyncio.run(loop.review(now=100)) == 1
    assert len(region.calls) == 4, "epochs=2 再蒸馏一次"
    assert region.calls[-1]["correct"] == "lexeme:江"
    e = lg.entries[key]
    assert e["review_stage"] == 1 and e["next_review_ts"] == 100 + 300
    assert e["status"] == "distilled"
    # 同一时刻不重复处理
    assert asyncio.run(loop.review(now=100)) == 0
    assert len(region.calls) == 4
    # 下一档到点 → 再复习
    assert asyncio.run(loop.review(now=400)) == 1
    assert lg.entries[key]["review_stage"] == 2
    assert lg.entries[key]["next_review_ts"] == 400 + 700
    assert loop.reviewed == 2 and loop.distilled == 3   # 1 次提问蒸馏 + 2 次复习


def test_review_without_teacher_is_noop():
    lg = QuestionLedger(review_unit_s=100.0)
    lg.open("k", "「江」", "江", {}, None, 0.9, now=0)
    lg.record_answer("k", {"char": "江", "structure": {}}, ok=True, now=0)
    loop, region, d = _make(_Region(), _Dict(), teacher=None, ledger=lg)
    assert asyncio.run(loop.review(now=1000)) == 0
    assert region.calls == []
    assert lg.entries["k"]["review_stage"] == 0, "没老师不推进复习档位"


# ── 整轮 run / status ────────────────────────────────────
def test_run_summary_counts():
    calls = []
    lg = QuestionLedger(budget=5, max_per_key=5, cooldown_s=0.0, review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, epochs=2, now=0,
                            llm=_char_llm(calls=calls))
    out = asyncio.run(loop.run(["江", "河"], rounds=2))
    assert out["chars"] == ["江", "河"] and out["rounds"] == 2
    assert out["steps"] == 4 and len(out["results"]) == 4
    assert out["actions"] == {"teacher": 2, "dictionary": 2}
    assert out["asked"] == 2 and out["distilled"] == 2 and out["reviewed"] == 0
    assert out["ledger"]["n_entries"] == 2 and out["ledger"]["asked"] == 2
    assert len(calls) == 2
    assert [x["action"] for x in out["results"]] == [
        "teacher", "teacher", "dictionary", "dictionary"]
    assert all(x["distilled"] for x in out["results"][:2])
    assert len(region.calls) == 4, "两个字各蒸馏 epochs=2 次"
    # 汇总的是本次 run 的计数；loop.status() 是累计
    st = loop.status()
    assert st["steps"] == 4 and st["asked"] == 2 and st["distilled"] == 2
    assert st["reviewed"] == 0
    # 再跑一次：本轮 asked=0（都被账本挡下）
    out2 = asyncio.run(loop.run(["江", "河"], rounds=1))
    assert out2["asked"] == 0 and out2["distilled"] == 0
    assert out2["actions"] == {"dictionary": 2}
    assert loop.status()["asked"] == 2 and loop.status()["steps"] == 6


def test_run_with_advanced_clock_triggers_review():
    ticks = {"t": 0.0}

    def clock():
        ticks["t"] += 100.0
        return ticks["t"]

    lg = QuestionLedger(budget=5, max_per_key=5, cooldown_s=0.0, review_unit_s=100.0)
    loop, region, d = _make(_Region(), _Dict(), ledger=lg, epochs=1, now=clock,
                            llm=_fixed_llm())
    asyncio.run(loop.step("江"))           # t=100 → next_review_ts=200
    assert lg.asked == 1
    n = asyncio.run(loop.review())          # t=200 → 到点
    assert n == 1
    assert lg.entries[next(iter(lg.entries))]["review_stage"] == 1


def test_internal_default_ledger_and_epochs_floor():
    loop, region, d = _make(_Region(), _Dict(), epochs=0, llm=_fixed_llm())
    assert isinstance(loop.ledger, QuestionLedger)
    assert loop.epochs == 1, "epochs 至少 1"
    r = asyncio.run(loop.step("江"))
    assert r["distilled"] is True and len(region.calls) == 1
    assert loop.ledger.asked == 1


def test_custom_registry_is_used_and_audited():
    reg = ToolRegistry()
    lg = QuestionLedger(review_unit_s=100.0)
    d = _Dict()
    loop, region, _ = _make(_Region(), d, ledger=lg, registry=reg, now=0,
                            llm=_fixed_llm())
    assert reg.names() == ["dictionary", "teacher"], "注入的工具挂到给定注册表"
    r = asyncio.run(loop.step("江"))
    assert r["action"] == "teacher" and r["distilled"] is True
    assert [x["tool"] for x in reg.log] == ["dictionary", "teacher"]
    assert reg.get("dictionary").calls == 1 and reg.get("teacher").calls == 1
    assert loop.status()["tools"] == ["dictionary", "teacher"]
