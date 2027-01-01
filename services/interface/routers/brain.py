"""routers/brain.py — 类脑 AI 系统 API

端点：
- POST /brain/ask         主动咨询（同步推理，返回结果）
- POST /brain/observe     被动感知（异步处理，写信号队列）
- GET  /brain/status      系统状态（信号队列/推理统计/内存统计）
- GET  /brain/stats       推理统计（L1/L2/L3 调用次数、命中率）
- GET  /brain/decisions   决策日志（分页）
- GET  /brain/memory      查询长期记忆
- POST /brain/memory      写入/更新记忆
- DELETE /brain/memory    删除记忆
- POST /brain/learn       反馈学习（标记决策正确/错误）
- POST /brain/process-queue  处理信号队列（后台任务触发或手动）
- GET  /brain/core/status   常驻类脑中枢状态
- POST /brain/core/start    启动常驻 tick 循环
- POST /brain/core/stop     停止常驻 tick 循环
- POST /brain/core/tick     手动触发一次中枢 tick
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

# brain/ask 请求级总超时（秒）：脑区预算（LLM 10s / SNN 8s 并行）之上
# 再留余量，任何内部异常（含 LLM 慢、DB 阻塞）都能在有限时间内返回，
# 不无限期占用调用方连接。
_ASK_TIMEOUT_S = 20.0

from models.brain import Action, CognitionResult, NeuralSignal, infer_modality
# (Brain AI 端点不需要用户鉴权，是全局系统服务)
from services.brain import (
    action_executor as ae,
    brain_core,
    memory as mem,
    reasoning as rsn,
    rules as rls,
    semantic as sem,
    snn_region as snn_mod,
)
from services.brain.snn_region import shadow_snn_region
from services.brain.broker import broker

# ── SSE 关机协调 ──────────────────────────────────────────────
# uvicorn 优雅关闭默认无限期等待存量连接结束；SSE 长连接会让它一直等到
# stop_grace_period 超时被 SIGKILL（exit 137），lifespan 里的关机落盘
# 钩子根本轮不到执行（实测 docker compose stop 后无 snn_shutdown_saved）。
# 这里用进程级 Event：main.lifespan 收到 SIGTERM/SIGINT 时置位，
# 下面两个流生成器立刻退出，连接干净关闭，uvicorn 才能继续走
# lifespan.shutdown → save(force_json=True) + snapshot_bin(tag="stop")。
_sse_shutdown: Optional[asyncio.Event] = None


def get_sse_shutdown_event() -> asyncio.Event:
    """进程级 SSE 退出事件（首次访问时创建）。"""
    global _sse_shutdown
    if _sse_shutdown is None:
        _sse_shutdown = asyncio.Event()
    return _sse_shutdown


def request_sse_shutdown() -> None:
    """请求所有 SSE 流退出（关机信号钩子调用）。"""
    get_sse_shutdown_event().set()


async def _sse_wait(shutdown: asyncio.Event, interval: float) -> None:
    """等待 interval 秒；shutdown 置位时立即返回（不等满）。"""
    try:
        await asyncio.wait_for(shutdown.wait(), timeout=interval)
    except asyncio.TimeoutError:
        pass

# v2 引擎（感知+感受前置）：统一用 reasoning.get_engine() 作为单一实例源。
# 2026-12-14 接线 v2（用户 A 决策）：此前 routers 自行构造 _v2_engine、
# core.py/group_chat 用 rsn.engine（v1）——双实例各自感知/感受层，行为不一致。
# 现推理调用点与学习端点共享同一 v2 实例。
def _get_v2_engine() -> Any:
    """获取推理引擎（v2 包装优先，构造失败回退 v1）。"""
    return rsn.get_engine()

logger = logging.getLogger("brain.api")


_TRAINED_ICON_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "static", "assets", "packages", "flutter_chat_ui", "assets",
)


def _load_training_samples() -> tuple:
    """加载内置多模态数据集作为训练样本（无请求样本时的回退）。

    接通 multimodal_dataset 此前的死代码链路：
    MultimodalDataset → build_dataset（真实图标特征提取 + 业务话术 + OA 真实表格）
    → contrastive_align / train_supervised / distill

    Returns:
        (samples, used_fallback)
    """
    from services.brain.multimodal_dataset import MultimodalDataset
    from services.brain.multimodal_dataset_builder import build_dataset
    ds = MultimodalDataset()
    icon = _TRAINED_ICON_DIR if os.path.isdir(_TRAINED_ICON_DIR) else None
    build_dataset(ds, icon_dir=icon)
    return ds.samples(), True

router = APIRouter(prefix="/brain", tags=["Brain AI"])

_CONFIG_FILE = os.environ.get(
    "BRAIN_CONFIG_FILE",
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "brain_config.json"),
)


def _load_brain_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "provider": "openai-compatible",
        "protocol": os.environ.get("QCLAW_LLM_PROTOCOL")
        or os.environ.get("OPENAI_PROTOCOL")
        or "openai",
        "api_base": os.environ.get("OPENAI_BASE_URL")
        or os.environ.get("QCLAW_LLM_BASE_URL")
        or "https://api.openai.com/v1",
        "api_key": os.environ.get("OPENAI_API_KEY")
        or os.environ.get("QCLAW_LLM_API_KEY", ""),
        "model": os.environ.get("OPENAI_MODEL")
        or os.environ.get("QCLAW_LLM_MODEL")
        or "qwen/qwen3.8-flash",
        "temperature": float(
            os.environ.get("OPENAI_TEMPERATURE")
            or os.environ.get("QCLAW_LLM_TEMPERATURE")
            or 0.3,
        ),
    }
    try:
        if os.path.exists(_CONFIG_FILE):
            with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in cfg and v is not None:
                        cfg[k] = v
    except Exception:
        pass
    # 兼容旧字段：若 protocol 未设但有 provider，用 provider 推断
    if not cfg.get("protocol") and cfg.get("provider"):
        p = str(cfg["provider"]).lower()
        if "anthropic" in p or "claude" in p:
            cfg["protocol"] = "anthropic"
        elif "gemini" in p or "google" in p:
            cfg["protocol"] = "gemini"
        else:
            cfg["protocol"] = "openai"
    return cfg


def _save_brain_config(cfg: Dict[str, Any]) -> None:
    try:
        tmp = _CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CONFIG_FILE)
    except Exception:
        pass



brain_config: Dict[str, Any] = _load_brain_config()

# 启动时将持久化配置同步到推理引擎实例
rsn.engine.update_llm_config(
    api_key=brain_config.get("api_key") or None,
    model=brain_config.get("model") or "qwen/qwen3.8-flash",
    api_base=brain_config.get("api_base") or None,
    temperature=brain_config.get("temperature"),
    protocol=brain_config.get("protocol"),
)

R = Dict[str, Any]


def _infer_signal_type(question: str) -> str:
    """从自然语言问题推断信号类型（供 /brain/ask 从 question 构造 signal）。

    业务关键词 → 对应业务类型；否则默认 user_request。
    这样 SNN 能正确编码业务语义（如审批费用 → auto_approve），
    而非固定 user_request 导致 SNN 走 chat 路径。
    """
    text = (question or "").lower()
    # 金额关键词 + 业务动词 → 费用/审批
    amount_kw = ("元", "¥", "￥", "金额", "费用", "amount", "price", "total", "价值", "预算")
    has_amount = any(k in text for k in amount_kw)
    # 审批/费用类关键词
    if any(k in text for k in ("报销", "采购", "购买", "费用", "支出", "付款", "预算")) or has_amount:
        if any(k in text for k in ("风险", "异常", "超限", "违规", "供应商", "新供应商", "高额")):
            return "threshold_breach"
        if any(k in text for k in ("审批", "申请", "待审批", "pending")):
            return "approval_pending"
        return "expense"
    # 告警类
    if any(k in text for k in ("告警", "异常", "故障", "错误", "超时", "失败", "alert", "error", "crash")):
        return "error"
    # 查询类
    if any(k in text for k in ("是什么", "怎么", "如何", "为什么", "查询", "搜索", "what", "how", "why")):
        return "query"
    # 闲聊
    if any(k in text for k in ("你好", "hello", "hi", "在吗", "谢谢", "好的")):
        return "chitchat"
    return "user_request"


def _llm_teach_snn(signal, cognition) -> dict:
    """LLM 当老师：知识蒸馏——用 LLM 决策指导 SNN 学习。

    每次 /brain/ask 推理后自动调用。
    1. 从 coordinator results 提取 llm 和 snn 的决策
    2. LLM 无决策（has_result=False / 超时 / 失败）→ 跳过（无老师可教）
    3. was_correct = (snn == llm)：一致→温和强化；分歧→惩罚 SNN 错误 + 向 LLM 纠偏
    4. 异常保护：蒸馏失败不影响主流程
    """
    try:
        coord = (cognition.memory_updates or {}).get("coordinator", {}) or {}
        results = coord.get("results", []) or []
        llm_decision = None
        snn_decision = None
        for r in results:
            if not isinstance(r, dict):
                continue
            if r.get("region") == "llm" and r.get("has_result"):
                llm_decision = r.get("decision")
            if r.get("region") == "snn" and r.get("has_result"):
                snn_decision = r.get("decision")
        if not llm_decision:
            return {"ok": False, "skipped": True, "reason": "no llm teacher decision"}
        was_correct = (snn_decision == llm_decision)
        train = snn_mod.snn_region.train_from_feedback(
            signal=signal,
            correct_decision=llm_decision,
            was_correct=was_correct,
            wrong_decision=snn_decision or llm_decision,
        )
        return {
            "ok": True,
            "llm_decision": llm_decision,
            "snn_decision": snn_decision,
            "was_correct": was_correct,
            "train": train,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ═══════════════════════════════════════════════════════════
# 请求模型
# ═══════════════════════════════════════════════════════════
class AskRequest(BaseModel):
    question: Optional[str] = Field(None, description="用户问题（可与 signal 二选一）")
    signal: Optional[Dict[str, Any]] = Field(
        None,
        description="感知信号（若无则从 question 自动推断）",
    )
    context: Dict[str, Any] = Field(default_factory=dict, description="附加上下文")
    session_id: Optional[str] = Field(None, description="会话 ID，用于工作记忆隔离")
    execute_actions: bool = Field(True, description="是否执行认知结果中的行动")
    engine: str = Field("v2", description="推理引擎：v1=现有，v2=感知+感受前置")


class ObserveRequest(BaseModel):
    signal: Dict[str, Any] = Field(..., description="感知信号")
    auto_process: bool = Field(True, description="是否立即处理（同步推理）")


class MemoryWriteRequest(BaseModel):
    type: str = Field(..., description="pattern/rule/feedback/lesson/preference")
    module: str = Field(..., description="模块名")
    key: str = Field(..., description="键名")
    value: Dict[str, Any] = Field(default_factory=dict, description="记忆内容")
    confidence: float = Field(0.5, ge=0.0, le=1.0)


class LearnRequest(BaseModel):
    signal_id: str
    correct: bool
    feedback: Optional[str] = None
    payload: Optional[dict] = None  # 客户端可传入原始信号 payload，供 SNN 反馈学习使用
    correct_decision: Optional[str] = None  # correct=false 时，客户端指定正确的决策类型（如 auto_approve/reject/escalate/flag）


class CognitiveTrainRequest(BaseModel):
    samples: List[dict] = Field(default_factory=list, description="训练样本列表（visual/audio/text + concepts 标签）；留空则回退到内置多模态数据集")
    eta: float = Field(0.05, ge=0.0, le=1.0, description="学习率")
    method: str = Field("supervised", description="训练方法: supervised/contrastive/distill")


class CognitiveRegisterRequest(BaseModel):
    name: str = Field(..., description="新概念名（如 banana）")
    aliases: Optional[List[str]] = None  # 中文别名等
    prior_features: Optional[dict] = None  # {"visual": [...], "audio": [...]}


class RuleCreateRequest(BaseModel):
    id: str
    module: str = "custom"
    condition: str = Field(..., description="规则表达式，如 'amount > 1000 and department == \"procurement\"'")
    action: str = "flag"
    confidence: float = Field(0.8, ge=0.0, le=1.0)
    description: str = ""
    enabled: bool = True


# ═══════════════════════════════════════════════════════════
# 核心端点
# ═══════════════════════════════════════════════════════════

class BrainConfigUpdate(BaseModel):
    provider: Optional[str] = Field(None, description="云端模型提供商（兼容旧字段）")
    protocol: Optional[str] = Field(
        None, description="API 协议类型：openai | anthropic | gemini"
    )
    api_base: Optional[str] = Field(None, description="API Base URL")
    api_key: Optional[str] = Field(None, description="API Key")
    model: Optional[str] = Field(None, description="模型名")
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)


@router.get("/config")
async def get_brain_config():
    cfg = dict(brain_config)
    key = cfg.pop("api_key", "")
    return {
        "ok": True,
        "config": cfg,
        "has_api_key": bool(key),
    }


@router.post("/config")
async def update_brain_config(
    request: BrainConfigUpdate,
):
    updates = request.model_dump(exclude_none=True)
    brain_config.update(updates)
    _save_brain_config(brain_config)
    rsn.engine.update_llm_config(
        api_key=brain_config.get("api_key") or None,
        model=brain_config.get("model") or "qwen/qwen3.8-flash",
        api_base=brain_config.get("api_base") or None,
        temperature=brain_config.get("temperature"),
        protocol=brain_config.get("protocol"),
    )
    # 不回显 api_key 明文，仅告知是否已配置
    masked = {k: v for k, v in brain_config.items() if k != "api_key"}
    masked["has_api_key"] = bool(brain_config.get("api_key"))
    return {"ok": True, "config": masked, "stats": rsn.engine.stats()}


@router.post("/config/test")
async def test_brain_config():
    result = await rsn.engine.test_llm_connection()
    return {"ok": bool(result.get("ok")), **result}


@router.post("/ask")
async def ask(
    request: AskRequest,
):
    """主动咨询：同步推理并返回结果。

    Brain AI 是全局系统服务，不需要用户登录即可使用。

    流程：
    1. 构造 NeuralSignal（从 request.signal 或 question 推断）
    2. 取工作记忆上下文
    3. 三层推理（L1→L2→L3）
    4. 写入决策日志
    5. 执行行动（可选）
    6. 返回结果
    """
    from services.db import managed_session

    # 1. 构造信号
    if request.signal:
        signal = NeuralSignal(
            type=request.signal.get("type", "user_request"),
            modality=request.signal.get("modality", "structured_event"),
            payload=request.signal.get("payload", {}),
            source="api_call",
            urgency=request.signal.get("urgency", 50),
            context=request.signal.get("context", {}),
        )
    elif request.question:
        # 从 question 推断（关键词分类，让 SNN 能正确编码业务语义）
        sig_type = _infer_signal_type(request.question)
        # 提取金额（若有）供 payload/SNN 金额分桶
        import re
        amount = None
        m = re.search(r'(\d[\d,]*(?:\.\d+)?)\s*(元|万元|块|¥|￥|amount)?', request.question)
        if m:
            try:
                val = float(m.group(1).replace(',', ''))
                # 万元换算
                if m.group(2) in ("万元",):
                    val *= 10000
                amount = val
            except ValueError:
                amount = None
        payload = {"question": request.question, "text": request.question}
        if amount is not None:
            payload["amount"] = amount
        # 根据金额推断紧急度（小额→低紧急度，大额/高风险→高紧急度）
        # 这样 SNN 能区分：小额审批→auto_approve，大额→escalate
        inferred_urgency = 50
        if amount is not None:
            if amount >= 100000:
                inferred_urgency = 90
            elif amount >= 10000:
                inferred_urgency = 70
            elif amount <= 1000:
                inferred_urgency = 30
        # 风险关键词放大紧急度
        if any(k in request.question.lower() for k in ("风险", "异常", "超限", "违规", "供应商")):
            inferred_urgency = max(inferred_urgency, 80)
        signal = NeuralSignal(
            type=sig_type,
            modality=infer_modality(payload, request.context),
            payload=payload,
            source="api_call",
            urgency=inferred_urgency,
            context=request.context,
        )
    else:
        raise HTTPException(400, "必须提供 question 或 signal")

    # 2. 工作记忆 + 长期/情景/技能记忆检索
    session_id = request.session_id or f"ask_anon_{signal.id}"
    working_memory = mem.working_memory.get_context(session_id)

    # 3. 推理（含请求级总超时兜底）
    memory_context: Dict[str, Any] = {}
    cognition: Optional[Any] = None
    action_results: List[Any] = []

    async def _run_reasoning():
        """推理+日志+执行+记忆写入，在 managed_session 内完成。"""
        nonlocal memory_context, cognition, action_results
        async with managed_session() as db:
            memory_context = await broker.retrieve_for_signal(db, signal.to_dict())
            # 选择推理引擎：v2（感知+感受前置，默认）或 v1（显式回退）
            if request.engine == "v1":
                cognition = await rsn.engine.reason(
                    signal, working_memory, db, memory_context=memory_context)
            else:
                v2 = _get_v2_engine()
                cognition = await v2.reason(signal, working_memory, db, memory_context=memory_context)

            # 4. 写入决策日志
            log_payload = {
                "signal_id": cognition.signal_id,
                "signal_type": signal.type,
                "decision": cognition.decision,
                "confidence": cognition.confidence,
                "reasoning_level": cognition.reasoning_level,
                "reasoning": cognition.reasoning,
                "actions": [a.to_dict() for a in cognition.actions],
            }
            await mem.log_decision(db, log_payload)
            await db.commit()

            # 5. 执行行动
            action_results = []
            if request.execute_actions and cognition.actions:
                action_results = await ae.executor.execute_all(cognition, db)
                # 更新决策日志的 action_results
                await db.execute(
                    text("UPDATE brain_decision_log SET action_results = :results "
                         "WHERE signal_id = :sid"),
                    {"results": json.dumps(action_results, ensure_ascii=False), "sid": cognition.signal_id},
                )
                await db.commit()

            # 6. 更新工作记忆
            mem.working_memory.push(session_id, signal.to_dict(), cognition.to_dict())
            await broker.remember_signal_and_cognition(db, signal.to_dict(), cognition.to_dict(), action_results)
            await db.commit()

    try:
        await asyncio.wait_for(_run_reasoning(), timeout=_ASK_TIMEOUT_S)
    except asyncio.TimeoutError:
        # 请求级兜底：脑区预算超时后仍未完成，降级返回 no_action，不阻塞调用方。
        # 正常路径 LLM 10s / SNN 8s 并行，总耗时应远小于此值。
        logger.warning("brain/ask: 推理总超时 %.1fs，降级 no_action signal_id=%s",
                       _ASK_TIMEOUT_S, signal.id)
        return {
            "ok": True,
            "signal_id": signal.id,
            "decision": "no_action",
            "confidence": 0.0,
            "reasoning_level": 1,
            "reasoning": f"推理总超时（>{_ASK_TIMEOUT_S:.0f}s），已降级。请重试或简化输入。",
            "cognition": {},
            "action_results": [],
            "session_id": session_id,
            "memory_context": memory_context,
            "llm_teach": {"ok": False, "skipped": True, "reason": "timeout"},
            "degraded": True,
        }

    if cognition is None:
        raise HTTPException(500, "推理未返回结果")

    # LLM 老师：知识蒸馏——用 LLM 决策指导 SNN 学习
    # 2026-12-29：_llm_teach_snn 内部是同步 train_from_feedback（2.7s CPU），
    # 直接调会堵住事件循环，挪到工作线程。
    llm_teach = await asyncio.to_thread(_llm_teach_snn, signal, cognition)

    return {
        "ok": True,
        "signal_id": signal.id,
        "decision": cognition.decision,
        "confidence": cognition.confidence,
        "cognition": cognition.to_dict(),
        "action_results": action_results,
        "session_id": session_id,
        "memory_context": memory_context,
        "llm_teach": llm_teach,
    }


@router.post("/observe")
async def observe(
    request: ObserveRequest,
):
    """被动感知：接收信号。auto_process=True 时同步推理，否则写队列。"""
    from services.db import managed_session

    signal_data = request.signal
    if "type" not in signal_data:
        raise HTTPException(400, "signal 必须包含 type 字段")

    signal = NeuralSignal(
        type=signal_data["type"],
        payload=signal_data.get("payload", {}),
        source=signal_data.get("source", "webhook"),
        urgency=signal_data.get("urgency", 50),
        context=signal_data.get("context", {}),
    )

    async with managed_session() as db:
        await mem.enqueue_signal(db, signal.to_dict())
        await db.commit()

    if not request.auto_process:
        return {"ok": True, "signal_id": signal.id, "queued": True}

    # 同步处理
    return await ask(AskRequest(
        signal=signal.to_dict(),
        context=signal.context,
        execute_actions=True,
    ))


@router.post("/review/dynamic")
async def review_dynamic(
    count: int = Query(3, ge=1, le=10),
    seed: Optional[int] = None,
):
    """动态复习：从知识库随机抽取不同历史信号注入，避免每日固定信号。

    从 brain_memory 的 episodic 记忆中抽取不同 signal_type 的样本，
    构造信号调 observe（auto_process=True），触发 LLM 老师蒸馏。
    种子默认用当前日期（当日一致、逐日不同），实现每日动态摄取不同知识。
    """
    import random
    from datetime import date
    from services.db import managed_session

    rng = random.Random(seed if seed is not None else int(date.today().strftime("%Y%m%d")))
    async with managed_session() as db:
        # 抽取不同 signal_type 的 episodic 记忆（避免同类重复）
        all_rows = await mem.memory_list(db, type_="episodic", limit=500)

    # 按 signal_type 分组，每组随机取一个代表样本
    by_type: Dict[str, List[dict]] = {}
    for row in all_rows:
        val = row.get("value")
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except (ValueError, TypeError):
                continue
        if not isinstance(val, dict):
            continue
        st = val.get("signal_type") or row.get("module")
        if not st:
            continue
        by_type.setdefault(st, []).append(row)

    # 随机选 count 个不同类型，每个随机取一个样本
    all_types = list(by_type.keys())
    rng.shuffle(all_types)
    selected_types = all_types[:count]

    results = []
    for st in selected_types:
        candidates = by_type[st]
        row = rng.choice(candidates)
        val = row.get("value")
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except (ValueError, TypeError):
                val = {}
        payload = val.get("signal_payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        # 从记忆中提取 urgency（无则按金额推断：金额越高越紧急）
        urgency = val.get("urgency")
        if not isinstance(urgency, (int, float)) or urgency <= 0:
            amt = payload.get("amount") if isinstance(payload, dict) else None
            try:
                amt = float(amt) if amt is not None else 0
            except (TypeError, ValueError):
                amt = 0
            if amt >= 80000:
                urgency = 90
            elif amt >= 10000:
                urgency = 70
            elif amt >= 1000:
                urgency = 50
            elif amt > 0:
                urgency = 30
            else:
                urgency = 50
        # 构造复习信号
        signal = {
            "type": st,
            "payload": payload,
            "source": "cron_review_dynamic",
            "urgency": urgency,
        }
        # 调用 observe（同步推理）
        obs = await observe(ObserveRequest(signal=signal, auto_process=True))
        results.append({
            "signal_type": st,
            "payload": payload,
            "urgency": urgency,
            "decision": obs.get("decision") if isinstance(obs, dict) else None,
            "confidence": obs.get("confidence") if isinstance(obs, dict) else None,
        })

    return {"ok": True, "count": len(results), "samples": results}


@router.post("/process-queue")
async def process_queue(
    limit: int = Query(20, ge=1, le=100),
):
    """处理信号队列。手动触发或后台 cron。"""
    from services.db import managed_session

    processed = []
    async with managed_session() as db:
        signals = await mem.dequeue_pending(db, limit=limit)
        for s in signals:
            # PG JSONB 列返回 dict；兼容字符串情况
            raw_payload = s.get("payload", {})
            if isinstance(raw_payload, str):
                raw_payload = json.loads(raw_payload) if raw_payload else {}
            raw_context = s.get("context", {})
            if isinstance(raw_context, str):
                raw_context = json.loads(raw_context) if raw_context else {}
            signal = NeuralSignal(
                id=s["id"],
                type=s["type"],
                payload=raw_payload,
                source=s.get("source", "queue"),
                urgency=s.get("urgency", 50),
                context=raw_context,
            )
            working_memory = mem.working_memory.get_context(f"queue_{s['id']}")
            cognition = await rsn.engine.reason(signal, working_memory, db)
            log_payload = {
                "signal_id": cognition.signal_id,
                "signal_type": signal.type,
                "decision": cognition.decision,
                "confidence": cognition.confidence,
                "reasoning_level": cognition.reasoning_level,
                "reasoning": cognition.reasoning,
                "actions": [a.to_dict() for a in cognition.actions],
            }
            await mem.log_decision(db, log_payload)
            await mem.mark_processed(db, signal.id)
            processed.append({"signal_id": signal.id, "decision": cognition.decision, "confidence": cognition.confidence})
        await db.commit()

    return {"ok": True, "processed": len(processed), "results": processed}


@router.get("/status")
async def status(
):
    """系统状态。"""
    from services.db import managed_session

    async with managed_session() as db:
        pending_count = await db.execute(
            text("SELECT COUNT(*) FROM brain_signal WHERE processed = false")
        )
        pending_count = pending_count.fetchone()[0]
        processed_count = await db.execute(
            text("SELECT COUNT(*) FROM brain_signal WHERE processed = true")
        )
        processed_count = processed_count.fetchone()[0]
        memory_count = (await db.execute(text("SELECT COUNT(*) FROM brain_memory"))).fetchone()[0]
        decisions_count = (await db.execute(text("SELECT COUNT(*) FROM brain_decision_log"))).fetchone()[0]

    return {
        "ok": True,
        "signal_queue": {"pending": pending_count, "processed": processed_count},
        "memory_entries": memory_count,
        "decisions_logged": decisions_count,
        "reasoning_stats": rsn.engine.stats(),
        "shadow_stats": shadow_snn_region.status(),
        "rules_loaded": len(rls.list_rules()),
        "action_executors": ae.list_executors(),
    }


@router.get("/stats")
async def stats(
):
    """推理统计。"""
    return {"ok": True, "stats": rsn.engine.stats()}


@router.get("/decisions")
async def decisions(
    limit: int = Query(50, ge=1, le=500),
    signal_type: Optional[str] = Query(None),
    decision: Optional[str] = Query(None),
):
    """决策日志。"""
    from services.db import managed_session

    async with managed_session() as db:
        rows = await mem.get_decisions(db, limit=limit, signal_type=signal_type, decision=decision)
    return {"ok": True, "decisions": rows, "count": len(rows)}


@router.get("/memory")
async def get_memory(
    type: Optional[str] = Query(None),
    module: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
):
    """查询长期记忆。"""
    from services.db import managed_session

    async with managed_session() as db:
        rows = await mem.memory_list(db, type_=type, module=module, limit=limit)
    return {"ok": True, "memory": rows, "count": len(rows)}


@router.post("/memory")
async def write_memory(
    request: MemoryWriteRequest,
):
    """写入/更新长期记忆。"""
    from services.db import managed_session

    async with managed_session() as db:
        await mem.memory_set(db, {
            "type": request.type,
            "module": request.module,
            "key": request.key,
            "value": request.value,
            "confidence": request.confidence,
        })
        await db.commit()
    return {"ok": True, "type": request.type, "module": request.module, "key": request.key}


@router.delete("/memory")
async def delete_memory(
    type: str = Query(...),
    module: str = Query(...),
    key: str = Query(...),
):
    """删除记忆条目。"""
    from services.db import managed_session

    async with managed_session() as db:
        deleted = await mem.memory_delete(db, type, module, key)
        await db.commit()
    return {"ok": True, "deleted": deleted}


@router.post("/learn")
async def learn(
    request: LearnRequest,
):
    """反馈学习：标记决策正确/错误。"""
    from services.db import managed_session

    async with managed_session() as db:
        updated = await mem.record_outcome(db, request.signal_id, request.correct, request.feedback)
        skill = await mem.summarize_skill_from_feedback(
            db,
            request.signal_id,
            request.correct,
            request.feedback,
        )
        await db.commit()
        semantic_result = {"ok": True, "skipped": True, "reason": "no decision log row"}
        if skill.get("ok") and broker.semantic is not None:
            try:
                decisions = await mem.get_decisions(db, limit=1, signal_type=skill.get("signal_type"), decision=skill.get("decision"))
                decision_row = decisions[0] if decisions else None
                if decision_row:
                    signal_for_semantic = {
                        "id": decision_row.get("signal_id"),
                        "type": decision_row.get("signal_type"),
                        "module": skill.get("module"),
                        "payload": {"decision": skill.get("decision"), "feedback": request.feedback or ""},
                        "source": "learn_feedback",
                        "urgency": 50,
                        "created_at": decision_row.get("created_at"),
                    }
                    cognition_for_semantic = {
                        "decision": skill.get("decision"),
                        "reasoning_level": skill.get("reasoning_level"),
                        "confidence": skill.get("success_rate", 0.5),
                        "reasoning": skill.get("summary", ""),
                    }
                    semantic_result = await broker.semantic.remember(
                        signal_for_semantic,
                        cognition_for_semantic,
                        action_results=[{"ok": request.correct, "action": "learn_feedback"}],
                    )
            except Exception as exc:
                semantic_result = {"ok": False, "error": str(exc)}
        # SNN 反馈学习：将决策标注传递给脉冲神经网络
        snn_result = {"ok": True, "skipped": True}
        try:
            if skill.get("ok"):
                decisions_all = await mem.get_decisions(db, limit=1, signal_type=skill.get("signal_type"), decision=skill.get("decision"))
                decision_row = decisions_all[0] if decisions_all else None
                if decision_row:
                    sig_id = decision_row.get("signal_id", "")
                    # payload 优先级：request.payload > brain_signal 表 > 从 action_results 提取
                    sig_payload = request.payload if request.payload else {}
                    if not sig_payload and sig_id:
                        from sqlalchemy import text as sa_text
                        sig_rows = (await db.execute(
                            sa_text("SELECT payload FROM brain_signal WHERE id = :sid"),
                            {"sid": sig_id},
                        )).fetchall()
                        if sig_rows and sig_rows[0][0]:
                            import json as _json
                            try:
                                sig_payload = _json.loads(sig_rows[0][0]) if isinstance(sig_rows[0][0], str) else sig_rows[0][0]
                            except (ValueError, TypeError):
                                sig_payload = {}
                    if not sig_payload:
                        # 从 action_results JSON 中尝试提取 amount 等信息
                        import json as _json
                        ar = decision_row.get("action_results", "[]")
                        if isinstance(ar, str):
                            try:
                                ar = _json.loads(ar)
                            except (ValueError, TypeError):
                                ar = []
                        if isinstance(ar, list):
                            for a in ar:
                                if isinstance(a, dict) and a.get("params"):
                                    params = a["params"]
                                    if "amount" in params or "category" in params:
                                        sig_payload = params
                                        break
                    signal_obj = NeuralSignal(
                        id=sig_id,
                        type=decision_row.get("signal_type", ""),
                        payload=sig_payload,
                        source=decision_row.get("source", "learn_feedback"),
                        urgency=decision_row.get("urgency", 50),
                    )
                    # correct=false 时优先用客户端指定的 correct_decision；否则回退到原始决策
                    effective_decision = request.correct_decision or skill.get("decision", "")
                    snn_result = await asyncio.to_thread(
                        snn_mod.snn_region.train_from_feedback,
                        signal=signal_obj,
                        correct_decision=effective_decision,
                        was_correct=request.correct,
                    )
        except Exception as exc:
            snn_result = {"ok": False, "error": str(exc)}

    # ── 感受层学习：将反馈传递给 SentienceNet ──
    sentience_result = {"ok": True, "skipped": True}
    try:
        v2 = _get_v2_engine()
        if v2 is not None and request.payload:
            # 从 payload 提取文本（text/question 字段）
            text = (
                request.payload.get("text")
                or request.payload.get("question")
                or request.payload.get("content")
                or ""
            )
            if text:
                # 推导感受方向：correct_decision 或有效决策 → 威胁方向
                eff = request.correct_decision or skill.get("decision", "") if skill.get("ok") else request.correct_decision or ""
                feedback_dir: Dict[str, str] = {}
                # 感知一次，供反馈推导与学习复用
                perception = v2.perception.perceive(request.payload)
                if eff in ("reject", "escalate", "flag"):
                    feedback_dir["threat"] = "high"
                    # urgency 仅在文本含紧急语义时才推 high（避免无紧急词时"学而无功"）
                    flat = perception.to_flat_vector()
                    if len(flat) > 17 and (flat[16] > 0.05 or flat[17] > 0.05):
                        feedback_dir["urgency"] = "high"
                elif eff in ("auto_approve", "approve"):
                    feedback_dir["threat"] = "low"
                else:
                    # 无明确决策：若标记错误则提升威胁（需重新审视）
                    if not request.correct:
                        feedback_dir["threat"] = "high"
                if feedback_dir:
                    st = v2.sentience.sense(perception)
                    learn_stats = v2.sentience.learn(perception, st.sentiments, feedback_dir)
                    sentience_result = {"ok": True, "skipped": False, "learned": learn_stats}
                # ── 概念层持续学习：反馈驱动模态 SNN 概念对齐 ──
                if eff and v2.cognitive_coder is not None:
                    visual_feat = request.payload.get("visual")
                    audio_feat = request.payload.get("audio")
                    if isinstance(visual_feat, dict) or isinstance(audio_feat, dict):
                        concept_learn = v2.cognitive_coder.learn_from_feedback(
                            visual=visual_feat if isinstance(visual_feat, dict) else None,
                            audio=audio_feat if isinstance(audio_feat, dict) else None,
                            correct_decision=eff,
                        )
                        if concept_learn.get("visual") or concept_learn.get("audio"):
                            sentience_result["concept_learned"] = concept_learn
    except Exception as exc:
        sentience_result = {"ok": False, "error": str(exc)}

    return {"ok": True, "updated": updated, "skill": skill, "semantic": semantic_result, "snn": snn_result, "sentience": sentience_result}


@router.post("/cognitive/train")
async def cognitive_train(request: CognitiveTrainRequest):
    """多模态认知训练：真实标注数据训练模态 SNN。

    接收训练样本（visual/audio/text + concepts 标签），
    用有监督/对比/蒸馏方法更新视觉/音频 SNN 的概念路径。

    - supervised: 用真实标注 concepts 作为教师
    - contrastive: 跨模态对比学习（其他模态作为软教师）
    - distill: 规则式教师蒸馏
    """
    try:
        v2 = _get_v2_engine()
        if v2 is None or v2.cognitive_coder is None:
            return {"ok": False, "error": "v2 引擎未初始化"}
        coder = v2.cognitive_coder
        # 无显式样本时回退到内置多模态数据集（接通此前死代码的训练链路）
        samples = request.samples
        fallback = False
        if not samples:
            samples, fallback = _load_training_samples()
        if request.method == "supervised" and samples and not samples[0].get("concepts"):
            # train_supervised 需要 concepts 标签；数据集样本未标注时用 concept 生成
            samples = [dict(s, concepts={s["concept"]: 0.9})
                       for s in samples if s.get("concept")]
        if request.method == "contrastive":
            stats = coder.contrastive_align(samples, eta=request.eta)
        elif request.method == "distill":
            stats = coder.distill(samples, eta=request.eta)
        else:
            stats = coder.train_supervised(samples, eta=request.eta)
        return {"ok": True, "stats": stats, "concepts": coder.registry.all(),
                "source": "dataset_fallback" if fallback else "request",
                "sample_count": len(samples)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@router.post("/cognitive/register")
async def cognitive_register(request: CognitiveRegisterRequest):
    """动态注册新概念（开放集）。

    - name: 概念名（如 banana）
    - aliases: 中文别名等
    - prior_features: 各模态先验特征
    """
    try:
        v2 = _get_v2_engine()
        if v2 is None or v2.cognitive_coder is None:
            return {"ok": False, "error": "v2 引擎未初始化"}
        coder = v2.cognitive_coder
        idx = coder.register_concept(
            name=request.name,
            prior_features=request.prior_features,
            aliases=request.aliases,
        )
        return {"ok": True, "index": idx, "concepts": coder.registry.all()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@router.get("/semantic/status")
async def semantic_status(
):
    """语义记忆（NebulaGraph）状态。"""
    return {"ok": True, **sem.semantic_memory.status()}


@router.get("/semantic/struct")
async def semantic_struct_health(
):
    """图记忆结构健康（部署监测）。

    确认「睡眠外化」链路是否真实在跑：
    - struct_nodes：BrainStruct 节点数（外化结构总数）
    - tree_edges / link_edges：树边 / 跨树边数
    - writes / retrieves：累计写入 / 召回次数（应随时间增长）
    - recent_vids：最近巩固的 5 个结构
    """
    return {"ok": True, **sem.semantic_memory.struct_health()}


@router.post("/semantic/ensure-schema")
async def semantic_ensure_schema(
):
    """创建/校验语义记忆 space、tag、edge。"""
    return await sem.semantic_memory.ensure_schema()


@router.get("/shadow")
async def shadow_status(
):
    """Shadow SNN 状态。"""
    return {"ok": True, **shadow_snn_region.status()}


@router.post("/shadow/replay")
async def shadow_replay(
    limit: int = Query(50, ge=1, le=500),
    dry_run: bool = Query(True),
):
    """Shadow SNN 从 disagreement 样本回放训练。

    读取 shadow 对比日志中 main_decision != shadow_decision 的样本，
    以主决策为正确目标训练 shadow 网络（不触碰主 SNN 网络）。
    """
    return {"ok": True, **shadow_snn_region.replay_disagreements(limit=limit, dry_run=dry_run)}


@router.post("/shadow/rederive")
async def shadow_rederive(
):
    """从当前主网络重新派生 shadow（修复拓扑漂移，2026-12-30）。

    shadow 平时几乎不长边（edges_added=0），主网络却在 relay 学习里从 7k
    涨到 20 万条；漂移过大后 shadow 驱动不了输出层 → 每次对比都是
    shadow=None vs main=决策 → teacher_aligned 塌到 ~0.04（readiness 0.4273
    的根因）。重新派生 = 复制当前主拓扑（清 ewc/theta_ref）+ 重新异质化 +
    对比统计归零。只影响 shadow，不触碰主网络。

    注意：同步执行（读主网络 + 重写 shadow 存档，约 2~5s），期间阻塞事件循环
    ——同时保证不会有 shadow.reason() 并发读写 self.snn。
    """
    return {"ok": True, **shadow_snn_region.rederive_from_main()}


@router.get("/core/status")
async def brain_core_status(
):
    """常驻类脑内核状态。"""
    return brain_core.status()


@router.post("/core/start")
async def brain_core_start(
):
    """启动常驻 tick 循环。"""
    return await brain_core.start()


@router.post("/core/stop")
async def brain_core_stop(
):
    """停止常驻 tick 循环。"""
    return await brain_core.stop()


@router.post("/core/tick")
async def brain_core_tick(
    limit: int = Query(20, ge=1, le=100),
):
    """手动触发一次常驻内核处理。"""
    brain_core.batch_limit = limit
    return await brain_core.tick()


# ═══════════════════════════════════════════════════════════
# 规则管理
# ═══════════════════════════════════════════════════════════

@router.get("/rules")
async def list_rules(
    module: Optional[str] = Query(None),
):
    """列出所有规则。"""
    rules = rls.list_rules(module=module)
    return {
        "ok": True,
        "rules": [
            {
                "id": r.id,
                "module": r.module,
                "action": r.action,
                "confidence": r.confidence,
                "description": r.description,
                "enabled": r.enabled,
            }
            for r in rules
        ],
        "count": len(rules),
    }


@router.post("/rules")
async def create_rule(
    request: RuleCreateRequest,
):
    """创建规则（条件表达式字符串形式）。"""
    from models.brain import BrainRule

    try:
        condition_fn = rls._compile_condition_str(request.condition)
    except Exception as e:
        raise HTTPException(400, f"规则表达式编译失败: {e}")

    rule = BrainRule(
        id=request.id,
        module=request.module,
        condition=condition_fn,
        action=request.action,
        confidence=request.confidence,
        description=request.description,
        enabled=request.enabled,
    )
    rls.register_rule(rule)
    return {"ok": True, "rule": {
        "id": rule.id, "module": rule.module, "action": rule.action,
        "confidence": rule.confidence, "description": rule.description,
    }}


@router.post("/rules/{rule_id}/toggle")
async def toggle_rule(
    rule_id: str,
    enabled: bool = Query(...),
):
    """启用/禁用规则。"""
    ok = rls.set_enabled(rule_id, enabled)
    if not ok:
        raise HTTPException(404, "规则不存在")
    return {"ok": True, "rule_id": rule_id, "enabled": enabled}


# ═══════════════════════════════════════════════════════════
# SNN 脉冲神经网络管理
# ═══════════════════════════════════════════════════════════

@router.get("/snn/status")
async def snn_status():
    """SNN 网络状态。"""
    return snn_mod.snn_region.status()


@router.get("/snn/generalization")
async def snn_generalization():
    """grokking 泛化探针（第三层健康判据）。

    在副本上测未共现概念组合的响应可组合性：
      - extra_ratio 高 = 组合出现大量成分外新输出 = 记忆表（grokking 风险）
      - extra_ratio 低 = 组合 ≈ 成分叠加 = 泛化
    零污染（enable_hebbian=False 副本，不触碰生产单例）。
    """
    from services.brain.generalization_probe import generalization_health
    try:
        return generalization_health(snn_mod.snn_region, reps=2)
    except Exception as e:
        return {"error": str(e), "healthy": True, "verdict": "unknown"}


@router.get("/snn/emergence")
async def snn_emergence():
    """涌现指标探针（EI + 临界性）。

    用户（2026-12-23）：有没有参数评判 SNN 涌现智能的概率。
    组合评分 emergence_score = 0.5·EI_norm + 0.5·criticality_score。
    纯只读，不污染生产推理路径。
    """
    from services.brain.emergence_probe import emergence_health
    try:
        return emergence_health(snn_mod.snn_region)
    except Exception as e:
        return {"error": str(e), "emergence_score": 0.0,
                "healthy": False, "verdict": "unknown"}


@router.post("/snn/plan")
async def snn_plan(op: str = Query(...), slot: int = Query(0, ge=0, le=7),
                    strength: float = Query(1.5, ge=0.1, le=10.0)):
    """操作说话计划工作记忆回路（SNN 内在神经回路，非 Python 对象）。

    op: activate | shift | commit | reset | checkpoint | rollback | status
    slot: 目标槽位（0-7）
    strength: 注入强度

    语义：
    - activate: 写入计划单元到槽（未提交，可覆写）
    - shift: 推进指针到下一槽
    - commit: 锁定当前槽内容（gate 抑制覆写，不灭活）
    - reset: 清空所有槽
    - checkpoint: 写检查点（回滚载体）
    - rollback: 回滚到检查点
    """
    res = snn_mod.snn_region.plan_op(op=op, slot=slot, strength=strength)
    return res


@router.post("/snn/reset")
async def snn_reset():
    """重置推理状态（不清除学习权重）。"""
    snn_mod.snn_region.reset()
    return {"ok": True, "message": "推理状态已重置"}


@router.post("/snn/reset-network")
async def snn_reset_network():
    """重置网络（清除所有学习，恢复默认拓扑）。"""
    snn_mod.snn_region.reset_network()
    return {"ok": True, "message": "网络已重置为默认拓扑"}


@router.post("/snn/save")
async def snn_save():
    """手动保存网络到磁盘。"""
    ok = snn_mod.snn_region.save()
    return {"ok": ok}


@router.post("/snn/inject")
async def snn_inject(nid: int = Query(..., ge=0), strength: float = Query(1.0)):
    """向指定神经元注入脉冲（调试 / 位值读出验证用）。

    用于验证「位值 → latch」链路：注入 45272（置位 S0）后，下一次
    ask 的 arithmetic 中继（45153）会驱动使能 R（45274），读出 O（45275）。
    """
    net = getattr(snn_mod.snn_region, "snn", None)
    if net is None:
        return {"ok": False, "error": "no snn instance"}
    try:
        net.inject_input(int(nid), float(strength))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "nid": int(nid), "strength": float(strength)}


@router.get("/snn/neuron")
async def snn_neuron(nid: int = Query(..., ge=0)):
    """读取单个神经元的实时状态（调试 / 位值读出验证用）。

    向量化实例下数组（_mem）是权威态，优先读数组值；对象值可能滞后。
    """
    net = getattr(snn_mod.snn_region, "snn", None)
    if net is None:
        return {"ok": False, "error": "no snn instance"}
    try:
        n = net.neurons[int(nid)]
    except Exception as e:
        return {"ok": False, "error": str(e)}
    mem = float(getattr(n, "membrane", 0.0) or 0.0)
    try:
        if hasattr(net, "_mem") and int(nid) < len(net._mem):
            mem = float(net._mem[int(nid)])
    except Exception:
        pass
    return {
        "ok": True,
        "nid": int(nid),
        "membrane": round(mem, 4),
        "adapt": round(float(getattr(n, "adapt", 0.0) or 0.0), 4),
        "threshold": float(getattr(n, "threshold", 0.0) or 0.0),
        "refractory_until": int(getattr(n, "refractory_until", -1) or -1),
        "fire_count": int(getattr(n, "fire_count", 0) or 0),
    }


@router.post("/snn/disclose")
async def snn_disclose():
    """触发 SNN 自决标记值得分享的神经元（对黑箱的可解释读出）。

    判据（满足任一即标记）：高 EWC 固化 / 高活跃度 / 桥接角色。
    阈值随 readiness 自适应：SNN 越成熟越挑剔。
    返回分享清单（含 reason/label/evidence/fire_count）。
    """
    res = snn_mod.snn_region.disclose()
    return res


@router.get("/snn/disclosure")
async def snn_disclosure():
    """只读分享状态（不重新标记）。"""
    return snn_mod.snn_region.disclosure_status()


@router.get("/snn/stream")
async def snn_stream(interval: float = Query(2.0, ge=0.5, le=30.0)):
    """SSE 流：实时推送 SNN 神经活动（流输出 API）。

    推送内容（每 interval 秒）：
    - activity_stream: 最近一次推理/迭代的逐帧放电轨迹
    - shared_neurons: SNN 主动标记的高价值神经元（注意力焦点）
    - readiness: 自主接管阶段
    - health: 网络健康
    心跳注释行保活（SSE 代理/浏览器不断连）。
    """
    async def _gen():
        shutdown = get_sse_shutdown_event()
        while not shutdown.is_set():
            try:
                st = snn_mod.snn_region.status()
                payload = {
                    "ts": time.time(),
                    "activity_stream": st.get("activity_stream", {}),
                    "shared_neurons": st.get("shared_neurons", []),
                    "readiness": st.get("readiness", {}),
                    "health": st.get("health", {}),
                    "sensory_stream": st.get("sensory_stream", {}),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except Exception as e:
                yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await _sse_wait(shutdown, interval)
        # 关机：流正常结束，连接随之关闭（uvicorn 不再等待）

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/snn/stream/activity")
async def snn_stream_activity(interval: float = Query(1.0, ge=0.2, le=30.0)):
    """SSE 流：只推活动轨迹（帧级，更低开销）。

    推送内容（每 interval 秒）：
    - frames: 最近一次推理的逐帧放电序列
    - active_union: 序列中出现过的神经元并集
    """
    async def _gen():
        shutdown = get_sse_shutdown_event()
        while not shutdown.is_set():
            try:
                st = snn_mod.snn_region.status()
                astream = st.get("activity_stream", {})
                payload = {
                    "ts": time.time(),
                    "frames": astream.get("frames", []),
                    "active_union": astream.get("active_union", []),
                    "frame_count": astream.get("frame_count", 0),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except Exception as e:
                yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await _sse_wait(shutdown, interval)
        # 关机：流正常结束，连接随之关闭（uvicorn 不再等待）

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/snn/label")
async def snn_label(payload: dict):
    """外部指认/修正（非强制）。

    标签只作证据（evidence），不直接改权重——SNN 按 readiness 决定采信度：
    teacher_led（readiness 低）→ 高采信；autonomous（readiness 高）→ 仅参考。
    采信后由 SNN 自行决定是否强化/弱化（后续经 train_from_feedback 生效）。

    请求体：{"neuron_id": int, "label": str, "confidence": float(0~1, 默认0.5)}
    """
    nid = payload.get("neuron_id")
    label = payload.get("label")
    if nid is None or not isinstance(nid, int):
        raise HTTPException(400, "neuron_id 必须为整数")
    if not label or not isinstance(label, str):
        raise HTTPException(400, "label 必须为非空字符串")
    conf = float(payload.get("confidence", 0.5))
    if not (0.0 <= conf <= 1.0):
        raise HTTPException(400, "confidence 必须在 0~1 之间")
    return snn_mod.snn_region.apply_label(nid, label, confidence=conf)


@router.get("/graph")
async def brain_graph(
    space: Optional[str] = Query(None, description="NebulaGraph space；默认使用 brain_semantic"),
    limit: int = Query(300, ge=1, le=1000, description="最多返回边数；节点/边均按此上限截断"),
):
    """语义图谱数据，供前端知识图谱直接渲染。

    返回 ECharts/前端 GraphData 可直接消费的结构：
        {ok, space, data:{nodes:[], links:[], categories:[]}}
    """
    from dependencies import get_client
    from models.schemas import check_identifier
    from modules.nebula_client import NebulaError
    from services.graph import run_query

    target_space = space or sem.semantic_memory.space or "brain_semantic"
    check_identifier(target_space, "空间名")
    if limit <= 0:
        raise HTTPException(status_code=400, detail="limit must be > 0")

    nGQL = (
        "MATCH (a)-[r]->(b) "
        "RETURN a, r, b "
        f"LIMIT {int(limit)}"
    )
    try:
        # Brain API 是全局系统服务；这里复用 Graph/Query API 的连接依赖。
        with get_client().session_with() as sess:
            rows = run_query(get_client(), sess, space=target_space, q=nGQL)
    except NebulaError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    nodes: list[dict] = []
    links: list[dict] = []
    seen_nodes: dict[str, dict] = {}
    categories: dict[str, int] = {}

    def category_index(name: str) -> int:
        key = name or "unknown"
        if key not in categories:
            categories[key] = len(categories)
        return categories[key]

    def node_label(vid: str, tags: dict) -> str:
        if tags:
            first_tag = next(iter(tags.values()), {})
            if first_tag:
                label = next(iter(first_tag.values()), "")
                if label is not None and str(label).strip():
                    return str(label)
        return str(vid)

    def add_node(v: dict | None):
        if not v:
            return
        vid = str(v.get("vid", ""))
        if not vid or vid in seen_nodes:
            return
        tags = v.get("tags") or {}
        tag_names = sorted(str(k) for k in tags.keys())
        cat = category_index(tag_names[0] if tag_names else "unknown")
        props = {k: v.get(k) for k in v.keys() if k not in {"vid", "tags"}}
        node = {
            "id": vid,
            "label": node_label(vid, tags),
            "category": cat,
            "symbolSize": 28,
            "tags": tag_names,
            "props": props,
        }
        seen_nodes[vid] = node
        nodes.append(node)

    for row in rows:
        a = row.get("a") or {}
        b = row.get("b") or {}
        r = row.get("r") or {}
        add_node(a)
        add_node(b)
        src = str(a.get("vid", ""))
        dst = str(b.get("vid", ""))
        if src and dst:
            links.append({
                "source": src,
                "target": dst,
                "label": str(r.get("edge", "")),
            })
            if len(links) >= limit:
                break

    category_names = [c for c, _ in sorted(categories.items(), key=lambda kv: kv[1])]
    return {
        "ok": True,
        "space": target_space,
        "data": {
            "nodes": nodes[:limit],
            "links": links[:limit],
            "categories": category_names,
        },
    }

@router.get("/snn/graph")
async def snn_graph(compact: int = 0, source: str = "snapshot"):
    """SNN 连接图（节点+边，供前端可视化）。

    ?compact=1 返回紧凑数组格式（节点 [id,type,fire] / 边 [s,t,w,step]），
    体积约降 60%；默认 0 保持旧的对象格式（向后兼容）。
    2026-12-30：同步重函数（~2s）改走线程池，不再阻塞事件循环。
    2026-12-30 二改：看板拓扑图默认读「拓扑快照」（4 小时刷新一次的 gzip
    备份，由后台任务写），不再每次遍历实时 44.6k 神经元 / 205k 边；
    快照缺失时自动回退实时计算。`?source=live` 可强制实时（调试用）。
    """
    if compact and source != "live":
        body = await asyncio.to_thread(snn_mod.snn_region.graph_snapshot_json)
        if body:
            return Response(content=body, media_type="application/json")
    body = await asyncio.to_thread(
        snn_mod.snn_region.connection_graph_json, bool(compact))
    return Response(content=body, media_type="application/json")


@router.post("/snn/graph/snapshot")
async def snn_graph_snapshot():
    """手动触发一次拓扑图快照（后台任务每 4 小时自动跑一次）。"""
    meta = await asyncio.to_thread(snn_mod.snn_region.write_graph_snapshot)
    return {"ok": bool(meta.get("ok")), "data": meta}


@router.get("/snn/orphan_pool")
async def snn_orphan_pool(limit: int = 200, free_only: int = 0):
    """孤岛池索引（只读）：小连通分量路径清单 + 空闲中继数 + 征用台账。

    ?free_only=1 只列未占用的路径。池条目字段：
    comp_id/nodes(head→tail)/hops/step_sum/gain/size/extra_edges/status/consumer。
    """
    return await asyncio.to_thread(
        snn_mod.snn_region.orphan_pool_status, int(limit), bool(free_only))


@router.post("/snn/orphan_pool/recruit")
async def snn_orphan_pool_recruit(request: dict):
    """征用孤岛池中一条路径，接成 src → head → … → tail → dst 的定向链。

    body: {"need_delay": 10, "src": 20, "dst": 18292,
           "consumer": "manual", "dry_run": false}
    - need_delay: 期望总延迟（步）；每节 ∈[1,6]，总延迟均摊到全部边
    - src / dst : 可选端点（只接 head / tail）
    - dry_run   : 只返回计划，不写图不记账
    征用后进入 probation：观察窗内链上放电则保留，否则由发育轮次还原释放。
    """
    def _opt_int(key):
        v = request.get(key)
        return int(v) if v is not None else None

    return await asyncio.to_thread(
        snn_mod.snn_region.orphan_recruit,
        _opt_int("need_delay"), _opt_int("src"), _opt_int("dst"),
        str(request.get("consumer") or "api"),
        bool(request.get("dry_run", False)))


@router.post("/snn/orphan_pool/reclaim")
async def snn_orphan_pool_reclaim(request: dict):
    """存量孤岛回收：把空闲小分量拆成孤立节点（节点回空闲中继池，不删节点）。

    body: {"max_paths": 200, "dry_run": false}
    只处理从没放过电的空闲路径；dry_run=True 只统计不写图。
    """
    def _opt_int(key):
        v = request.get(key)
        return int(v) if v is not None else None

    return await asyncio.to_thread(
        snn_mod.snn_region.orphan_reclaim,
        _opt_int("max_paths"),
        bool(request.get("dry_run", False)),
        str(request.get("consumer") or "api"))


@router.get("/snn/tools")
async def snn_tools_status():
    """工具通道状态（2026-12-30）：运行时队列/计数/老师/账本 + 探针统计。

    SNN 不确定（u >= BRAIN_TOOL_MIN_U）时会把候选字放进后台队列，
    由 worker 走 查字典 → 问老师 → 蒸馏；这里能看到队列与最近结果。
    """
    try:
        return {"ok": True, "data": await asyncio.to_thread(
            snn_mod.snn_region.tool_status)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/snn/tools/explore")
async def snn_tools_explore(request: dict):
    """手动把一个字放进探索队列（调试/验证用）。

    body: {"char": "江"}
    队列里的字由后台 worker 串行处理（查字典 cost=0 → 账本 → 问老师 cost=1
    → 交叉验证 → 蒸馏）；结果轮询 GET /snn/tools 的 recent 字段。
    """
    try:
        ch = str((request or {}).get("char") or "").strip()
        if len(ch) != 1:
            return {"ok": False, "error": "char must be a single character"}
        # 运行时懒建（字典库加载）放工作线程；入队要在事件循环线程（起 worker）
        await asyncio.to_thread(snn_mod.snn_region._ensure_tool_runtime)
        return snn_mod.snn_region.submit_tool_explore(ch)
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/snn/train")
async def snn_train(request: dict):
    """手动训练 SNN（注入信号模式并学习）。

    支持传 payload 以训练金额/详情条件化决策：
        {"signal_type":"approval_pending","decision":"escalate","payload":{"amount":600000},"steps":50}
    """
    signal_type = request.get("signal_type", "user_request")
    decision = request.get("decision", "auto_approve")
    steps = int(request.get("steps", 10))
    urgency = int(request.get("urgency", 50))
    payload = request.get("payload", {})
    signal = NeuralSignal(type=signal_type, payload=payload, urgency=urgency)
    for _ in range(steps):
        await asyncio.to_thread(
            snn_mod.snn_region.train_from_feedback,
            signal=signal, correct_decision=decision, was_correct=True,
        )
    return {"ok": True, "steps": steps, "stats": snn_mod.snn_region.status()}


@router.post("/snn/lexeme_retrain")
async def snn_lexeme_retrain(request: dict):
    """手动触发一次「语块竞争 → 对比重训」（方向① B 的调试/补样本入口）。

    B 在生产里只在两种情况下触发：语块竞争闸门拒绝（p1<0.5 或 margin<0.2）
    或 cv_intent 冲突覆盖——实测稀有（301 次放电里 12 次拒绝，一轮复合句探针
    0 次）。这里提供一个不走推理路径的入口，直接把
    「概念 → 中继 → 目标语块槽」的对比反馈跑一遍，用于验证闭环 / 补样本。

    body:
        {"concept": "chitchat", "target": "你好", "rejected": ["再见"],
         "act": 1.0, "reason": "manual"}
    """
    concept = str(request.get("concept") or "chitchat").strip()
    target = str(request.get("target") or "").strip()
    if not target:
        return {"ok": False, "error": "target required"}
    if not target.startswith("lexeme:"):
        target = f"lexeme:{target}"
    rejected = request.get("rejected") or []
    if isinstance(rejected, str):
        rejected = [rejected]
    rejected = [r if str(r).startswith("lexeme:") else f"lexeme:{r}" for r in rejected if r]
    try:
        act = float(request.get("act", 1.0))
    except (TypeError, ValueError):
        act = 1.0
    signal = NeuralSignal(type="user_request",
                          payload={"_concept_vector": {concept: act}})
    try:
        res = await asyncio.to_thread(
            snn_mod.snn_region.train_lexeme_competition_feedback,
            signal, target, rejected, str(request.get("reason") or "manual"),
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    st = snn_mod.snn_region._stats
    return {
        "ok": True, "result": res,
        "retrain": {
            "calls": int(st.get("lexeme_retrain_calls", 0)),
            "edges": int(st.get("lexeme_retrain_edges", 0)),
            "weakened": int(st.get("lexeme_retrain_weakened", 0)),
            "last": st.get("lexeme_retrain_last"),
        },
    }


@router.get("/snn/connections")
async def snn_connections(limit: int = Query(0, ge=0, le=100000)):
    """列出连接（含权重和步长）。

    limit>0 时只取权重最高的前 N 条，避免全量序列化（生产 101898 条 ≈6.5MB）。
    limit=0（默认）= 全量，兼容旧调用方。
    """
    net = snn_mod.snn_region.snn
    connections = []
    for src in net.out_edges:
        for tgt, conn in net.out_edges[src].items():
            connections.append({
                "source": src, "target": tgt,
                "weight": round(conn.weight, 4),
                "step": conn.step,
                "delay": conn.step,  # 兼容旧前端字段
            })
    connections.sort(key=lambda e: (-e["weight"], e["source"], e["target"]))
    total = len(connections)
    if limit and limit > 0:
        connections = connections[:limit]
    return {"ok": True, "count": len(connections), "total": total,
            "connections": connections}


@router.get("/dev/status")
async def dev_status():
    """发育状态（增殖/突触探索/自发分簇可观测）。

    用户 2026-11-26 洞察：增殖分化的网络骨架形成。
    返回阶段/动态区神经元/内部边/分簇统计。
    """
    try:
        return {"ok": True, **snn_mod.snn_region.development_status()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/dev/hw")
async def dev_hw():
    """硬件算力绑定状态（方案 B：max_proliferate 动态绑定设备算力）。

    用户 2026-12-09：max_proliferate 不写死，绑定设备算力上限百分比（默认 70%）。
    返回当前硬件信息 / 算力上限 / 分配比例（用户可通过环境变量覆盖）。
    """
    try:
        return {"ok": True, **snn_mod.snn_region.dev_driver.hw_status()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/dev/hw")
async def dev_hw_set(req: Request):
    """运行时调整硬件算力分配比例（用户可控）。

    用户 2026-12-09：max_proliferate 绑定设备算力，百分比用户可控。
    Body: {"cpu_ratio": 0.7, "mem_ratio": 0.7}（缺省保留现有值）。
    调整后立即重算算力上限并热更新 max_proliferate。
    """
    try:
        body = await req.json()
        drv = snn_mod.snn_region.dev_driver
        if "cpu_ratio" in body:
            drv._hw_ratio_cpu = max(0.0, min(1.0, float(body["cpu_ratio"])))
        if "mem_ratio" in body:
            drv._hw_ratio_mem = max(0.0, min(1.0, float(body["mem_ratio"])))
        # 强制重算（忽略探测间隔，立即生效）
        cap = drv._sync_hw_cap(force=True)
        return {"ok": True, "hw_cap": cap, **drv.hw_status()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/dev/tick")
async def dev_tick():
    """手动触发一次发育循环（增殖→突触探索→自发分簇→修剪）。

    安全：只在动态区(40-199)生长，核心区(0-39)不动，
    不破坏现有 12/12 决策（test_eval_preserved 已验证）。
    """
    try:
        # 2026-12-29：发育循环实测 8.9s，同步执行会堵住整个事件循环，
        # 挪到工作线程（图访问由 snn_region._GRAPH_LOCK 串行化）。
        result = await asyncio.to_thread(snn_mod.snn_region.development_tick)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/dev/neurons")
async def dev_neurons():
    """发育区神经元列表（含类型/阈值/放电）。"""
    net = snn_mod.snn_region.snn
    neurons = []
    for nid in range(40, min(220, net.num_neurons)):
        if nid >= len(net.neurons):
            continue
        n = net.neurons[nid]
        if n.neuron_type.value == "unused":
            continue
        neurons.append({
            "id": nid, "type": n.neuron_type.value,
            "threshold": n.threshold, "fires": n.fire_count,
            "in_deg": len(net.in_edges.get(nid, {})),
            "out_deg": len(net.out_edges.get(nid, {})),
        })
    return {"ok": True, "count": len(neurons), "neurons": neurons}


# ─────────────────────────────────────────────────────────────
# 图谱布局 API — 供前端调用，返回 world 坐标
# 传入 nodes/links，服务端用 networkx 计算布局，返回 {id:[x,y]}
# 支持 spring（力导）/ circular / category 三种算法
# ─────────────────────────────────────────────────────────────

import math as _math

@router.post("/graph/layout")
async def graph_layout(request: dict):
    """计算图谱布局坐标。

    请求体:
        {
            "nodes": [{"id":"a"}, {"id":"b"}, ...],
            "links": [{"source":"a","target":"b"}, ...],
            "algorithm": "spring" | "circular" | "category",
            "categories": [{"id":"a","category":0}, ...],
            "seed": 42,
            "worldRadius": 800
        }
    返回:
        {"ok": true, "algorithm": "spring", "positions": {"a":[x,y], ...}}
    """
    try:
        nodes = request.get("nodes") or []
        links = request.get("links") or []
        algorithm = (request.get("algorithm") or "spring").lower()
        seed = int(request.get("seed", 42))
        world_radius = float(request.get("worldRadius", 800))
        categories = request.get("categories") or []

        node_ids = [n.get("id") for n in nodes if n.get("id")]
        seen = set()
        uniq_ids = []
        for nid in node_ids:
            if nid not in seen:
                seen.add(nid)
                uniq_ids.append(nid)

        if not uniq_ids:
            return {"ok": True, "algorithm": algorithm, "positions": {}}

        if algorithm == "category":
            positions = _layout_category(uniq_ids, categories, world_radius)
        elif algorithm == "circular":
            positions = _layout_circular(uniq_ids, world_radius)
        else:
            positions = _layout_spring(uniq_ids, links, seed, world_radius)

        return {"ok": True, "algorithm": algorithm, "positions": positions}
    except Exception as exc:  # noqa: BLE001
        logger.warning("graph_layout failed: %s", exc)
        return {"ok": False, "error": str(exc), "positions": {}}


def _layout_spring(node_ids: list, links: list, seed: int, world_radius: float) -> dict:
    """力导布局（Fruchterman-Reingold 变体）。"""
    import networkx as nx

    G = nx.Graph()
    G.add_nodes_from(node_ids)
    node_set = set(node_ids)
    for e in links:
        src = e.get("source")
        dst = e.get("target")
        if src and dst and src in node_set and dst in node_set and src != dst:
            if not G.has_edge(src, dst):
                G.add_edge(src, dst)

    pos = nx.spring_layout(G, k=2.0, iterations=80, seed=seed)

    xs = [p[0] for p in pos.values()]
    ys = [p[1] for p in pos.values()]
    if not xs:
        return {}
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    xr = (xmax - xmin) or 1.0
    yr = (ymax - ymin) or 1.0
    scale = world_radius * 2.0 / max(xr, yr)
    cx, cy = (xmin + xmax) / 2.0, (ymin + ymax) / 2.0

    out = {}
    for nid, (x, y) in pos.items():
        out[nid] = [round((x - cx) * scale, 2), round((y - cy) * scale, 2)]
    return out


def _layout_circular(node_ids: list, world_radius: float) -> dict:
    """环形布局，均匀分布在圆周上。"""
    n = len(node_ids)
    if n == 0:
        return {}
    out = {}
    for i, nid in enumerate(node_ids):
        angle = (i / n) * 2 * _math.pi - _math.pi / 2
        out[nid] = [
            round(_math.cos(angle) * world_radius * 0.85, 2),
            round(_math.sin(angle) * world_radius * 0.85, 2),
        ]
    return out


def _layout_category(node_ids: list, categories: list, world_radius: float) -> dict:
    """按 category 分组，组中心绕大圆分布，组内 golden-angle 螺旋。"""
    golden_angle = 2.399963229728653
    cat_of: dict = {c.get("id"): int(c.get("category", 0)) for c in categories if c.get("id")}

    groups: dict = {}
    for nid in node_ids:
        cat = cat_of.get(nid, 0)
        groups.setdefault(cat, []).append(nid)

    group_keys = sorted(groups.keys())
    gcount = len(group_keys)
    out = {}

    if gcount == 1:
        _fill_spiral(list(groups.values())[0], 0.0, 0.0, world_radius * 0.7, golden_angle, out)
        return out

    for gi, cat in enumerate(group_keys):
        angle = (gi / gcount) * 2 * _math.pi - _math.pi / 2
        gx = _math.cos(angle) * world_radius * 0.6
        gy = _math.sin(angle) * world_radius * 0.6
        _fill_spiral(groups[cat], gx, gy, world_radius * 0.35, golden_angle, out)

    return out


def _fill_spiral(nodes: list, cx: float, cy: float, radius: float,
                 golden_angle: float, out: dict) -> None:
    """黄金角螺旋排布（确定性，无随机）。"""
    n = len(nodes)
    if n == 0:
        return
    local_r = radius / (n ** 0.5)
    for i, nid in enumerate(nodes):
        a = i * golden_angle
        r = local_r * (i + 1) ** 0.5
        out[nid] = [round(cx + _math.cos(a) * r, 2), round(cy + _math.sin(a) * r, 2)]


# ── SNN-LLM-用户三方群聊（2026-12-10）────────────────────────
class GroupChatCreateRequest(BaseModel):
    session_id: Optional[str] = Field(None, description="会话 ID（无则创建）")


class GroupChatMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, description="用户发言")
    session_id: Optional[str] = Field(None, description="会话 ID（无则创建）")


@router.post("/chat/session")
async def group_chat_create(req: GroupChatCreateRequest = None):
    """创建群聊会话。"""
    from services.brain.group_chat import create_session
    req = req or GroupChatCreateRequest()
    session = create_session(req.session_id)
    return {"ok": True, "session": session}


@router.get("/chat/voice/{filename}")
async def group_chat_voice(filename: str):
    """SNN 表达语音（微信语音气泡播放源）。

    文件名白名单校验（只允许 snn_*.wav，防目录穿越）。
    """
    import os
    from fastapi.responses import FileResponse
    from fastapi import HTTPException
    if not filename.startswith("snn_") or not filename.endswith(".wav"):
        raise HTTPException(400, "无效语音文件")
    # 禁止路径穿越
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "无效语音文件")
    config_dir = os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data")
    fpath = os.path.join(config_dir, "snn_voice", filename)
    if not os.path.isfile(fpath):
        raise HTTPException(404, "语音文件不存在")
    return FileResponse(fpath, media_type="audio/wav")


@router.post("/chat/message")
async def group_chat_message(req: GroupChatMessageRequest):
    """用户发言 → SNN 表达 → LLM 回应 → 反馈回灌。返回一轮三方消息。"""
    from services.brain import reasoning as rsn
    from services.brain.group_chat import run_round
    result = await run_round(rsn.get_engine(), req.text, req.session_id)
    return {"ok": True, **result}


@router.get("/chat/history")
async def group_chat_history(session_id: str):
    """查看群聊会话历史。"""
    from services.brain.group_chat import get_session
    session = get_session(session_id)
    if session is None:
        raise HTTPException(404, f"会话不存在: {session_id}")
    return {"ok": True, "session": session}


@router.get("/chat/sessions")
async def group_chat_sessions():
    """列出所有群聊会话。"""
    from services.brain.group_chat import list_sessions
    return {"ok": True, "sessions": list_sessions()}
