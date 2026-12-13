# -*- coding: utf-8 -*-
"""test_v2_chitchat_snn_active.py — v2 闲聊 SNN 激活回归

2026-12-14 接线 v2 后生产验证「你还好吗」返回「我判断这是【no_action】
（置信度 0.00）· 所有脑区均无结论」——SNN 没激活。

根因：reasoning_v2.py 的 chitchat 关 LLM 分支，`plan is None` 时（感受
不显著，闲聊常如此）只设 {"llm": ...} 单键，丢失 snn/rule/semantic
预算键 → coordinator 遍历 plan 注册脑区找不到 SNN → 无结论。

修复：plan is None 时基于完整 chitchat 预算表（compute_budget.allocate）
作基底，仅把 llm 置 0，snn 保留 3000ms（语块层启用时激活）。

测试：mock base.coordinator.run 捕获 plan，验证 chitchat 下 plan 含
snn 且 allowed、llm allowed=False。
"""
import sys
import os
import asyncio
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import reasoning as rsn
from services.brain.reasoning_v2 import ReasoningEngineV2
from models.brain import NeuralSignal

# 模拟生产容器 env（BRAIN_LEXEME_GENERATION=1）。未启用时 sentience_budget
# 有意把 snn 预算置 0（「保持原行为零回归」设计），非代码 bug。
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")


def _chitchat_signal(text="你还好吗"):
    return NeuralSignal(
        type="chat", modality="text",
        payload={"text": text, "question": text},
        source="test", urgency=50,
    )


def test_chitchat_plan_has_snn_active():
    """chitchat 时 plan 含 snn 预算（SNN 激活），llm 关断。"""
    v2 = ReasoningEngineV2(rsn.engine)
    captured = {}

    class _FakeResult:
        def __init__(self):
            self.decision = "chat"
            self.confidence = 0.8
            self.actions = []
            self.reasoning = "test"
            self.signal_id = "t"
            self.risks = []
            self.memory_updates = {}

    async def _fake_run(signal, ctx, plan=None):
        captured["plan"] = plan
        captured["intent"] = ctx.get("intent")
        return _FakeResult()

    # 用 patch 替换 coordinator.run，捕获 plan
    with patch.object(rsn.engine.coordinator, "run", _fake_run):
        asyncio.run(v2.reason(_chitchat_signal(), [], None))

    plan = captured.get("plan")
    assert plan is not None, "chitchat 应有 plan（非 None）"
    assert captured.get("intent") == "chitchat", \
        f"intent 应为 chitchat, got {captured.get('intent')}"
    # SNN 必须激活（闲聊唯一回复来源）
    assert "snn" in plan, f"plan 应含 snn 键, got {list(plan.keys())}"
    assert plan["snn"].allowed, "snn 预算应 allowed（SNN 激活）"
    assert plan["snn"].time_ms > 0, f"snn 预算 time_ms>0, got {plan['snn'].time_ms}"
    # LLM 必须关断（SNN 唯一来源）
    assert "llm" in plan, "plan 应含 llm 键"
    assert not plan["llm"].allowed, "llm 预算应 allowed=False（关断）"
    assert plan["llm"].time_ms == 0, "llm 预算 time_ms 应为 0"


def _fake_result_factory():
    class _FakeResult:
        def __init__(self):
            self.decision = "chat"
            self.confidence = 0.8
            self.actions = []
            self.reasoning = "test"
            self.signal_id = "t"
            self.risks = []
            self.memory_updates = {}
    return _FakeResult


def test_chitchat_plan_keeps_other_regions():
    """chitchat plan 不应只有 llm 单键——保留 rule/semantic 等其他脑区。"""
    v2 = ReasoningEngineV2(rsn.engine)
    captured = {}

    async def _fake_run(signal, ctx, plan=None):
        captured["plan"] = plan
        return _fake_result_factory()()

    with patch.object(rsn.engine.coordinator, "run", _fake_run):
        asyncio.run(v2.reason(_chitchat_signal(), [], None))

    plan = captured["plan"]
    # 不能只有 llm 一个键（原 bug）
    assert len(plan) > 1, \
        f"plan 应含多脑区（原 bug 只有 llm 单键）, got {list(plan.keys())}"


def test_chitchat_low_sentiment_plan_none_branch():
    """plan=None 分支（感受不显著）也必须保留 snn——这是生产实测命中的路径。

    2026-12-14 生产「你还好吗」返回「所有脑区均无结论」：
    _has_significant_sentiment=False → plan=None → chitchat 关 LLM 分支
    只设 {"llm": ...} 单键，snn/rule/semantic 预算全丢 → coordinator 拿不到
    SNN 预算 → 空 candidates →「所有脑区均无结论」。

    修复：plan=None 时基于完整 chitchat 预算表作基底，仅 llm 置 0，
    snn 保留 3000ms。测试用 mock sentience 强制低 sentiment 触发此分支。
    """
    v2 = ReasoningEngineV2(rsn.engine)
    captured = {}

    class _LowSentiment:
        sentiments = {"threat": 0.05, "safety": 0.1, "confusion": 0.05,
                      "urgency": 0.05, "interest": 0.05, "familiarity": 0.05}
        def to_dict(self):
            return dict(self.sentiments)

    async def _fake_run(signal, ctx, plan=None):
        captured["plan"] = plan
        captured["intent"] = ctx.get("intent")
        return _fake_result_factory()()

    with patch.object(rsn.engine.coordinator, "run", _fake_run), \
         patch.object(v2.sentience, "sense", lambda *a, **kw: _LowSentiment()):
        asyncio.run(v2.reason(_chitchat_signal("你好啊"), [], None))

    plan = captured["plan"]
    assert plan is not None, "chitchat 应有 plan"
    assert captured.get("intent") == "chitchat"
    assert "snn" in plan, \
        f"plan=None 分支修复后应含 snn 键, got {list(plan.keys())}"
    assert plan["snn"].allowed, "snn 预算应 allowed（SNN 激活）"
    assert plan["snn"].time_ms > 0
    assert not plan["llm"].allowed, "llm 应关断"
    # 不能只有 llm 单键（原 bug 核心）
    assert len(plan) > 1, f"plan 应含多脑区, got {list(plan.keys())}"
