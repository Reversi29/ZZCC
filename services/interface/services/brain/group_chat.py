# -*- coding: utf-8 -*-
"""group_chat.py — SNN-LLM-用户三方群聊（世界观/价值观形成通道）。

用户 2026-12-10：让 SNN 在聊天里和 LLM 老师直接交流，用户参与。
目的：SNN 的世界观/价值观不再只靠单向 reward 塑形，而是在对话中
社会性形成（像孩子通过和老师/同伴讨论形成三观）。

核心思路
--------
SNN 能「说话」（lexeme 语块 + 组合生成），但表意不明是正常的——
**牙牙学语是必要过程**。群聊让 SNN 发声，LLM 老师回应（仍兼评判+
对话），用户在旁参与。LLM 的反馈通过 train_from_lexeme_feedback
回灌 SNN，让 SNN 在对话中学会「意图→语块→语义域」的映射。

三方角色
--------
- user：像普通群聊发言（触发一轮）
- snn：reason() 推理 → lexeme 生成文本（牙牙学语，可能表意不明）
- llm：_call_llm 回应（带 SNN 表达 + 用户发言 + 会话历史 + SNN 状态）

反馈回灌（LLM 评价 SNN 的表达）：
LLM 回复里内嵌 [SNN_VERDICT:correct/wrong]，群聊层解析后调
train_from_lexeme_feedback 回灌，塑造 SNN 的意图→语块偏好（价值观）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("brain.group_chat")

# ── 会话存储（MVP：内存，重启丢失） ──────────────────────
_sessions: Dict[str, Dict[str, Any]] = {}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def create_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    """创建群聊会话。返回会话对象。"""
    sid = session_id or f"group_{int(time.time() * 1000)}"
    session = {
        "id": sid,
        "created_at": _now(),
        "messages": [],  # [{sender, text, ts, meta}]
    }
    _sessions[sid] = session
    return session


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    return _sessions.get(session_id)


def list_sessions() -> List[Dict[str, Any]]:
    return [
        {"id": s["id"], "created_at": s["created_at"],
         "message_count": len(s["messages"]),
         "last_message": s["messages"][-1]["text"][:50] if s["messages"] else ""}
        for s in _sessions.values()
    ]


def _append(session: Dict[str, Any], sender: str, text: str,
            meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """追加一条消息。"""
    msg = {"sender": sender, "text": text, "ts": _now(), "meta": meta or {}}
    session["messages"].append(msg)
    return msg


def _session_to_prompt(session: Dict[str, Any], max_turns: int = 12) -> str:
    """会话历史 → LLM prompt 文本（最近 max_turns 条）。"""
    msgs = session["messages"][-max_turns:]
    lines = []
    for m in msgs:
        name = {"user": "用户", "snn": "SNN", "llm": "LLM老师"}.get(m["sender"], m["sender"])
        lines.append(f"{name}: {m['text']}")
    return "\n".join(lines)


def _build_llm_prompt(session: Dict[str, Any], user_text: str,
                      snn_text: str, snn_state: Dict[str, Any]) -> str:
    """构造 LLM 老师 prompt：用户发言 + SNN 表达 + 历史 + SNN 状态。"""
    history = _session_to_prompt(session, max_turns=8)
    state_brief = json.dumps(snn_state, ensure_ascii=False, default=str)[:500]
    return (
        "你是一位 AI 老师的助手，参与一个三方群聊：SNN（神经认知网络）、"
        "你（LLM 老师）、用户。SNN 正在学习说话，表达可能表意不明、"
        "牙牙学语——这是它成长的必要过程，请耐心引导。\n\n"
        f"【会话历史】\n{history}\n\n"
        f"【用户最新发言】\n{user_text}\n\n"
        f"【SNN 刚才的表达】\n{snn_text}\n\n"
        f"【SNN 内部状态摘要】\n{state_brief}\n\n"
        "请回应：\n"
        "1. 对 SNN 的表达给出评价——它是说对了、说偏了、还是需要引导？\n"
        "2. 用一句话向 SNN 示范正确表达（引导它形成意图→语块→语义域的映射）\n"
        "3. 结尾单独一行输出 [SNN_VERDICT:correct] 或 [SNN_VERDICT:wrong]，"
        "表示你对 SNN 表达是否恰当的判断（用于反馈回灌训练）\n"
        "你的回应要温和、有耐心，像老师引导牙牙学语的孩子。"
    )


async def run_round(engine, user_text: str, session_id: Optional[str] = None) -> Dict[str, Any]:
    """跑一轮群聊：用户发言 → SNN 表达 → LLM 回应 → 反馈回灌。

    Args:
        engine: ReasoningEngine 实例（rsn.engine）
        user_text: 用户发言文本
        session_id: 会话 ID（无则创建）

    Returns:
        {session_id, messages: [user, snn, llm], snn_verdict}
    """
    session = get_session(session_id) if session_id else None
    if session is None:
        session = create_session(session_id)

    # 1. 用户发言
    _append(session, "user", user_text)

    # 2. SNN 表达（牙牙学语）：构造信号 → reason() → lexeme 回复
    from models.brain import NeuralSignal
    from services.brain import reasoning as rsn

    snn_text = ""
    snn_lexeme_id = None
    snn_state: Dict[str, Any] = {}
    try:
        signal = NeuralSignal(
            type="user_request",
            modality="text",
            payload={"text": user_text, "question": user_text},
            source="group_chat",
            urgency=50,
        )
        # v1 引擎走完整推理（SNN region 参与）
        result = await engine.reason(signal, [], None)
        # 取 SNN 表达：优先 chat_reply（SNN 真正的"说话"= lexeme 语块），
        # 再兜底其他回复类 action。注意顺序：不能先匹配 type="chat"
        # （那是"SNN 脉冲神经网络推理"占位，非真实表达）——必须精确匹配
        # chat_reply 的 params.reply_text，那才是 SNN 用 lexeme 说的话。
        reply = None
        for act in (getattr(result, "actions", None) or []):
            if str(getattr(act, "type", "")) == "chat_reply":
                a_params = getattr(act, "params", None) or {}
                reply = a_params.get("reply_text") or str(getattr(act, "reason", "") or "")
                snn_lexeme_id = a_params.get("lexeme_id")
                break
        if not reply:
            # 无 chat_reply：找长 reason 的回复类 action 作兜底
            for act in (getattr(result, "actions", None) or []):
                a_type = str(getattr(act, "type", "")).lower()
                a_reason = str(getattr(act, "reason", None) or "")
                if ("reply" in a_type or "chat" in a_type) and len(a_reason) > 5:
                    reply = a_reason
                    break
        if reply:
            snn_text = reply
        else:
            # 兜底：用决策名（牙牙学语——表达可能很简单）
            decision = getattr(result, "decision", None) or "unknown"
            conf = getattr(result, "confidence", 0.0)
            snn_text = f"我判断这是【{decision}】（置信度 {conf:.2f}）"
        snn_state = {
            "decision": getattr(result, "decision", None),
            "confidence": getattr(result, "confidence", 0.0),
            "reasoning": getattr(result, "reasoning", None),
        }
    except Exception as e:
        logger.warning("group_chat SNN reason failed: %s", e)
        snn_text = f"(SNN 暂时无法表达：{e})"
    except Exception as e:
        logger.warning("group_chat SNN reason failed: %s", e)
        snn_text = f"(SNN 暂时无法表达：{e})"
    except Exception as e:
        logger.warning("group_chat SNN reason failed: %s", e)
        snn_text = f"(SNN 暂时无法表达：{e})"

    _append(session, "snn", snn_text,
            meta={"lexeme_id": snn_lexeme_id, "state": snn_state})

    # 3. LLM 老师回应（评判+对话）
    llm_text = ""
    verdict = None
    try:
        prompt = _build_llm_prompt(session, user_text, snn_text, snn_state)
        llm_text = await engine._call_llm(prompt, timeout=45.0)
        # 解析 verdict
        if "[SNN_VERDICT:correct]" in llm_text:
            verdict = True
        elif "[SNN_VERDICT:wrong]" in llm_text:
            verdict = False
    except Exception as e:
        logger.warning("group_chat LLM failed: %s", e)
        llm_text = f"(LLM 老师暂时无法回应：{e})"

    _append(session, "llm", llm_text, meta={"verdict": verdict})

    # 4. 反馈回灌：LLM 评价 SNN 表达 → train_from_lexeme_feedback
    #    （SNN 学会意图→语块偏好 = 价值观塑造）
    if verdict is not None and snn_lexeme_id:
        try:
            from services.brain import snn_region as snn_mod
            region = snn_mod.snn_region
            if region is not None:
                fb = region.train_from_lexeme_feedback(
                    signal=signal, lexeme_id=snn_lexeme_id,
                    was_correct=verdict, eta=0.02)
                logger.info("group_chat feedback: %s", fb)
        except Exception as e:
            logger.warning("group_chat feedback failed: %s", e)

    return {
        "session_id": session["id"],
        "messages": session["messages"][-3:],
        "snn_verdict": verdict,
    }
