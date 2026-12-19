"""personality_transplant.py — 大五人格移植（内化实验）

背景（用户观点，2026-12-19）：
    内禀有三个合法来源——涌现、移植、内化。大五人格在训练侧有启发：
    把 5 个维度翻译成调制参数移植给 SNN，长期运行内化，移除外挂参数后
    行为倾向仍保留 = 内化成功（真内禀）。

设计：
    BigFiveProfile: 大五得分 0~1（0.5 中性）
    map_bigfive_to_params: 大五 → 调制偏置
        - openness 高 → explore_bias 正（更愿尝试新连接）
        - neuroticism 高 → threshold_bias 负（更易激活，反应敏感）
        - conscientiousness 高 → max_weight_bias 正（更强固化）
        - extraversion 高 → gain_bias 正（更强传播，行动力）
        - agreeableness 高 → 社交/合作偏置（当前主要影响 chat 倾向）
    apply_profile_to_snn: 把偏置应用到 SNN（临时改变阈值/增益/权重上限）
    remove_profile_from_snn: 移除移植，恢复原值（可逆，验证外挂可控）

内化判据（核心）：
    网络在高偏置下运行学习（权重固化），移除移植参数后，若行为倾向仍保留
    = 内化成功。本模块提供 get_active_bias 供验证偏置是否生效。

设计原则：
    - 移植是"初始条件"，不是"行为规则"——它改变网络参数，不直接决定输出
    - 移除后网络仍工作（结构未破坏），只是偏置归零
    - 内化靠权重固化，不靠持久化偏置表
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

# ── 大五维度 ──────────────────────────────────────────
BIGFIVE_DIMS = ["openness", "conscientiousness", "extraversion",
                "agreeableness", "neuroticism"]

# ── 调制参数名（映射到 SNN 参数）──────────────────────
# 这些偏置在 apply 时叠加到基线参数上，remove 时还原
BIAS_KEYS = ["explore_bias", "threshold_bias", "gain_bias",
             "max_weight_bias", "agree_bias"]

# ── 映射强度（0~1 偏置幅度）────────────────────────────
# 阈值偏置范围（默认阈值 1.0，偏置 ±0.2）
_THRESHOLD_RANGE = 0.2
# 增益偏置范围（默认 gain 1.0，偏置 ±0.15）
_GAIN_RANGE = 0.15
# 权重上限偏置（默认 max_weight 3.0，偏置 ±0.6）
_MAX_WEIGHT_RANGE = 0.6
# 探索偏置（默认 explore_prob 0.08，偏置 ±0.04）
_EXPLORE_RANGE = 0.04


@dataclass
class BigFiveProfile:
    """大五人格得分 0~1（0.5 中性，1 极高，0 极低）。"""
    openness: float = 0.5
    conscientiousness: float = 0.5
    extraversion: float = 0.5
    agreeableness: float = 0.5
    neuroticism: float = 0.5

    @classmethod
    def neutral(cls) -> "BigFiveProfile":
        return cls()

    def clamped(self) -> "BigFiveProfile":
        """夹到 0~1。"""
        return BigFiveProfile(
            openness=max(0.0, min(1.0, self.openness)),
            conscientiousness=max(0.0, min(1.0, self.conscientiousness)),
            extraversion=max(0.0, min(1.0, self.extraversion)),
            agreeableness=max(0.0, min(1.0, self.agreeableness)),
            neuroticism=max(0.0, min(1.0, self.neuroticism)),
        )

    def to_dict(self) -> Dict[str, float]:
        return {k: getattr(self, k) for k in BIGFIVE_DIMS}


def map_bigfive_to_params(profile: BigFiveProfile) -> Dict[str, float]:
    """大五 → 调制偏置。

    各维度对偏置的贡献（0.5 中性 → 偏置 0）：
    - openness 高 → explore_bias 正（探索）
    - neuroticism 高 → threshold_bias 负（阈值降，敏感）
    - conscientiousness 高 → max_weight_bias 正（固化强）
    - extraversion 高 → gain_bias 正（传播强）
    - agreeableness 高 → agree_bias 正（合作/社交倾向）
    """
    p = profile.clamped()
    # (得分 - 0.5) * 2 → -1~+1；乘强度范围
    # 神经质高 → threshold_bias 负（阈值降，更敏感/易激活）——生物语义
    return {
        "explore_bias": round((p.openness - 0.5) * 2 * _EXPLORE_RANGE, 4),
        "threshold_bias": round((0.5 - p.neuroticism) * 2 * _THRESHOLD_RANGE, 4),
        "gain_bias": round((p.extraversion - 0.5) * 2 * _GAIN_RANGE, 4),
        "max_weight_bias": round((p.conscientiousness - 0.5) * 2 * _MAX_WEIGHT_RANGE, 4),
        "agree_bias": round((p.agreeableness - 0.5) * 2 * 0.1, 4),
    }


# ── 运行时状态：当前激活的偏置（供 get_active_bias 查询）──
# 存于 SNN 实例属性 _personality_bias，避免全局污染
_ATTR = "_personality_bias"
_ATTR_ORIG = "_personality_orig"


def apply_profile_to_snn(snn, profile: BigFiveProfile) -> Dict[str, float]:
    """移植人格到 SNN。

    修改神经元阈值、增益、以及权重上限。记录原始值以便 remove 还原。
    只影响可逆参数（阈值/增益/权重上限），不改拓扑结构。

    Returns:
        实际应用的偏置 dict（供 get_active_bias 读取）。
    """
    bias = map_bigfive_to_params(profile)
    if not hasattr(snn, _ATTR_ORIG):
        # 首次移植：记录原始基线
        orig = {
            "threshold": [n.threshold for n in snn.neurons],
            "gain": [getattr(n, "gain", 1.0) for n in snn.neurons],
            "max_weight": getattr(snn, "max_weight", 3.0),
        }
        setattr(snn, _ATTR_ORIG, orig)

    # 应用阈值偏置（高神经质 → 阈值降低 → 更敏感）
    tb = bias["threshold_bias"]
    if abs(tb) > 1e-9:
        for n in snn.neurons:
            n.threshold = max(0.1, n.threshold + tb)

    # 应用增益偏置（高外向 → 增益提升 → 传播更强）
    gb = bias["gain_bias"]
    if abs(gb) > 1e-9:
        for n in snn.neurons:
            if hasattr(n, "gain"):
                n.gain = max(0.1, getattr(n, "gain", 1.0) + gb)

    # 应用权重上限偏置（高尽责 → 上限提升 → 固化更强）
    wb = bias["max_weight_bias"]
    if abs(wb) > 1e-9 and hasattr(snn, "max_weight"):
        snn.max_weight = max(0.5, snn.max_weight + wb)

    setattr(snn, _ATTR, bias)
    return bias


def remove_profile_from_snn(snn) -> bool:
    """移除移植，恢复原值。返回是否成功还原。"""
    if not hasattr(snn, _ATTR_ORIG):
        return False
    orig = getattr(snn, _ATTR_ORIG)
    try:
        # 还原阈值
        if "threshold" in orig:
            for i, n in enumerate(snn.neurons):
                if i < len(orig["threshold"]):
                    n.threshold = orig["threshold"][i]
        # 还原增益
        if "gain" in orig:
            for i, n in enumerate(snn.neurons):
                if i < len(orig["gain"]) and hasattr(n, "gain"):
                    n.gain = orig["gain"][i]
        # 还原权重上限
        if "max_weight" in orig and hasattr(snn, "max_weight"):
            snn.max_weight = orig["max_weight"]
        # 清除状态
        if hasattr(snn, _ATTR):
            delattr(snn, _ATTR)
        delattr(snn, _ATTR_ORIG)
        return True
    except Exception:
        return False


def get_active_bias(snn) -> Dict[str, float]:
    """查询当前激活的偏置（未移植时返回全 0）。"""
    return getattr(snn, _ATTR, {k: 0.0 for k in BIAS_KEYS})


# ── 生产接入：环境变量配置（默认关闭，符合项目惯例）───────
PERSONALITY_ENV = "BRAIN_PERSONALITY"
PF_ENV_KEYS = {
    "openness": "BRAIN_PF_OPENNESS",
    "conscientiousness": "BRAIN_PF_CONSCIENTIOUSNESS",
    "extraversion": "BRAIN_PF_EXTRAVERSION",
    "agreeableness": "BRAIN_PF_AGREEABLENESS",
    "neuroticism": "BRAIN_PF_NEUROTISSIM",
}


def load_profile_from_env() -> Optional[BigFiveProfile]:
    """从环境变量加载大五人格配置（生产接入）。

    BRAIN_PERSONALITY=1 时启用；5 个得分从 BRAIN_PF_<DIM> 读，
    默认 0.5（中性，无偏置）。未启用返回 None。

    设计原则（项目惯例）：生产特性默认关闭，显式开启才生效。
    默认中性人格 = 无行为改变 = 零回归。
    """
    import os
    if os.environ.get(PERSONALITY_ENV, "") != "1":
        return None
    def _read(env_key: str, default: float = 0.5) -> float:
        raw = os.environ.get(env_key, "")
        if raw.strip() == "":
            return default
        try:
            v = float(raw)
        except ValueError:
            return default
        return max(0.0, min(1.0, v))
    return BigFiveProfile(
        openness=_read(PF_ENV_KEYS["openness"]),
        conscientiousness=_read(PF_ENV_KEYS["conscientiousness"]),
        extraversion=_read(PF_ENV_KEYS["extraversion"]),
        agreeableness=_read(PF_ENV_KEYS["agreeableness"]),
        neuroticism=_read(PF_ENV_KEYS["neuroticism"]),
    ).clamped()


def apply_profile_to_region(snn) -> Dict[str, float]:
    """从环境变量应用人格到 SNN（生产启动路径）。

    未启用时返回全 0 偏置（不改动网络）。
    Returns:
        应用的偏置 dict（未启用时全 0）。
    """
    profile = load_profile_from_env()
    if profile is None:
        return {k: 0.0 for k in BIAS_KEYS}
    return apply_profile_to_snn(snn, profile)
