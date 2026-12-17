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
import os
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("brain.group_chat")

# ── 会话存储（JSON 文件持久化，重启不丢） ─────────────────
# 生产数据落在 /app/config_data（= 宿主机 interface/data 挂载），
# 与 snn_network.json 等同目录。多路径候选兼容容器/宿主机。
_HERE = os.path.dirname(os.path.abspath(__file__))
_SESSIONS_CANDIDATE_DIRS = [
    os.environ.get("BRAIN_DATA_DIR", ""),   # 显式配置优先
    "/app/config_data",                      # 容器：宿主 interface/data 挂载点
    os.path.join(_HERE, "..", "..", "..", "data"),  # 宿主机 interface/data
    os.path.join(_HERE, "..", "..", "data"),         # 容器 /app/data
]
_SESSIONS_DIR = None
for _d in _SESSIONS_CANDIDATE_DIRS:
    if _d and os.path.isdir(os.path.abspath(_d)):
        _SESSIONS_DIR = os.path.abspath(_d)
        break
if _SESSIONS_DIR is None:
    _SESSIONS_DIR = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "data"))
_SESSIONS_PATH = os.path.join(_SESSIONS_DIR, "group_chat_sessions.json")

# 会话上限：保留最近 N 个，超限淘汰最旧（防文件无限膨胀）
_MAX_SESSIONS = 100

_sessions: Dict[str, Dict[str, Any]] = {}

# 会话 ID 唯一性：同毫秒并发可能撞时间戳，用递增计数器保底
_sid_counter = 0


def _load_sessions() -> None:
    """启动时从文件加载已持久化会话。"""
    global _sessions
    try:
        if os.path.exists(_SESSIONS_PATH):
            with open(_SESSIONS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _sessions = data
                logger.info("group_chat: loaded %d sessions from %s",
                            len(_sessions), _SESSIONS_PATH)
    except Exception as e:
        logger.warning("group_chat: sessions load failed (%s)", e)


def _save_sessions() -> None:
    """原子写（tmp + rename），避免写一半损坏。"""
    try:
        os.makedirs(_SESSIONS_DIR, exist_ok=True)
        tmp = _SESSIONS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_sessions, f, ensure_ascii=False, default=str)
        os.replace(tmp, _SESSIONS_PATH)
    except Exception as e:
        logger.warning("group_chat: sessions save failed (%s)", e)


def _trim_sessions() -> None:
    """保留最近 _MAX_SESSIONS 个会话（按 _created_ts 淘汰最旧）。"""
    if len(_sessions) <= _MAX_SESSIONS:
        return
    ordered = sorted(_sessions.keys(),
                     key=lambda sid: _sessions[sid].get("_created_ts", 0))
    for sid in ordered[:len(_sessions) - _MAX_SESSIONS]:
        _sessions.pop(sid, None)


# 启动加载一次
_load_sessions()


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def create_session(session_id: Optional[str] = None) -> Dict[str, Any]:
    """创建群聊会话。返回会话对象。"""
    global _sid_counter
    if session_id:
        sid = session_id
    else:
        _sid_counter += 1
        # 时间戳 + 计数器，确保唯一（同毫秒不撞）
        sid = f"group_{int(time.time() * 1000)}_{_sid_counter}"
    session = {
        "id": sid,
        "created_at": _now(),
        "_created_ts": int(time.time() * 1000),  # 毫秒精度，淘汰排序用
        "messages": [],  # [{sender, text, ts, meta}]
    }
    _sessions[sid] = session
    _save_sessions()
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


# SNN 主动追问（2026-12-10 方案①）
# 置信度低于此阈值 → SNN 主动说疑问语块（confused），触发 LLM 教学。
# 高置信度不追问：避免每轮都多一次 reason + LLM 调用（烧 token）。
_FOLLOWUP_CONF_THRESHOLD = 0.45


