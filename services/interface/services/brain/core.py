"""services/brain/core.py — 类脑常驻内核（Phase A）

目标：把 request-trigger 推理升级为可常驻运行的中枢闭环：

    感知信号 → 丘脑门控 → 记忆检索 → 皮层推理 → 行动执行 → 记忆写回 → 统计广播

当前版本保持轻量、可插拔：
- BrainCore 负责后台 tick 与队列消费
- Thalamus 负责优先级/去重/噪声过滤
- MemoryBroker 只做薄封装，后续可替换为 embedding / NebulaGraph / 多记忆类型
- 行动执行和推理仍复用现有 ReasoningEngine / ActionExecutor
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os as _os
import time
from typing import Any, Dict, List, Optional

from models.brain import CognitionResult, NeuralSignal
from sqlalchemy import text

from services.brain import action_executor as ae
from services.brain import memory as mem
from services.brain import reasoning as rsn
from services.brain import rules as rls
from services.brain.broker import MemoryBroker

from services.brain.action_executor import build_action_feedback_signal, replay_action_feedback
from services.brain.snn_region import snn_region as _snn_region

logger = logging.getLogger("brain.core")


class Thalamus:
    """丘脑：输入门控、去重、优先级调整。"""

    def __init__(self, min_urgency: int = 0, dedupe_ttl: int = 900):
        self.min_urgency = min_urgency
        self.dedupe_ttl = dedupe_ttl
        self._seen: Dict[str, float] = {}

    def gate(self, signal: NeuralSignal, force: bool = False) -> Dict[str, Any]:
        now = time.time()
        key = self._key(signal)
        last = self._seen.get(key)
        if last and now - last < self.dedupe_ttl and not force:
            return {"pass": False, "reason": "duplicate_recent", "key": key}
        if signal.urgency < self.min_urgency and not force:
            return {"pass": False, "reason": "below_min_urgency", "key": key}

        # 简单内稳态/注意力调整：非常紧急信号提高优先级；噪声信号降低。
        adjusted = signal.urgency
        payload = signal.payload or {}
        if payload.get("error") or payload.get("failed"):
            adjusted = min(100, adjusted + 10)
        if signal.type == "noise" or payload.get("ignored"):
            adjusted = max(0, adjusted - 30)
        signal.urgency = adjusted

        self._seen[key] = now
        self._prune()
        return {"pass": True, "reason": "accepted", "key": key}

    def _key(self, signal: NeuralSignal) -> str:
        raw = json.dumps({
            "type": signal.type,
            "source": signal.source,
            "payload": signal.payload,
        }, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _prune(self) -> None:
        cutoff = time.time() - self.dedupe_ttl
        for k, ts in list(self._seen.items()):
            if ts < cutoff:
                self._seen.pop(k, None)

    def stats(self) -> dict:
        return {"seen": len(self._seen), "min_urgency": self.min_urgency, "dedupe_ttl": self.dedupe_ttl}


class BrainCore:
    """常驻类脑内核。"""

    def __init__(
        self,
        interval_seconds: int = 15,
        batch_limit: int = 20,
        execute_actions: bool = True,
        # 内源时间感知（Endogenous Rhythm）
        quiet_threshold_seconds: int = 1800,   # 30 分钟无外部信号 → quiet（记忆巩固）
        rest_threshold_seconds: int = 7200,    # 2 小时无外部信号 → rest（突触修剪）
        endogenous_min_interval: int = 600,    # 内源活动最小间隔（10 分钟）
        snn_iteration_interval: int = 60,      # 独立 SNN 迭代间隔（秒），0=禁用
        development_interval: int = 0,          # 发育循环间隔（秒），0=禁用（保守默认）
        disclosure_interval: int = 300,         # 自决分享标记间隔（秒），0=禁用
    ):
        self.interval_seconds = max(1, interval_seconds)
        self.batch_limit = max(1, batch_limit)
        self.execute_actions = execute_actions
        # 内源时间感知参数
        self.quiet_threshold_seconds = max(60, quiet_threshold_seconds)
        self.rest_threshold_seconds = max(self.quiet_threshold_seconds + 60, rest_threshold_seconds)
        self.endogenous_min_interval = max(60, endogenous_min_interval)
        # 独立 SNN 迭代参数
        self.snn_iteration_interval = max(0, snn_iteration_interval)
        self._last_snn_iterate = 0.0
        # 发育循环参数（用户 2026-11-26: 增殖分化骨架形成）
        self.development_interval = max(0, development_interval)
        self._last_development = 0.0
        # 自决分享标记参数
        self.disclosure_interval = max(0, disclosure_interval)
        self._last_disclosure = 0.0
        self.thalamus = Thalamus()
        self.broker = MemoryBroker()
        self._last_reason_ms = 0.0  # 最近一次推理时长（ms），内感受用
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._stats = {
            "started_at": None,
            "stopped_at": None,
            "ticks": 0,
            # 内源时间感知统计
            "last_activity_ts": None,       # 最近一次处理外部信号的时间戳
            "last_endogenous_ts": None,     # 最近一次内源活动的时间戳
            "endogenous_count": 0,          # 内源活动累计次数
            "endogenous_phase": "active",   # active / quiet / rest
            "endogenous_idle_seconds": 0,
            "signals_seen": 0,
            "signals_gated_out": 0,
            "signals_processed": 0,
            "actions_executed": 0,
            "last_tick_at": None,
            "last_processed_at": None,
            "last_error": "",
        }

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def config(self) -> dict:
        return {
            "interval_seconds": self.interval_seconds,
            "batch_limit": self.batch_limit,
            "execute_actions": self.execute_actions,
            "thalamus": self.thalamus.stats(),
            "snn_iteration_interval": self.snn_iteration_interval,
            "disclosure_interval": self.disclosure_interval,
        }

    def stats(self) -> dict:
        return dict(self._stats)

    def status(self) -> dict:
        endo_stats = {
            "phase": self._stats.get("endogenous_phase", "active"),
            "idle_seconds": self._stats.get("endogenous_idle_seconds", 0),
            "endogenous_count": self._stats.get("endogenous_count", 0),
            "quiet_threshold_seconds": self.quiet_threshold_seconds,
            "rest_threshold_seconds": self.rest_threshold_seconds,
            "min_interval_seconds": self.endogenous_min_interval,
            "snn_iteration_interval": self.snn_iteration_interval,
            "snn_iterations": self._stats.get("snn_iterations", 0),
            "last_snn_iterate_ts": self._stats.get("last_snn_iterate_ts"),
            "sleep_prune_total": self._stats.get("sleep_prune_total", 0),
        }
        return {
            "ok": True,
            "running": self.running,
            "config": self.config(),
            "endogenous": endo_stats,
            "stats": self.stats(),
            "working_memory": self.broker.stats()["working_memory"],
            "memory": self.broker.stats(),
            "semantic": self.broker.semantic.status() if self.broker.semantic else {"enabled": False},
            "reasoning": rsn.get_engine().stats(),
            "rules_loaded": len(rls.list_rules()),
            "actions": ae.list_executors(),
        }

    async def start(self) -> dict:
        if self.running:
            return self.status()
        self._stop.clear()
        self._stats["started_at"] = _iso()
        self._stats["stopped_at"] = None
        self._task = asyncio.create_task(self._run(), name="brain-core")
        logger.info("brain_core_started interval=%d batch=%d", self.interval_seconds, self.batch_limit)
        return self.status()

    async def stop(self) -> dict:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except asyncio.TimeoutError:
                self._task.cancel()
            except Exception as exc:
                self._stats["last_error"] = str(exc)
        self._stats["stopped_at"] = _iso()
        self._task = None
        logger.info("brain_core_stopped")
        return self.status()

    async def _run(self) -> None:
        while not self._stop.is_set():
            started = time.time()
            try:
                result = await self.tick()
                self._stats["last_processed_at"] = _iso()
                if result.get("processed", 0):
                    self._stats["signals_processed"] += int(result.get("processed", 0))
                    self._stats["actions_executed"] += int(result.get("actions", 0))
            except Exception as exc:
                self._stats["last_error"] = str(exc)
                logger.exception("brain_core_tick_failed")
            # 内源时间感知：BrainCore 自发生成内源活动（记忆巩固/突触修剪）
            try:
                endo = await self._endogenous_tick()
                if endo.get("ok"):
                    self._stats["endogenous_phase"] = endo.get("phase", "active")
                    self._stats["endogenous_idle_seconds"] = endo.get("idle_seconds", 0)
            except Exception as exc:
                self._stats["last_error"] = f"endogenous: {exc}"
            # 独立 SNN 迭代：定期驱动 SNN 前向传播（不依赖外部信号到达）
            try:
                if self.snn_iteration_interval > 0:
                    now = time.time()
                    if now - self._last_snn_iterate >= self.snn_iteration_interval:
                        iter_res = await self._snn_iterate()
                        if iter_res.get("ok"):
                            self._last_snn_iterate = now
            except Exception as exc:
                self._stats["last_error"] = f"snn_iterate: {exc}"
            # 独立发育循环：增殖→突触探索→自发分簇（用户 2026-11-26）
            # 保守默认禁用（development_interval=0），启用后定期驱动发育。
            try:
                if self.development_interval > 0:
                    now = time.time()
                    if now - self._last_development >= self.development_interval:
                        dev_res = await self._development_tick()
                        if dev_res.get("ok"):
                            self._last_development = now
            except Exception as exc:
                self._stats["last_error"] = f"development: {exc}"
            elapsed = time.time() - started
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=max(0.1, self.interval_seconds - elapsed))
            except asyncio.TimeoutError:
                continue

    async def tick(self) -> Dict[str, Any]:
        """手动/自动 tick：处理一批待办信号。"""
        async with self._lock:
            self._stats["ticks"] += 1
            self._stats["last_tick_at"] = _iso()
            from services.db import managed_session

            seen = 0
            gated_out = 0
            results = []
            total_actions = 0
            async with managed_session() as db:
                signals = await mem.dequeue_pending(db, limit=self.batch_limit)
                seen = len(signals)
                for item in signals:
                    signal = _signal_from_row(item)
                    gate = self.thalamus.gate(signal)
                    if not gate["pass"]:
                        gated_out += 1
                        await mem.mark_processed(db, signal.id)
                        continue

                    memory_context = await self.broker.retrieve_for_signal(db, signal.to_dict())
                    working_memory = self.broker.get_working(f"queue_{signal.id}")
                    # 内感受注入（2026-12-18）：每个信号携带当前系统自身状态。
                    # 系统指标 → 内感受状态 → 概念注入（SNN 感知自己累不累）。
                    try:
                        from services.brain.interoception import interoception
                        m = {
                            "activity": min(1.0, self._stats.get("signals_processed", 0) / 100.0),
                            "avg_reason_ms": self._last_reason_ms or 0.0,
                            "queue_depth": min(1.0, seen / max(1, self.batch_limit)),
                            "error_rate": min(1.0, self._stats.get("signals_gated_out", 0) / max(1, self._stats.get("signals_seen", 1))),
                        }
                        ic_state = interoception.sense(m)
                        signal.payload = dict(signal.payload or {})
                        signal.payload["_interoception"] = ic_state
                    except Exception:
                        pass
                    _t0 = time.time()
                    cognition = await rsn.get_engine().reason(signal, working_memory, db, memory_context=memory_context)
                    # 记录推理时长（内感受 arousal 用）
                    self._last_reason_ms = (time.time() - _t0) * 1000.0
                    action_results = []
                    if self.execute_actions and cognition.actions:
                        action_results = await ae.executor.execute_all(cognition, db)
                        total_actions += len(action_results)
                        # 闭环反馈（2026-12-18，本体感觉）：动作结果回灌 SNN，
                        # 让 SNN 感知「哪个动作 + 结果如何」，学会调整行为。
                        # 异步不阻塞执行主路径——反馈是增强，非必要条件。
                        try:
                            for _res in action_results:
                                fb_sig = build_action_feedback_signal(
                                    _res.get("action_type", ""), _res, cognition.to_dict())
                                # 2026-12-29：replay_action_feedback 内含同步
                                # train_from_feedback（2.7s CPU），挪工作线程
                                await asyncio.to_thread(
                                    replay_action_feedback, _snn_region, fb_sig)
                        except Exception:
                            pass

                    await mem.log_decision(db, cognition.to_dict())
                    await self.broker.remember_signal_and_cognition(db, signal.to_dict(), cognition.to_dict(), action_results)
                    await db.execute(
                        text("UPDATE brain_decision_log SET action_results = :results WHERE signal_id = :sid"),
                        {
                        "results": json.dumps(action_results, ensure_ascii=False),
                        "sid": cognition.signal_id,
                    })
                    await mem.mark_processed(db, signal.id)
                    self.broker.push_working(f"queue_{signal.id}", signal.to_dict(), cognition.to_dict())
                    results.append({
                        "signal_id": signal.id,
                        "decision": cognition.decision,
                        "confidence": cognition.confidence,
                        "reasoning_level": cognition.reasoning_level,
                        "memory_context_counts": memory_context["counts"],
                        "actions": len(action_results),
                    })
                await db.commit()

            self._stats["signals_seen"] += seen
            self._stats["signals_gated_out"] += gated_out
            if seen > 0:
                self._stats["last_activity_ts"] = time.time()

            # 自决分享标记：每 disclosure_interval 秒自动触发一次，
            # SNN 自己决定哪些神经元值得向外部说，不依赖人工调用。
            if self.disclosure_interval > 0 and seen > 0:
                now = time.time()
                if now - self._last_disclosure >= self.disclosure_interval:
                    try:
                        from services.brain.snn_region import snn_region as _snn
                        if _snn is not None and hasattr(_snn, "disclose"):
                            dres = _snn.disclose()
                            self._stats["last_disclosure_at"] = _iso()
                            self._stats["last_disclosure_count"] = len(dres.get("items", []))
                    except Exception as _e:
                        self._stats["last_disclosure_error"] = str(_e)
                    self._last_disclosure = now

            return {
                "ok": True,
                "seen": seen,
                "gated_out": gated_out,
                "processed": len(results),
                "actions": total_actions,
                "results": results,
            }


    async def _consolidate_pruned_structures(self, signatures: List[str]) -> None:
        """结构外化巩固：被剪子网签名 → Nebula 图节点（睡眠记忆整理）。

        图是慢记忆（结构副本），SNN 是快记忆（动态）；
        被剪不是毁灭，是外化。失败只降级不阻断 BrainCore。

        Args:
            signatures: sleep_prune 产出的被剪子网局部签名列表。
        """
        if not signatures:
            return
        try:
            from services.brain import semantic
            from services.brain.struct_externalize import (
                signature_hash,
                structure_signature_to_semantics,
            )

            consolidated = 0
            for sig in signatures[:20]:  # 单次上限，防刷图
                if not sig or len(sig) < 4:
                    continue
                sem = structure_signature_to_semantics(sig)
                if not sem:
                    continue
                struct = {
                    "signature": sig,
                    "structure_hash": sem.get("structure_hash"),
                    "consolidated_at": sem.get("consolidated_at"),
                    "concepts": sem.get("concepts", [])[:20],
                    "source_episode": "sleep_prune_consolidation",
                    "stability": 0.6,
                    "region": "pruned",
                    "edge_count": sem.get("edge_count"),
                    "weight_sum": sem.get("weight_sum"),
                }
                r = await semantic.semantic_memory.remember_struct(struct)
                if r.get("ok"):
                    consolidated += 1
            if consolidated:
                self._stats["struct_consolidated"] = self._stats.get("struct_consolidated", 0) + consolidated
        except Exception as exc:
            logger.warning("struct_consolidate_task_error: %s", exc)

    async def _endogenous_tick(self) -> Dict[str, Any]:
        """内源时间感知：根据活动历史自发生成内源活动。

        节律状态机（第一版：节律感知 + 记录，不做信号入队）：
        - active：近期处理过外部信号（idle < quiet_threshold）→ 不生成内源活动
        - quiet：安静一段时间（idle >= quiet_threshold）→ 轻度记忆巩固（记录）
        - rest：更长时间无信号（idle >= rest_threshold）→ 突触修剪 + 探索（记录）

        第一版只感知节律状态并记录到 _stats（endogenous_phase/count/actions），
        不实际生成信号入队（避免触发 LLM）。后续第二版可接入 SNN 记忆巩固/
        突触修剪的实际动作，届时用 _make_endogenous_signal 生成内源信号。
        """
        now = time.time()
        # 更新外部活动时间（tick 处理了信号时由调用方更新 last_activity_ts）
        last_activity = self._stats.get("last_activity_ts") or now
        idle_seconds = max(0, int(now - last_activity))
        self._stats["endogenous_idle_seconds"] = idle_seconds

        # 阶段判定
        phase = "active"
        if idle_seconds >= self.rest_threshold_seconds:
            phase = "rest"
        elif idle_seconds >= self.quiet_threshold_seconds:
            phase = "quiet"

        # 频率控制：内源活动最小间隔内不重复生成
        last_endo = self._stats.get("last_endogenous_ts") or 0
        if now - last_endo < self.endogenous_min_interval:
            return {"ok": False, "phase": phase, "idle_seconds": idle_seconds, "skipped": "recent_endogenous"}

        # 内源节律动作（第一版：节律感知 + 记录；第二版接入实际巩固/修剪）
        # 内源信号类型按阶段生成（后续可接 SNN 记忆巩固/突触修剪）
        actions = []
        if phase == "rest":
            actions = ["synaptic_pruning", "memory_consolidation"]
        elif phase == "quiet":
            actions = ["memory_consolidation"]

        if not actions:
            return {"ok": False, "phase": phase, "idle_seconds": idle_seconds, "skipped": "active_phase"}

        # 第二版：rest 阶段实际执行 SNN 大规模修剪（睡眠突触稳态）
        # 对应人脑睡眠的集中修剪——清醒时细水长流（_homeostatic_ratio_control），
        # 睡眠时大规模整理（_homeostatic_prune batch 提高 + 零度回收）
        sleep_prune_result = None
        development_result = None
        if phase == "rest":
            try:
                from services.brain import snn_region as snn_mod
                sleep_prune_result = await asyncio.to_thread(
                    snn_mod.snn_region.sleep_prune)
            except Exception as exc:
                logger.warning("sleep_prune_error: %s", exc)
                sleep_prune_result = {"ok": False, "error": str(exc)}
            # 结构外化巩固（2026-12-16，睡眠记忆整理）：
            # 被剪结构不是毁灭，是外化到 Nebula 图（慢记忆）。
            # 异步写图，不阻塞 BrainCore 循环；失败只降级不阻断。
            if sleep_prune_result and sleep_prune_result.get("pruned_signatures"):
                try:
                    await self._consolidate_pruned_structures(sleep_prune_result["pruned_signatures"])
                except Exception as exc:
                    logger.warning("struct_consolidate_error: %s", exc)
            # 睡眠期发育：增殖→突触探索→自发分簇（人脑睡眠发育对应）
            # 保守默认：仅当 development_interval>0 启用。
            if self.development_interval > 0:
                try:
                    development_result = await asyncio.to_thread(
                        snn_mod.snn_region.development_tick)
                except Exception as exc:
                    logger.warning("development_tick_error: %s", exc)
                    development_result = {"ok": False, "error": str(exc)}

        # 记录内源节律状态（不做实际信号入队，避免触发 LLM；动作留第二版）
        self._stats["last_endogenous_ts"] = now
        self._stats["endogenous_count"] = self._stats.get("endogenous_count", 0) + 1
        self._stats["endogenous_phase"] = phase
        self._stats["endogenous_actions"] = actions
        return {
            "ok": True,
            "phase": phase,
            "idle_seconds": idle_seconds,
            "actions": actions,
            "endogenous_count": self._stats["endogenous_count"],
            "sleep_prune": sleep_prune_result,
            "development": development_result,
        }

    async def _snn_iterate(self) -> dict:
        """独立 SNN 迭代：定期驱动 SNN 前向传播（不依赖外部信号到达）。

        解决“SNN 迭代周期完全依赖信号到达”的问题：
        - BrainCore 每 snn_iteration_interval 秒主动驱动一次
        - 用最近决策上下文/内源脉冲保持 SNN 活性（放电/探索/EWC 更新）
        - 推理语义：不改变权重（同 reason()）
        """
        try:
            from services.brain import snn_region as snn_mod
            result = await asyncio.to_thread(snn_mod.snn_region.snn_iterate)
            self._stats["snn_iterations"] = self._stats.get("snn_iterations", 0) + 1
            self._stats["last_snn_iterate_ts"] = time.time()
            return result
        except Exception as exc:
            logger.warning("snn_iterate_error: %s", exc)
            return {"ok": False, "error": str(exc)}

    async def _development_tick(self) -> dict:
        """独立发育循环：增殖→突触探索→自发分簇（发育式结构形成）。

        用户 2026-11-26 洞察：人脑先增殖再分化、突触从无到有探索。
        定期驱动发育（development_interval 秒），仅在动态区生长，
        核心区不动，不破坏现有 12/12 决策。
        """
        try:
            from services.brain import snn_region as snn_mod
            # 2026-12-29：发育循环实测 8.3s/5min，同步调用会把整个事件循环
            # 堵死（SSE 断流、HTTP 卡死、同轮 reasoning 的 elapsed 被放大成
            # 3~4s）。挪到工作线程执行，事件循环继续服务其他请求；
            # 图访问由 snn_region._GRAPH_LOCK 与 reason()/snn_iterate() 串行化。
            result = await asyncio.to_thread(snn_mod.snn_region.development_tick)
            self._stats["development_ticks"] = self._stats.get("development_ticks", 0) + 1
            self._stats["last_development_ts"] = time.time()
            self._stats["last_development"] = result
            return result
        except Exception as exc:
            logger.warning("development_tick_error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def _make_endogenous_signal(self, sig_type: str, urgency: int) -> dict:
        """构造内源信号 dict（source=endogenous 标记）。"""
        import uuid
        return {
            "id": str(uuid.uuid4()),
            "type": sig_type,
            "payload": {
                "endogenous": True,
                "reason": f"endogenous_rhythm_{sig_type}",
                "note": "内源时间感知自动生成，非外部输入",
            },
            "source": "endogenous",
            "urgency": urgency,
            "context": {"endogenous": True},
        }


def _signal_from_row(row: dict) -> NeuralSignal:
    payload = row.get("payload", {}) or {}
    context = row.get("context", {}) or {}
    if isinstance(payload, str):
        payload = json.loads(payload) if payload else {}
    if isinstance(context, str):
        context = json.loads(context) if context else {}
    return NeuralSignal(
        id=row["id"],
        type=row.get("type", ""),
        payload=payload,
        source=row.get("source", "queue"),
        urgency=row.get("urgency", 50),
        context=context,
    )


def _iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# 全局单例
brain_core = BrainCore(
    interval_seconds=int(_os.environ.get("BRAIN_CORE_INTERVAL", "15")),
    snn_iteration_interval=int(_os.environ.get("BRAIN_SNN_ITERATION_INTERVAL", "60")),
    development_interval=int(_os.environ.get("BRAIN_DEVELOPMENT_INTERVAL", "0")),
)
