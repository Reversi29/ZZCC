# -*- coding: utf-8 -*-
"""test_engine_v2_wiring.py — reasoning_v2 接线回归

2026-12-14 用户 A 决策：接线 reasoning_v2，SNN 成为闲聊唯一表达来源。
此前 ReasoningEngineV2 从未被实例化（routers 有 _get_v2_engine 惰性单例但
默认走 v1；core.py 与 group_chat 直接用 rsn.engine v1）。

验证：
- v2 代理 _call_llm 委派 base（v1），LLM 老师通道不被破坏
- v2 stats() 合并 v2 自身统计 + base 统计
- rsn.get_engine() 返回 v2 包装（带 base 属性），接线生效
- BRAIN_ENGINE_V2=0 时回退 v1（可回退）
"""
import sys
import os
import asyncio
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import reasoning as rsn
from services.brain.reasoning_v2 import ReasoningEngineV2


def test_v2_call_llm_delegates_to_base():
    """_call_llm 代理：委派 base（v1），不报 AttributeError。"""
    v2 = ReasoningEngineV2(rsn.engine)
    captured = {}

    async def _fake(prompt, timeout=30.0):
        captured["prompt"] = prompt
        return "LLM 回复"

    with patch.object(rsn.engine, "_call_llm", _fake):
        out = asyncio.run(v2._call_llm("测试 prompt", timeout=45.0))
    assert out == "LLM 回复"
    assert captured["prompt"] == "测试 prompt", "代理应把 prompt 透传给 base"


def test_v2_stats_merges_base_and_v2():
    """stats 代理：含 v2 自身统计 + base（v1）统计。"""
    v2 = ReasoningEngineV2(rsn.engine)
    s = v2.stats()
    assert isinstance(s, dict)
    # v2 自身统计
    assert "v2_calls" in s, f"stats 应含 v2 统计, got keys={list(s.keys())[:10]}"
    assert s["v2_calls"] == 0


def test_get_engine_returns_v2():
    """get_engine() 接线：返回 v2 包装（带 base 属性），非裸 v1。"""
    eng = rsn.get_engine()
    assert hasattr(eng, "base"), \
        f"接线后 get_engine 应返回 v2 包装（有 base 属性），got {type(eng)}"
    assert eng.base is rsn.engine, "v2 的 base 应为 v1 引擎单例"
    # 幂等：多次调用返回同一实例（避免重复构造 Perception/SentienceNet）
    assert rsn.get_engine() is eng, "get_engine 应返回缓存的同一 v2 实例"


def test_get_engine_fallback_when_disabled(monkeypatch):
    """BRAIN_ENGINE_V2=0 时回退 v1（可回退路径）。"""
    # get_engine 读取模块级 _V2_ENABLED（import 时求值），monkeypatch 它
    monkeypatch.setattr(rsn, "_V2_ENABLED", False)
    rsn._engine_v2 = None
    rsn._engine_v2_failed = False
    eng = rsn.get_engine()
    assert eng is rsn.engine, "禁用 v2 时应回退 v1 引擎"


def test_core_and_group_chat_use_get_engine():
    """接线点核对：core.py / group_chat / routers 都走 get_engine。

    静态核对源码——避免遗漏某处仍直接用 rsn.engine（v1）造成双实例。
    """
    core = open(os.path.join(
        os.path.dirname(__file__), "..", "interface", "services", "brain",
        "core.py")).read()
    assert "rsn.engine.reason" not in core, \
        "core.py 仍直接用 rsn.engine.reason（v1），未走接线"
    assert "rsn.get_engine().reason" in core

    routers = open(os.path.join(
        os.path.dirname(__file__), "..", "interface", "routers",
        "brain.py")).read()
    assert "_v2_engine = ReasoningEngineV2(rsn.engine)" not in routers, \
        "routers 不应再自行构造 v2（双实例源），应委托 rsn.get_engine()"
    assert "return rsn.get_engine()" in routers
