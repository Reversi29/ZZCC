# -*- coding: utf-8 -*-
"""工具层接入运行路径（阶段④）测试：ToolRuntime + SNNRegion 热路径钩子。

只测纯逻辑（不建真 SNNRegion、不连真 LLM，毫秒级）：
- submit 过滤：非单字 / 重复入队 / 冷却期 / 队列上限
- worker 串行消费：step 被调用、recent/status 计数、ledger 落盘
- 单条失败不影响 worker（失败计数 + 后续照常处理）
- SNNRegion._tool_explore_candidate：单字输入 / 竞争头名单字 / 无候选
- SNNRegion._maybe_tool_explore：u 低不入队、u 高入队（探针门控）
- build_runtime：没 LLM 时 teacher=None（只查字典），账本路径受控
"""
import asyncio
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.tools.runtime import (ToolRuntime, build_runtime,  # noqa: E402
                                          runtime_enabled)


class _Loop:
    """假 ExploreLoop：记录 step 调用，按 chars 决定成功/失败。"""

    def __init__(self, fail=(), teacher=None):
        self.fail = set(fail)
        self.calls = []
        self.review_calls = 0
        self.teacher = teacher
        self.ledger = None

    async def step(self, char, now=None):
        self.calls.append(char)
        if char in self.fail:
            raise RuntimeError("boom")
        return {"char": char, "u": 0.8, "need_tool": True, "action": "teacher",
                "reason": "ok", "distilled": True, "verdict": "agree", "ms": 1.0}

    async def review(self, now=None):
        self.review_calls += 1
        return 0

    def status(self):
        return {"steps": len(self.calls), "has_teacher": self.teacher is not None}


class _Ledger:
    def __init__(self):
        self.saved = 0

    def save(self, path=None):
        self.saved += 1
        return path or "/tmp/ledger.json"


