"""services/brain/reasoning_v2.py — Layer 3: 认知层（感知+感受前置）

格物致知路线：感知→感受→认知→决策。

与 reasoning.py (v1) 的区别：
- v1: 信号 → 意图分类 → 预算分配 → 并行脑区 → 融合决策
- v2: 信号 → 感知特征 → 感受状态 → 感受驱动预算 → 并行脑区 → 融合决策 → 诚意检查

v2 是增量演进，保留 v1 的 coordinator/compute_budget/脑区注册，
只在前端加感知层和感受层，在融合后加诚意检查。

兼容策略：
- v1 (ReasoningEngine) 保持默认
- v2 (ReasoningEngineV2) 通过 engine=v2 参数启用
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from models.brain import CognitionResult, NeuralSignal
from services.brain.perception import Perception, PerceptionResult
from services.brain.sentience import SentienceNet, SentimentState, SentienceDrivenBudget, _lexeme_enabled
from services.brain.cognitive_coder import CognitiveCoder, ConceptVector
from services.brain.metacognition import MetacognitionTracker, calibrate_confidence, _compute_outcome
from services.brain.reasoning import ReasoningEngine

logger = logging.getLogger("brain.reasoning_v2")


def _inject_active_vision(
    visual_feat: Optional[Dict[str, float]],
    perceiver: Any,
    image_path: Optional[str],
    n_windows: Optional[int] = None,
) -> Dict[str, float]:
    """主动视觉注入：图像路径存在时跑扫视感知，返回融合概念。

    Args:
        visual_feat: 被动视觉特征（保留，不覆盖）
        perceiver: SaccadePerceiver 实例
        image_path: 图像文件路径（None/空 → 不扫视）
        n_windows: 扫视窗口数（默认用 perceiver.max_windows）

    Returns:
        fused_concepts dict（主动扫视融合结果，空 dict 表示未触发/失败）

    设计：
        - 路径不存在 → 返回空（降级被动视觉，不抛异常）
        - 扫视失败 → 返回空（视觉是增强，不阻塞主推理）
        - 不修改 visual_feat（被动证据保留），fused 单独返回供调用方合并
    """
    if not image_path:
        return {}
    try:
        import os
        if not os.path.exists(image_path):
            return {}
    except Exception:
        return {}
    try:
        result = perceiver.scan_image(image_path, n_windows=n_windows)
        return result.get("fused_concepts") or {}
    except Exception:
        return {}


def _scan_temporal_from_path(path: Optional[List[Dict[str, Any]]]) -> List[Dict[str, float]]:
    """扫视路径 → 帧级时序（SNN 时空认知第一层：视觉时序化）。

    缺口：scan_image 返回 path（逐窗口 {window, features, concepts, saliency}），
    但旧逻辑只取 fused_concepts——SNN 感知到「看到苹果」但感知不到
    「先看苹果再看香蕉」的扫视顺序。

    展开：每个扫视窗口 → 一个时间步，概念强度按 saliency 加权。
    输出帧 key 用概念名（由 snn_region 注入时映射为概念通道 nid），
    与音频的 nid 时序（_last_acoustic_temporal）同形，可统一进 temporal_weights。

    Args:
        path: 扫视窗口序列（有序）

    Returns:
        帧序列 [{概念名: 强度}, ...]，每步对应一个扫视窗口
    """
    if not path:
        return []
    frames: List[Dict[str, float]] = []
    for wp in path:
        if not isinstance(wp, dict):
            continue
        concepts = wp.get("concepts") or {}
        if not isinstance(concepts, dict):
            concepts = {}
        saliency = float(wp.get("saliency") or 0.0)
        # saliency 加权：高显著性窗口权重大（0.5 下限保底，防低显著性被清零）
        weight = max(0.5, saliency)
        frame: Dict[str, float] = {}
        for name, strength in concepts.items():
            # int 键原样保留（V1 层直连注入 nid，如 5123）——snn_region
            # _encode_signal 对 int 键走直连分支（cname >= _V1_BASE），
            # str() 强转会破坏直连。spatial_bin 可借 V1 承载高分辨率
            # 空间表征（绕开概念槽 320 上限与 WTA 边暴涨）。
            key = name if isinstance(name, int) else str(name)
            if not key:
                continue
            v = float(strength or 0.0)
            # V1 直连（int 键）连续密度低强度保留：方向2 连续注入（密度×8）
            # 最小 0.008，0.05 阈值会丢多数 bin。V1 直连键放宽到 0.005（连续
            # 密度携带梯度）。str 键（业务概念）保持 0.05（噪声过滤）。
            thr = 0.005 if isinstance(name, int) else 0.05
            if v <= thr:
                continue
            if isinstance(name, int):
                # V1 直连（int 键）不做 saliency 加权：强度已定
                # （v1_strength=0.5 达 V1 阈值），加权会拉到 0.25 亚阈值
                # 导致 V1 不放电（scan_image v1 实测 V1=0 的根因）。
                # 与 scan_dvs_events 的 v1 直连强度语义一致（保持原始）。
                frame[key] = v
            else:
                frame[key] = v * weight
        frames.append(frame)
    return frames


def _inject_active_vision_temporal(
    visual_feat: Optional[Dict[str, float]],
    perceiver: Any,
    image_path: Optional[str],
    n_windows: Optional[int] = None,
) -> Dict[str, Any]:
    """主动视觉时序注入：返回融合概念 + 扫视路径时序。

    与 _inject_active_vision 的区别：保留扫视路径（path）展开的帧级时序，
    让 SNN 感知扫视顺序（先看什么、再看到什么），而非只看到融合结果。

    Returns:
        {fused_concepts, dominant_concept, temporal}；未触发/失败 → {}
    """
    if not image_path:
        return {}
    try:
        import os
        if not os.path.exists(image_path):
            return {}
    except Exception:
        return {}
    try:
        result = perceiver.scan_image(image_path, n_windows=n_windows)
        temporal = _scan_temporal_from_path(result.get("path") or [])
        # 视觉运动检测（2026-12-18，对标 MT/V5）：
        # 扫视路径逐窗口差分 → 运动特征（flow/lum/edge/color）。
        # 注入 payload._visual_motion，SNN 感知「图像在动」。
        from services.brain.motion_features import motion_from_scan_path
        motion = motion_from_scan_path(result.get("path") or [])
        return {
            "fused_concepts": result.get("fused_concepts") or {},
            "dominant_concept": result.get("dominant_concept"),
            "temporal": temporal,
            "motion": motion,
        }
    except Exception:
        return {}


def _inject_active_dvs(
    perceiver: Any,
    dvs_path: Optional[str],
    n_frames: Optional[int] = None,
) -> Dict[str, Any]:
    """主动感知扫视 DVS 事件流（事件相机数据）。

    与 _inject_active_vision_temporal 的区别：输入是 DVS 事件数组
    （.npy，N×4 [x,y,p,t]），而非静态图像。扫视窗口跟随每帧事件
    质心（眼睛跟随运动焦点），对应 MT/V5 运动感知的底层输入。

    Returns:
        {fused_concepts, dominant_concept, temporal, motion}；未触发/失败 → {}
    """
    if not dvs_path:
        return {}
    try:
        import os
        import numpy as np
        if not os.path.exists(dvs_path):
            return {}
        events = np.load(dvs_path, allow_pickle=True)
        events = np.asarray(events, dtype=float)
        if events.ndim != 2 or events.shape[0] == 0 or events.shape[1] < 4:
            return {}
        result = perceiver.scan_dvs_events(events, n_frames=n_frames or 16)
        temporal = _scan_temporal_from_path(result.get("path") or [])
        from services.brain.motion_features import motion_from_scan_path
        motion = motion_from_scan_path(result.get("path") or [])
        return {
            "fused_concepts": result.get("fused_concepts") or {},
            "dominant_concept": result.get("dominant_concept"),
            "temporal": temporal,
            "motion": motion,
        }
    except Exception:
        return {}


class ReasoningEngineV2:
    """认知主流程：感知 → 感受 → 认知 → 决策。

    复用 v1 的 coordinator/脑区，前端加感知+感受。
    """

    def __init__(self, base: ReasoningEngine):
        self.base = base  # v1 引擎（含 coordinator/regions/budget）
        self.perception = Perception()
        self.sentience = SentienceNet()
        self.cognitive_coder = CognitiveCoder()  # 多模态认知编码器
        self.sentience_budget = SentienceDrivenBudget(base.compute_budget)
        self._stats = {
            "v2_calls": 0,
            "consistency_flags": 0,
            "concept_calls": 0,
        }
        # 元认知：方法论自主总结（从真实推理统计任务→策略，非预设表）
        self.metacognition = MetacognitionTracker(window=500)

    async def reason(
        self,
        signal: NeuralSignal,
        working_memory: List[dict],
        db,
        memory_context: Optional[Dict[str, Any]] = None,
    ) -> CognitionResult:
        """主入口：感知→感受→认知→决策。

        Args:
            signal: 输入信号
            working_memory: 工作记忆
            db: 数据库连接
            memory_context: 记忆上下文

        Returns:
            CognitionResult（含感知/感受信息在 memory_updates）
        """
        self._stats["v2_calls"] += 1
        memory_context = memory_context or {}

        # ── 1. 感知 ──
        payload = signal.payload or {}
        perception = self.perception.perceive(payload)

        # ── 2. 多模态认知编码（认知对齐） ──
        # 感知特征 → 统一概念向量。不同模态（视觉/语言/音频）对同一
        # 概念（如苹果/危险/紧急）激活收敛到统一概念空间，实现跨模态认知。
        raw_text = perception.raw_text
        # 从 payload 提取视觉/音频字段（多模态输入经 signal.payload 传入）
        visual_feat = payload.get("visual")
        if not isinstance(visual_feat, dict):
            visual_feat = None
        audio_feat = payload.get("audio")
        if not isinstance(audio_feat, dict):
            audio_feat = None

        # Phase 2 多感官并行：感知层产物（perception.features 里的
        # visual_*/audio_* 前缀特征）接入认知编码层。
        # 感知层帧级感知器（_perceive_modal_frame）已把视频帧→visual_*、
        # 音频帧→audio_* 前缀特征合并进 perception.features。这里还原为
        # 无前缀 dict 传给 encode()，让视觉/音频 SNN 并行编码，实现多感官并行。
        # 显式 payload 传入优先（视觉/音频字段），否则用感知层提取的。
        pfeats = perception.features or {}
        if visual_feat is None:
            visual_feat = {k[len("visual_"):]: float(v)
                           for k, v in pfeats.items()
                           if isinstance(k, str) and k.startswith("visual_") and isinstance(v, (int, float))}
            if not visual_feat:
                visual_feat = None
        if audio_feat is None:
            audio_feat = {k[len("audio_"):]: float(v)
                          for k, v in pfeats.items()
                          if isinstance(k, str) and k.startswith("audio_") and isinstance(v, (int, float))}
            if not audio_feat:
                audio_feat = None

        # Phase 3 跨感官串行绑定：从感知层提取各模态时序。
        # 感知层 perceive() 已设置 modality/timestep（视频 0.1s/音频 0.03s/
        # 文本 0.5s/事件 1.0s），这里还原为 {modality: timestep} 传给 encode，
        # 让对齐层做时序绑定（先激活模态引导）。
        timesteps: Dict[str, float] = {}
        try:
            p_dict = perception.to_dict()
            if isinstance(p_dict, dict):
                p_mod = p_dict.get("modality")
                p_ts = p_dict.get("timestep")
                if p_mod and p_ts:
                    timesteps[p_mod] = float(p_ts)
        except Exception:
            timesteps = {}

        concept_vector = self.cognitive_coder.encode(
            text=raw_text,
            visual=visual_feat,
            audio=audio_feat,
            payload=payload,
            timesteps=timesteps,
        )
        # ── 主动视觉注入（2026-12-17）：payload 带图像路径时扫视 ──
        # SaccadePerceiver.scan_image 此前定义了但生产无调用点。
        # 视觉从「全图被动统计」升级为「SNN 自主注意力」（多窗口扫视+融合）。
        # fused_concepts 作为独立证据叠加进概念向量（取高不覆盖被动）。
        # 时序化（2026-12-18）：保留扫视路径逐窗口时序，注入 payload
        # 供主 SNN 感知扫视顺序（时空认知第一层：视觉时序化）。
        image_path = payload.get("image_path") or payload.get("image") or payload.get("visual_path")
        # DVS 事件流（2026-12-23）：payload 带 dvs_path（.npy 事件文件）时走
        # scan_dvs_events（事件相机数据），扫视窗口跟随运动焦点（MT/V5 感知）。
        dvs_path = payload.get("dvs_path")
        if isinstance(dvs_path, str) and dvs_path:
            active_vis = _inject_active_dvs(
                self.cognitive_coder.perceiver, dvs_path)
            if active_vis:
                for c, v in active_vis.get("fused_concepts", {}).items():
                    if c not in concept_vector.concepts or concept_vector.concepts[c] < v:
                        concept_vector.concepts[c] = v
                    concept_vector.modality_sources.setdefault(c, []).append("active_dvs")
                self._stats["active_dvs_calls"] = self._stats.get("active_dvs_calls", 0) + 1
                temporal = active_vis.get("temporal") or []
                if temporal:
                    signal.payload = dict(signal.payload or {})
                    signal.payload["_visual_scan_temporal"] = temporal
                    self._stats["visual_temporal_calls"] = self._stats.get("visual_temporal_calls", 0) + 1
                motion = active_vis.get("motion") or {}
                if motion:
                    signal.payload = dict(signal.payload or {})
                    signal.payload["_visual_motion"] = motion
        elif isinstance(image_path, str) and image_path:
            active_vis = _inject_active_vision_temporal(
                visual_feat, self.cognitive_coder.perceiver, image_path)
            if active_vis:
                for c, v in active_vis.get("fused_concepts", {}).items():
                    if c not in concept_vector.concepts or concept_vector.concepts[c] < v:
                        concept_vector.concepts[c] = v
                    concept_vector.modality_sources.setdefault(c, []).append("active_vision")
                self._stats["active_vision_calls"] = self._stats.get("active_vision_calls", 0) + 1
                # 扫视路径时序 → payload 供主 SNN _encode_signal 读取
                temporal = active_vis.get("temporal") or []
                if temporal:
                    signal.payload = dict(signal.payload or {})
                    signal.payload["_visual_scan_temporal"] = temporal
                    self._stats["visual_temporal_calls"] = self._stats.get("visual_temporal_calls", 0) + 1
                # 视觉运动（2026-12-18，对标 MT/V5）：运动特征 → payload
                # 供主 SNN _encode_signal 感知「图像在动」→ 运动概念激活
                motion = active_vis.get("motion") or {}
                if motion:
                    signal.payload = dict(signal.payload or {})
                    signal.payload["_visual_motion"] = motion
        self._stats["concept_calls"] += 1
        concept_input = self.cognitive_coder.to_sentience_input(concept_vector)

        # ── 3. 感受 ──
        # 感受层接收：感知向量 + 认知编码注入的概念感受
        sentiment_state = self.sentience.sense(perception)
        sentiments = sentiment_state.sentiments
        # 概念感受叠加（认知对齐：概念激活增强对应感受）
        for dim, val in concept_input.items():
            if val > 0.05:
                sentiments[dim] = max(sentiments.get(dim, 0.0), val)

        # ── 4. 感受注入上下文（供 coordinator 使用） ──
        # 把感受状态放入 context，脑区可读取（如 LLM prompt 增强）
        # 同时把感受强度用于意图分类的增强
        enhanced_context = dict(memory_context)
        enhanced_context["perception"] = perception.to_dict()
        enhanced_context["sentiments"] = sentiment_state.to_dict()
        enhanced_context["sentience"] = sentiments
        enhanced_context["concepts"] = concept_vector.to_dict()
        enhanced_context["concept_vector"] = concept_vector.to_vector()

        # 意图分类：v2 直接调 coordinator.run 不走 v1.reason()，
        # 需显式把 signal.type 映射为 intent 放入 context，否则 llm_region
        # 读 context.get("intent", "business") 默认 business → 业务决策 prompt。
        # chat 类型 → chitchat（对话语义回复，废弃金额/审批决策）。
        try:
            _intent_obj = self.base._classify_signal(signal)
            enhanced_context["intent"] = getattr(_intent_obj, "value", "business")
        except Exception:
            _st = (signal.type or "").lower()
            if _st in ("chat", "dialogue", "conversation"):
                enhanced_context["intent"] = "chitchat"
            elif _st in ("query", "knowledge", "search"):
                enhanced_context["intent"] = "query"
            else:
                enhanced_context["intent"] = "business"

        # ── 5. 感受驱动预算（若感受显著则用 v2 预算，否则回退 v1 意图预算） ──
        plan = None
        if self._has_significant_sentiment(sentiments):
            try:
                # 用感受驱动预算（基于 v1 的 compute_budget）
                plan = self.sentience_budget.allocate(sentiments)
            except Exception as e:
                logger.warning("v2: sentiment budget failed, fallback v1: %s", str(e))
                plan = None

        # 用户 2026-12-01：SNN 学会「意图→语块→字符」后，聊天回复由 SNN
        # lexeme 唯一生成（语块输出槽只注册 chat_reply，无业务审批风险）。
        # 用户明确不用 LLM——chitchat/chat 类型强制 LLM 关闭，SNN 是唯一回复
        # 来源（否则 session 历史会激活 LLM 生成模板覆盖 SNN 语块）。
        try:
            _intent_now = enhanced_context.get("intent", "")
            if _intent_now in ("chitchat", "chat", "dialogue", "conversation"):
                from services.brain.compute_budget import RegionBudget as _RB
                # 修复 2026-12-14：plan is None 分支此前只设 {"llm": ...} 单键，
                # 丢失 snn/rule/semantic 等脑区预算 → coordinator 拿不到 SNN
                # 预算 → “所有脑区均无结论”。应基于完整 chitchat 预算表，
                # 仅把 llm 置 0，其余脑区预算保留（SNN 3000ms 激活）。
                if plan is None:
                    try:
                        # 用 v1 意图预算作基底（chitchat 含 snn=3000/rule/semantic）
                        base_plan = self.base.compute_budget.allocate(
                            self.base._classify_signal(signal))
                        plan = dict(base_plan) if isinstance(base_plan, dict) else {}
                    except Exception:
                        plan = {}
                    # 无论基底是否成功，确保 llm 关断 + snn 激活（语块层启用时）
                    plan.setdefault("llm", _RB(time_ms=0, tokens=0, allowed=False))
                    plan["llm"] = _RB(time_ms=0, tokens=0, allowed=False)
                    # SNN 是闲聊唯一回复来源（语块层启用时），确保激活
                    if _lexeme_enabled():
                        plan.setdefault("snn", _RB(time_ms=3000, tokens=0))
                        plan["snn"] = _RB(time_ms=3000, tokens=0)
                elif isinstance(plan, dict) and "llm" in plan:
                    plan["llm"] = _RB(time_ms=0, tokens=0, allowed=False)
        except Exception as e:
            logger.warning("v2: disable llm for chitchat failed: %s", str(e))

        # ── 6. 调用 v1 引擎的协调器（带 v2 context） ──
        # v1.reason() 内部会重新分配意图预算，这里直接调 coordinator
        # 概念向量注入 signal.payload，供主 SNN 连续通道读取
        if concept_vector and concept_vector.concepts:
            signal.payload = dict(signal.payload or {})
            signal.payload["_concept_vector"] = dict(concept_vector.concepts)
        # 感受认知接入：sentience 6 维连续感受（threat/safety/interest/
        # confusion/urgency/familiarity）作为主 SNN 的底层认知输入。
        # 主 SNN 不再是人工编码 type/urgency/金额分档，而是感知"多危险/多紧急/多熟悉"。
        if sentiments:
            signal.payload = dict(signal.payload or {})
            signal.payload["_sentience"] = dict(sentiments)
        # ── Layer1 感知特征回写（BRAIN_V1_REVIVE=1，默认关）──────────
        # 诊断（2026-12-25，revive-v1）：Layer1 感知层算出的 28 维
        # TextPerceptionChannel 特征只进 perception/感受层，从未进 SNN 的
        # V1 感知层 → 纯文本信号 V1 零注入、零放电（实测 2/999）。
        # 回写后由 snn_region._encode_signal 稀疏铺到 V1 网格（走
        # temporal_weights 正规通道），打通 Layer1→Layer2。
        if os.environ.get("BRAIN_V1_REVIVE", "0") == "1":
            try:
                _pf = {k: v for k, v in (perception.features or {}).items()
                       if isinstance(v, (list, tuple))}
                if _pf:
                    signal.payload = dict(signal.payload or {})
                    signal.payload["_perception_features"] = _pf
            except Exception as e:
                logger.warning("v2: perception features writeback failed: %s", str(e))
        # ── 声学特征回写（2026-12-12，声调/音色桥生产链路接通）──
        # 感知层算出 audio_tone/audio_mfcc 等声学特征，但此前只进
        # perception.features（事后记录），从未回灌 signal.payload，
        # 导致 _encode_signal 读 payload.get("audio_tone") 恒 None——
        # 声调/音色桥在生产链路实际是断的（单测手工构造 payload 绕过）。
        # 这里把声学特征从 perception.features 回写 payload，供主 SNN 读取。
        # audio_tone 是字符串（rising/falling），audio_mfcc 是帧序列
        # （list[list[float]]），均非 float——不能走上面 visual_/audio_
        # 的 float 过滤，需单独按原始类型回写。
        pfeats_ac = perception.features or {}
        for _k in ("audio_tone", "audio_mfcc", "audio_f0_track",
                   "audio_f0", "audio_f0_voiced"):
            if _k in pfeats_ac and pfeats_ac[_k] is not None:
                signal.payload = dict(signal.payload or {})
                signal.payload[_k] = pfeats_ac[_k]
        if plan is not None:
            result = await self.base.coordinator.run(
                signal, enhanced_context, plan=plan
            )
        else:
            # 回退：v1 完整流程
            result = await self.base.reason(
                signal, working_memory, db, memory_context=enhanced_context
            )

        # ── 7. 诚意检查（决策-感受一致性） ──
        result = self._validate_consistency(result, sentiments, signal)

        # 附加感知/感受/概念信息
        result.memory_updates["perception"] = perception.to_dict()
        result.memory_updates["sentience"] = sentiment_state.to_dict()
        result.memory_updates["concepts"] = concept_vector.to_dict()
        result.memory_updates["_v2"] = {
            "perception_dim": perception.neuron_count(),
            "sentiment_dims": list(sentiments.keys()),
            "concept_dims": len(concept_vector.to_vector()),
            "dominant_concepts": concept_vector.dominant(top=3),
            "consistency_flags": self._stats["consistency_flags"],
        }

        # 主导概念注入 reasoning 文本（可解释性）
        dominant = concept_vector.dominant(top=3)
        if dominant:
            desc = ", ".join(
                f"{d['concept']}({d['strength']:.2f})" for d in dominant
            )
            if result.reasoning:
                result.reasoning += f" | [concepts] 主导概念: {desc}"
            else:
                result.reasoning = f"[concepts] 主导概念: {desc}"

        # 元认知记录：从真实推理统计策略特征（自主总结，非预设）
        try:
            _cv = concept_vector.concepts if hasattr(concept_vector, "concepts") else {}
            # 感受唤醒：threat+safety+interest 均值（内在反应强度）
            _sent = result.memory_updates.get("sentience", {})
            _sentiments = _sent.get("sentiments", {}) if isinstance(_sent, dict) else {}
            _arousal_dims = ["threat", "safety", "interest"]
            _arousal = sum(float(_sentiments.get(d, 0.0)) for d in _arousal_dims) / 3.0
            # 记忆检索强度：语义记忆检索命中的概念数占比
            _mem = result.memory_updates.get("_v2", {}) if isinstance(
                result.memory_updates.get("_v2"), dict) else {}
            _concept_n = len(_cv)
            _dominant = _mem.get("dominant_concepts", []) if isinstance(_mem, dict) else []
            _memory_retrieval = min(1.0, len(_dominant) / 3.0) if _dominant else 0.0
            # 一致性标志（来自 _validate_consistency 写入的 memory_updates["consistency"]）
            _flags = result.memory_updates.get("consistency") or []
            if isinstance(_flags, str):
                _flags = [_flags]
            # 质量代理：独立于 confidence（用一致性标志，避免自我指涉）
            _outcome = _compute_outcome(result.confidence, list(_flags))
            # 抑制参与度（坑4 修复）：读真实 SNN 输入神经元入边负权重占比，
            # 替代原硬编码 0.0 死特征。从 snn_region 单例取本轮计算值。
            _inhib_participation = 0.0
            try:
                from services.brain import snn_region as _snn_mod
                _inhib_participation = float(getattr(
                    _snn_mod.snn_region, "_last_inhibition_participation", 0.0) or 0.0)
            except Exception:
                _inhib_participation = 0.0
            self.metacognition.record(
                task={"concepts": _cv, "signal_type": signal.type or ""},
                features={
                    "confidence": result.confidence,
                    "urgency": (signal.urgency or 0) / 100.0,
                    "concept_diversity": min(1.0, _concept_n / 5.0),
                    "pred_error": 1.0 - result.confidence,
                    "sentience_arousal": _arousal,
                    "memory_retrieval": _memory_retrieval,
                    "inhibition_participation": _inhib_participation,
                },
                outcome=_outcome,
            )
            self._stats["metacognition_records"] = self.metacognition._stats()["records"]
            # 回灌：陌生任务下调置信度（知道自己不会，更谨慎）
            _profile = self.metacognition.get_profile(_cv, signal_type=signal.type or "")
            if _profile is not None:
                _calibrated = calibrate_confidence(result.confidence, _profile)
                if abs(_calibrated - result.confidence) > 1e-6:
                    self._stats["metacognition_calibrations"] = self._stats.get("metacognition_calibrations", 0) + 1
                    result.confidence = _calibrated
        except Exception:
            pass  # 元认知失败不阻塞主推理

        return result

    # ── 辅助 ──
    def _has_significant_sentiment(self, sentiments: Dict[str, float]) -> bool:
        """感受是否显著（有维度超过阈值）。"""
        return any(v > 0.3 for v in sentiments.values())

    # ── 代理：v2 未覆盖的接口委派给 base（v1） ──
    # 2026-12-14 接线 v2：group_chat 用 engine._call_llm（LLM 老师通道），
    # core 用 engine.stats()。v2 只实现 reason，需补代理避免 AttributeError。
    async def _call_llm(self, prompt: str, timeout: float = 30.0) -> str:
        """LLM 老师通道：委派 base（v1 的 _call_llm）。

        注意：这是 LLM 老师角色（群聊层独立调用，教 SNN 意图），
        不受 v2 的 chitchat 关断影响——关断只作用于推理层 LLM 脑区。
        """
        return await self.base._call_llm(prompt, timeout=timeout)

    def stats(self) -> dict:
        """统计：合并 v2 自身统计与 base（v1）统计。"""
        s = dict(getattr(self.base, "stats", lambda: {})() or {})
        s.update(self._stats)
        return s

    def _validate_consistency(
        self,
        result: CognitionResult,
        sentiments: Dict[str, float],
        signal: NeuralSignal,
    ) -> CognitionResult:
        """诚意检查：决策是否与感受一致。

        不一致时标记（不直接改决策，只降级置信度并记录）。

        规则：
        - threat 高但 decision=auto_approve → 不一致（风险信号被批准）
        - confusion 高但 decision=escalate → 不一致（没理解就升级）
        - safety 高但 decision=escalate → 轻微不一致（安全信号被过度处理）
        """
        threat = sentiments.get("threat", 0.0)
        confusion = sentiments.get("confusion", 0.0)
        safety = sentiments.get("safety", 0.0)
        urgency = sentiments.get("urgency", 0.0)

        flags: List[str] = []

        if threat > 0.7 and result.decision in ("auto_approve", "approve"):
            flags.append("threat_but_approved")
            result.confidence *= 0.7
        if confusion > 0.6 and result.decision == "escalate":
            flags.append("confused_but_escalated")
            result.confidence *= 0.8
        if safety > 0.8 and result.decision == "escalate":
            flags.append("safe_but_escalated")
            result.confidence *= 0.9
        if urgency > 0.8 and result.decision == "no_action":
            flags.append("urgent_but_noaction")
            result.confidence *= 0.7

        if flags:
            self._stats["consistency_flags"] += 1
            result.memory_updates["consistency"] = {
                "flags": flags,
                "sentiments": {k: round(v, 3) for k, v in sentiments.items()},
            }

        return result
