# -*- coding: utf-8 -*-
"""SNN 问题账本「落盘 + 冲突复审」测试（阶段② 补漏）。

纯逻辑（不建 SNNRegion、不连 LLM，毫秒级）：
- save/load：往返一致、原子写（无 .tmp 残留）、父目录自动创建
- load：缺失文件 / JSON 损坏 / 非对象 JSON → 空账本，不抛异常
- default_path：BRAIN_TEACHER_LEDGER_FILE > BRAIN_CONFIG_DIR > /app/config_data
- resolve_conflict：teacher → conflict_resolved（可再问）/ dict → 保持 conflict
- resolved_conflicts 归档 + status()/to_dict/from_dict 带出
- 与现有 should_ask 规则兼容（budget / max_asks / cooldown / answered / conflict）
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.tools import QuestionLedger  # noqa: E402


def _ledger(**kw):
    kw.setdefault("budget", 9)
    kw.setdefault("max_per_key", 3)
    kw.setdefault("cooldown_s", 0.0)
    return QuestionLedger(**kw)


def _conflicted(lg, key="k", now=1000):
    lg.open(key, "「江」：u=0.90", "江", {"rad:水": 1.0}, "你好", 0.9, now=now)
    lg.record_conflict(key, {"teacher": {"char": "江"}, "dict": {"radical": "火"},
                             "reason": "conflict"}, now=now)
    return lg.entries[key]


# ── 落盘 ─────────────────────────────────────────────────

def test_save_load_roundtrip(tmp_path):
    lg = _ledger(budget=7, max_per_key=4, cooldown_s=12.5)
    lg.open("k1", "q1", "江", {"rad:水": 1.0}, "你好", 0.9, now=1)
    lg.record_answer("k1", {"char": "江", "confidence": 0.9}, raw='{"char":"江"}',
                     ok=True, now=2)
    lg.open("k2", "q2", "河", {}, None, 0.8, now=3)
    lg.record_conflict("k2", {"teacher": {"char": "河"}, "reason": "conflict"}, now=4)
    lg.open("k3", "q3", "海", {}, None, 0.8, now=5)
    lg.record_conflict("k3", {"teacher": {"char": "海"}, "reason": "conflict"}, now=6)
    lg.resolve_conflict("k3", "teacher", note="复审：字典部首录错", now=7)

    path = lg.save(str(tmp_path / "nested" / "dir" / "ledger.json"))
    assert os.path.isfile(path)
    assert not os.path.exists(path + ".tmp"), "原子写后不该残留 .tmp"
    assert not os.path.exists(str(tmp_path / "nested" / "dir" / "ledger.json.tmp"))

    lg2 = QuestionLedger.load(path)
    assert lg2.budget == 7 and lg2.max_per_key == 4 and lg2.cooldown_s == 12.5
    assert lg2.asked == lg.asked == 3
    assert set(lg2.entries) == {"k1", "k2", "k3"}
    assert lg2.entries["k1"]["status"] == "answered"
    assert lg2.entries["k1"]["answer"] == {"char": "江", "confidence": 0.9}
    assert lg2.entries["k1"]["raw"] == '{"char":"江"}'
    assert lg2.entries["k1"]["features"] == ["rad:水"]
    assert lg2.entries["k1"]["next_review_ts"] == lg.entries["k1"]["next_review_ts"]
    assert lg2.entries["k2"]["status"] == "conflict"
    assert len(lg2.entries["k2"]["conflicts"]) == 1
    assert lg2.entries["k3"]["status"] == "conflict_resolved"
    assert lg2.entries["k3"]["conflicts"] == []
    assert len(lg2.conflict_samples) == 1
    assert lg2.conflict_samples[0]["key"] == "k2"
    assert len(lg2.resolved_conflicts) == 1
    assert lg2.resolved_conflicts[0]["resolve"] == {
        "accept": "teacher", "note": "复审：字典部首录错", "ts": 7.0}
    assert lg2.to_dict() == lg.to_dict()


def test_save_is_atomic_overwrite(tmp_path):
    p = str(tmp_path / "ledger.json")
    lg = _ledger()
    lg.open("k", "q", "江", {}, None, 0.9, now=1)
    lg.save(p)
    lg.open("k2", "q2", "河", {}, None, 0.9, now=2)
    lg.save(p)                                  # 覆盖旧文件
    lg2 = QuestionLedger.load(p)
    assert set(lg2.entries) == {"k", "k2"} and lg2.asked == 2
    assert os.listdir(str(tmp_path)) == ["ledger.json"], "目录里只应有正式文件"


def test_load_missing_or_corrupt_returns_empty(tmp_path):
    missing = str(tmp_path / "nope.json")
    lg = QuestionLedger.load(missing)
    assert isinstance(lg, QuestionLedger)
    assert lg.entries == {} and lg.asked == 0 and lg.conflict_samples == []
    assert lg.resolved_conflicts == []

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    lg2 = QuestionLedger.load(str(bad))
    assert lg2.entries == {} and lg2.asked == 0

    lst = tmp_path / "list.json"
    lst.write_text("[1, 2, 3]", encoding="utf-8")
    lg3 = QuestionLedger.load(str(lst))
    assert lg3.entries == {} and lg3.asked == 0

    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    assert QuestionLedger.load(str(empty)).entries == {}

    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"entries": "garbage", "asked": "x"}), encoding="utf-8")
    lg4 = QuestionLedger.load(str(partial))   # 结构不对也不抛
    assert isinstance(lg4, QuestionLedger)


def test_default_path_env_override(monkeypatch):
    monkeypatch.delenv("BRAIN_TEACHER_LEDGER_FILE", raising=False)
    monkeypatch.setenv("BRAIN_CONFIG_DIR", "/tmp/cfg_xyz")
    assert QuestionLedger.default_path() == "/tmp/cfg_xyz/teacher_ledger.json"

    monkeypatch.setenv("BRAIN_TEACHER_LEDGER_FILE", "/tmp/other/lg.json")
    assert QuestionLedger.default_path() == "/tmp/other/lg.json", "显式文件优先"

    monkeypatch.delenv("BRAIN_TEACHER_LEDGER_FILE")
    monkeypatch.delenv("BRAIN_CONFIG_DIR", raising=False)
    assert QuestionLedger.default_path() == "/app/config_data/teacher_ledger.json"


def test_save_load_use_default_path(tmp_path, monkeypatch):
    target = tmp_path / "sub" / "teacher_ledger.json"
    monkeypatch.setenv("BRAIN_TEACHER_LEDGER_FILE", str(target))
    lg = _ledger()
    lg.open("k", "q", "江", {}, None, 0.9, now=1)
    out = lg.save()
    assert out == str(target) and target.is_file()
    lg2 = QuestionLedger.load()
    assert lg2.asked == 1 and "k" in lg2.entries

    monkeypatch.delenv("BRAIN_TEACHER_LEDGER_FILE")
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path / "cfg"))
    lg2.save()
    assert (tmp_path / "cfg" / "teacher_ledger.json").is_file()
    assert QuestionLedger.load().asked == 1


# ── 冲突复审 ─────────────────────────────────────────────

def test_resolve_conflict_teacher_allows_asking_again():
    lg = _ledger()
    e = _conflicted(lg, "k", now=1000)
    orig = e["conflicts"][0]
    assert lg.should_ask("k", u=0.9, now=5000) == (False, "conflict")

    moved = lg.resolve_conflict("k", "teacher", note="老师对，字典错", now=2000)
    assert isinstance(moved, list) and len(moved) == 1
    assert moved[0]["reason"] == "conflict"
    assert moved[0]["resolve"] == {"accept": "teacher", "note": "老师对，字典错", "ts": 2000.0}
    assert e["status"] == "conflict_resolved"
    assert e["conflicts"] == []
    assert lg.conflict_samples == []
    assert len(lg.resolved_conflicts) == 1
    # 归档是拷贝：原样本对象不被就地打上 resolve
    assert "resolve" not in orig
    assert moved[0] is not orig

    # 裁定老师对之后可重新问
    assert lg.should_ask("k", u=0.9, now=2001) == (True, "ok")
    lg.open("k", "q", "江", {"rad:水": 1.0}, "你好", 0.9, now=3000)
    assert e["status"] == "open" and e["asks"] == 1


def test_resolve_conflict_dict_keeps_isolated():
    lg = _ledger()
    e = _conflicted(lg, "k", now=1000)
    moved = lg.resolve_conflict("k", "dict", note="字典对", now=2000)
    assert len(moved) == 1
    assert moved[0]["resolve"]["accept"] == "dict"
    assert e["status"] == "conflict", "裁定字典对 → 继续隔离"
    assert e["conflicts"] == []
    assert lg.conflict_samples == []
    assert len(lg.resolved_conflicts) == 1
    assert lg.should_ask("k", u=0.9, now=999999) == (False, "conflict")


def test_resolve_conflict_invalid_accept_and_no_samples():
    lg = _ledger()
    _conflicted(lg, "k", now=1000)
    with pytest.raises(ValueError):
        lg.resolve_conflict("k", "both", now=2000)
    with pytest.raises(ValueError):
        lg.resolve_conflict("k", None, now=2000)
    assert lg.entries["k"]["status"] == "conflict", "非法 accept 不该改状态"
    assert len(lg.conflict_samples) == 1
    assert lg.resolve_conflict("no_such_key", "teacher") is None

    lg.open("plain", "q", "江", {}, None, 0.9, now=1)
    assert lg.resolve_conflict("plain", "teacher") is None, "没有冲突样本 → None"
    assert lg.entries["plain"]["status"] == "open"
    # 第二次裁定同一 key：样本已移走 → None
    assert lg.resolve_conflict("k", "teacher", now=3000) is not None
    assert lg.resolve_conflict("k", "teacher", now=3001) is None


def test_resolve_conflict_only_touches_that_key():
    lg = _ledger()
    _conflicted(lg, "k1", now=1000)
    _conflicted(lg, "k2", now=1000)
    lg.record_conflict("k1", {"reason": "target_mismatch"}, now=1001)
    assert len(lg.conflict_samples) == 3

    moved = lg.resolve_conflict("k1", "dict", now=2000)
    assert len(moved) == 2
    assert lg.entries["k1"]["conflicts"] == []
    assert len(lg.entries["k2"]["conflicts"]) == 1
    assert [s["key"] for s in lg.conflict_samples] == ["k2"]
    assert lg.should_ask("k2", u=0.9, now=5000) == (False, "conflict")


def test_resolved_conflicts_in_status_and_roundtrip(tmp_path):
    lg = _ledger()
    _conflicted(lg, "k1", now=1000)
    _conflicted(lg, "k2", now=1000)
    lg.resolve_conflict("k1", "teacher", now=2000)
    lg.resolve_conflict("k2", "dict", now=2001)
    st = lg.status()
    assert st["resolved_conflicts"] == 2
    assert st["conflict_samples"] == 0
    assert st["by_status"].get("conflict_resolved") == 1
    assert st["by_status"].get("conflict") == 1

    p = lg.save(str(tmp_path / "lg.json"))
    lg2 = QuestionLedger.load(p)
    assert lg2.status()["resolved_conflicts"] == 2
    assert [s["resolve"]["accept"] for s in lg2.resolved_conflicts] == ["teacher", "dict"]
    assert lg2.entries["k1"]["status"] == "conflict_resolved"
    assert lg2.entries["k2"]["status"] == "conflict"
    assert lg2.should_ask("k1", u=0.9, now=10**6) == (True, "ok")
    assert lg2.should_ask("k2", u=0.9, now=10**6) == (False, "conflict")

    # 旧版 to_dict（没有 resolved_conflicts 字段）也能恢复
    d = lg.to_dict()
    d.pop("resolved_conflicts")
    old = QuestionLedger.from_dict(d)
    assert old.resolved_conflicts == [] and old.status()["resolved_conflicts"] == 0


# ── 与现有 should_ask 规则兼容 ────────────────────────────

def test_conflict_resolved_still_bounded_by_rules():
    lg = _ledger(budget=9, max_per_key=1, cooldown_s=60.0)
    _conflicted(lg, "k", now=1000)
    lg.resolve_conflict("k", "teacher", now=1000)
    # 冷却仍生效
    assert lg.should_ask("k", u=0.9, now=1010) == (False, "cooldown")
    assert lg.should_ask("k", u=0.9, now=2000) == (True, "ok")
    # 重新问一次 → 配额用完 → max_asks
    lg.open("k", "q", "江", {}, None, 0.9, now=2000)
    assert lg.should_ask("k", u=0.9, now=9000) == (False, "max_asks")
    # 预算用完 → budget
    lg2 = _ledger(budget=1, max_per_key=3, cooldown_s=0.0)
    _conflicted(lg2, "k", now=1000)
    lg2.resolve_conflict("k", "teacher", now=1000)
    assert lg2.should_ask("k", u=0.9, now=2000) == (False, "budget")
    # 不确定度太低 → confident（先于条目状态）
    lg3 = _ledger()
    _conflicted(lg3, "k", now=1000)
    lg3.resolve_conflict("k", "teacher", now=1000)
    assert lg3.should_ask("k", u=0.01, now=2000) == (False, "confident")


def test_existing_ledger_rules_unchanged():
    lg = _ledger(budget=2, max_per_key=1, cooldown_s=0.0)
    assert lg.should_ask("k1", u=0.9, now=1000) == (True, "ok")
    lg.open("k1", "q", "江", {}, None, 0.9, now=1000)
    assert lg.should_ask("k1", u=0.9, now=2000) == (False, "max_asks")
    lg.record_answer("k1", {"char": "江"}, ok=True, now=1000)
    assert lg.should_ask("k1", u=0.9, now=1010) == (False, "answered")
    assert lg.should_ask("k1", u=0.9, now=1000 + 86400 + 1) == (True, "ok")
    lg.open("k2", "q", "河", {}, None, 0.9, now=2000)
    assert lg.should_ask("k3", u=0.9, now=3000) == (False, "budget")
    # failed 后按 max_asks / cooldown 走
    lg2 = _ledger(budget=9, max_per_key=2, cooldown_s=30.0)
    lg2.open("k", "q", "江", {}, None, 0.9, now=1000)
    lg2.record_answer("k", None, ok=False, now=1000)
    assert lg2.entries["k"]["status"] == "failed"
    assert lg2.should_ask("k", u=0.9, now=1010) == (False, "cooldown")
    assert lg2.should_ask("k", u=0.9, now=2000) == (True, "ok")
    # 状态文案里没有多出来的键
    assert set(lg2.status()) == {"n_entries", "asked", "budget", "by_status",
                                 "conflict_samples", "resolved_conflicts"}
