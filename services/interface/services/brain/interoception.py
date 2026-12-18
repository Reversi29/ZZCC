"""services/brain/interoception.py — 内感受通道（自身生理状态感知）。

生物脑对照：
- 现有 SentienceNet 的 6 个感受维度（threat/safety/interest/confusion/
  urgency/familiarity）全是「信号属性」感受——信号危不危险、熟不熟悉。
- 缺「自身生理状态」感受（interoception）——
  生物脑 James-Lange / Damasio 躯体标记假说里的内感受：
  系统不知道「我现在累不累、加载多重、唤醒度多高」。
- 内感受是决策层的关键输入：累了该休息、过载该减速、
  情绪价负该回避——不是对信号的判断，是对自身状态的判断。

四个内感受维度（从系统运行指标推导，0~1 归一化）：
- arousal：唤醒水平（活动量 + 推理时长）——高活动=高唤醒
- fatigue：疲劳（队列积压 + 错误率的累积负担）
- load：当前负荷（队列深度 + 错误率）
- valence：情绪价（成功/失败比例，正=顺、负=逆）

设计：
- 纯函数式计算，无副作用、无 I/O。
- 空/缺失指标安全降级中性（按 0 计），不抛异常。
- state_to_concepts() 把状态映射为概念名，经 SNN _encode_signal
  感知（与反馈概念、运动概念同机制）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# 维度阈值（与测试断言对齐，语义化）
_AROUSAL_HIGH = 0.6
_AROUSAL_LOW = 0.4
_FATIGUE_HIGH = 0.6
_FATIGUE_LOW = 0.3
_LOAD_HIGH = 0.6
_LOAD_LOW = 0.3
_VALENCE_POS = 0.2
_VALENCE_NEG = -0.2

# 指标加权（activity/queue/error 等 0~1 归一化输入）
_W_AROUSAL_ACTIVITY = 0.6
_W_AROUSAL_REASON = 0.4
_REASON_MS_REF = 1000.0  # 推理时长参考基准（ms）

_W_LOAD_QUEUE = 0.7
_W_LOAD_ERROR = 0.3
_W_FATIGUE_QUEUE = 0.6
_W_FATIGUE_ERROR = 0.4


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """通用夹紧（支持负区间）。"""
    return lo if v < lo else (hi if v > hi else v)


def _g(metrics: Optional[Dict[str, Any]], key: str) -> float:
    """安全取指标（缺失/非数 → 0.0）。"""
    if not metrics:
        return 0.0
    v = metrics.get(key)
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


class Interoception:
    """内感受通道：从系统运行指标推导自身生理状态。

    与 SentienceNet 的区别：
    - SentienceNet 感知「输入信号是什么属性」（外部）
    - Interoception 感知「系统现在是什么状态」（自身）
    """

    def __init__(self) -> None:
        self._stats = {"sense_calls": 0, "last_state": {}}

    def sense(self, metrics: Optional[Dict[str, Any]]) -> Dict[str, float]:
        """从运行指标推导内感受状态。

        Args:
            metrics: 系统运行指标（均可选，缺失按 0 计）：
                - activity：活动量 0~1（近期调用频率归一化）
                - avg_reason_ms：平均推理时长（ms）
                - queue_depth：队列积压 0~1
                - error_rate：错误率 0~1
                - success_rate：成功率 0~1
                - cpu_ratio：CPU 占用 0~1（可选，增强疲劳估计）

        Returns:
            {arousal, fatigue, load, valence} 四维度 0~1 状态
        """
        self._stats["sense_calls"] += 1
        m = metrics or {}
        activity = _clamp(_g(m, "activity"))
        reason_ratio = _clamp(_g(m, "avg_reason_ms") / _REASON_MS_REF)
        queue = _clamp(_g(m, "queue_depth"))
        error = _clamp(_g(m, "error_rate"))
        success = _clamp(_g(m, "success_rate"))
        cpu = _clamp(_g(m, "cpu_ratio"))

        # 唤醒：活动量主导 + 推理时长（忙起来=唤醒）
        arousal = _clamp(
            _W_AROUSAL_ACTIVITY * activity
            + _W_AROUSAL_REASON * reason_ratio)

        # 负荷：队列积压主导 + 错误率
        load = _clamp(_W_LOAD_QUEUE * queue + _W_LOAD_ERROR * error)

        # 疲劳：累积负担（队列 + 错误 + CPU）
        fatigue = _clamp(
            _W_FATIGUE_QUEUE * queue
            + _W_FATIGUE_ERROR * error
            + 0.2 * cpu)

        # 情绪价：成功/失败比例（正=顺境，负=逆境）
        valence = _clamp((success - error) * 0.5, -1.0, 1.0)

        state = {
            "arousal": round(arousal, 4),
            "fatigue": round(fatigue, 4),
            "load": round(load, 4),
            "valence": round(valence, 4),
        }
        self._stats["last_state"] = state
        return state

    def state_to_concepts(self, state: Optional[Dict[str, float]]) -> List[str]:
        """状态 → 概念名列表（委托给 state_to_concepts，便于直接调用）。"""
        return state_to_concepts(state)

    def get_stats(self) -> Dict[str, Any]:
        """状态统计。"""
        return dict(self._stats)


def state_to_concepts(state: Optional[Dict[str, float]]) -> List[str]:
    """内感受状态 → SNN 概念名列表。

    语义：只有越过阈值的极端状态才产生概念（中性不报，防误报）。
    概念经 _ensure_concept_channel 映射为概念通道神经元。

    Args:
        state: {arousal, fatigue, load, valence}

    Returns:
        概念名列表（如 ["arousal_high", "valence_neg"]），空表示全中性。
    """
    if not state:
        return []
    concepts: List[str] = []
    arousal = _clamp(_g(state, "arousal"))
    fatigue = _clamp(_g(state, "fatigue"))
    load = _clamp(_g(state, "load"))
    valence = _clamp(_g(state, "valence"), -1.0, 1.0)

    if arousal >= _AROUSAL_HIGH:
        concepts.append("arousal_high")
    elif arousal < _AROUSAL_LOW:
        concepts.append("arousal_low")

    if fatigue >= _FATIGUE_HIGH:
        concepts.append("fatigue_high")
    elif fatigue < _FATIGUE_LOW:
        concepts.append("fatigue_low")

    if load >= _LOAD_HIGH:
        concepts.append("load_high")
    elif load < _LOAD_LOW:
        concepts.append("load_low")

    if valence >= _VALENCE_POS:
        concepts.append("valence_pos")
    elif valence <= _VALENCE_NEG:
        concepts.append("valence_neg")

    return concepts


# 模块级便捷实例（供 core/reasoning 直接导入）
interoception = Interoception()