async def _drain(rt, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not rt._queue and not rt._pending:
            # 再等一小拍，让 finally 里的记账完成
            await asyncio.sleep(0.02)
            if not rt._queue and not rt._pending:
                return True
        await asyncio.sleep(0.01)
    return False


# ── submit 过滤 ────────────────────────────────────────────
def test_submit_filters():
    async def _go():
        lg = _Ledger()
        loop = _Loop()
        rt = ToolRuntime(object(), loop=loop, ledger=lg, max_queue=2,
                         per_char_cooldown_s=60.0, poll_s=0.01)
        assert rt.submit("") is False
        assert rt.submit("江河") is False          # 非单字
        assert rt.submit("江") is True
        assert rt.submit("江") is False            # 已在队列
        assert rt.submit("河") is True
        assert rt.submit("山") is False            # 队列满(2)
        assert await _drain(rt) is True
        assert loop.calls == ["江", "河"]
        assert lg.saved >= 2
        assert rt.submit("江") is False            # 冷却期内
        rt.stop()
    asyncio.run(_go())


def test_status_and_recent():
    async def _go():
        rt = ToolRuntime(object(), loop=_Loop(), ledger=_Ledger(), poll_s=0.01)
        rt.submit("江", u=0.9, reason="low_prob")
        await _drain(rt)
        st = rt.status()
        assert st["enabled"] is True and st["submitted"] == 1
        assert st["done"] == 1 and st["failed"] == 0
        assert st["queued"] == 0 and st["pending"] == []
        assert st["recent"][-1]["char"] == "江"
        assert st["recent"][-1]["distilled"] is True
        assert st["loop"]["steps"] == 1
        rt.stop()
    asyncio.run(_go())


def test_worker_survives_step_failure():
    async def _go():
        loop = _Loop(fail=("江",))
        rt = ToolRuntime(object(), loop=loop, ledger=_Ledger(), poll_s=0.01)
        rt.submit("江")
        rt.submit("河")
        assert await _drain(rt) is True
        assert loop.calls == ["江", "河"]          # 失败后继续处理下一个
        assert rt.done == 1 and rt.failed == 1
        assert "error" in rt.recent[-2]
        assert rt.recent[-1]["char"] == "河"
        rt.stop()
    asyncio.run(_go())


def test_review_runs_on_interval():
    async def _go():
        loop = _Loop(teacher=object())
        rt = ToolRuntime(object(), loop=loop, ledger=_Ledger(),
                         review_interval_s=0.0, poll_s=0.01)
        rt.submit("江")
        await _drain(rt)
        await asyncio.sleep(0.05)
        rt.stop()
    asyncio.run(_go())


# ── SNNRegion 钩子（纯逻辑，用 SimpleNamespace 承载）────────
class _Lex:
    def __init__(self, m):
        self.m = m

    def text_of(self, lid):
        return self.m.get(lid)


def _region(comp=None, lexeme=None):
    from services.brain.snn_region import SNNRegion
    r = SimpleNamespace()
    r._last_lexeme_comp = comp
    r.lexeme = _Lex(lexeme or {})
    r._stats = {}
    r._tool_runtime = None
    r._submitted = []

    class _RT:
        def submit(self, ch, u=None, reason=None):
            r._submitted.append((ch, u, reason))
            return True

    r._ensure_tool_runtime = lambda: _RT()
    r._tool_explore_candidate = lambda text: SNNRegion._tool_explore_candidate(r, text)
    r._tool_char_in_kb = lambda ch: SNNRegion._tool_char_in_kb(r, ch)
    r._maybe_tool_explore = lambda sig: SNNRegion._maybe_tool_explore(r, sig)
    r._tool_explore_impl = lambda sig: SNNRegion._tool_explore_impl(r, sig)
    return r


def test_candidate_selection():
    from services.brain.snn_region import SNNRegion
    r = _region(comp={"top": "lexeme:好", "margin": 0.1, "n": 2, "p1": 0.6, "p2": 0.5},
                lexeme={"lexeme:好": "好", "lexeme:你好": "你好", "lexeme:江": "江"})
    assert SNNRegion._tool_explore_candidate(r, "江") == "江"      # 单字输入优先
    assert SNNRegion._tool_explore_candidate(r, "你好吗") == "好"   # 竞争头名是单字
    r2 = _region(comp={"top": "lexeme:你好", "n": 2}, lexeme={"lexeme:你好": "你好"})
    assert SNNRegion._tool_explore_candidate(r2, "你好") is None    # 多字语块 → 无候选
    # 不在语块库的字 → 不提交（蒸馏落不到槽上，白花一次 LLM）
    r3 = _region(comp={"top": "lexeme:江"}, lexeme={"lexeme:好": "好"})
    assert SNNRegion._tool_explore_candidate(r3, "江") is None
    assert SNNRegion._tool_explore_candidate(r3, "你好吗") is None


def test_probe_gate():
    from services.brain.reasoning import NeuralSignal
    # 确定（margin 0.9 → u=0.1）→ 不入队
    r = _region(comp={"n": 2, "p1": 0.95, "p2": 0.05, "margin": 0.9,
                      "gate": True, "top": "lexeme:江"},
                lexeme={"lexeme:江": "江"})
    r._maybe_tool_explore(NeuralSignal(type="chat", payload={"text": "江"}))
    assert r._submitted == []
    assert r._stats["tool_probe_calls"] == 1

    # 不确定（margin 0.2 → u=0.8）→ 入队
    r2 = _region(comp={"n": 2, "p1": 0.6, "p2": 0.4, "margin": 0.2,
                       "gate": False, "reason": "small_margin", "top": "lexeme:江"},
                 lexeme={"lexeme:江": "江"})
    r2._maybe_tool_explore(NeuralSignal(type="chat", payload={"text": "江"}))
    assert len(r2._submitted) == 1
    ch, u, reason = r2._submitted[0]
    assert ch == "江" and u == pytest.approx(0.8) and reason == "small_margin"
    assert r2._stats["tool_explore_submitted"] == 1

    # 本轮没说话（comp=None → u=1.0）→ 也入队（最该查工具）
    r3 = _region(comp=None, lexeme={"lexeme:山": "山"})
    r3._maybe_tool_explore(NeuralSignal(type="chat", payload={"text": "山"}))
    assert r3._submitted and r3._submitted[0][0] == "山"

    # 字不在语块库 → 不入队（老师答了也蒸馏不进）
    r4 = _region(comp=None)
    r4._maybe_tool_explore(NeuralSignal(type="chat", payload={"text": "山"}))
    assert r4._submitted == []


def test_hook_swallows_errors():
    from services.brain.reasoning import NeuralSignal
    r = _region(comp={"n": 2, "p1": 0.6, "p2": 0.4, "margin": 0.2},
                lexeme={"lexeme:江": "江"})
    r._ensure_tool_runtime = lambda: (_ for _ in ()).throw(RuntimeError("init boom"))
    # 钩子内部把异常吞掉（记录后返回），不应抛出
    r._maybe_tool_explore(NeuralSignal(type="chat", payload={"text": "江"}))
    assert r._submitted == []


# ── build_runtime ─────────────────────────────────────────
def test_build_runtime_without_llm(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("BRAIN_TEACHER_LEDGER_FILE", str(tmp_path / "teacher_ledger.json"))
    monkeypatch.setattr("services.brain.tools.teacher.make_llm_callable",
                        lambda *a, **k: (None, {}))
    rt = build_runtime(SimpleNamespace())
    assert isinstance(rt, ToolRuntime)
    assert rt.teacher is None
    st = rt.status()
    assert st["enabled"] is True and st["has_teacher"] is False
    assert st["loop"]["has_teacher"] is False
    assert rt.ledger.budget >= 1
    rt.stop()


def test_runtime_enabled_env(monkeypatch):
    monkeypatch.delenv("BRAIN_TOOL_RUNTIME", raising=False)
    assert runtime_enabled() is True
    monkeypatch.setenv("BRAIN_TOOL_RUNTIME", "0")
    assert runtime_enabled() is False