def _snn_voice_url(session_id: Optional[str], snn_state: Dict[str, Any],
                  reply_text: str,
                  acoustic_profile: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """SNN 表达方式 → 语音（微信语音气泡）。

    依据 SNN 自己放电决定的 expression_mode（text/voice/both/silent）
    决定是否合成语音：
      - voice / both → 合成 wav，返回可访问 URL
      - text / silent → 不发语音，返回 None

    合成失败不影响主链路（牙牙学语阶段 SNN 说不清没关系）。
    """
    mode = str(snn_state.get("expression_mode") or "both")
    if mode in ("text", "silent"):
        return None
    text = (reply_text or "").strip()
    # silent 已排除；voice/text 不发语音；其余（voice/both）才合成
    if mode not in ("voice", "both"):
        return None
    if not text:
        return None
    try:
        import os
        from services.brain.acoustic import synthesize_text, save_wav
        # 只合成可发音内容：去掉模板话术（非 SNN 真实表达）与标点
        if text.startswith("(SNN 暂时无法表达") or text.startswith("我判断这是"):
            return None
        pcm = synthesize_text(text, acoustic_profile=acoustic_profile)
        if not pcm:
            return None
        config_dir = os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data")
        voice_dir = os.path.join(config_dir, "snn_voice")
        os.makedirs(voice_dir, exist_ok=True)
        sid = (session_id or "anon").replace("/", "_")[:24]
        fname = f"snn_{sid}_{_now().replace(':', '').replace('-', '').replace(' ', '_')[:14]}_{os.urandom(2).hex()}.wav"
        fpath = os.path.join(voice_dir, fname)
        save_wav(pcm, fpath)
        return f"/api/v1/brain/chat/voice/{fname}"
    except Exception as e:
        logger.warning("group_chat: snn voice synth failed: %s", e)
        return None


def _say_contrast_profile(
    text: str, snn_profile: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """say 对比训练：SNN 表达文本的真实韵律 vs SNN 自己放电的声学参数。

    关键：say 生成同样文本的真实语音，提取其 F0/MFCC 分布。
    SNN 的放电 profile（音色槽/声调槽/语速）与 say 真实韵律的差距
    = 训练信号——SNN 向真实语音分布校准，而非手搓合成器的理想分布。

    Args:
        text: SNN 说的文本
        snn_profile: SNN 自己放电生成的声学参数

    Returns:
        {"say_profile": {...}, "gap": {...}, "snn_profile": {...}}
        say 不可用或文本为空时 None。
    """
    if not text or not text.strip():
        return None
    try:
        from services.brain import acoustic
        if not hasattr(acoustic, "compare_say_vs_synth"):
            return None
        report = acoustic.compare_say_vs_synth(text)
        if not report.get("is_available"):
            return None
        say_p = report["say"]
        synth_p = report["synth"]
        gap = report["gap"]
        out = {
            "say_profile": {
                "f0_mean": say_p["f0_mean"],
                "f0_min": say_p["f0_min"],
                "f0_max": say_p["f0_max"],
                "c1_min": say_p["c1_min"],
                "c1_max": say_p["c1_max"],
                # 停顿统计：say 真实停顿结构（节奏维度训练信号）
                "pause_long": say_p.get("pause_long", 0),
                "pause_max": say_p.get("pause_max", 0),
            },
            "synth_profile": {
                "f0_mean": synth_p["f0_mean"],
                "f0_min": synth_p["f0_min"],
                "f0_max": synth_p["f0_max"],
            },
            "gap": gap,
        }
        if snn_profile:
            out["snn_profile"] = snn_profile
        return out
    except Exception as e:
        logger.debug("group_chat say contrast failed: %s", e)
        return None


def _append(session: Dict[str, Any], sender: str, text: str,
            meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """追加一条消息并持久化。"""
    msg = {"sender": sender, "text": text, "ts": _now(), "meta": meta or {}}
    session["messages"].append(msg)
    _trim_sessions()
    _save_sessions()
    return msg


def _session_to_prompt(session: Dict[str, Any], max_turns: int = 12) -> str:
    """会话历史 → LLM prompt 文本（最近 max_turns 条）。"""
    msgs = session["messages"][-max_turns:]
    lines = []
    for m in msgs:
        name = {"user": "用户", "snn": "SNN", "llm": "LLM老师"}.get(m["sender"], m["sender"])
        lines.append(f"{name}: {m['text']}")
    return "\n".join(lines)


def _parse_intent_elements(llm_text: str) -> List[str]:
    """从 LLM 回复解析意图要素列表。

    LLM 在回复结尾输出 [SNN_INTENT:intent1+intent2+...]，
    拆解用户话里的意图要素（query_weather / city:北京 / location / time 等）。
    这些要素回灌给 SNN 强化概念通道——教它「理解」用户话里的信息，
    而不是规范它「该说什么语块」。

    返回: 意图要素名列表（去空、去重、保持顺序）。
    """
    import re
    m = re.search(r"\[SNN_INTENT:([^\]]+)\]", llm_text or "")
    if not m:
        return []
    raw = m.group(1)
    items: List[str] = []
    for part in re.split(r"[+,;]\s*", raw):
        name = part.strip().strip("`")
        if name and name not in items:
            items.append(name)
    return items


def _parse_snn_char(llm_text: str) -> Optional[str]:
    """从 LLM 回复解析 SNN 应学的目标汉字（[SNN_CHAR:字]）。

    LLM 老师判断 SNN 应学会表达某个具体汉字时输出，用于位编码训练
    （概念→位模式强化）。无标记返回 None。

    校验：仅接受单个 CJK 基本区汉字（与 bitcode 的位编码能力一致）。
    """
    import re
    m = re.search(r"\[SNN_CHAR:([^\]]+)\]", llm_text or "")
    if not m:
        return None
    ch = m.group(1).strip()
    if len(ch) != 1:
        return None
    if not (0x4E00 <= ord(ch) <= 0x9FFF):
        return None
    return ch


def _parse_snn_phrase(llm_text: str) -> Optional[str]:
    """从 LLM 回复解析 SNN 应学的目标语块（[SNN_PHRASE:正确语块]）。

    LLM 老师判断 SNN 此刻应学会表达某个完整语块时输出（如
    [SNN_PHRASE:北京今天多云转晴]），用于强化「意图概念→目标语块」路径。
    这是 MEMORY 记录的「LLM 建议正确语块回灌」架构增强——纯惩罚竞争
    （只回灌 SNN 实际说的对错）不足以让 SNN 切换到新候选槽位，必须由
    LLM 直接给出正确语块作为正样本强化。无标记返回 None。

    校验：非空、长度合理（≤32 字）、含中文。
    """
    import re
    m = re.search(r"\[SNN_PHRASE:([^\]]+)\]", llm_text or "")
    if not m:
        return None
    phrase = m.group(1).strip()
    if not phrase or len(phrase) > 32:
        return None
    if not any(0x4E00 <= ord(c) <= 0x9FFF for c in phrase):
        return None
    return phrase


def _build_llm_prompt(session: Dict[str, Any], user_text: str,
                      snn_text: str, snn_state: Dict[str, Any],
                      vision_context: str = "") -> str:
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
        + (f"{vision_context}\n\n" if vision_context else "")
        + "## 你的角色：教 SNN 理解意图，不是规范它的回答\n\n"
        "【重要】你不是在纠正 SNN 怎么说，而是在教它理解用户在说什么。\n"
        "SNN 会牙牙学语、会漏掉要点、会答非所问——这些都是成长过程，不要批评它。\n\n"
        "请回应：\n"
        "1. 拆解用户最新发言的【意图要素】——用户想问什么？关于什么？"
        "（如：天气、时间、地点北京、金额、流程等）\n"
        "2. 温和引导 SNN 关注它可能遗漏的意图要素"
        "（如：“用户提到了北京，你感受到这个地点了吗？”，"
        "而不是“你应该说北京今天多云转晴”）\n"
        "3. 结尾单独一行输出 [SNN_INTENT:意图要素1+意图要素2+...]，"
        "列出你拆解出的用户意图要素（如 query_weather+city:北京），"
        "用于回灌训练让 SNN 学会理解这些意图\n"
        "4. 若你判断 SNN 此刻应该学会表达某个具体汉字（而非整句语块），"
        "可在结尾单独一行输出 [SNN_CHAR:字]（如 [SNN_CHAR:水]），"
        "用于位编码训练让 SNN 学会用位模式表达这个字。此标记可选，"
        "通常只在 SNN 对某个字表现出兴趣或需求时给出\n"
        "5. 若你判断 SNN 此刻应学会表达某个完整语块（如用户问北京天气，"
        "SNN 只说了“今天多云转晴”漏掉地点，你希望它学会说“北京今天多云转晴”），"
        "可在结尾单独一行输出 [SNN_PHRASE:正确语块]（如 [SNN_PHRASE:北京今天多云转晴]），"
        "用于强化「意图概念→目标语块」路径。此标记可选，引导为主，"
        "仅在 SNN 表达已接近但缺关键要素、且你确信应引导它补全时给出\n\n"
        "语气要求：温和、有耐心、多引导。像老师陪牙牙学语的孩子慢慢说，"
        "不要直接给标准答案，而是帮它自己感受到用户在问什么。"
    )


async def _snn_express(engine, text: str, concepts: Dict[str, float],
                      source: str = "group_chat") -> Tuple[Any, str, Optional[str], Dict[str, Any]]:
    """SNN 表达：构造信号 → reason() → 取 lexeme 回复。

    2026-12-10 方案①（SNN 主动追问）抽出复用：主表达与追问语块
    共用同一套提取逻辑。

    Returns: (result, text, lexeme_id, state)
    """
    from models.brain import NeuralSignal

    signal = NeuralSignal(
        # 2026-12-14：群聊是闲聊/对话，用 type="chat" → _classify_signal 返回
        # CHITCHAT → v2 的 chitchat 分支强制关断推理层 LLM + 激活 SNN（3000ms），
        # SNN 成为唯一表达来源。此前用 "user_request" → BUSINESS → 走业务全
        # 脑区路径（LLM 参与后又被 _snn_express 丢弃，浪费一次 LLM 调用且
        # 语义错位）。LLM 老师通道不受影响（run_round 独立调 _call_llm）。
        type="chat",
        modality="text",
        payload={"text": text, "question": text,
                 "_concept_vector": concepts},
        source=source,
        urgency=50,
    )
    result = await engine.reason(signal, [], None)

    # 取 SNN 表达：只有带 params.lexeme_id 的 chat_reply 才是 SNN 真正的
    # "说话"（= lexeme 语块，_attach_lexeme_reply 产出）。
    # 2026-12-14 用户截图为证：LLM 脑区（reasoning.py）也产 chat_reply，
    # 但 params 无 lexeme_id（仅 reply_text/reason）——若不加校验，SNN 没
    # 选中语块时会拿走 LLM 的流畅文本冒充 SNN 表达，造成"SNN 突然流利"
    # 的假象，且反馈回灌的是 LLM 的话（训练信号失真）。
    reply = None
    lexeme_id = None
    bit_char = None
    expr_mode = "both"
    acoustic_profile: Optional[Dict[str, Any]] = None
    for act in (getattr(result, "actions", None) or []):
        if str(getattr(act, "type", "")) == "chat_reply":
            a_params = getattr(act, "params", None) or {}
            # 表达方式：SNN 自己放电决定（text/voice/both/silent）。
            # 未决定时默认 both（发育式：先探索，不急于收敛）。
            expr_mode = a_params.get("expression_mode") or "both"
            # 2026-12-15：神经音频流——SNN 放电率 → 声学参数。
            # SNN 放电音色槽（1080-1087）/声调槽（1060-1063）的频率
            # 映射到 F0/共振峰/语速，让 SNN「自己的放电」驱动发声，
            # 而非规则合成器查固定表读字。
            acoustic_profile = a_params.get("acoustic_profile") or None
            # 只认带 lexeme_id 的（SNN 语块）；LLM 脑区产的 chat_reply 无
            # lexeme_id，跳过（不冒充 SNN 表达）。
            if a_params.get("lexeme_id"):
                reply = a_params.get("reply_text") or str(getattr(act, "reason", "") or "")
                lexeme_id = a_params.get("lexeme_id")
                break
            # 位编码表达（bitcode=True）：SNN 真正产出的字素，lexeme_id=None
            # 但这是 SNN 自己的表达（非 LLM 冒充）。2026-12-14 修复：
            # 此前只认 lexeme_id 导致 bitcode 回复被丢 → 牙牙学语模板。
            if a_params.get("bitcode") or (getattr(act, "reason", "") and a_params.get("bit_char")):
                reply = a_params.get("reply_text") or a_params.get("bit_char") or str(getattr(act, "reason", "") or "")
                bit_char = a_params.get("bit_char") or str(getattr(act, "reason", "") or "")
                break
    if not reply:
        # 无 SNN 语块：牙牙学语。用决策名表达（真实暴露 SNN 不会说/没拿稳），
        # 不拿 LLM 文本冒充。注意 decision 是结果决策名，非 LLM 生成。
        decision = getattr(result, "decision", None) or "unknown"
        conf = getattr(result, "confidence", 0.0)
        reply = f"我判断这是【{decision}】（置信度 {conf:.2f}）"

    state = {
        "decision": getattr(result, "decision", None),
        "confidence": getattr(result, "confidence", 0.0),
        "reasoning": getattr(result, "reasoning", None),
        "expression_mode": expr_mode,
        # 2026-12-15：神经音频流——SNN 放电率的声学参数，供语音合成使用
        "acoustic_profile": acoustic_profile,
    }
    if bit_char:
        state["bit_char"] = bit_char
    return result, reply, lexeme_id, state


def _snn_uncertain(result: Any, lexeme_id: Optional[str],
                   state: Dict[str, Any]) -> bool:
    """SNN 本轮表达是否不确定（应主动追问）。

    判据（任一命中）：
    - 置信度低（< 0.45）：多个输出竞争，SNN 没拿稳
    - 无 lexeme 语块：SNN 没找到能表达的话（牙牙学语的"我不会说"）

    高置信度 + 有语块 = SNN 认为自己懂了，不追问（避免无限循环烧 token）。
    """
    conf = float(state.get("confidence") or 0.0)
    if conf and conf < _FOLLOWUP_CONF_THRESHOLD:
        return True
    # 位编码表达（bit_char）也算 SNN 真的说了话（字素），不判不确定
    if not lexeme_id and not state.get("bit_char"):
        # 没选中任何语块 = 表达失败（牙牙学语）
        # 但要排除“本来就不该有语块”的情况（reason 本身失败已在外层捕获）
        return True
    return False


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
    from services.brain import reasoning as rsn

    snn_text = ""
    snn_lexeme_id = None
    snn_state: Dict[str, Any] = {}
    followup = False
    try:
        # 概念向量注入（2026-12-10）：群聊信号此前未注入 _concept_vector，
        # SNN 对「今天天气怎么样」只能回通用 query 语块「我来查查这个」，
        # 而非 query_weather 预置候选「今天天气怎么样」——意图子类型永远
        # 无法激活，语义域塑造无法进行。用 _text_to_concepts 从用户文本
        # 生成概念向量（与 /brain/ask 路径一致），让 SNN 看到 query_weather
        # 等子意图概念，才能学会「天气→查天气应用」而非「打招呼」。
        from services.brain.cognitive_coder import _text_to_concepts
        cv = _text_to_concepts(user_text)
        result, snn_text, snn_lexeme_id, snn_state = await _snn_express(
            engine, user_text, cv)
        # 方案①：SNN 主动追问。低置信度/无语块 → SNN 不确定 →
        # 注入 confused 概念，SNN 自己选一句疑问语块（如「什么意思呀」）。
        # 这样 SNN 表达出「我不懂」，LLM 在疑问下教学而非在猜测下纠正。
        if _snn_uncertain(result, snn_lexeme_id, snn_state):
            fu_cv = dict(cv)
            fu_cv["confused"] = max(fu_cv.get("confused", 0.0), 0.9)
            fu_result, fu_text, fu_lexeme_id, fu_state = await _snn_express(
                engine, user_text, fu_cv, source="group_chat_followup")
            if fu_text and (fu_lexeme_id or fu_state.get("bit_char")) and "我判断这是" not in fu_text:
                # SNN 成功说出疑问语块 → 追加为追问表达
                followup = True
                snn_text = fu_text
                snn_lexeme_id = fu_lexeme_id
                snn_state = fu_state
                snn_state["followup"] = True
                snn_state["base_confidence"] = float(snn_state.get("confidence") or 0.0)
    except Exception as e:
        logger.warning("group_chat SNN reason failed: %s", e)
        snn_text = f"(SNN 暂时无法表达：{e})"

    # SNN 表达 → 语音（若 SNN 自己选择发语音）
    voice_url = _snn_voice_url(session["id"], snn_state, snn_text,
                                snn_state.get("acoustic_profile"))
    if voice_url:
        snn_state["voice_url"] = voice_url
    # 2026-12-15：say 对比训练——真实韵律 vs SNN 放电声学参数。
    # say 只作对比训练的正样本（真实韵律目标），不替代表达侧合成。
    # gap 作为反馈信号，校准 SNN 感知层向真实语音分布收敛。
    _say_cmp = _say_contrast_profile(
        snn_text, snn_state.get("acoustic_profile"))
    if _say_cmp:
        snn_state["say_contrast"] = _say_cmp
    _append(session, "snn", snn_text,
            meta={"lexeme_id": snn_lexeme_id, "state": snn_state,
                  "followup": followup, "voice_url": voice_url})

    # 3. LLM 老师回应（评判+对话）
    llm_text = ""
    verdict = None
    intent_elements: List[str] = []
    try:
        # 真实网图视觉先验注入（2026-12-17）：LLM 老师用真实世界视觉知识引导 SNN
        try:
            from services.brain.web_image_collector import WebImageCollector
            _vc = WebImageCollector()
            vision_ctx = _vc.build_llm_vision_context(max_images=10)
        except Exception:
            vision_ctx = ""
        prompt = _build_llm_prompt(session, user_text, snn_text, snn_state,
                                   vision_context=vision_ctx)
        llm_text = await engine._call_llm(prompt, timeout=45.0)
        # 解析 verdict（保留兼容：LLM 仍可输出 correct/wrong，但已非主判据）
        if "[SNN_VERDICT:correct]" in llm_text:
            verdict = True
        elif "[SNN_VERDICT:wrong]" in llm_text:
            verdict = False
        # 解析意图要素（用户 2026-12-10 裁定：LLM 教 SNN 理解意图）
        intent_elements = _parse_intent_elements(llm_text)
    except Exception as e:
        logger.warning("group_chat LLM failed: %s", e)
        llm_text = f"(LLM 老师暂时无法回应：{e})"

    _append(session, "llm", llm_text, meta={"verdict": verdict, "intent_elements": intent_elements})

    # 4. 反馈回灌：LLM 拆解的意图要素 → 强化概念通道（教 SNN 理解意图）
    #    （2026-12-10 用户裁定：LLM 教 SNN 理解文字含义和意图，引导为主，
    #     不规范 SNN 的回答。反馈不再强化 SNN 实际说的语块对错，而是把 LLM
    #     拆解出的意图要素回灌到概念通道——SNN 学会「感知用户话里的意图」，
    #     而不是「复述标准答案」）
    #
    #    位编码训练（[SNN_CHAR]）独立于 snn_lexeme_id：位编码说字时
    #    lexeme_id=None，若包在 if snn_lexeme_id 里会被跳过 → [SNN_CHAR]
    #    从不生效。故位编码训练用独立守卫（intent_elements 或 SNN_CHAR）。
    #    语块引导（[SNN_PHRASE]）同理由 LLM 主动给出，独立于 SNN 实际表达。
    _target_phrase = _parse_snn_phrase(llm_text)
    _snn_bit_char = snn_state.get("bit_char")
    if (snn_lexeme_id or _snn_bit_char or _parse_snn_char(llm_text) or _target_phrase) and intent_elements:
        try:
            from services.brain import snn_region as snn_mod
            region = snn_mod.snn_region
            if region is not None:
                # 重建信号（_snn_express 内已构造，此处复用同样概念向量）
                from models.brain import NeuralSignal
                from services.brain.cognitive_coder import _text_to_concepts
                sig_cv = _text_to_concepts(user_text)
                # 追问场景：补上 confused（SNN 本轮表达的是疑问语块）
                if followup:
                    sig_cv["confused"] = max(sig_cv.get("confused", 0.0), 0.9)
                # 把 LLM 拆解的意图要素合并进信号概念向量（教 SNN 理解这些意图）
                for elem in intent_elements:
                    sig_cv[elem] = max(sig_cv.get(elem, 0.0), 0.75)
                # 与 _snn_express 一致用 type="chat"：SNN 经 chitchat 路径
                # 表达，反馈也强化同一条分类路径（否则 SNN 学到的是 business
                # 路径下的语块，与实际推理路径错位）。
                signal = NeuralSignal(
                    type="chat", modality="text",
                    payload={"text": user_text, "question": user_text,
                             "_concept_vector": sig_cv},
                    source="group_chat", urgency=50,
                )
                # 强化「意图概念 → SNN 实际表达语块」路径。
                # was_correct=True：意图要素是 LLM 拆解的，SNN 应学会感知它们。
                if snn_lexeme_id:
                    fb = region.train_from_feedback(
                        signal=signal, correct_decision=snn_lexeme_id,
                        was_correct=True, eta=0.02)
                    logger.info("group_chat intent feedback: %s", fb)

                # ── say 对比校准（2026-12-15）：真实韵律 vs SNN 放电声学 ──
                # say 生成 SNN 所说文本的真实语音（真实韵律），与 SNN 自己
                # 放电的声学参数对比。gap 作训练信号，校准 SNN 声调槽/音色槽
                # 放电向真实语音分布收敛（感知-表达对齐）。
                # say 只作对比训练正样本，不替代表达侧合成。
                _say_cmp = snn_state.get("say_contrast")
                if _say_cmp:
                    try:
                        ac = region.train_acoustic_calibration(
                            signal=signal, say_contrast=_say_cmp)
                        logger.info("group_chat say calibration: %s", ac)
                    except Exception as ace:
                        logger.warning(
                            "group_chat say calibration failed: %s", ace)

                # ── 语块引导（[SNN_PHRASE]）：LLM 教 SNN 说正确语块 ──
                # MEMORY 记录的「LLM 建议正确语块回灌」架构增强。
                # 纯惩罚竞争（只回灌 SNN 实际说的对错）不足以让 SNN 切换到
                # 新候选槽位——新槽无权重，惩罚不改写 SNN 的选择。LLM 直接
                # 给出正确语块作为正样本，强化「意图概念→目标语块」路径。
                # _ensure_dynamic_output_slot 会自动注册未存在的语块槽。
                if _target_phrase:
                    try:
                        phrase_id = f"lexeme:{_target_phrase}"
                        # 确保语块已注册（register 幂等；未注册则创建）
                        if region.lexeme is not None:
                            region.lexeme.register(_target_phrase, source="llm_phrase")
                        fb = region.train_from_feedback(
                            signal=signal, correct_decision=phrase_id,
                            was_correct=True, eta=0.03)
                        logger.info("group_chat phrase feedback: %s", fb)
                    except Exception as pe:
                        logger.warning("group_chat phrase train failed: %s", pe)

                # ── 位编码训练接入（A 方案）：LLM 教 SNN 说字 ──
                # LLM 输出 [SNN_CHAR:字] → 强化**实际激活的语义域**→位模式。
                # 关键：SNN 说字来自语义域位组（非 LLM 伪概念），
                # 训到 LLM 伪概念（query_character）推理时不激活，无效。
                # 必须训到 SNN 本轮实际激活的语义域（如 rad:水 域 494），
                # 才能纠正「河」→「水」。
                try:
                    target_char = _parse_snn_char(llm_text)
                    if target_char:
                        from services.brain import bitcode as bc
                        # 重新编码当前文本，刷新语义域激活状态。
                        # 关键：只训「实际发声的那个域」（dom_nids[0]，最高特异性，
                        # 即推理时注入并解码出语的域），而非全部激活域。
                        #   _encode_signal 返回的 neurons 含字源结构 nid
                        #   （rad:/sheng:，490-497）与语义域 nid 数值空间重叠；
                        #   且 active_domains 对「海」返回 [497(sheng:每),
                        #   494(rad:水), 516] 多个真域——全训会让 rad:水 域
                        #   494（江域）被「海」污染（实测 494/496 位组被训成海）。
                        # _last_active_domains 是 active_domains 的排序结果
                        # （只含真语义域 nid），取首个即发声域。
                        region._encode_signal(signal)
                        active_doms = list(
                            getattr(region, "_last_active_domains", None) or [])
                        dom_nids = active_doms[:1]
                        if not dom_nids:
                            # 无激活域：回退语义域 learner 的激活列表首个
                            sd = getattr(region, "_semantic_domain", None)
                            if sd is not None:
                                dom_nids = (sd.active_domains(
                                    region._encode_signal(signal)) or [])[:1]
                        # 对每个激活域训练目标字（域学会说该字）
                        trained = []
                        for dnid in dom_nids:
                            try:
                                r = bc.train_domain_char(
                                    region, dnid, target_char,
                                    epochs=20,
                                    t_start=int(time.time() * 1000))
                                if r.get("ok"):
                                    trained.append({"domain": dnid, **r})
                            except Exception as de:
                                logger.warning(
                                    "group_chat bitcode domain train fail %s: %s",
                                    dnid, de)
                        logger.info("group_chat bitcode training: %s", trained)
                        # 持久化位组（train_domain_char 新建位组，需保存）
                        if trained:
                            try:
                                region.save()
                            except Exception as se:
                                logger.warning(
                                    "group_chat bitcode save failed: %s", se)
                except Exception as be:
                    logger.warning("group_chat bitcode train failed: %s", be)
        except Exception as e:
            logger.warning("group_chat feedback failed: %s", e)

    return {
        "session_id": session["id"],
        "messages": session["messages"][-3:],
        "snn_verdict": verdict,
        "intent_elements": intent_elements,
        "target_phrase": _target_phrase,
        "followup": followup,
    }
