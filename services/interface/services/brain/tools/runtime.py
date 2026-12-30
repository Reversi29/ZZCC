# -*- coding: utf-8 -*-
"""runtime.py — 工具层接入 SNN 运行路径（阶段④）。

前面三个阶段（registry / dictionary / teacher / ledger / explore）都是**离线可跑**
的模块：脚本和测试能驱动，但线上 SNN 推理时不会用到它们。本模块把这条通道接上：

    线上 reason() → 语块竞争结果 _last_lexeme_comp → 不确定度探针 probe()
      → need_tool（u >= BRAIN_TOOL_MIN_U）→ submit(候选字)
      → 后台 worker（本模块）→ ExploreLoop.step(char)：
            读 → 探针 → 查字典（cost=0）→ 账本 should_ask → 问老师（LLM，cost=1）
            → 交叉验证 → 蒸馏（train_from_*，图锁内）→ 账本落盘

设计约束（与用户 2026-12-30 方向一致）：
- 不在请求热路径里做任何重活：热路径只做「探针 + 入队」（微秒级），
  其余（重推理、LLM、蒸馏）都在后台 asyncio 任务里跑；
- 触发由 SNN 自己的不确定度决定，不由调用方写死（submit 只是候选入口）；
- 预算/去重/冷却由 QuestionLedger 管（预算耗尽只查字典不再问老师）；
- 单条失败不影响 worker，worker 异常不影响推理（全部 try/except 隔离）；
- 蒸馏的图写入在 `train_from_feedback` 里已用 `_graph_serialized_sync` 串行化，
  且 `ExploreLoop` 把它放进线程（asyncio.to_thread），不堵事件循环。

环境变量：
  BRAIN_TOOL_RUNTIME              开关（默认 "1" 开；"0" 关闭）
  BRAIN_TOOL_RUNTIME_MAX_QUEUE    队列上限（默认 32）
  BRAIN_TOOL_RUNTIME_PER_CHAR_S   同一个字两次探索的最小间隔秒（默认 1800）
  BRAIN_TOOL_RUNTIME_REVIEW_S     到点复习检查间隔秒（默认 1800）
  BRAIN_TOOL_DISTILL_EPOCHS       蒸馏轮数（默认 3）
  BRAIN_TOOL_TEACHER_TIMEOUT      老师单次调用超时秒（默认 90；实测 LLM 26–31s/次）
  BRAIN_TEACHER_BUDGET            提问总预算（默认 20，账本文件里的值优先）
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from typing import Any, Deque, Dict, Optional

logger = logging.getLogger("brain.tools.runtime")


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
        return v if v == v else default
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        v = int(float(os.environ.get(name, "") or default))
        return v
    except Exception:
        return default


def runtime_enabled() -> bool:
    """运行路径工具通道开关（默认开；"0"/"false"/"off" 关闭）。"""
    v = str(os.environ.get("BRAIN_TOOL_RUNTIME", "1") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


class ToolRuntime:
    """工具通道运行时：有界队列 + 单个后台 worker（串行执行 ExploreLoop.step）。"""

    def __init__(self, region: Any, *, loop: Any, ledger: Any = None,
                 dict_tool: Any = None, teacher: Any = None,
                 max_queue: Optional[int] = None,
                 per_char_cooldown_s: Optional[float] = None,
                 review_interval_s: Optional[float] = None,
                 poll_s: float = 1.0) -> None:
        self.region = region
        self.loop = loop
        self.ledger = ledger if ledger is not None else getattr(loop, "ledger", None)
        self.dict_tool = dict_tool
        self.teacher = teacher
        self.max_queue = int(max_queue if max_queue is not None
                             else _env_int("BRAIN_TOOL_RUNTIME_MAX_QUEUE", 32))
        self.per_char_cooldown_s = float(
            per_char_cooldown_s if per_char_cooldown_s is not None
            else _env_float("BRAIN_TOOL_RUNTIME_PER_CHAR_S", 1800.0))
        self.review_interval_s = float(
            review_interval_s if review_interval_s is not None
            else _env_float("BRAIN_TOOL_RUNTIME_REVIEW_S", 1800.0))
        self.poll_s = max(0.01, float(poll_s))

        self._queue: Deque[Dict[str, Any]] = deque()
        self._pending: set = set()
        self._last_done: Dict[str, float] = {}
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._last_review = time.time()
        self._loop_id: Optional[int] = None

        # 计数
        self.submitted = 0
        self.done = 0
        self.failed = 0
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=50)

    # ── 入队 ───────────────────────────────────────────────
    def submit(self, char: str, u: Optional[float] = None,
               reason: Optional[str] = None) -> bool:
        """把一个候选字放进探索队列。返回是否真的入队。

        过滤：非单字 / 已在队列 / 冷却期内 / 队列满 → False。
        """
        ch = str(char or "").strip()
        if len(ch) != 1:
            return False
        now = time.time()
        if ch in self._pending:
            return False
        if now - float(self._last_done.get(ch, 0.0)) < self.per_char_cooldown_s:
            return False
        if len(self._queue) >= self.max_queue:
            return False
        self._queue.append({"char": ch, "u": u, "reason": reason, "ts": now})
        self._pending.add(ch)
        self.submitted += 1
        self._ensure_started()
        return True

    def _ensure_started(self) -> bool:
        """在当前事件循环里确保 worker 在跑（没有运行中的循环 → 不起）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        lid = id(loop)
        if self._task is not None and not self._task.done() and self._loop_id == lid:
            return True
        if self._stopping:
            return False
        self._loop_id = lid
        try:
            self._task = loop.create_task(self._run())
            return True
        except Exception as e:
            logger.warning("tool_runtime: create worker failed: %s", e)
            self._task = None
            return False

    async def _run(self) -> None:
        logger.info("tool_runtime: worker started (max_queue=%d per_char=%ss review=%ss)",
                    self.max_queue, self.per_char_cooldown_s, self.review_interval_s)
        try:
            while not self._stopping:
                try:
                    await self._maybe_review()
                    if not self._queue:
                        await asyncio.sleep(self.poll_s)
                        continue
                    item = self._queue.popleft()
                    ch = str(item.get("char") or "")
                    t0 = time.time()
                    entry: Dict[str, Any] = {"ts": round(time.time(), 1), "char": ch}
                    try:
                        res = await self.loop.step(ch)
                        res = res if isinstance(res, dict) else {}
                        self.done += 1
                        entry.update({
                            "u": res.get("u"), "action": res.get("action"),
                            "reason": res.get("reason"),
                            "distilled": bool(res.get("distilled")),
                            "verdict": res.get("verdict"),
                        })
                        logger.info(
                            "tool_runtime: char=%s u=%s action=%s reason=%s "
                            "distilled=%s verdict=%s ms=%.0f",
                            ch, res.get("u"), res.get("action"), res.get("reason"),
                            bool(res.get("distilled")), res.get("verdict"),
                            (time.time() - t0) * 1000)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        self.failed += 1
                        entry["error"] = f"{type(e).__name__}: {e}"
                        logger.warning("tool_runtime: step(%r) failed: %s", ch, e)
                    finally:
                        self._pending.discard(ch)
                        self._last_done[ch] = time.time()
                    entry["ms"] = round((time.time() - t0) * 1000, 1)
                    self.recent.append(entry)
                    try:
                        if self.ledger is not None and hasattr(self.ledger, "save"):
                            self.ledger.save()
                    except Exception as e:
                        logger.debug("tool_runtime: ledger save failed: %s", e)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("tool_runtime: worker loop error: %s", e)
                    await asyncio.sleep(self.poll_s)
        finally:
            logger.info("tool_runtime: worker stopped")

    async def _maybe_review(self) -> None:
        """到点复习：账本里 due 的条目重新蒸馏（不重复计提问预算）。"""
        if self.review_interval_s <= 0:
            return
        now = time.time()
        if now - self._last_review < self.review_interval_s:
            return
        self._last_review = now
        if getattr(self.loop, "teacher", None) is None:
            return
        try:
            n = await self.loop.review()
            if n:
                logger.info("tool_runtime: reviewed %d due entries", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("tool_runtime: review failed: %s", e)

    def stop(self) -> None:
        self._stopping = True
        t = self._task
        if t is not None and not t.done():
            try:
                t.cancel()
            except Exception:
                pass

    # ── 状态 ───────────────────────────────────────────────
    def status(self) -> Dict[str, Any]:
        task = self._task
        out: Dict[str, Any] = {
            "enabled": True,
            "running": bool(task is not None and not task.done()),
            "queued": len(self._queue),
            "pending": sorted(self._pending),
            "submitted": self.submitted,
            "done": self.done,
            "failed": self.failed,
            "max_queue": self.max_queue,
            "per_char_cooldown_s": self.per_char_cooldown_s,
            "review_interval_s": self.review_interval_s,
            "has_teacher": self.teacher is not None,
            "teacher_model": (getattr(self.teacher, "model", "") or None)
                             if self.teacher is not None else None,
            "recent": list(self.recent)[-10:],
        }
        try:
            out["loop"] = self.loop.status()
        except Exception as e:
            out["loop"] = {"error": str(e)}
        return out


def build_runtime(region: Any, *, dict_tool: Any = None, teacher: Any = None,
                  ledger: Any = None, loop: Any = None) -> ToolRuntime:
    """按环境配置组装运行时（字典常驻、账本落盘、老师按 LLM 配置挂载）。

    任何组件失败都退化：没 LLM → teacher=None（只查字典不提问）；
    字典库缺失 → 字典工具空转（返回空特征），不会抛。
    """
    from .dictionary import DictionaryTool
    from .explore import ExploreLoop
    from .ledger import QuestionLedger

    if ledger is None:
        ledger = QuestionLedger.load()
        # 显式设了环境变量则以环境为准（账本文件里的旧预算不覆盖用户意图）
        env_b = os.environ.get("BRAIN_TEACHER_BUDGET")
        if env_b:
            try:
                ledger.budget = max(1, int(float(env_b)))
            except Exception:
                pass

    if dict_tool is None:
        dict_tool = DictionaryTool()

    if teacher is None:
        try:
            from .teacher import TeacherTool, make_llm_callable
            llm, info = make_llm_callable()
            if llm is not None:
                teacher = TeacherTool(
                    llm=llm, ledger=ledger, dict_tool=dict_tool,
                    model=str((info or {}).get("model") or ""),
                    timeout=_env_float("BRAIN_TOOL_TEACHER_TIMEOUT", 90.0),
                    epochs=1, retries=1)
        except Exception as e:
            logger.warning("tool_runtime: teacher unavailable: %s", e)
            teacher = None

    if loop is None:
        epochs = max(1, _env_int("BRAIN_TOOL_DISTILL_EPOCHS", 3))
        loop = ExploreLoop(region, dict_tool, teacher=teacher, ledger=ledger,
                           epochs=epochs)

    return ToolRuntime(region, loop=loop, ledger=ledger, dict_tool=dict_tool,
                       teacher=teacher)
