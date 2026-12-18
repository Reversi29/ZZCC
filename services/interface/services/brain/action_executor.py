"""services/brain/action_executor.py — 统一行动执行器

- 所有 AI 决策通过此层执行，可审计
- 支持自定义 action 类型（插件可通过 sdk.brain_action 扩展）
- 内置执行器：flag / need_info / no_action / send_notification / trigger_flow
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from models.brain import Action, CognitionResult

logger = logging.getLogger("brain.action")


# 执行器注册表：action_type -> async callable(action, cognition, db) -> dict
_EXECUTORS: Dict[str, Callable[..., Awaitable[dict]]] = {}


def register_executor(action_type: str, fn: Callable[..., Awaitable[dict]]) -> None:
    _EXECUTORS[action_type] = fn
    logger.info("action_executor_registered: %s", action_type)


def list_executors() -> List[str]:
    return list(_EXECUTORS.keys())


# ═══════════════════════════════════════════════════════════
# 内置执行器
# ═══════════════════════════════════════════════════════════

def _executed_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


async def _exec_flag(action: Action, cognition: CognitionResult, db) -> dict:
    """标记信号为风险。仅记录，不修改业务数据。"""
    return {
        "ok": True,
        "action": "flag",
        "flagged": True,
        "reason": action.reason,
        "params": action.params,
        "executed_at": _executed_at(),
    }


async def _exec_need_info(action: Action, cognition: CognitionResult, db) -> dict:
    return {
        "ok": True,
        "action": "need_info",
        "missing_info": action.params.get("missing_fields", []),
        "message": action.reason or "需要补充信息",
    }


async def _exec_no_action(action: Action, cognition: CognitionResult, db) -> dict:
    return {
        "ok": True,
        "action": "no_action",
        "reason": action.reason,
    }


async def _exec_chat_reply(action: Action, cognition: CognitionResult, db) -> dict:
    """闲聊回复：仅记录文本，不执行业务操作。

    LLM 将回复文本放在 action.reason（prompt 约定）。
    """
    reply_text = action.reason or action.params.get("reply_text", "")
    return {
        "ok": True,
        "action": "chat_reply",
        "reply_text": reply_text,
        "reasoning": cognition.reasoning,
        "executed_at": _executed_at(),
    }


async def _exec_reply(action: Action, cognition: CognitionResult, db) -> dict:
    """知识查询回复：返回文本答案。"""
    reply_text = action.reason or action.params.get("reply_text", "")
    return {
        "ok": True,
        "action": "reply",
        "reply_text": reply_text,
        "reasoning": cognition.reasoning,
        "executed_at": _executed_at(),
    }


async def _exec_curiosity_request(action: Action, cognition: CognitionResult, db) -> dict:
    """对外求知请求：SNN 遇到不认识的信号类型，主动向外部寻求判断依据。

    生物对应：未知刺激 → 定向注意 → 主动探索/询问。
    不替用户做决定，只诚实声明“我不知道这个”并请求外部回应。
    """
    unknown = action.params.get("unknown_types", [])
    return {
        "ok": True,
        "action": "curiosity_request",
        "unknown_types": unknown,
        "message": action.reason or "SNN 主动求知：遇到不认识的信号类型",
        "reasoning": cognition.reasoning,
        "executed_at": _executed_at(),
    }


async def _exec_approve(action: Action, cognition: CognitionResult, db) -> dict:
    """批准/自动通过。仅记录决策，实际业务变更需外部集成。"""
    return {
        "ok": True,
        "action": "approve",
        "approved": True,
        "reason": action.reason,
        "params": action.params,
        "signal_id": cognition.signal_id,
        "executed_at": _executed_at(),
    }


async def _exec_reject(action: Action, cognition: CognitionResult, db) -> dict:
    """拒绝/驳回。"""
    return {
        "ok": True,
        "action": "reject",
        "rejected": True,
        "reason": action.reason,
        "params": action.params,
        "signal_id": cognition.signal_id,
        "executed_at": _executed_at(),
    }


async def _exec_escalate(action: Action, cognition: CognitionResult, db) -> dict:
    """升级审批。记录决策 + 尝试写通知。"""
    result = {
        "ok": True,
        "action": "escalate",
        "escalated": True,
        "reason": action.reason,
        "params": action.params,
        "signal_id": cognition.signal_id,
        "executed_at": _executed_at(),
    }
    # 尝试发通知（best-effort）
    try:
        await _exec_send_notification(
            Action(type="send_notification", params={
                "title": f"AI 系统升级审批: {cognition.decision}",
                "message": f"信号 {cognition.signal_id[:12]} 需升级处理。{action.reason}",
                "level": "warning",
            }, reason=action.reason),
            cognition, db
        )
        result["notified"] = True
    except Exception as e:
        result["notified"] = False
        result["notify_error"] = str(e)
    return result


async def _exec_send_notification(action: Action, cognition: CognitionResult, db) -> dict:
    """发送通知（发布到事件总线）。"""
    import json
    from sqlalchemy import text

    payload = {
        "title": action.params.get("title", "AI 系统通知"),
        "message": action.params.get("message", action.reason or ""),
        "level": action.params.get("level", "info"),
        "signal_id": cognition.signal_id,
        "decision": cognition.decision,
    }

    # 用独立 DB session 写通知，避免污染外层事务
    from services.db import managed_session

    try:
        async with managed_session() as notify_db:
            await notify_db.execute(
                text("""
                    INSERT INTO notifications (title, message, level, created_at)
                    VALUES (:title, :message, :level, NOW())
                """),
                {"title": payload["title"], "message": payload["message"], "level": payload["level"]},
            )
            await notify_db.commit()
        return {"ok": True, "action": "send_notification", "notified": True, "payload": payload}
    except Exception as e:
        logger.warning("notification_write_failed: %s", str(e))
        return {
            "ok": True,
            "action": "send_notification",
            "notified": False,
            "warning": f"notifications table missing or write failed: {e}",
            "payload": payload,
        }


async def _exec_trigger_flow(action: Action, cognition: CognitionResult, db) -> dict:
    """触发流程编排（依赖 flow.py 未来实现）。占位实现。"""
    return {
        "ok": True,
        "action": "trigger_flow",
        "flow_id": action.params.get("flow_id"),
        "warning": "flow_engine not implemented yet",
        "params": action.params,
    }


# 注册内置执行器
register_executor("flag", _exec_flag)
register_executor("need_info", _exec_need_info)
register_executor("no_action", _exec_no_action)
register_executor("approve", _exec_approve)
register_executor("auto_approve", _exec_approve)
register_executor("reject", _exec_reject)
register_executor("escalate", _exec_escalate)
register_executor("send_notification", _exec_send_notification)
register_executor("trigger_flow", _exec_trigger_flow)
register_executor("chat_reply", _exec_chat_reply)
register_executor("reply", _exec_reply)
register_executor("curiosity_request", _exec_curiosity_request)


# ═══════════════════════════════════════════════════════════
# ActionExecutor
# ═══════════════════════════════════════════════════════════
class ActionExecutor:
    """统一行动执行器。"""

    async def execute(
        self,
        action: Action,
        cognition: CognitionResult,
        db,
    ) -> dict:
        """执行单个行动。"""
        executor = _EXECUTORS.get(action.type)
        # 未注册的 action 类型走默认记录器：确保决策有 action_results 落库
        if executor is None:
            return {
                "ok": True,
                "action_type": action.type,
                "action": action.type,
                "recorded": True,
                "default_handler": True,
                "reason": action.reason,
                "params": action.params,
                "signal_id": cognition.signal_id,
                "executed_at": _executed_at(),
            }
        try:
            result = await executor(action, cognition, db)
            result["action_type"] = action.type
            result["action_reason"] = action.reason
            return result
        except Exception as e:
            logger.error("action_execute_failed: action=%s error=%s", action.type, str(e))
            return {
                "ok": False,
                "error": str(e),
                "action": action.to_dict(),
            }

    async def execute_all(
        self,
        cognition: CognitionResult,
        db,
    ) -> List[dict]:
        """执行认知结果中的所有行动。"""
        results = []
        for action in cognition.actions:
            result = await self.execute(action, cognition, db)
            results.append(result)
        return results


executor = ActionExecutor()


# ════════════════════════════════════════════════════════════
# 闭环反馈（本体感觉：动作结果回灌 SNN，2026-12-18）
# ════════════════════════════════════════════════════════════
# 生物脑是闭合的：感知→决策→动作→本体反馈→修正。
# 原实现是开环的——ActionExecutor 发出动作后无反馈回路告诉 SNN
# 「我做完了、结果如何」。本层把动作结果回灌成反馈信号，
# 让 SNN 能感知「动作→结果」关联，学会调整自己的行为。

def build_action_feedback_signal(
    action_type: str,
    result: Optional[Dict[str, Any]],
    cognition: Optional[Dict[str, Any]],
) -> Any:
    """动作结果 → 反馈信号（NeuralSignal，type=action_feedback）。

    payload 概念化：把动作结果转为 SNN 可感知的概念——
    feedback_ok / feedback_error（成败）、feedback_<action_type>（动作类型）。
    这些概念名经 _ensure_concept_channel 映射为概念通道神经元，
    SNN 据此感知「哪个动作」+「结果如何」。

    安全降级：result/cognition 缺失时 ok=False，仍产生反馈信号
    （失败也是反馈——SNN 需要知道「这次没成功」）。
    """
    from models.brain import NeuralSignal

    result = result if isinstance(result, dict) else {}
    cognition = cognition if isinstance(cognition, dict) else {}
    ok = bool(result.get("ok"))
    payload: Dict[str, Any] = {
        "action_type": action_type or result.get("action_type", ""),
        "ok": ok,
        "error": result.get("error", ""),
        "signal_id": cognition.get("signal_id", ""),
        "decision": cognition.get("decision", ""),
        "confidence": cognition.get("confidence", 0.0),
        "action_results": {
            # 概念化结果：供 _encode_signal 映射为概念通道激活
            "feedback_ok" if ok else "feedback_error",
            f"feedback_{action_type or result.get('action_type', 'unknown')}",
        },
        "executed_at": result.get("executed_at", _executed_at()),
    }
    return NeuralSignal(
        type="action_feedback",
        modality="structured_event",
        payload=payload,
        source="action_executor",
        urgency=int(cognition.get("confidence", 0.0) * 100) or 50,
    )


def replay_action_feedback(region: Any, signal: Any) -> Dict[str, Any]:
    """把反馈信号回灌 SNN（感知「动作→结果」关联）。

    两步闭环：
    1. 感知：_encode_signal 把反馈信号编码为输入神经元 + 概念通道激活
       （feedback_ok / feedback_error / feedback_<action>），SNN 感知到
       「哪个动作」「成功还是失败」。
    2. 学习：用动作成败作 reward 信号，强化/惩罚原决策通路——
       成功→原动作通路强化（值得重复）；失败→惩罚（该避免）。

    安全降级：region 为 None 或编码失败时返回状态字典，不抛异常、
    不阻断执行主路径（反馈是增强，不是必要条件）。

    Returns:
        {"ok": bool, "nids": list, "feedback_concepts": list, "learned": bool}
    """
    result: Dict[str, Any] = {"ok": False, "nids": [], "feedback_concepts": [], "learned": False}
    if region is None or signal is None:
        return result
    try:
        payload = getattr(signal, "payload", None) or {}
        concepts = payload.get("action_results") or []
        result["feedback_concepts"] = list(concepts)
        # 1. 感知：编码为输入神经元（类型槽）+ 概念通道激活
        nids = region._encode_signal(signal)
        result["nids"] = list(nids)
        result["ok"] = bool(nids)
        # 2. 学习：动作用于作 reward（成功强化原决策通路，失败惩罚）
        ok_flag = bool(payload.get("ok"))
        decision = str(payload.get("decision") or "")
        if decision and hasattr(region, "train_from_feedback"):
            # correct_decision：成功→原决策；失败→ None（只惩罚不指定正确动作）
            try:
                region.train_from_feedback(
                    correct_decision=decision if ok_flag else None,
                    was_correct=ok_flag,
                    eta=0.02,
                )
                result["learned"] = True
            except Exception:
                result["learned"] = False
        logger.info(
            "action_feedback_replayed: action=%s ok=%s nids=%d learned=%s",
            payload.get("action_type"), ok_flag, len(nids), result["learned"])
    except Exception as e:
        logger.warning("action_feedback_replay_failed: %s", e)
    return result
