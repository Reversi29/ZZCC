"""services/brain/perception.py — Layer 1: 感知层

从原始输入提取特征向量，不预设语义标签。

核心原则：
- 感知层只提取特征，不判断语义（不做 type/urgency/amount 的人工编码）
- 输出 PerceptionResult（多通道特征向量），供感受层使用
- 当前用规则提取（Phase 1），后续可替换为 embedding

通道定义：
- lexical: 词汇通道（token 频次/稀有度）
- sentiment: 情感通道（极性/唤醒度）
- formality: 正式度通道（语言风格/紧急标记）
- numeric: 数值通道（数字/货币特征）
- structure: 结构通道（句长/疑问/组织）
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# 模态轴常量与推断（与感知层解耦，避免循环依赖：models.brain 不 import perception）
from models.brain import MODALITIES, MODALITY_TIMESTEP, infer_modality

# 流模态：走逐帧感知；静态/事件：走抽帧。
# 三流（text/audio/video）是时间序列，静态字符串/图像是流的切片（单帧）。
_STREAM_MODALITIES = {"text_stream", "audio_stream", "video_stream"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ── 通道定义 ──
@dataclass(frozen=True)
class ChannelDef:
    """感知通道定义。"""
    name: str
    dim: int
    desc: str = ""


# 通道配置（每个通道的维度数决定输入神经元数量）
CHANNELS: Dict[str, ChannelDef] = {
    "lexical": ChannelDef("lexical", 8, "token_freq_buckets, rare_word_ratio, avg_word_len, unique_ratio"),
    "sentiment": ChannelDef("sentiment", 6, "pos_polarity, neg_polarity, arousal, dominance, uncertainty"),
    "formality": ChannelDef("formality", 4, "formality_score, politeness, urgency_markers, imperative"),
    "numeric": ChannelDef("numeric", 6, "has_number, number_magnitude, currency_present, count_numbers"),
    "structure": ChannelDef("structure", 4, "sentence_count, avg_sentence_len, has_question, has_exclamation"),
}


# 情感词典（Phase 1 用规则，后续可替换为 embedding）
POSITIVE_WORDS = {
    "通过", "批准", "同意", "确认", "完成", "成功", "顺利", "正常", "好", "可", "ok", "approved",
    "支持", "欢迎", "感谢", "感谢", "nice", "good", "great", "fine", "yes",
}
NEGATIVE_WORDS = {
    "拒绝", "驳回", "失败", "错误", "异常", "风险", "高", "违规", "超过", "超标", "严重",
    "危险", "紧急", "urgent", "risk", "error", "failed", "violation", "breach",
    "reject", "deny", "alert", "危险", "问题", "缺失", "缺少", "不", "无",
}
UNCERTAIN_WORDS = {
    "可能", "或许", "大概", "估计", "不确定", "待定", "unknown", "maybe",
    "不确定", "pending", "likely", "consider",
}
URGENCY_MARKERS = {
    "紧急", "马上", "立即", "立刻", "尽快", "加急", "urgent", "asap", "now", "immediately",
    "高", "风险", "违规", "紧急", "马上", "立刻", "尽快", "加急", "urgent", "asap",
}
FORMAL_WORDS = {
    "审批", "申请", "采购", "报销", "合同", "部门", "预算", "费用", "金额", "供应商",
    "approval", "purchase", "expense", "contract", "budget", "request",
}
IMPERATIVE_PATTERNS = [
    r"^(请|帮我|麻烦|请帮我|请协助|需要|我要)",
    r"^(approve|reject|escalate|please|help|need|i want)",
]


# ── 感知结果 ──
@dataclass
class PerceptionResult:
    """感知层的输出：多通道特征向量。

    不预设语义标签，只包含从原始输入提取的统计特征。
    """
    features: Dict[str, List[float]] = field(default_factory=dict)
    channels: List[str] = field(default_factory=list)
    raw_text: str = ""
    text_length: int = 0
    token_count: int = 0
    perceived_at: str = field(default_factory=_now_iso)
    # 模态轴：三流帧映射 SNN 时间步时用的步长（秒）。
    # 视频帧最密（step 多）、文本最疏（step 少），与感官时频一致。
    # 默认 None 表示未指定流式时间步（结构化事件）。
    timestep: Optional[float] = None
    modality: str = "structured_event"

    def to_flat_vector(self) -> List[float]:
        """展平为向量，供 SNN 输入。"""
        flat: List[float] = []
        for ch_name, ch_def in CHANNELS.items():
            flat.extend(self.features.get(ch_name, [0.0] * ch_def.dim))
        return flat

    def neuron_count(self) -> int:
        """感知输入神经元总数。"""
        return sum(ch.dim for ch in CHANNELS.values())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "features": self.features,
            "channels": self.channels,
            "raw_text": self.raw_text[:200],
            "text_length": self.text_length,
            "token_count": self.token_count,
            "perceived_at": self.perceived_at,
            "modality": self.modality,
            "timestep": self.timestep,
        }


# ── 工具函数 ──
def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _clip01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _bucket(value: float, buckets: int = 8, lo: float = 0.0, hi: float = 1.0) -> List[float]:
    """将连续值分桶为 one-hot 向量。"""
    out = [0.0] * buckets
    if hi <= lo:
        return out
    idx = int((_clip01((value - lo) / (hi - lo))) * (buckets - 1))
    out[idx] = 1.0
    return out


# ── 感知通道 ──
class TextPerceptionChannel:
    """文本感知：从原始文本提取多通道特征向量。

    不做人工编码（不判断 type/urgency/amount），
    只提取统计和结构特征，让下游学习如何解释。
    """

    def perceive(self, raw_text: str) -> PerceptionResult:
        """从原始文本提取特征向量。"""
        text = (raw_text or "").strip()
        if not text:
            return PerceptionResult(
                features={ch.name: [0.0] * ch.dim for ch in CHANNELS.values()},
                channels=list(CHANNELS.keys()),
                raw_text="",
                text_length=0,
                token_count=0,
            )

        tokens = re.findall(r"[\w\u4e00-\u9fff]+", text.lower())
        # 中文分词：含中文的 token 拆为字符级（避免长串淹没关键词）
        # 同时生成 bigram（双字组合）用于双字词匹配
        char_tokens: List[str] = []
        bigram_tokens: List[str] = []
        for t in tokens:
            if re.search(r"[\u4e00-\u9fff]", t):
                segs = re.findall(r"[\u4e00-\u9fff]+|[0-9]+", t)
                for seg in segs:
                    if re.match(r"^[\u4e00-\u9fff]+$", seg):
                        chars = list(seg)
                        char_tokens.extend(chars)
                        # bigram：相邻两字组合
                        for i in range(len(chars) - 1):
                            bigram_tokens.append(chars[i] + chars[i + 1])
                    else:
                        char_tokens.append(seg)
            else:
                char_tokens.append(t)
        # 关键词匹配用：字符 + bigram 联合（提高双字词召回）
        match_tokens = char_tokens + bigram_tokens
        token_count = len(char_tokens) if char_tokens else 0
        text_length = len(text)

        features: Dict[str, List[float]] = {}

        # ── lexical 通道（8 维） ──
        unique_ratio = len(set(tokens)) / token_count if token_count else 0.0
        avg_word_len = sum(len(t) for t in tokens) / token_count if token_count else 0.0
        features["lexical"] = [
            *([0.0] * 8),
        ]
        # token 频次分桶（按出现频率）
        freq_counts = [0.0] * 8
        if tokens:
            from collections import Counter
            freq = Counter(tokens)
            total = token_count
            # 按频次从低到高排序，分 8 桶
            sorted_tokens = sorted(freq.items(), key=lambda x: x[1])
            for i, (_, cnt) in enumerate(sorted_tokens):
                bucket = int(i * 8 / len(sorted_tokens)) if sorted_tokens else 0
                freq_counts[min(bucket, 7)] = _clip01(cnt / total)
        features["lexical"] = freq_counts

        # ── sentiment 通道（6 维） ──
        # 用 match_tokens（字符+bigram）提高双字词召回
        pos_hits = sum(1 for t in match_tokens if t in POSITIVE_WORDS)
        neg_hits = sum(1 for t in match_tokens if t in NEGATIVE_WORDS)
        unc_hits = sum(1 for t in match_tokens if t in UNCERTAIN_WORDS)
        match_count = max(1, len(match_tokens))
        # neg/pos 命中时设基准（不被 match_count 稀释），提高感受层区分度
        pos_score = 0.4 if pos_hits > 0 else 0.0
        neg_score = 0.4 if neg_hits > 0 else 0.0
        unc_score = 0.3 if unc_hits > 0 else 0.0
        features["sentiment"] = [
            _clip01(pos_score),
            _clip01(neg_score),
            _clip01((pos_score + neg_score) / 2.0),  # arousal
            _clip01((pos_score - neg_score) / 2.0),   # dominance
            _clip01(unc_score),
            _clip01(0.0),
        ]

        # ── formality 通道（4 维） ──
        formal_hits = sum(1 for t in match_tokens if t in FORMAL_WORDS)
        urgency_hits = sum(1 for t in match_tokens if t in URGENCY_MARKERS)
        is_imperative = any(re.match(p, text.lower()) for p in IMPERATIVE_PATTERNS)
        # urgency_markers 命中时设基准 0.4（不被 match_count 稀释），
        # 让"紧急/风险/违规"等标记显著激活，而非按比例淹没
        urgency_score = 0.4 if urgency_hits > 0 else 0.0
        features["formality"] = [
            _clip01(formal_hits / match_count),
            _clip01(0.0),  # politeness（Phase 1 简化）
            _clip01(urgency_score),
            _clip01(1.0 if is_imperative else 0.0),
        ]

        # ── numeric 通道（6 维） ──
        numbers = re.findall(r"\d+", text)
        number_values = [float(n) for n in numbers] if numbers else []
        has_number = _clip01(1.0 if number_values else 0.0)
        max_magnitude = max(number_values) if number_values else 0.0
        magnitude = _clip01(math.log10(max_magnitude + 1) / 6.0) if number_values else 0.0
        has_currency = _clip01(1.0 if re.search(r"[¥￥$€£元]", text) else 0.0)
        features["numeric"] = [
            has_number,
            magnitude,
            has_currency,
            _clip01(len(number_values) / 5.0),
            _clip01(0.0),
            _clip01(0.0),
        ]

        # ── structure 通道（4 维） ──
        sentences = re.split(r"[。！？.!?；;]", text)
        sentences = [s for s in sentences if s.strip()]
        avg_sentence_len = sum(len(s) for s in sentences) / len(sentences) if sentences else 0.0
        features["structure"] = [
            _clip01(len(sentences) / 5.0),
            _clip01(avg_sentence_len / 50.0),
            _clip01(1.0 if "?" in text or "？" in text else 0.0),
            _clip01(1.0 if "!" in text or "！" in text else 0.0),
        ]

        return PerceptionResult(
            features=features,
            channels=list(CHANNELS.keys()),
            raw_text=text,
            text_length=text_length,
            token_count=token_count,
        )


# ── 时序感知通道 ──
class TemporalPerceptionChannel:
    """时序感知：从事件流中提取时间特征。

    不是预设 urgency，而是让系统观察事件到达的节奏。
    """

    def perceive(self, signal_history: List[Dict]) -> PerceptionResult:
        """从信号历史中提取时序特征。"""
        features: Dict[str, List[float]] = {}
        n = len(signal_history)

        # cadence 通道（4 维）
        if n < 2:
            features["cadence"] = [0.0, 0.0, 0.0, 0.0]
        else:
            # 事件到达率
            times = []
            for s in signal_history:
                ts = s.get("created_at", "")
                try:
                    times.append(datetime.fromisoformat(ts).timestamp())
                except (ValueError, TypeError):
                    times.append(0.0)
            times = [t for t in times if t > 0]
            if len(times) >= 2:
                intervals = [times[i + 1] - times[i] for i in range(len(times) - 1)]
                avg_interval = sum(intervals) / len(intervals) if intervals else 0.0
                var_interval = (
                    sum((i - avg_interval) ** 2 for i in intervals) / len(intervals)
                    if intervals else 0.0
                )
                features["cadence"] = [
                    _clip01(1.0 / (avg_interval + 1.0)),
                    _clip01(var_interval / (avg_interval ** 2 + 1.0)),
                    _clip01(0.0),  # burstiness（简化）
                    _clip01(0.0),
                ]
            else:
                features["cadence"] = [0.0, 0.0, 0.0, 0.0]

        # novelty 通道（3 维）
        features["novelty"] = [0.0, 0.0, 0.0]

        return PerceptionResult(
            features=features,
            channels=list(features.keys()),
            raw_text="",
            text_length=n,
            token_count=n,
        )


# 需要 math（顶部 import 后补充）
import math  # noqa: E402


# ── 统一感知入口 ──
class Perception:
    """感知层主入口：组合文本 + 时序通道。"""

    def __init__(self):
        self.text_channel = TextPerceptionChannel()
        self.temporal_channel = TemporalPerceptionChannel()

    def perceive(self, payload: Dict[str, Any], signal_history: Optional[List[Dict]] = None,
                 modality: Optional[str] = None) -> PerceptionResult:
        """从 payload 感知。

        Args:
            payload: 信号 payload（含 question/text/message/description 等）
            signal_history: 信号历史（用于时序感知）

        Returns:
            PerceptionResult
        """
        # 提取原始文本
        raw_text = " ".join([
            str(payload.get("question", "")),
            str(payload.get("text", "")),
            str(payload.get("message", "")),
            str(payload.get("description", "")),
            str(payload.get("title", "")),
        ]).strip()

        # ── 结构化字段注入感知（认知对齐前提） ──
        # 金额/风险/紧急度等结构化字段必须进入感知，否则感受层对金额无响应。
        # 金额→数字文本（numeric 通道提取 magnitude）；风险/紧急→关键词。
        # 这样感知层能"看到"payload 的结构化语义，而非只依赖自然语言。
        struct_inject = []
        amount = payload.get("amount")
        if amount is None:
            amount = payload.get("price") or payload.get("value") or payload.get("total")
        if isinstance(amount, (int, float)) and amount > 0:
            struct_inject.append(str(int(amount)))  # numeric 通道提取 magnitude
        risk = str(payload.get("risk_level", "") or payload.get("risk", "")).lower()
        if risk and any(k in risk for k in ("critical", "high", "严重", "高风险", "紧急")):
            struct_inject.append("危险 紧急")
        deadline = str(payload.get("deadline", "")).lower()
        if deadline and any(k in deadline for k in ("today", "今天", "immediate", "立即", "now")):
            struct_inject.append("紧急 立即")
        if struct_inject:
            raw_text = raw_text + " " + " ".join(struct_inject)

        # 文本感知
        text_result = self.text_channel.perceive(raw_text)

        # 模态轴：三流帧映射 SNN 时间步。
        # 显式传入优先，其次从 payload 推断，默认结构化事件。
        # 视频帧最密（step 多）、文本最疏（step 少），与感官时频一致。
        m = modality
        if m not in MODALITIES:
            m = infer_modality(payload)
        text_result.modality = m
        text_result.timestep = MODALITY_TIMESTEP.get(m, 1.0)

        # ── 统一入口：流 vs 抽帧分派（你 2026-11-29 02:43 的第 4 步）──
        # 流模态（text/audio/video）→ 逐帧感知（每帧一个时间切片，帧间保留时序）
        # 静态/事件模态 → 抽帧（单时间切片一次性感知）
        # 这就是'字符串/图像=流的时间切片'：静态是流的切片，走抽帧分支。
        if m in _STREAM_MODALITIES:
            frames = self._split_frames(payload, m)
            frame_results = []
            for i, frame in enumerate(frames):
                # ── 模态帧感知：video→视觉特征、audio→音频特征、text→文本通道 ──
                # 这是流处理的核心：每帧按模态提取对应特征，而非全走文本通道。
                # 视频帧=图像路径→image()（视觉 10 维）；音频帧=音频路径→audio()（3 维）；
                # 文本帧=字符串→文本通道（现状）。帧数据形态由 _extract_modal_features 探测。
                fr = self._perceive_modal_frame(frame, m)
                frame_results.append(fr)
            # 帧级结果聚合：取最后帧为主，叠加帧数/时域特征
            if frame_results:
                last = frame_results[-1]
                last.features["frame_count"] = float(len(frame_results))
                last.features["stream_depth"] = float(len(frame_results))
                # 合并所有帧特征（聚合时序信息，供 SNN 时域窗口）
                agg = {}
                for fr in frame_results:
                    for k, v in fr.features.items():
                        if isinstance(v, (int, float)):
                            agg[k] = agg.get(k, 0.0) + v
                last.features["stream_aggregate"] = agg
                text_result = last

        # 时序感知（有历史时）
        if signal_history:
            temporal_result = self.temporal_channel.perceive(signal_history)
            # 合并特征
            text_result.features.update(temporal_result.features)
            text_result.channels.extend(temporal_result.channels)

        return text_result

    def _perceive_modal_frame(self, frame: str, modality: str) -> PerceptionResult:
        """按模态感知单个帧：video→视觉特征、audio→音频特征、text→文本通道。

        流处理的核心：每帧不是一律走文本通道，而是按模态提取对应感知特征。
        帧数据形态探测：
        - 帧是存在路径（图像/音频文件）→ 提取模态特征（image/audio）
        - 帧是 URL 或普通字符串 → 回退文本通道（现状）

        特征带模态前缀合并（visual_*/audio_*），供 SNN 模态编码器使用。
        """
        fr = self.text_channel.perceive(frame)
        fr.modality = modality
        fr.timestep = MODALITY_TIMESTEP.get(modality, 1.0)

        # 模态特征提取：帧是路径才可能提取（image/audio 都需要路径参数）
        if modality in ("video_stream", "audio_stream"):
            path = frame.strip()
            # 本地文件存在 → 提取
            if path and (path.startswith("/") or path.startswith("./")) and os.path.exists(path):
                try:
                    from services.brain.multimodal_features import MultimodalExtractor
                    if modality == "video_stream":
                        feats = MultimodalExtractor.image(path)
                        prefix = "visual"
                    else:
                        feats = MultimodalExtractor.audio(path)
                        prefix = "audio"
                    # 合并进帧特征（带前缀，避免与文本通道冲突）
                    for k, v in feats.items():
                        fr.features[f"{prefix}_{k}"] = float(v)
                    # ── 声学感知层（F0 基频轨迹）──
                    # 音频帧同时提 F0 轨迹 + 声调签名（升/降/平/降升），
                    # 对接 phoneme_channel 声调维度（_TONE_NIDS）。
                    # 时序保留：逐帧 F0 序列存到帧特征，SNN 可感知滑音。
                    if modality == "audio_stream":
                        try:
                            from services.brain.acoustic import (load_pcm, extract_f0,
                                                                tone_contour_signature,
                                                                extract_mfcc)
                            samples, sr = load_pcm(path)
                            f0 = extract_f0(samples, sr)
                            fr.features["audio_f0_track"] = [
                                round(x[1], 3) for x in f0]
                            # 完整帧元组（帧号, F0, voiced_prob）——F0 轨迹时序注入
                            # 用完整元组而非纯 F0 列表，保留帧序号与浊音度，
                            # f0_temporal_from_frames 按帧序做下采样。
                            fr.features["audio_f0"] = [
                                [int(x[0]), round(float(x[1]), 3), float(x[2])]
                                for x in f0]
                            fr.features["audio_f0_voiced"] = float(
                                sum(1 for x in f0 if x[1] > 0.0) / max(1, len(f0)))
                            fr.features["audio_tone"] = tone_contour_signature(f0)
                            # ── 帧级音色（2026-12-12 帧级时序注入）──
                            # MFCC 逐帧序列 → audio_mfcc（list[list[float]]）。
                            # 静态指纹（mfcc_average）会抹平时序——帧序列才是
                            # 时序注入的载体：每帧量化到音色槽（1080+），
                            # 逐时间步注入，让 SNN 感知音色如何随时间变化。
                            mfcc_frames = extract_mfcc(samples, sr)
                            if mfcc_frames:
                                fr.features["audio_mfcc"] = mfcc_frames
                        except Exception:
                            pass  # F0 提取失败不影响其他特征
                except Exception:
                    pass  # 特征提取失败不影响文本感知
        return fr

    @staticmethod
    def _split_frames(payload: Dict[str, Any], modality: str) -> List[str]:
        """按模态把 payload 拆成帧序列（流的时间切片）。

        各模态帧定义：
        - text_stream: 按空白/标点分块（每块一帧）
        - audio_stream: payload 若有 frames/segments 用它们，否则单帧
        - video_stream: payload 若有 frames 用它们，否则单帧
        - structured_event: 单帧（抽帧分支不会走到这，兜底）

        静态字符串/图像 = 流的切片（单帧），走抽帧分支。
        """
        # 显式帧列表
        for key in ("frames", "segments", "stream"):
            if isinstance(payload.get(key), list):
                return [str(x) for x in payload[key]]
        if modality == "text_stream":
            raw = str(payload.get("text", "") or payload.get("question", "") or "")
            # 按句子/短语分块（逗号/句号/换行）
            import re as _re
            parts = [p.strip() for p in _re.split(r'[，。；\n,.!?]', raw) if p.strip()]
            return parts or [raw]
        # ── 音频帧（2026-12-12 帧级时序注入前置缺口修复）──
        # 此前 audio_stream 的 payload 用 audio/audio_url/speech/wav 键
        # 传音频路径时，这里会返回空字符串（只查 frames/segments/stream），
        # 导致 _perceive_modal_frame 拿不到音频路径，acoustic.py 的
        # F0/MFCC 提取永远进不了帧分支——语音输入的时序维度彻底断掉。
        # 修复：音频键单帧拆分，让音频路径能进帧分支。
        # 注意：路径必须以 / 或 ./ 开头（_perceive_modal_frame 的路径检查），
        # 相对路径不带前缀不会被识别（既有设计，非本次引入）。
        for key in ("audio", "audio_url", "speech", "wav"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                return [v.strip()]
        # 其他流/事件：单帧
        raw = " ".join(str(payload.get(k, "")) for k in
                        ("text", "question", "message", "description", "title"))
        return [raw.strip()] or [""]
