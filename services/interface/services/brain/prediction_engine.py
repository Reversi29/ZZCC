"""services/brain/prediction_engine.py — 跨模态预测编码闭环。

生物脑对照（预测处理框架，Rao & Ballard / Friston 自由能）：
- 生物脑不是被动前向处理器，是**预测处理器**——每层预测下层输入，
  误差（预测-实际）反向传播修正。
- 多感觉联合区核心能力：看到红→预测警报，听到警报→预测红色。
  跨模态预测是「预测→比较→修正」闭环的核心。

现有架构缺口：
- ModalSNNEncoder._predictive_error 是**特征级单模态**（预测特征自身
  下一值，习惯化），默认关闭、仅训练时更新。
- SNN 有输出放电预测（snn_region prediction_* stats）。
- 缺**跨模态预测**：视觉预测音频、音频预测视觉。

本模块实现跨模态预测引擎：
- 视觉特征 → 音频特征预测（及反向），EMA 预测器
- 误差大（预测不中）→ mismatch 概念（预测失败信号，需注意）
- 误差小（预测中）→ expect 概念（预测确认，习惯化）
- 在线学习：每次 observe 更新预测器（推理时学习，非仅训练）

设计：
- 纯内存预测器（EMA），无副作用 I/O。
- 冷启动：观察 < min_obs 次前不产生预测（无统计基础）。
- 缺失模态安全降级（无 audio 或无 visual → 空）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# 冷启动：观察不足不预测
_MIN_OBS = 3
# EMA 速率（预测下一值）
_ALPHA = 0.3
# 误差阈值：预测误差 > 此值 → mismatch
_MISMATCH_ERR = 0.25
# 预测置信下限（预测器输出低于此值视为无预测）
_PRED_FLOOR = 0.1

# 视觉/音频特征集合（用于映射预测，只预测已知特征）
_VISUAL_FEATURES = ("red", "green", "blue", "round", "bright", "dark")
_AUDIO_FEATURES = ("alarm", "loudness", "pitch", "music")


class PredictionEngine:
    """跨模态预测引擎：视觉↔音频双向 EMA 预测。

    状态：
        _vis_to_aud：视觉特征→音频特征预测器 {vis_f: {aud_f: EMA}}
        _aud_to_vis：音频特征→视觉特征预测器 {aud_f: {vis_f: EMA}}
        _obs_count：观察计数（冷启动保护）

    方法：
        observe(visual, audio)：观察一对模态，在线更新预测器（推理时学习）
        predict_from(modality, features)：给定模态特征，预测对方模态
        check(visual, audio)：比较预测 vs 实际，返回跨模态概念
    """

    def __init__(self) -> None:
        # 视觉特征→音频特征预测器：{vis_f: {aud_f: 预测值}}
        self._vis_to_aud: Dict[str, Dict[str, float]] = {}
        # 音频特征→视觉特征预测器：{aud_f: {vis_f: 预测值}}
        self._aud_to_vis: Dict[str, Dict[str, float]] = {}
        self._obs_count = 0
        self._stats = {"observe_calls": 0, "check_calls": 0,
                       "mismatch_count": 0, "expect_count": 0}

    def observe(self, visual: Optional[Dict[str, float]] = None,
                audio: Optional[Dict[str, float]] = None) -> None:
        """观察一对模态，在线更新预测器（推理时学习）。

        每次感知都调用：视觉特征预测音频特征（EMA），反向亦然。
        这就是「预测→比较→修正」的修正环节——预测器随观测漂移。
        """
        self._stats["observe_calls"] += 1
        self._obs_count += 1
        vis = visual or {}
        aud = audio or {}
        # 视觉→音频
        for vf, vv in vis.items():
            if vf not in _VISUAL_FEATURES:
                continue
            d = self._vis_to_aud.setdefault(vf, {})
            for af, av in aud.items():
                if af not in _AUDIO_FEATURES:
                    continue
                cur = d.get(af, av)
                # EMA：预测下一值
                d[af] = (1 - _ALPHA) * cur + _ALPHA * av
        # 音频→视觉
        for af, av in aud.items():
            if af not in _AUDIO_FEATURES:
                continue
            d = self._aud_to_vis.setdefault(af, {})
            for vf, vv in vis.items():
                if vf not in _VISUAL_FEATURES:
                    continue
                cur = d.get(vf, vv)
                d[vf] = (1 - _ALPHA) * cur + _ALPHA * vv

    def predict_from(self, modality: str,
                     features: Dict[str, float]) -> Dict[str, float]:
        """给定模态特征，预测对方模态特征值。

        Args:
            modality: "visual" 或 "audio"
            features: 该模态特征

        Returns:
            预测的对方模态特征值 {feat: 0~1}，冷启动或无预测 → {}
        """
        if self._obs_count < _MIN_OBS:
            return {}
        table = self._vis_to_aud if modality == "visual" else self._aud_to_vis
        pred: Dict[str, float] = {}
        for f, fv in features.items():
            d = table.get(f)
            if not d:
                continue
            for pf, pv in d.items():
                if pv >= _PRED_FLOOR:
                    pred[pf] = max(pred.get(pf, 0.0), pv)
        return pred

    def check(self, visual: Optional[Dict[str, float]] = None,
              audio: Optional[Dict[str, float]] = None) -> List[str]:
        """比较跨模态预测 vs 实际，返回跨模态概念。

        Returns:
            概念列表：
            - mismatch：预测不中（如视觉红但音频是音乐非警报）——需注意
            - expect：预测中（如视觉红→警报且音频确实警报）——习惯化
            - 空：无跨模态信息（缺模态/冷启动/无预测）
        """
        self._stats["check_calls"] += 1
        if not visual or not audio:
            return []
        concepts: List[str] = []

        # 视觉→音频预测检查
        pred_aud = self.predict_from("visual", visual)
        if pred_aud:
            # 预测的音频特征中，哪些实际出现
            matched = 0
            for af, av in audio.items():
                pv = pred_aud.get(af, 0.0)
                if pv >= _PRED_FLOOR and av >= pv * 0.7:
                    matched += 1
            # 有预测但没匹配到 → mismatch
            if matched == 0:
                # 预测警报但实际音乐 → mismatch
                concepts.append("mismatch")
                self._stats["mismatch_count"] += 1
            else:
                concepts.append("expect")
                self._stats["expect_count"] += 1

        # 音频→视觉预测检查（反向）
        pred_vis = self.predict_from("audio", audio)
        if pred_vis and "mismatch" not in concepts and "expect" not in concepts:
            matched = 0
            for vf, vv in visual.items():
                pv = pred_vis.get(vf, 0.0)
                if pv >= _PRED_FLOOR and vv >= pv * 0.7:
                    matched += 1
            if matched == 0:
                concepts.append("mismatch")
                self._stats["mismatch_count"] += 1
            else:
                concepts.append("expect")
                self._stats["expect_count"] += 1

        return concepts

    def get_stats(self) -> Dict[str, Any]:
        """引擎统计。"""
        return dict(self._stats)


# 模块级便捷实例（供 encode / core 直接导入）
prediction_engine = PredictionEngine()
