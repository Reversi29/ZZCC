# -*- coding: utf-8 -*-
"""explore.py — 自主探索循环（阶段③）：把「探针 → 字典 → 老师 → 账本 → 蒸馏」串成一个能跑的循环。

一轮 `step(char)` 做什么（顺序固定，全部由当次状态决定，不写死）：

  1. 读：`await region.reason(NeuralSignal(type="chat", payload={"text": char}, urgency=10), {})`
     → 用 `uncertainty.probe(region)` 读当次读出，得到不确定度 u / need_tool；
  2. 确定（not need_tool）→ **什么都不做**（action="none"，不查字典、不问老师）；
  3. 不确定 → 查字典（cost=0，经 `registry.invoke` 记审计）→ 结构事实特征；
  4. 老师可用（teacher 不为 None 且注册表里有 teacher）且账本 `should_ask` 允许
     （去重/预算/冷却/次数上限）→ `ledger.open` → `await registry.invoke_async(teacher_spec, q)`
     → 老师答了：`record_answer(ok=True)` → `teacher.distill(...)`（蒸馏成功时 distill
     自己会 `mark_distilled`）；老师没答/答不了：`record_answer(ok=False)`；
  5. 返回结构化结果（见 `step` 文档）。

复习 `review(now)`：账本里 `due_reviews` 到点的条目，用存下来的 question/answer 重新蒸馏
（`teacher.distill(region, question, {"ok": True, "question": q, "answer": answer}, ...)`），
成功则 `ledger.mark_reviewed(key, now)`；返回成功处理的条数。

`run(chars, rounds=1, now=None)`：对每个字循环 rounds 轮 step，再 review 一次，返回汇总。

边界：
- teacher 为 None（未配置 LLM）→ 只查字典不提问，reason 记 "no_teacher"；
- ledger 为 None → 用内部默认 QuestionLedger（预算等按环境变量）；
- region 没有 `lexeme` → `formulate` 自己兜底，这里不额外依赖；
- LLM 调用不写死：llm 由注入的 teacher 持有（`TeacherTool(llm=...)` 或同接口假件）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

from .ledger import QuestionLedger
from .registry import ToolRegistry, ToolSpec
from .teacher import formulate

logger = logging.getLogger(__name__)

try:  # reasoning.py 从 models.brain 导入并再导出 NeuralSignal
    from services.brain.reasoning import NeuralSignal
except Exception:  # pragma: no cover - 兜底：直接用模型定义
    from models.brain import NeuralSignal

ACTIONS = ("none", "dictionary", "teacher")

_Now = Union[None, float, int, Callable[[], float]]


class ExploreLoop:
    """自主探索循环（阶段③）：SNN 不确定 → 查字典 → 问老师 → 蒸馏 → 账本 → 到点复习。"""

    def __init__(self, region: Any, dict_tool: Any, teacher: Any = None,
                 ledger: Any = None, registry: Optional[ToolRegistry] = None,
                 epochs: int = 3, now: _Now = None) -> None:
        self.region = region
        self.dict_tool = dict_tool
        self.teacher = teacher
        self.ledger = ledger if ledger is not None else QuestionLedger()
        self.registry = registry if registry is not None else ToolRegistry()
        self.epochs = max(1, int(epochs))
        self._now = now          # None / 数字 / 可调用（测试里可控时间）

        self._ensure_tools()

        # 计数
        self.steps = 0
        self.asked = 0           # 实际发出的提问（ledger.open 次数）
        self.distilled = 0       # 蒸馏成功次数（含复习）
        self.reviewed = 0        # 复习成功次数
        self.actions: Dict[str, int] = {}
        self.history: List[Dict[str, Any]] = []   # 最近 200 条 step 结果

    # ── 工具挂载 ───────────────────────────────────────────
    def _ensure_tools(self) -> None:
        """把注入的字典/老师挂到注册表（已有同名工具则沿用注册表里的）。"""
        reg = self.registry
        if reg.get("dictionary") is None and self.dict_tool is not None:
            fn = getattr(self.dict_tool, "query", None)
            if fn is not None:
                try:
                    reg.register(ToolSpec(
                        name="dictionary",
                        description="本地字源字典（说文解字）：返回部首/声符/六书/字族/甲骨文标记等结构事实",
                        kind=getattr(self.dict_tool, "KIND", "dictionary"),
                        cost=0.0,
                        fn=fn,
                        encode=getattr(self.dict_tool, "encode", None),
                    ))
                except ValueError:
                    pass
        if reg.get("teacher") is None and self.teacher is not None:
            fn = getattr(self.teacher, "query", None)
            if fn is not None:
                try:
                    reg.register(ToolSpec(
                        name="teacher",
                        description="LLM 老师：SNN 查完字典仍不确定时，带着困惑状态向老师提问（cost=1）",
                        kind=getattr(self.teacher, "KIND", "teacher"),
                        cost=1.0,
                        fn=fn,
                        encode=getattr(self.teacher, "encode", None),
                    ))
                except ValueError:
                    pass

    def _teacher_spec(self) -> Optional[ToolSpec]:
        if self.teacher is None:
            return None
        return self.registry.get("teacher")

    # ── 时间 ───────────────────────────────────────────────
    def _now_at(self, now: _Now = None) -> float:
        v = self._now if now is None else now
        if v is None:
            return time.time()
        if callable(v):
            return float(v())
        return float(v)

    # ── 一步 ───────────────────────────────────────────────
    async def step(self, char: str, now: _Now = None) -> Dict[str, Any]:
        """对一个字走一轮：读 → 探针 → （不确定时）查字典 → （仍不确定且允许时）问老师 → 蒸馏。

        返回 {char, u, need_tool, action, n_features, verdict, distilled, reason, ms}
        另附 level / key（账本去重键）/ error（老师失败时）。
        action: "none" | "dictionary" | "teacher"。
        reason: confident（确定，不动作）/ no_teacher / budget / cooldown / max_asks /
                answered / conflict（账本不让问）/ ok（老师答了且蒸馏成功）/
                teacher_failed / conflict / target_mismatch / not_in_lexeme_kb …（蒸馏失败原因）。
        """
        t0 = time.time()
        now_ts = self._now_at(now)

        # 1) 读
        sig = NeuralSignal(type="chat", payload={"text": char}, urgency=10)
        await self.region.reason(sig, {})
        p = self.region_probe()

        out: Dict[str, Any] = {
            "char": char,
            "u": float(p.get("u", 1.0)),
            "need_tool": bool(p.get("need_tool")),
            "action": "none",
            "n_features": 0,
            "verdict": None,
            "distilled": False,
            "reason": "confident",
            "ms": 0.0,
            "level": p.get("level"),
            "key": None,
        }
        # 2) 确定 → 什么都不做
        if not out["need_tool"]:
            return self._finish(out, t0)

        # 3) 不确定 → 查字典（cost=0，经注册表记审计）
        feats = self._lookup(char, out["u"])
        out["action"] = "dictionary"
        out["n_features"] = len(feats)

        # 4) 老师
        tspec = self._teacher_spec()
        if self.teacher is None or tspec is None:
            out["reason"] = "no_teacher"
            return self._finish(out, t0)

        q = formulate(self.region, char, features=feats, dict_tool=self.dict_tool)
        out["key"] = q.get("key")
        try:
            allow, why = self.ledger.should_ask(q["key"], u=q.get("u", out["u"]), now=now_ts)
        except Exception as e:      # 账本异常不能打断主流程：按不让问处理
            logger.warning("explore: ledger.should_ask failed: %s", e)
            allow, why = False, f"ledger_error: {e}"
        if not allow:
            out["reason"] = str(why or "not_allowed")
            return self._finish(out, t0)

        self.ledger.open(q["key"], q.get("text") or "", char,
                         q.get("features") or {}, q.get("guess"),
                         q.get("u", out["u"]), now=now_ts)
        self.asked += 1
        out["action"] = "teacher"
        inv = await self.registry.invoke_async(tspec, q, reason=f"u={out['u']:.2f}")
        obs = (inv or {}).get("observation") or {}

        if not obs.get("ok"):
            self.ledger.record_answer(q["key"], None,
                                      raw=str(obs.get("raw") or obs.get("error") or ""),
                                      ok=False, now=now_ts)
            out["reason"] = "teacher_failed"
            out["error"] = obs.get("error")
            return self._finish(out, t0)

        self.ledger.record_answer(q["key"], obs.get("answer"),
                                  raw=str(obs.get("raw") or ""), ok=True, now=now_ts)
        try:
            # 2026-12-30：蒸馏是同步图写（train_from_* 持图锁，单次 1~2.7s）。
            # 放进工作线程，避免在事件循环线程里堵住 SSE/HTTP（线上运行路径）。
            dres = await asyncio.to_thread(
                self.teacher.distill, self.region, q, obs,
                epochs=self.epochs, ledger=self.ledger)
        except Exception as e:      # 蒸馏失败不能打断主流程
            logger.warning("explore: distill failed: %s", e)
            dres = {"ok": False, "reason": f"distill_error: {e}"}
        dres = dres if isinstance(dres, dict) else {}

        out["distilled"] = bool(dres.get("ok"))
        verdict = dres.get("verdict")
        if verdict is None:
            verdict = self._verdict(q, obs)
        out["verdict"] = verdict
        if out["distilled"]:
            self.distilled += 1
            out["reason"] = "ok"
        else:
            out["reason"] = str(dres.get("reason") or "distill_failed")
        return self._finish(out, t0)

    # ── 复习 ───────────────────────────────────────────────
    async def review(self, now: _Now = None) -> int:
        """对账本里到点的条目重新蒸馏，并 mark_reviewed。返回成功处理的条数。"""
        now_ts = self._now_at(now)
        due = self.ledger.due_reviews(now=now_ts)
        done = 0
        if self.teacher is None:
            return 0
        for e in due:
            key = e.get("key")
            ans = e.get("answer")
            if not key or not isinstance(ans, dict):
                continue
            q = self._question_from_entry(e)
            obs = {"ok": True, "question": q, "answer": ans,
                   "raw": str(e.get("raw") or ""), "review": True}
            try:
                dres = await asyncio.to_thread(
                    self.teacher.distill, self.region, q, obs,
                    epochs=self.epochs, ledger=self.ledger)
            except Exception as ex:
                logger.warning("explore: review distill failed: %s", ex)
                continue
            dres = dres if isinstance(dres, dict) else {}
            if not dres.get("ok"):
                # 冲突：distill 已 record_conflict（status=conflict，不再 due）；
                # 其他失败（如语块库没有该字）：保持 due，下一轮再试。
                continue
            self.ledger.mark_reviewed(key, now=now_ts)
            self.reviewed += 1
            self.distilled += 1
            done += 1
        return done

    # ── 整轮 ───────────────────────────────────────────────
    async def run(self, chars: Iterable[str], rounds: int = 1,
                  now: _Now = None) -> Dict[str, Any]:
        """对每个字循环 rounds 轮 step，再 review 一次。返回汇总。"""
        chs = [str(c) for c in (chars or []) if str(c).strip()]
        n_rounds = max(1, int(rounds))
        results: List[Dict[str, Any]] = []
        actions: Dict[str, int] = {}
        asked0, dist0 = self.asked, self.distilled
        for _ in range(n_rounds):
            for ch in chs:
                r = await self.step(ch, now=now)
                results.append(r)
                actions[r["action"]] = actions.get(r["action"], 0) + 1
        n_rev = await self.review(now=now)
        return {
            "chars": chs,
            "rounds": n_rounds,
            "steps": len(results),
            "actions": actions,
            "asked": self.asked - asked0,
            "distilled": self.distilled - dist0,
            "reviewed": n_rev,
            "results": results,
            "ledger": self.ledger.status(),
        }

    # ── 状态 ───────────────────────────────────────────────
    def status(self) -> Dict[str, Any]:
        return {
            "steps": self.steps,
            "asked": self.asked,
            "distilled": self.distilled,
            "reviewed": self.reviewed,
            "actions": dict(self.actions),
            "has_teacher": self.teacher is not None and self.registry.get("teacher") is not None,
            "epochs": self.epochs,
            "tools": self.registry.names(),
            "ledger": self.ledger.status(),
        }

    # ── 内部 ───────────────────────────────────────────────
    def region_probe(self) -> Dict[str, Any]:
        """不确定度探针（延迟导入，便于测试替换）。"""
        from services.brain import uncertainty
        return uncertainty.probe(self.region)

    def _lookup(self, char: str, u: float) -> Dict[str, float]:
        """查字典（cost=0）。走注册表审计；注册表里没有字典时退回直接调用。"""
        spec = None
        try:
            spec = self.registry.choose(u, kind="dictionary", budget=0.0)
        except Exception:
            spec = None
        if spec is None:
            spec = self.registry.get("dictionary")
        if spec is not None:
            try:
                inv = self.registry.invoke(spec, char, reason=f"u={u:.2f}")
                return dict((inv or {}).get("features") or {})
            except Exception as e:
                logger.warning("explore: dictionary failed: %s", e)
                return {}
        if self.dict_tool is not None:      # 注册表里没有字典 → 直接调（不经审计）
            try:
                return dict(self.dict_tool.encode(self.dict_tool.query(char)))
            except Exception as e:
                logger.warning("explore: dictionary (direct) failed: %s", e)
        return {}

    def _verdict(self, q: Dict[str, Any], obs: Dict[str, Any]) -> Optional[str]:
        try:
            cv = self.teacher.cross_validate(q, obs)
            return cv.get("verdict") if isinstance(cv, dict) else None
        except Exception:
            return None

    @staticmethod
    def _question_from_entry(e: Dict[str, Any]) -> Dict[str, Any]:
        """账本条目 → 蒸馏用的 question dict（特征从 list 还原成 dict）。"""
        feats = e.get("features") or []
        fd = {str(k): 1.0 for k in feats}
        guess = e.get("guess")
        return {
            "key": e.get("key"),
            "char": e.get("char") or "",
            "text": e.get("question") or "",
            "features": fd,
            "guess": guess,
            "guess_id": (f"lexeme:{guess}" if guess else None),
            "u": e.get("u"),
        }

    def _finish(self, out: Dict[str, Any], t0: float) -> Dict[str, Any]:
        out["ms"] = round((time.time() - t0) * 1000, 2)
        self.steps += 1
        a = out.get("action") or "none"
        self.actions[a] = self.actions.get(a, 0) + 1
        self.history.append(dict(out))
        if len(self.history) > 200:
            del self.history[:-200]
        return out
