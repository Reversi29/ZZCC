# -*- coding: utf-8 -*-
"""registry.py — SNN 工具注册表（阶段① + 阶段② 异步通道）。

定位：工具是 SNN 的一个「输出动作」——SNN 不确定时（不确定度探针）才触发，
工具返回的是**观察**，不是答案：观察要经编码器变成结构事实进入输入通道，
再由反馈训练落到连接上。工具调用本身不写 SNN 的输出。

三个约束（用户 2026-12-30 确认的方向）：
1. 选哪个工具由不确定度探针决定（`choose(uncertainty=...)`），不由调用方写死；
2. 本地免费工具优先（字典/字源 cost=0），LLM 老师只做兜底（cost=1）；
3. 每次调用可审计（记调用日志：谁触发、查了什么、返回什么、花多少成本）。

阶段②：`ToolSpec.fn` 可以是 async（LLM 老师）；同步上下文用 `invoke()`，
事件循环里用 `await invoke_async()`。注册表本身不含具体工具实现。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# 不确定度阈值：u >= 阈值才认为「该查工具」。可用环境变量覆盖。
_DEFAULT_MIN_U = 0.5


def _min_u() -> float:
    try:
        v = float(os.environ.get("BRAIN_TOOL_MIN_U", _DEFAULT_MIN_U))
        return max(0.0, min(1.0, v))
    except Exception:
        return _DEFAULT_MIN_U


@dataclass
class ToolSpec:
    """一个可注册的工具。

    name        工具名（唯一）
    description 给审计/日志看的一句话说明
    kind        工具类别："dictionary"（查字/查义）/"teacher"（问 LLM 老师）…
    cost        相对成本：本地免费=0，LLM 老师=1（用于 choose 的预算/排序）
    fn          (query) -> dict，返回原始观察（结构化 dict）；可为 async 函数
    encode      (observation) -> Dict[str, float]，观察编码器：只允许输出
                结构事实特征（如 "rad:水": 1.0），不允许输出语义标签
    """
    name: str
    description: str
    kind: str
    cost: float = 0.0
    fn: Optional[Callable[[Any], Dict[str, Any]]] = None
    encode: Optional[Callable[[Dict[str, Any]], Dict[str, float]]] = None
    calls: int = 0
    last_ms: float = 0.0

    def call(self, query: Any) -> Dict[str, Any]:
        """执行工具调用（同步；带耗时统计）。失败返回 {"ok": False, "error": ...}。

        如果 fn 是 async（如 LLM 老师），在同步上下文里用 asyncio.run 跑；
        在已有事件循环里请用 `await spec.acall(query)`（这里会返回 ok=False 的报错）。
        """
        if self.fn is None:
            return {"ok": False, "error": f"tool {self.name} has no fn"}
        t0 = time.time()
        try:
            obs = self.fn(query)
            if inspect.isawaitable(obs):
                # 无运行中的事件循环才能 asyncio.run；有循环时请用 acall。
                try:
                    asyncio.get_running_loop()
                    running = True
                except RuntimeError:
                    running = False
                if running:
                    if hasattr(obs, "close"):
                        obs.close()
                    raise RuntimeError("running event loop: use await spec.acall(query)")
                obs = asyncio.run(obs)
            ok = True
        except Exception as e:  # 工具异常不能打断 SNN 主流程
            logger.warning("tool %s failed: %s", self.name, e)
            obs = {"ok": False, "error": str(e)}
            ok = False
        self.calls += 1
        self.last_ms = round((time.time() - t0) * 1000, 2)
        if isinstance(obs, dict) and ok:
            obs.setdefault("ok", True)
        return obs

    async def acall(self, query: Any) -> Dict[str, Any]:
        """异步版 call（await fn；fn 是同步函数时直接调用）。"""
        if self.fn is None:
            return {"ok": False, "error": f"tool {self.name} has no fn"}
        t0 = time.time()
        try:
            obs = self.fn(query)
            if inspect.isawaitable(obs):
                obs = await obs
            ok = True
        except Exception as e:
            logger.warning("tool %s failed: %s", self.name, e)
            obs = {"ok": False, "error": str(e)}
            ok = False
        self.calls += 1
        self.last_ms = round((time.time() - t0) * 1000, 2)
        if isinstance(obs, dict) and ok:
            obs.setdefault("ok", True)
        return obs

    def encode_observation(self, obs: Dict[str, Any]) -> Dict[str, float]:
        """观察 → 结构特征（特征名: 强度）。没有编码器时返回空（只留原始观察）。"""
        if self.encode is None or not isinstance(obs, dict) or not obs.get("ok"):
            return {}
        try:
            return dict(self.encode(obs))
        except Exception as e:
            logger.warning("tool %s encode failed: %s", self.name, e)
            return {}

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "kind": self.kind, "cost": self.cost, "calls": self.calls,
                "last_ms": self.last_ms}


class ToolRegistry:
    """工具注册表：注册、查询、按不确定度挑工具。"""

    def __init__(self) -> None:
        self._tools: Dict[str, ToolSpec] = {}
        self.log: List[Dict[str, Any]] = []   # 调用审计日志（最近 200 条）

    def register(self, spec: ToolSpec) -> ToolSpec:
        if not spec.name:
            raise ValueError("tool name required")
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = spec
        return spec

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._tools.get(name)

    def names(self) -> List[str]:
        return list(self._tools)

    def choose(self, uncertainty: float, kind: Optional[str] = None,
               budget: float = 1.0) -> Optional[ToolSpec]:
        """按不确定度挑工具：u < 阈值 → 不查（返回 None）；
        否则在 kind 匹配、cost <= budget 的工具里挑成本最低的。
        成本相同的多个工具按注册顺序（先注册者优先）。"""
        try:
            u = float(uncertainty)
        except Exception:
            u = 1.0
        if u < _min_u():
            return None
        cands = [t for t in self._tools.values()
                 if (kind is None or t.kind == kind) and t.cost <= budget]
        if not cands:
            return None
        return min(cands, key=lambda t: t.cost)

    def _log_call(self, spec: ToolSpec, query: Any, reason: str,
                  obs: Dict[str, Any], feats: Dict[str, float]) -> Dict[str, Any]:
        """写一条调用审计日志并返回 {"observation","features"}。"""
        self.log.append({
            "ts": round(time.time(), 3), "tool": spec.name, "kind": spec.kind,
            "query": str(query)[:64], "reason": reason,
            "ok": bool(obs.get("ok")), "ms": spec.last_ms,
            "n_features": len(feats),
        })
        if len(self.log) > 200:
            del self.log[:-200]
        return {"observation": obs, "features": feats}

    def invoke(self, spec: ToolSpec, query: Any, reason: str = "") -> Dict[str, Any]:
        """调用工具 + 记录审计日志（同步）。返回 {"observation": ..., "features": ...}。"""
        obs = spec.call(query)
        feats = spec.encode_observation(obs)
        return self._log_call(spec, query, reason, obs, feats)

    async def invoke_async(self, spec: ToolSpec, query: Any,
                           reason: str = "") -> Dict[str, Any]:
        """调用工具 + 记录审计日志（异步；LLM 老师这类 async 工具走这里）。"""
        obs = await spec.acall(query)
        feats = spec.encode_observation(obs)
        return self._log_call(spec, query, reason, obs, feats)

    def status(self) -> Dict[str, Any]:
        return {"tools": [t.to_dict() for t in self._tools.values()],
                "min_u": _min_u(), "log_len": len(self.log)}


def default_registry(llm: Optional[Callable[[str], Any]] = None,
                     ledger: Any = None,
                     include_teacher: Optional[bool] = None) -> ToolRegistry:
    """默认注册表：本地字源字典（cost=0）常驻；LLM 老师（cost=1）按需挂。

    LLM 老师只在「字典也帮不上」时兜底（cost 更高，choose 会排在字典之后），
    且必须显式给 `llm`（一个 async/sync 的 prompt→str 调用）或设环境变量
    BRAIN_TOOL_TEACHER=1（此时用环境里的 LLM 配置自建一个调用）。
    """
    reg = ToolRegistry()
    try:
        from services.brain.tools.dictionary import DictionaryTool
        reg.register(DictionaryTool.spec())
    except Exception as e:   # 字典库缺失也不能让注册表挂掉
        logger.warning("default_registry: dictionary tool unavailable: %s", e)
    want_teacher = include_teacher
    if want_teacher is None:
        want_teacher = os.environ.get("BRAIN_TOOL_TEACHER", "0") == "1"
    if want_teacher and llm is not None:
        try:
            from services.brain.tools.teacher import TeacherTool
            reg.register(TeacherTool.spec(llm=llm, ledger=ledger))
        except Exception as e:
            logger.warning("default_registry: teacher tool unavailable: %s", e)
    return reg
