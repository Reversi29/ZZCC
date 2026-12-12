"""models/brain.py — 类脑 AI 数据模型

定义 NeuralSignal（感知信号）、CognitionResult（认知结果）、Action（行动）等核心数据结构。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional


def _uuid() -> str:
    return uuid.uuid4().hex


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ── 行动 ──
@dataclass
class Action:
    """类脑系统的行动指令。

    通过 ActionExecutor 统一执行，所有行动可审计。
    """
    type: str                              # approve / reject / escalate / create_document / send_notification / trigger_flow / ...
    params: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""                       # 为什么执行此行动
    priority: int = 5                      # 1-10

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type,
            "params": self.params,
            "reason": self.reason,
            "priority": self.priority,
        }


# ── 模态轴（正交于语义轴 type）─────────────────────
# 感知通道类型。与语义类型正交：模态决定“怎么感知”，语义决定“是什么事”。
MODALITY_TEXT = "text_stream"            # 文本流：token 序列，时间步=token 或句窗
MODALITY_AUDIO = "audio_stream"          # 音频流：音频窗，时间步=帧窗
MODALITY_VIDEO = "video_stream"          # 视频流：帧序列，时间步=帧
MODALITY_EVENT = "structured_event"      # 结构化事件（默认，与现有行为一致）

MODALITIES = (MODALITY_TEXT, MODALITY_AUDIO, MODALITY_VIDEO, MODALITY_EVENT)

# 各模态默认时间步跨度（秒）。三流帧映射 SNN step 时使用。
# 视频帧率最高（step 密），文本最疏（step 稀），与神经系统的感官时频一致。
MODALITY_TIMESTEP = {
    MODALITY_VIDEO: 0.1,      # 10 fps 帧率
    MODALITY_AUDIO: 0.03,     # ~33ms 音频窗
    MODALITY_TEXT: 0.5,       # 半秒句窗
    MODALITY_EVENT: 1.0,      # 事件驱动，非流式
}


def infer_modality(payload: Optional[Dict[str, Any]] = None,
                   context: Optional[Dict[str, Any]] = None) -> str:
    """从 payload/context 推断信号模态。

    优先级：context["modality"]（显式声明）> payload 类型特征 > 默认结构化事件。
    模态轴供感知层调度时间步，不干扰语义决策（模态缺失即回退结构化事件）。
    """
    explicit = (context or {}).get("modality")
    if explicit in MODALITIES:
        return explicit
    p = payload or {}
    # 音频专属键优先：audio/audio_url/speech/wav 是无歧义音频信号。
    # 必须排在 frames/video/image 之前——frames 是通用帧容器
    # （视频帧/音频窗都用），排在前面会把 frames 键的音频 payload
    # 误判 video（致声学特征全丢）。2026-12-12 帧级时序注入发现此缺口。
    if p.get("audio") or p.get("audio_url") or p.get("speech") or p.get("wav"):
        return MODALITY_AUDIO
    if p.get("frames") or p.get("frame") or p.get("video") or p.get("image"):
        return MODALITY_VIDEO
    # 纯文本：只有自然语言字段、无业务金额/审批语义时归文本流
    if p.get("text") or p.get("question") or p.get("message"):
        return MODALITY_TEXT
    return MODALITY_EVENT


# ── 感知信号 ──
@dataclass
class NeuralSignal:
    """感知层输入信号——类脑系统的统一输入单元。

    正交双轴：
    - **语义轴** `type`：业务事件语义（expense / approval_pending / ...）
    - **模态轴** `modality`：感知通道类型（text_stream / audio_stream / video_stream / structured_event）

    两轴正交而非压平：
    - 同一语义可多模态（报销 = 文本流 / 语音流 / 视频流，语义均 expense）
    - 同一模态可多语义（文本流可承载 query / chitchat / user_request）
    - 三流帧（视频帧 / 音频窗 / 文本 token）天然映射 SNN 时间步 step，
      模态轴供感知层做时间步调度与跨模态对齐
    """
    type: str                              # 语义轴：approval_pending / threshold_breach / plugin_event / ...
    modality: str = "structured_event"     # 模态轴：text_stream / audio_stream / video_stream / structured_event
    payload: Dict[str, Any] = field(default_factory=dict)
    source: str = "manual"                 # api_call / event_bus / webhook / cron / manual
    urgency: int = 50                      # 0-100，影响注意力分配
    context: Dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=_uuid)
    created_at: str = field(default_factory=_now_iso)
    processed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "modality": self.modality,
            "payload": self.payload,
            "source": self.source,
            "urgency": self.urgency,
            "context": self.context,
            "created_at": self.created_at,
            "processed": self.processed,
        }


# ── 认知结果 ──
@dataclass
class CognitionResult:
    """推理引擎输出——类脑系统的核心决策。"""
    reasoning_level: int                   # 1=规则 / 2=统计 / 3=LLM
    confidence: float                      # 0.0-1.0
    decision: str                          # auto_approve / reject / escalate / flag / need_info / no_action
    reasoning: str                         # 推理过程说明
    signal_id: str = ""                    # 由 reason() 方法在返回前注入
    actions: List[Action] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)
    memory_updates: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "reasoning_level": self.reasoning_level,
            "confidence": self.confidence,
            "decision": self.decision,
            "reasoning": self.reasoning,
            "actions": [a.to_dict() for a in self.actions],
            "risks": self.risks,
            "memory_updates": self.memory_updates,
            "created_at": self.created_at,
        }


# ── 规则定义 ──
@dataclass
class BrainRule:
    """L1 规则引擎的规则。

    condition 是 Callable[[dict, dict], bool]：
      - 第一个参数 signal.payload
      - 第二个参数 signal.context
    """
    id: str
    module: str                            # procurement / expense / hr / ...
    condition: Any                         # Callable[[dict, dict], bool]
    action: str                            # approve / reject / escalate / flag / need_info
    confidence: float = 0.8
    description: str = ""
    enabled: bool = True

    def matches(self, payload: Dict[str, Any], context: Dict[str, Any]) -> bool:
        try:
            return bool(self.condition(payload, context))
        except Exception:
            return False


# ── 记忆条目 ──
@dataclass
class MemoryEntry:
    """长期记忆条目。"""
    type: str                              # pattern / rule / feedback / lesson / preference
    module: str                            # procurement / expense / ...
    key: str
    value: Dict[str, Any]
    confidence: float = 0.5
    hit_count: int = 0
    miss_count: int = 0
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type,
            "module": self.module,
            "key": self.key,
            "value": self.value,
            "confidence": self.confidence,
            "hit_count": self.hit_count,
            "miss_count": self.miss_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
