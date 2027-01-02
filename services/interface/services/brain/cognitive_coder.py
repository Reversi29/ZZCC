"""services/brain/cognitive_coder.py — Layer 2.5: 多模态认知编码器（认知对齐）

格物致知：感知(perception) → 认知编码(cognitive_coder) → 感受(sentience) → 决策。

问题背景：
    多模态认知对齐的目标是"视觉认苹果、文字/音频映射到同一概念"。
    不同模态（视觉/语言/音频）通过各自感知通道产生特征，但必须
    对齐到**同一个概念表征**，否则"苹果的图片"和"苹果的文字"在
    系统里是两回事，无法形成统一认知。

设计：
    CognitiveCoder 是统一概念编码器。它接收多模态感知输入，输出
    一个**统一概念向量**（unified concept embedding），维度固定
    （CONCEPT_DIMS），每个维度代表一个抽象概念（如 apple/danger/
    urgency/approval...）。

    编码方式（Phase 2）：每个模态有一个独立 SNN（ModalSNNEncoder），
    把该模态的原始特征编码为"模态概念激活"。所有模态概念激活通过
    对齐层融合到统一概念空间。

    Phase 1：规则式编码（_text_to_concepts/_visual_to_concepts/
    _audio_to_concepts）+ 加权融合，可解释、无需训练。
    Phase 2：模态专用 SNN 编码（ModalSNNEncoder），用规则式编码
    作为教师信号蒸馏初始化，再通过对比学习（跨模态互信息）微调。

    对齐层是学习的主战场：不同模态对同一概念的激活通过对比学习
    收敛到同一概念维度。

    这样：
    - 视觉"苹果图片" → 概念向量 [apple=0.9, ...]
    - 文字"苹果" → 概念向量 [apple=0.85, ...]
    - 两个概念向量接近 → 系统知道是同一个"苹果"

    输出对齐后的概念向量直接喂给感受层（sentience），感受层对概念
    响应（如 apple 概念 → familiarity 升高），实现跨模态统一感受。
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("brain.cognitive_coder")

# ── 概念维度配置 ──
# 每个维度是一个抽象概念。概念空间是开放集，可动态扩展。
CONCEPT_NAMES: List[str] = [
    "apple",        # 0: 苹果
    "danger",       # 1: 危险
    "urgency",      # 2: 紧急
    "approval",     # 3: 审批通过
    "rejection",    # 4: 拒绝
    "escalation",   # 5: 升级
    "query",        # 6: 查询/疑问
    "chitchat",     # 7: 闲聊
    "familiarity",  # 8: 熟悉
    "novelty",      # 9: 新颖
]

CONCEPT_DIMS = len(CONCEPT_NAMES)

# 概念索引映射
CONCEPT_IDX: Dict[str, int] = {name: i for i, name in enumerate(CONCEPT_NAMES)}


class ConceptRegistry:
    """概念空间开放集注册表。

    初始概念空间固定（CONCEPT_NAMES），但支持动态注册新概念
    （如视觉认出'香蕉'→register('banana')→分配新维度）。

    参照 neuro_registry.InputRegistry 模式：
    - 初始固定概念
    - register(name) 动态分配新维度
    - get/all 查询
    """

    def __init__(self, initial: Optional[List[str]] = None):
        self.names: List[str] = list(initial or CONCEPT_NAMES)
        self.idx: Dict[str, int] = {name: i for i, name in enumerate(self.names)}
        self._next_slot = len(self.names)
        # 概念别名（中文名等）：alias → canonical name
        self.aliases: Dict[str, str] = {}

    def register(self, name: str, aliases: Optional[List[str]] = None) -> int:
        """注册新概念，返回维度索引。已存在则返回原索引。

        Args:
            name: 规范概念名（如 banana）
            aliases: 别名列表（如 ["香蕉"]），用于多语言/多模态匹配
        """
        if name in self.idx:
            return self.idx[name]
        idx = self._next_slot
        self._next_slot += 1
        self.names.append(name)
        self.idx[name] = idx
        if aliases:
            for a in aliases:
                self.aliases[a] = name
        return idx

    def resolve(self, token: str) -> Optional[str]:
        """解析 token 到规范概念名（含别名）。"""
        if token in self.idx:
            return token
        return self.aliases.get(token)

    def get(self, name: str) -> Optional[int]:
        """查询概念维度索引。"""
        return self.idx.get(name)

    def all(self) -> List[str]:
        """全部概念名。"""
        return list(self.names)

    def __len__(self) -> int:
        return len(self.names)


@dataclass
class ConceptVector:
    """统一概念向量：多模态对齐后的认知表征。

    每个维度 [0,1] 表示该概念的激活强度。
    """
    concepts: Dict[str, float] = field(default_factory=dict)
    modality_sources: Dict[str, List[str]] = field(default_factory=dict)  # 概念 → 贡献模态
    aligned_at: str = ""
    # Phase 3 跨感官串行绑定：模态激活顺序（先激活=引导）。
    # {"text": 0.5, "visual": 0.1} timestep 小=先激活（视频帧最密）。
    activation_order: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "concepts": {k: round(v, 3) for k, v in self.concepts.items()},
            "modality_sources": self.modality_sources,
            "aligned_at": self.aligned_at,
            "activation_order": self.activation_order,
        }

    def to_vector(self) -> List[float]:
        """转固定维度向量。"""
        return [self.concepts.get(name, 0.0) for name in CONCEPT_NAMES]

    def dominant(self, top: int = 3) -> List[Dict[str, Any]]:
        """Top-N 主导概念。"""
        sorted_c = sorted(self.concepts.items(), key=lambda x: x[1], reverse=True)
        return [
            {"concept": k, "strength": round(v, 3)}
            for k, v in sorted_c[:top]
            if v > 0.05
        ]


# ── 模态特征定义 ──
# 视觉特征维度
VISUAL_FEATURES = ["red", "green", "blue", "round", "square", "large", "small", "bright", "dark", "edge"]
# 关键：edge（边缘密度）是灰阶业务图标的真正判别特征——9 维全图统计量
# （red/green/blue 在灰图上=亮度，颜色维信息量为零）无法区分 danger(edge 0.28)
# vs query(edge 0.44)，实测 4 概念 edge 单调：approval 0.15 < danger 0.28 <
# urgency 0.37 < query 0.44。加入 edge 后 10 维特征 kNN 99% 可分。
# 音频特征维度
AUDIO_FEATURES = ["loudness", "pitch", "rhythm"]
# 文本语义特征维度（低层特征，非概念；SNN 学习特征→概念推理）
TEXT_FEATURES = [
    "urgent_marker",   # 紧急标记（urgent/asap/立即/加急）
    "risk_marker",     # 风险标记（danger/risk/critical/违规）
    "has_number",      # 数值存在（有金额/数量）
    "query_marker",    # 疑问句（?/请问/查询）
    "approval_marker", # 审批标记（批准/同意/通过）
    "rejection_marker",# 拒绝标记（拒绝/驳回）
    "greeting_marker", # 问候标记（hello/hi/你好）
    "apple_marker",    # 苹果标记（apple/苹果）
    "novelty_marker",  # 新颖标记（新/方案/建议/想法）
    "escalation_marker",# 升级标记（上报/升级/转交/处理）
]

# 概念的先验特征（规则式初始化用，Phase 2 可被 SNN 学习替代）
# 视觉：红+圆→apple，暗+红→danger，亮→novelty
# 业务概念先验用 bright/edge（灰阶图标判别特征）：
# - approval: bright 极亮（0.94，对勾镂空）
# - urgency: bright 中亮（0.78，闪电）+ edge 中等
# - query: edge 最高（0.44，放大镜边框细密）
# - danger: bright 中暗（0.56，三角实心）
# 注：先验特征名是布尔放电（阈值 0.5），bright>0.5 全放电无区间区分，
# 真正区间判别靠 _visual_to_concepts 规则教师（蒸馏教师）。
_VISUAL_CONCEPT_PRIOR = {
    "apple": ["red", "green", "round"],
    "danger": ["dark", "red"],
    "novelty": ["bright"],
    "approval": ["bright"],
    "query": ["bright", "edge"],
    "urgency": ["bright", "edge"],
}
# 音频：响度+音调→danger/urgency
_AUDIO_CONCEPT_PRIOR = {
    "danger": ["loudness", "pitch"],
    "urgency": ["loudness", "pitch"],
}
# 文本：低层语义特征→概念（三模态对称）
_TEXT_CONCEPT_PRIOR = {
    "urgency": ["urgent_marker"],
    "danger": ["risk_marker"],
    "approval": ["approval_marker"],
    "rejection": ["rejection_marker"],
    "query": ["query_marker"],
    "chitchat": ["greeting_marker"],
    "apple": ["apple_marker"],
    "novelty": ["novelty_marker"],
    "escalation": ["escalation_marker"],
}

# P1 开放集领域业务名词：首次出现在文本时注册为开放集概念
# （concept_registry），使 SNN 建立概念→语块连接。
# 这些是 ZZCC OA 常见业务词，非穷尽——新词可继续追加。
_OPEN_SET_BUSINESS_TERMS = (
    "报销", "发票", "请款", "借款", "请假", "休假", "年假", "事假", "病假",
    "库存", "采购", "订货", "补货", "请购", "预算", "合同", "审批",
    "考勤", "打卡", "薪资", "工资", "绩效", "任务", "项目", "会议",
    "公告", "通讯录", "日报", "周报", "纪要", "网盘", "表单", "流程",
)


# ── 模态专用 SNN 编码器 ──
class ModalSNNEncoder:
    """模态专用 SNN 编码器。

    每个模态一个小 SNN：
    - 输入层 = 模态特征维度（视觉 9 / 音频 3）
    - 隐藏层 = 每个概念一个检测神经元
    - 输出层 = 概念激活（CONCEPT_DIMS）

    用规则式先验初始化连接（特征→概念的先验映射），
    再用蒸馏/对比学习训练。Phase 2 核心。

    使用本地轻量脉冲网络（复用 SNN 类，纯 Python，无重依赖）。
    """

    def __init__(self, modality: str, feature_names: List[str], concept_prior: Dict[str, List[str]],
                 registry: Optional[ConceptRegistry] = None,
                 prior_weights: Optional[Dict[str, Dict[str, float]]] = None):
        self.modality = modality
        self.feature_names = list(feature_names)
        self.concept_prior = concept_prior
        # 连续权重先验（方向二：布尔先验 → 连续权重，机制性根因）。
        # prior_weights[concept][feat] = 权重。None 时回退布尔逻辑
        # （单特征 1.5 / 多特征 0.9），向后兼容现有调用与测试。
        self.prior_weights = prior_weights or {}
        # 连续权重模式：显式传 prior_weights 才启用动态阈值（概念检测层阈值=
        # 权重和×比例）。布尔模式（默认）保持阈值 1.0 向后兼容。
        self._use_continuous_weights = bool(prior_weights)
        self._continuous_threshold_ratio = 0.7
        self.registry = registry or ConceptRegistry()
        self.num_features = len(self.feature_names)
        # 神经元布局：0..num_features-1 输入，num_features..num_features+len(registry)-1 概念检测，+len 输出
        self._input_start = 0
        self._hidden_start = self.num_features
        self._output_start = self.num_features + len(self.registry)
        self.num_neurons = self._output_start + len(self.registry)

        # 纯 Python 脉冲网络状态（轻量，不依赖 SNN 类避免循环依赖）
        self._init_network()

        # ── 输入侧增益回路（z-score 归一化回路）──
        # 移植自"把算法翻译成神经结构"：外层 CognitiveCoder 已用 z-score 自适应
        # 判别（增强集 88.5%），但视觉 SNN 内部仍是固定阈值 0.5（增强集 0/24）。
        # 本回路把同一套 z-score 搬进 SNN 输入侧：注入前减均值、除标准差，
        # 让同一套固定阈值在不同数据集分布下保持判别力（分布漂移的根因）。
        # 增量统计（EMA），不新增神经元、不动拓扑、不动核心区。
        # enable_gain_loop=True 才启用，向后兼容（不破坏现有固定阈值测试）。
        # 注意：bool("0")==True（非空字符串），必须用 =="1" 判断，否则默认 "0" 误启。
        self.enable_gain_loop = os.environ.get("BRAIN_SNN_GAIN_LOOP", "0") == "1"
        self._gain_means: Dict[str, float] = {}
        self._gain_stds: Dict[str, float] = {}
        self._gain_counts: Dict[str, int] = {}
        self._gain_ema_alpha: float = 0.15
        self._gain_z_floor: float = 0.02  # 归一化下限（防除零 + 防负值）
        self._gain_z_ceil: float = 1.0   # 归一化上限（脉冲输入值域 0~1）

        # ── 预测编码（Predictive Coding）回路 ──
        # 核心：预测层用当前上下文预测下一特征（EMA 预测器），
        # 误差层 = 实际 - 预测（预测误差）。预测误差驱动注意力：
        #   可预测输入（误差≈0）→ 弱响应（习惯化）
        #   新奇输入（误差大）→ 强响应（注意力/好奇心）
        # 这是"预测误差驱动注意力"的神经基础（Rao & Ballard 1999）。
        # 与增益回路同构：增量统计、不新增神经元、不动拓扑。
        # enable_predictive_coding=True 才启用，向后兼容。
        # 注意：bool("0")==True（非空字符串），必须用 =="1" 判断，否则默认 "0" 误启。
        self.enable_predictive_coding = os.environ.get("BRAIN_SNN_PREDICTIVE", "0") == "1"
        self._pred_means: Dict[str, float] = {}   # 预测层：特征 EMA 预测值
        self._pred_alpha: float = 0.25            # 预测器 EMA 速率（预测下一值）
        self._pred_gain: float = 1.0              # 误差注入增益（预测误差放大倍数）
        self._pred_floor: float = 0.02            # 归一化下限
        self._pred_ceil: float = 1.0              # 归一化上限
        self._pred_count: Dict[str, int] = {}     # 每特征预测计数（冷启动保护）
        self._pred_min_count: int = 3             # 冷启动后预测才生效（前 3 次无预测）

    def _predictive_error(self, fname: str, fval: float) -> float:
        """预测编码：计算特征预测误差，映射回 [0,1] 注入域。

        预测误差 = 实际值 - 预测值（EMA 预测器预测下一特征值）。
        误差大（新奇）→ 注入接近 1（强响应）；误差小（可预测）→ 注入接近
        下限（弱响应，习惯化）。这正是预测误差驱动注意力：

            可预测（err≈0）→ 弱响应：系统已习惯，无需额外注意
            新奇（err大）→ 强响应：需分配注意力/好奇心

        Args:
            fname: 特征名
            fval: 实际特征值

        Returns:
            注入值（0~1，误差越大越强）
        """
        if not self.enable_predictive_coding:
            return fval
        n = self._pred_count.get(fname, 0)
        if n < self._pred_min_count:
            return fval  # 冷启动：无预测值，注入实际值（不惩罚首次遇到）
        pred = self._pred_means.get(fname, fval)
        err = abs(fval - pred)
        # 误差增益：err∈[0,1] 映射到注入域。误差大→接近1（强响应）。
        scaled = self._pred_floor + err * self._pred_gain
        return max(self._pred_floor, min(self._pred_ceil, scaled))

    def _predictive_update(self, features: Dict[str, float]) -> None:
        """预测层增量更新（EMA 预测下一值）。

        在 distill_step（训练）时更新，encode/encode_windowed 推理时只读
        （与"推理≠学习"原则一致）。
        """
        if not self.enable_predictive_coding:
            return
        alpha = self._pred_alpha
        for fname, fval in features.items():
            if fname not in self.feature_names:
                continue
            n = self._pred_count.get(fname, 0)
            cur = self._pred_means.get(fname, fval)
            if n == 0:
                new = fval
            else:
                new = (1 - alpha) * cur + alpha * fval
            self._pred_means[fname] = new
            self._pred_count[fname] = n + 1

    def predictive_stats(self) -> Dict[str, Dict[str, float]]:
        """预测层统计（供看板/API：哪些特征已建立预测）。"""
        return {
            f: {"pred": round(self._pred_means.get(f, 0.0), 4),
                "count": self._pred_count.get(f, 0)}
            for f in self.feature_names
            if self._pred_count.get(f, 0) > 0
        }

    def _concept_count(self) -> int:
        """当前概念数（实例级，支持动态注册）。"""
        return len(self.registry)

    # ── 输入侧增益回路（z-score 归一化回路）──
    def _gain_normalize(self, fname: str, fval: float) -> float:
        """增益回路：把原始特征值经 z-score 归一化映射回 [0,1] 脉冲域。

        移植自算法（把算法翻译成神经结构）：外层 CognitiveCoder 的 z-score
        自适应判别（增强集 88.5%）在 SNN **外部**生效，而 SNN 内部仍用固定
        阈值 0.5（增强集 0/24）——因为不同数据集特征分布不同，固定阈值无法
        适配。本回路把同一套 z-score 搬进 SNN 输入侧，让固定阈值在任何分布下
        都有判别力。

        实现：z = (v - mean) / std（均值累加器 - 实际输入 = 差分，除标准差 = 增益校正），
        再线性映射回脉冲域。均值/标准差由增量统计回路（_gain_update）在线维护。

        回路未启用或统计样本不足（<2）时返回原值（向后兼容固定阈值行为）。

        Args:
            fname: 特征名
            fval: 原始特征值（0~1）

        Returns:
            归一化后的注入值（0~1）
        """
        if not self.enable_gain_loop:
            return fval
        n = self._gain_counts.get(fname, 0)
        if n < 2:
            return fval  # 统计不足：不冒险改动注入（固定阈值行为）
        m = self._gain_means.get(fname, fval)
        s = self._gain_stds.get(fname, 0.0)
        if s < 1e-6:
            return fval  # 标准差为零（特征恒定）：无法归一化
        z = (fval - m) / s
        # 线性映射回 [0,1] 脉冲域：z=0（等于均值）→ 0.5（阈值边界）
        # 对称映射，保持判别方向的相对关系（高于均值 → >0.5 → 可触发阈值）
        scaled = 0.5 + z * 0.5
        return max(self._gain_z_floor, min(self._gain_z_ceil, scaled))

    def _gain_update(self, features: Dict[str, float]) -> None:
        """增益回路增量统计（在线学习：均值/标准差 + 样本计数）。

        均值用 EMA 平滑（抗抖）；标准差用增量方差（E[x²] - E[x]²）。
        与外层 update_visual_reference 的 EMA 同构，但作用在 SNN 输入侧，
        让 SNN 自身的阈值判别适配当前数据分布。

        在 distill_step 里调用（训练时更新统计）；encode/encode_windowed 只读
        （推理时不污染统计，与"推理≠学习"原则一致）。
        """
        if not self.enable_gain_loop:
            return
        alpha = self._gain_ema_alpha
        for fname, fval in features.items():
            if fname not in self.feature_names:
                continue
            n = self._gain_counts.get(fname, 0)
            cur_m = self._gain_means.get(fname, fval)
            cur_s2 = self._gain_stds.get(fname, 0.0) ** 2
            if n == 0:
                new_m = fval
                new_s2 = 0.0
            else:
                new_m = (1 - alpha) * cur_m + alpha * fval
                # 增量方差：EMA 平方均值 - 均值的平方（保正）
                new_s2 = (1 - alpha) * (cur_s2 + cur_m * cur_m)
                new_s2 += alpha * fval * fval
                new_s2 -= new_m * new_m
                if new_s2 < 0:
                    new_s2 = 0.0
            self._gain_means[fname] = new_m
            self._gain_stds[fname] = float(new_s2 ** 0.5)
            self._gain_counts[fname] = n + 1

    def gain_stats(self) -> Dict[str, Dict[str, float]]:
        """返回增益回路统计（供看板/API 观察：哪些特征已学习分布）。"""
        return {
            f: {
                "mean": round(self._gain_means.get(f, 0.0), 4),
                "std": round(self._gain_stds.get(f, 0.0), 4),
                "count": self._gain_counts.get(f, 0),
            }
            for f in self.feature_names
            if self._gain_counts.get(f, 0) > 0
        }

    def _normalize_prior(self, concept: str) -> Dict[str, float]:
        """归一化概念先验为连续权重 dict。

        方向二：布尔先验 → 连续权重。
        - prior_weights[concept] 显式给出 → 直接用（连续权重，表达连续阈值/贡献度）
        - 否则回退布尔逻辑：单特征 1.5 / 多特征 0.9（向后兼容）

        Returns:
            {feat: weight}，空 dict 表示无先验（突触发生兜底）
        """
        # 显式连续权重优先
        if concept in self.prior_weights and self.prior_weights[concept]:
            return dict(self.prior_weights[concept])
        # 回退布尔逻辑
        feats = self.concept_prior.get(concept, [])
        if not feats:
            return {}
        w = 1.5 if len(feats) <= 1 else 0.9
        return {f: w for f in feats}

    def register_feature(self, name: str) -> int:
        """动态注册新感知特征（开放集）。

        新物体特征（如 yellow/curved）动态注册，扩展输入层维度。
        注册后重建网络（输入→概念检测→输出），概念先验连接重建。

        Args:
            name: 特征名（如 yellow）

        Returns:
            特征索引（已存在则返回原索引）
        """
        if name in self.feature_names:
            return self.feature_names.index(name)
        # 追加特征，重建网络布局
        self.feature_names.append(name)
        self.num_features = len(self.feature_names)
        self._hidden_start = self.num_features
        self._output_start = self.num_features + len(self.registry)
        self.num_neurons = self._output_start + len(self.registry)
        # 重建网络（保留 registry 概念，先验连接重建）
        self._init_network()
        return self.num_features - 1

    def _init_network(self):
        """初始化完整 SNN 实例（升级：真正的脉冲动力学 + STDP）。

        神经元布局：
        - 0..F-1 输入层（特征，阈值 0.5）
        - F..F+C-1 概念检测层（阈值 0.5，先验连接）
        - F+C..F+2C-1 概念输出层（阈值 0.3）

        用 snn.py 的完整 SNN 类建拓扑，enable_hebbian 控制 STDP。
        蒸馏（有监督）用 set_weight 直接更新，推理时 enable_hebbian=False
        防意外 LTD（主 SNN 的 Hebbian bug 教训）。
        """
        from services.brain.snn import SNN, NeuronType

        self._input_start = 0
        self._hidden_start = self.num_features
        self._output_start = self.num_features + len(self.registry)
        total = self._output_start + len(self.registry)
        self.num_neurons = total

        # 完整 SNN 实例
        self.snn = SNN(num_neurons=total)
        # 输入层：特征神经元
        for i in range(self.num_features):
            self.snn.add_neuron(i, NeuronType.INPUT, threshold=0.5)
        # 概念检测层：布尔模式阈值 1.0（AND 门）；连续权重模式阈值=权重和×比例
        # （方向二：连续权重让概念对特征组合敏感，权重和越高越易触发）。
        # 布尔模式向后兼容（现有测试依赖 threshold=1.0）；连续权重模式
        # 用权重和动态阈值，避免单特征高权重（如 bright:1.4）在任何输入触发。
        for i in range(self._hidden_start, self._output_start):
            if self._use_continuous_weights:
                # 概念索引：i - _hidden_start
                cidx = i - self._hidden_start
                if 0 <= cidx < len(self.registry.all()):
                    concept = self.registry.all()[cidx]
                    wsum = sum(self._normalize_prior(concept).values())
                    thr = max(0.8, wsum * self._continuous_threshold_ratio)
                else:
                    thr = 1.0
                self.snn.add_neuron(i, NeuronType.EXCITATORY, threshold=thr)
            else:
                self.snn.add_neuron(i, NeuronType.EXCITATORY, threshold=1.0)
        # 概念输出层
        for i in range(self._output_start, total):
            self.snn.add_neuron(i, NeuronType.OUTPUT, threshold=0.3)

        # 先验连接：特征 → 概念检测（连续权重，方向二）。
        # 布尔逻辑（单特征 1.5 / 多特征 0.9）由 _normalize_prior 归一化，
        # prior_weights 显式给定则用连续权重（表达连续阈值/贡献度）。
        for cidx, concept in enumerate(self.registry.all()):
            wmap = self._normalize_prior(concept)
            for feat, w in wmap.items():
                if feat in self.feature_names:
                    fidx = self.feature_names.index(feat)
                    self.snn.connect(fidx, self._hidden_start + cidx, weight=w)
        # 概念检测 → 概念输出
        self._rebuild_hidden_output()
        # 推理时禁用 Hebbian（防意外 LTD）
        self.snn.enable_hebbian = False
        # 移植回路记录：_port_nearest_centroid 产出，供 ported_readout 读取
        self.ported_records: List[Dict[str, Any]] = []

    def _set_weight(self, src: int, tgt: int, w: float):
        """更新完整 SNN 权重（连接不存在则新建，兼容轻量模型 setdefault）。"""
        if hasattr(self, "snn"):
            conn = self.snn.out_edges.get(src, {}).get(tgt)
            if conn:
                self.snn.set_weight(src, tgt, w)
            else:
                # 新连接：connect 建连接（延迟 1，默认阈值传播）
                self.snn.connect(src, tgt, weight=max(0, min(3.0, w)), step=1)
        else:
            self.weights.setdefault(src, {})[tgt] = w

    def _get_weight(self, src: int, tgt: int) -> float:
        """读取完整 SNN 权重（兼容轻量模型回退）。"""
        if hasattr(self, "snn"):
            conn = self.snn.out_edges.get(src, {}).get(tgt)
            return conn.weight if conn else 0.0
        return self.weights.get(src, {}).get(tgt, 0.0)

    def encode(self, features: Dict[str, float]) -> Dict[str, float]:
        """模态特征 → 概念激活（完整 SNN 脉冲传播）。

        输入特征注入 → 概念检测神经元积分 → 放电 → 概念输出激活。
        返回 {concept: activation}。
        """
        # 推理时禁用 Hebbian（防意外 LTD）
        self.snn.enable_hebbian = False
        # 重置状态（清前次编码残留膜电位/事件，不清权重）
        self.snn.reset()
        # 1. 注入输入特征（增益中性：概念编码不需连续通道 gain，
        # 避免 gain(1+s*0.55) 放大传播导致单特征误激活）。
        # 增益回路启用时，注入前经 z-score 归一化（分布漂移根因的结构性修复）。
        # 预测编码启用时，注入经预测误差调制（可预测→弱、新奇→强）。
        for fname, fval in features.items():
            if fname in self.feature_names:
                iv = self._gain_normalize(fname, fval)
                iv = self._predictive_error(fname, iv)
                self.snn.inject_input(self.feature_names.index(fname), iv)

        # 2. 脉冲传播（输入→概念检测→概念输出）
        activations: Dict[str, float] = {}
        max_act: Dict[int, float] = {}
        for _ in range(5):
            self.snn.step()
            out = self.snn.get_outputs()
            for nid, firing in out.items():
                if firing:
                    cidx = nid - self._output_start
                    if 0 <= cidx < self._concept_count():
                        max_act[nid] = max(max_act.get(nid, 0.0), 1.0)
        # 3. 概念激活（放电即激活；膜电位已清零，用放电记录）
        for cidx in range(self._concept_count()):
            out_nid = self._output_start + cidx
            if out_nid in max_act:
                activations[self.registry.all()[cidx]] = 1.0
        return activations

    def encode_windowed(self, window_features: List[Dict[str, float]]) -> List[Dict[str, float]]:
        """逐窗口注入（主动感知 Phase 1：扫视路径时间编码）。

        与 encode() 不同：不每次 reset()，保留膜电位残留作为序列记忆
        （LIF 天然：前窗口放电残留影响后窗口，形成时间编码）。

        设计（active_perception_phase1.md §5）：
        - 时间步 t 注入窗口 W_t 特征 → 脉冲传播 → 记录窗口概念激活
        - 注意力焦点 = 特定时间步的放电模式
        - 扫视顺序 = 时间编码

        Args:
            window_features: 窗口特征序列 [{feat: val}, ...]（按扫视顺序）

        Returns:
            [{concept: activation}, ...] 每窗口概念激活序列
        """
        self.snn.enable_hebbian = False
        self.snn.reset()  # 一次性重置（清前次编码残留，但逐窗口保留内部残留）
        results: List[Dict[str, float]] = []
        for wf in window_features:
            # 注入当前窗口特征（增益回路：只读归一化；预测编码：误差调制）
            for fname, fval in wf.items():
                if fname in self.feature_names:
                    iv = self._gain_normalize(fname, fval)
                    iv = self._predictive_error(fname, iv)
                    self.snn.inject_input(self.feature_names.index(fname), iv)
            # 脉冲传播（时间步）
            max_act: Dict[int, float] = {}
            for _ in range(5):
                self.snn.step()
                out = self.snn.get_outputs()
                for nid, firing in out.items():
                    if firing:
                        cidx = nid - self._output_start
                        if 0 <= cidx < self._concept_count():
                            max_act[nid] = max(max_act.get(nid, 0.0), 1.0)
            # 本窗口概念激活（放电即激活，不 reset——保留残留）
            act: Dict[str, float] = {}
            for cidx in range(self._concept_count()):
                out_nid = self._output_start + cidx
                if out_nid in max_act:
                    act[self.registry.all()[cidx]] = 1.0
            results.append(act)
        return results

    def distill_step(self, features: Dict[str, float], teacher: Dict[str, float], eta: float = 0.05):
        """蒸馏训练：让 SNN 逼近规则式教师编码。

        对教师激活的概念，加强其特征→概念检测的连接；
        对教师未激活的概念，削弱（如果误激活）。

        Args:
            features: 模态特征
            teacher: 规则式教师编码 {concept: strength}
            eta: 学习率
        """
        # ── 脉冲前向 + STDP（方向2：真正的脉冲学习） ──
        # 训练时启用 Hebbian：特征放电→概念检测跟随（step+2 窗口）→LTP
        # 时序因果强化教师概念的路径；delta 规则下方补突触发生（新连接）
        # 增益回路：训练时更新统计（推理只读，不污染）
        self._gain_update(features)
        # 预测编码：训练时更新预测器（推理只读）
        self._predictive_update(features)
        self.snn.enable_hebbian = True
        self.snn.reset()
        for fname, fval in features.items():
            if fname in self.feature_names:
                iv = self._gain_normalize(fname, fval)
                iv = self._predictive_error(fname, iv)
                self.snn.inject_input(self.feature_names.index(fname), iv)
        for _ in range(4):
            self.snn.step()
        self.snn.enable_hebbian = False

        for concept, t_val in teacher.items():
            cidx = self.registry.get(concept)
            if cidx is None:
                continue
            hid = self._hidden_start + cidx
            if t_val > 0.3:
                # 教师激活：加强该概念的特征连接
                feats = self._normalize_prior(concept)
                # 无先验特征 → 突触发生：用输入高幅值特征建立连接
                if not feats:
                    feats = {f: 1.0 for f, v in features.items() if v > 0.5}
                else:
                    # 先验特征全不放电（如 bright 未传入=0.0）时回退高幅值兜底，
                    # 否则先验会挡住突触发生导致概念学不到（test_approve_feedback
                    # 传 {red:0.9,round:0.9} 无 bright，改前无先验走兜底能学，
                    # 改后 approval 先验 ["bright"] 挡死）。
                    active = {f for f in feats if f in self.feature_names and features.get(f, 0.0) > 0.5}
                    if not active:
                        active = {f for f, v in features.items() if v > 0.5}
                    if active:
                        feats = {f: feats.get(f, 1.0) for f in active}
                for feat, w in feats.items():
                    if feat in self.feature_names:
                        fidx = self.feature_names.index(feat)
                        cur = self._get_weight(fidx, hid)
                        self._set_weight(fidx, hid, min(3.0, cur + eta * max(0.5, w)))
            else:
                # 教师未激活：削弱该概念连接（如果过高）
                feats = self._normalize_prior(concept)
                for feat in feats:
                    if feat in self.feature_names:
                        fidx = self.feature_names.index(feat)
                        cur = self._get_weight(fidx, hid)
                        if cur > 0.3:
                            self._set_weight(fidx, hid, max(0.1, cur - eta * 0.5))

        # ── 非教师概念的抑制（防 winner-take-all 坍缩）──
        # 原实现只遍历 teacher.items()，**不在教师字典里的概念永不衰减**。
        # apple 的先验连接（red/green/round→apple）几乎对任何输入都触发
        # Hebbian LTP，只增不减，最终主导所有样本：实测 7 个不同语义图标
        # 全部坍缩到 apple(1.00)，真标签蒸馏也救不回。
        # 现对未激活概念施加衰减，让被拒概念的先验连接逐步弱化。
        # 关键修复：Hebbian 阶段（enable_hebbian=True）会**全局**加强所有先验边，
        # 包括非 teacher 概念的 apple/novelty——实测一次蒸馏 apple 边净增 +0.175，
        # 而非教师衰减仅 eta*0.5=-0.025，远不足以抵消 → 坍缩。
        # 将非教师衰减提升到 eta*4（=0.20 > 0.175），确保非教师概念边**净衰减**，
        # 方向正确：teacher 概念加强、非 teacher 概念抑制。
        active = {c for c, v in teacher.items() if v > 0.3}
        for name in self.registry.all():
            if name in active:
                continue
            nidx = self.registry.get(name)
            if nidx is None:
                continue
            nhid = self._hidden_start + nidx
            for feat in self._normalize_prior(name):
                if feat in self.feature_names:
                    fidx = self.feature_names.index(feat)
                    cur = self._get_weight(fidx, nhid)
                    if cur > 0.05:
                        self._set_weight(fidx, nhid, max(0.0, cur - eta * 4))

    def register_concept(self, name: str, prior_features: Optional[List[str]] = None) -> int:
        """动态注册新概念（开放集）。

        新概念分配新维度，并建立先验特征→概念检测连接。

        Args:
            name: 概念名（如 banana）
            prior_features: 先验特征列表（如 ["yellow", "curved"]）

        Returns:
            新概念维度索引
        """
        from services.brain.snn import NeuronType
        cidx = self.registry.register(name)
        # 更新输出层起始位置：隐藏层容量 = 概念数，输出层紧随其后
        # 关键：保证隐藏层与输出层不重叠（_output_start >= _hidden_start + len(registry)）
        self._output_start = self.num_features + len(self.registry)
        # 扩展神经元容量（完整 SNN：add_neuron）
        new_num_neurons = self._output_start + len(self.registry)
        if new_num_neurons > self.num_neurons:
            # 新增概念检测神经元：连续权重模式用动态阈值，否则 AND 门阈值 1.0
            for i in range(self.num_neurons, new_num_neurons):
                if i >= self._hidden_start and i < self._output_start:
                    if self._use_continuous_weights:
                        cidx = i - self._hidden_start
                        if 0 <= cidx < len(self.registry.all()):
                            cn = self.registry.all()[cidx]
                            wsum = sum(self._normalize_prior(cn).values())
                            thr = max(0.8, wsum * self._continuous_threshold_ratio)
                        else:
                            thr = 1.0
                        self.snn.add_neuron(i, NeuronType.EXCITATORY, threshold=thr)
                    else:
                        self.snn.add_neuron(i, NeuronType.EXCITATORY, threshold=1.0)
                else:
                    self.snn.add_neuron(i, NeuronType.OUTPUT, threshold=0.3)
            self.num_neurons = new_num_neurons

        # 建立先验连接（连续权重：prior_weights 优先，否则布尔逻辑归一化）
        if prior_features:
            # 显式连续权重或布尔逻辑（单特征 1.5 / 多特征 0.9）
            if name in self.prior_weights and self.prior_weights[name]:
                wmap = dict(self.prior_weights[name])
            else:
                w = 1.5 if len(prior_features) <= 1 else 0.9
                wmap = {f: w for f in prior_features}
            for feat, w in wmap.items():
                if feat in self.feature_names:
                    fidx = self.feature_names.index(feat)
                    self._set_weight(fidx, self._hidden_start + cidx, w)
        # 重建所有 hidden→output 连接（用新的 _output_start，保证不重叠）
        self._rebuild_hidden_output()
        return cidx

    def _port_nearest_centroid(self, centroids: Dict[str, Dict[str, float]],
                               means: Dict[str, float],
                               stds: Dict[str, float],
                               features: Optional[List[str]] = None,
                               ewc: float = 3.0) -> List[Dict[str, Any]]:
        """移植“最近质心判别”为神经回路（结构即知识）。

        数学依据：
            E_c = Σ(x_k - q_{c,k})² = Σx_k² - 2·q_c·x + Σq_c²
            前两项对所有概念 c 相同 → 判别等价于取 q_c·x 最大者
        因此每个概念一个累加器 P_c，入边权重 = 质心分量（z-score 归一化），
        加侧向抑制做赢者通吃。**零手工判别代码**——判别逻辑完全由突触权重承载。

        移植内容不豁免（符合 SNN 自主性原则）：
        - 带 provenance 标记，SNN 能认知“哪些是移植的”
        - 不豁免发育修剪门控（keep_weight 同样生效）
        - Hebbian 更新受 EWC 缩放（防固化知识被打穿，Δw 实测 -1.90→-0.475）

        Args:
            centroids: {concept: {feat: value}} 质心（概念质心）
            means/stds: 归一化系数（与质心同分布）
            features: 参与判别的特征维（默认取质心首维顺序）
            ewc: 移植突触固化重要性（0=完全可塑, 1=完全固化）

        Returns:
            移植记录 [{neuron_id, concept, provenance, edges:[(src,tgt,w)]}]
        """
        if not hasattr(self, "snn") or not centroids:
            return []
        from services.brain.snn import NeuronType
        feats = features or list(next(iter(centroids.values())).keys())
        # 分配新的自由累加器（ID 递增，不破坏 _output_start 布局）
        base = self.num_neurons
        records: List[Dict[str, Any]] = []
        for cidx, (concept, cen) in enumerate(centroids.items()):
            pid = base + cidx
            # 关键：累加器阈值设极高（1e9）→ **永不放电**。
            # 膜电位 = Σ w_f·x_f = q·x 亲和点积（最近质心的数学等价式）。
            # 若阈值设 0.5（默认），输入特征会直接打穿累加器→放电→膜电位清零，
            # 读出全废（实测 0/24）。高阈值让累加器只做积分不放电，膜电位持续累积。
            self.snn.add_neuron(pid, NeuronType.EXCITATORY, threshold=1e9, decay=0.95)
            edges = []
            for k, feat in enumerate(feats):
                if feat not in self.feature_names:
                    continue
                m, s = means.get(feat, 0.0), stds.get(feat, 1.0)
                z = (cen.get(feat, 0.0) - m) / s if s else 0.0
                w = 0.3 + 0.7 * min(1.0, max(0.0, (z + 1.5) / 3.0))
                self.snn.connect(self.feature_names.index(feat), pid, weight=w, step=1)
                edges.append((self.feature_names.index(feat), pid, w))
            # 侧向抑制：膜电位读出模式下已无需（赢者通吃由读出层做：取膜电位最大者）。
            # 保留边以兼容 provenance 记录，但不建连接（避免干扰积分）。
            for (src, tgt, _w) in edges:
                conn = self.snn.out_edges.get(src, {}).get(tgt)
                if conn:
                    conn.provenance = f"ported:nearest_centroid:{concept}"
                    conn.ewc = ewc
            records.append({"neuron_id": pid, "concept": concept,
                            "provenance": f"ported:nearest_centroid:{concept}",
                            "edges": edges})
        # num_neurons 已由 add_neuron 递推更新
        return records

    def ported_readout(self, firing: Dict[int, int]) -> Dict[str, float]:
        """读取移植累加器的放电模式 → {concept: activation}（赢者通吃胜出者=1）。

        已弃用：放电读出在累加器阈值 0.5 下失效（膜电位被清零）。
        保留签名向后兼容；改用 ported_readout_potential（膜电位读出）。

        firing: {neuron_id: 窗口内放电次数}
        """
        out: Dict[str, float] = {}
        for rec in getattr(self, "ported_records", []):
            pid = rec["neuron_id"]
            f = firing.get(pid, 0)
            if f > 0:
                out[rec["concept"]] = max(out.get(rec["concept"], 0.0), 1.0)
        return out

    def ported_readout_potential(self, top_k: int = 1) -> Dict[str, float]:
        """膜电位读出（最近质心的数学等价式，取代放电读出）。

        数学依据：最近质心 argmin_c|x-q_c|² ≡ argmax_c(q_c·x - |q_c|²/2)。
        累加器膜电位 = Σ_f w_f·x_f = q·x 亲和点积。高阈值累加器不放电，
        膜电位持续累积；取膜电位最大者即最近质心胜出者。

        与放电读出的差异：放电读出受阈值/清零/不应期污染（实测 0/24）；
        膜电位读出是连续的、不受放电动力学干扰。

        Args:
            top_k: 返回膜电位最高的前 k 个概念（1=硬赢者通吃）

        Returns:
            {concept: activation}（activation = 归一化膜电位，最高者=1）
        """
        recs = getattr(self, "ported_records", [])
        if not recs or not hasattr(self, "snn"):
            return {}
        pots = {}
        for rec in recs:
            nid = rec["neuron_id"]
            if nid < self.snn.num_neurons:
                pots[rec["concept"]] = self.snn.neurons[nid].membrane
        if not pots:
            return {}
        # 归一化到 [0,1]（最高膜电位=1）
        top = max(pots.values())
        if top <= 0:
            return {}
        out: Dict[str, float] = {}
        ranked = sorted(pots.items(), key=lambda kv: kv[1], reverse=True)
        for c, v in ranked[:top_k]:
            out[c] = round(v / top, 4)
        return out

    def _rebuild_hidden_output(self):
        """重建所有 hidden→output 连接（概念数变化后调用）。

        保证隐藏层神经元（_hidden_start + cidx）连到正确的输出
        （_output_start + cidx），避免概念数变化后错位。
        """
        # 移除旧 hidden→output 连接（完整 SNN 用 disconnect）
        if hasattr(self, "snn"):
            for src in list(self.snn.out_edges.keys()):
                for tgt in list(self.snn.out_edges[src].keys()):
                    if self._hidden_start <= src < self._output_start and tgt >= self._output_start:
                        self.snn.disconnect(src, tgt)
        else:
            for src in list(self.weights.keys()):
                for tgt in list(self.weights[src].keys()):
                    if self._hidden_start <= src < self._output_start and tgt >= self._output_start:
                        del self.weights[src][tgt]
        # 重建
        for cidx in range(len(self.registry)):
            hid = self._hidden_start + cidx
            out = self._output_start + cidx
            self._set_weight(hid, out, 1.0)


# ── 模态特征提取（Phase 1 规则式） ──
def _visual_to_concepts(visual_features: Dict[str, float]) -> Dict[str, float]:
    """视觉特征 → 概念假设（规则式，Phase 1）。

    关键约束：演示概念（apple）只在彩色数据上激活。
    这批业务图标是单色的（实测 red==green==blue 恒等、saturation 恒 0），
    颜色通道退化成了亮度通道，会让 apple 规则在单色图标上误触发。
    """
    concepts: Dict[str, float] = {}
    red = visual_features.get("red", 0.0)
    green = visual_features.get("green", 0.0)
    blue = visual_features.get("blue", 0.0)
    round_s = visual_features.get("round", 0.0)
    bright = visual_features.get("bright", 0.0)
    dark = visual_features.get("dark", 0.0)
    saturation = visual_features.get("saturation", 0.0)
    edge = visual_features.get("edge", 0.0)

    # apple：需要真彩色 + 圆形轮廓。单色数据（saturation≈0）直接不产出，
    # 否则 red/green 在灰图上等于亮度，会把 document/error 误判成苹果。
    # 实测 icon-document red=green=blue=0.521 → 无闸门时 apple=0.352（误触发）。
    if saturation > 0.15:
        apple = (red + green) / 2.0 * round_s
        if apple > 0.1:
            concepts["apple"] = min(1.0, apple)

    # ── 业务概念判别（FA 语义图标，bright/edge 区间）──
    # 实测 4 概念判别特征均值：approval bright=0.94（对勾极亮镂空）、
    # urgency bright=0.78+edge=0.37（闪电）、danger bright=0.56+edge=0.28（三角）、
    # query bright=0.54+edge=0.44（放大镜边框细密）。
    # 关键：danger vs query 在 9 维全图统计上几乎不可分（bright 0.56/0.54），
    # 唯一判别轴是 edge（0.28 vs 0.44）。bright 区分 approval/urgency 层次。
    # 业务概念优先于演示概念（novelty），避免高亮图标被 novelty 抢走。
    # edge 上限钳制：icon-error 等小图边缘密度饱和到 1.0（归一化截断），
    # 是异常值而非 query 语义；FA 数据集 edge 正常范围 0.15-0.44，
    # 用 0.38<edge<0.60 窗口判 query，超上限（饱和）不判，回落 danger。
    danger_rule = (dark * 0.5 + red * 0.3)
    if bright > 0.80:
        concepts["approval"] = min(1.0, (bright - 0.80) * 5.0)
    elif bright > 0.68:
        concepts["urgency"] = min(1.0, (bright - 0.68) * 3.0)
    elif 0.38 < edge < 0.60:
        concepts["query"] = min(1.0, (edge - 0.38) * 4.0)
    elif danger_rule > 0.1:
        concepts["danger"] = min(1.0, danger_rule)

    # novelty：高亮度兜底（仅当无业务概念匹配时，避免抢 approval/urgency）
    # 演示概念不参与业务判别；业务图标（approval 0.94/urgency 0.78）已由上面
    # 区间判别覆盖，novelty 只在真正无业务语义的高亮输入上触发。
    if not any(c in concepts for c in ("approval", "urgency", "query", "danger")):
        if bright > 0.6:
            concepts["novelty"] = min(1.0, bright * 0.7)

    return concepts


# ── 自适应视觉判别（主动感知 Phase 1）──
# 固定阈值（_visual_to_concepts）无法适配不同数据集分布：增强集核心形状 bright
# 整体偏高（0.69-0.96），落进按原始 FA 调的阈值区间导致误判（danger 0.70→urgency、
# urgency 0.85→approval）。
# 自适应方案：z-score 归一化（从参考集学 mean/std）+ 最近质心判别。
# 对形状统一数据（增强集核心 4 张作参考）判别增强集全部 96 张达 90.6%
# （approval 24/24、query 24/24、danger 21/24、urgency 18/24），
# 显著优于固定阈值（增强核心仅 25%）。
# 关键：归一化系数必须来自同分布数据（参考=增强核心时 90.6%，参考=原始 FA 时 44.8%）。
# 参考质心初始用增强集核心形状（z-score 空间），场景数据可动态更新。
_VISUAL_ADAPTIVE_FEATS = ("bright", "edge", "dark", "round")

# 增强集核心形状 4 张 z-score 归一化系数（mean/std，用于输入归一化）
_VISUAL_ADAPTIVE_MEANS = {
    "bright": 0.799, "edge": 0.270, "dark": 0.201, "round": 0.506,
}
_VISUAL_ADAPTIVE_STDS = {
    "bright": 0.133, "edge": 0.112, "dark": 0.133, "round": 0.059,
}

# 增强集核心形状 z-score 空间质心（每概念，判别用）
_VISUAL_ADAPTIVE_CENTROIDS = {
    "danger": {"bright": -0.74, "edge": -0.09, "dark": 0.74, "round": 0.75},
    "approval": {"bright": 1.21, "edge": -1.34, "dark": -1.21, "round": -0.95},
    "query": {"bright": -0.82, "edge": 1.07, "dark": 0.82, "round": 0.92},
    "urgency": {"bright": 0.38, "edge": 0.27, "dark": -0.38, "round": -0.61},
}


def _visual_to_concepts_adaptive(visual_features: Dict[str, float],
                                 centroids: Optional[Dict[str, Dict[str, float]]] = None,
                                 means: Optional[Dict[str, float]] = None,
                                 stds: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """自适应视觉判别：z-score 归一化 + 最近质心。

    固定阈值无法适配不同数据集分布；用参考集学的 mean/std 归一化输入，
    再按最近质心判别。参考质心可动态更新（centroids/means/stds 参数）。

    Args:
        visual_features: 视觉特征 {bright, edge, dark, round, ...}
        centroids: 参考质心（默认增强集核心形状）
        means/stds: 归一化系数（默认增强集核心形状）

    Returns:
        {concept: strength}，只含判别出的概念
    """
    if not visual_features:
        return {}
    centroids = centroids or _VISUAL_ADAPTIVE_CENTROIDS
    means = means or _VISUAL_ADAPTIVE_MEANS
    stds = stds or _VISUAL_ADAPTIVE_STDS

    # 有效性门控：输入特征必须落在参考范围（mean±5σ）内，
    # 否则回退规则教师。测试传部分特征（如 {dark:0.9,red:0.8} 模拟暗红危险色）
    # 的 dark=0.9 远超参考（增强核心 dark 0.04-0.31），z-score 后偏离大、strength 低，
    # 不适合自适应判别（参考是完整业务图标特征范围）。
    # A5 改进：3σ→5σ 放宽（真实 FA 特征分布广，3σ 过严误杀大量合法输入）。
    for feat in ("bright", "edge", "dark"):
        raw = visual_features.get(feat, 0.0)
        m = means.get(feat, 0.0)
        s = stds.get(feat, 1.0)
        if s != 0 and abs(raw - m) > 5 * s:
            return {}  # 超出参考范围：回退规则教师

    # 归一化输入（z-score）
    z = {}
    for feat in _VISUAL_ADAPTIVE_FEATS:
        raw = visual_features.get(feat, 0.0)
        std = stds.get(feat, 1.0)
        z[feat] = (raw - means.get(feat, 0.0)) / std if std != 0 else 0.0

    # 最近质心判别
    best, best_d = None, 1e18
    for concept, cen in centroids.items():
        d = sum((z[feat] - cen.get(feat, 0.0)) ** 2 for feat in _VISUAL_ADAPTIVE_FEATS)
        if d < best_d:
            best_d, best = d, concept

    # 强度：距离越近越强（1/(1+d)）
    strength = 1.0 / (1.0 + best_d)
    return {best: strength} if best else {}


def _labeled_teacher(sample: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """从样本的真实标注构建教师信号；无标注返回 None。

    优先 "concepts"（多标签 {name: 0~1}），其次 "concept"（单标签，强度 0.9）。
    返回空字典表示「有标注字段但内容为空」，仍应优先于规则式猜测。
    """
    concepts = sample.get("concepts")
    if isinstance(concepts, dict):
        cleaned = {k: float(v) for k, v in concepts.items() if float(v) > 0}
        return cleaned
    concept = sample.get("concept")
    if concept:
        return {str(concept): 0.9}
    return None


def _text_to_concepts(text: str) -> Dict[str, float]:
    """文本特征 → 概念假设（关键词规则，Phase 1）。"""
    concepts: Dict[str, float] = {}
    if not text:
        return concepts
    t = text.lower()

    if any(k in t for k in ("苹果", "apple")):
        concepts["apple"] = 0.9
    if any(k in t for k in ("危险", "风险", "违规", "danger", "risk", "critical")):
        concepts["danger"] = 0.9
    if any(k in t for k in ("紧急", "立即", "马上", "加急", "urgent", "asap")):
        concepts["urgency"] = 0.9
    if any(k in t for k in ("批准", "同意", "通过", "审批", "approve", "approved", "ok")):
        concepts["approval"] = 0.8
    if any(k in t for k in ("拒绝", "驳回", "reject", "deny")):
        concepts["rejection"] = 0.8
    if any(k in t for k in ("升级", "上报", "escalate", "escalation")):
        concepts["escalation"] = 0.8
    if any(k in t for k in ("?", "？", "查询", "请问", "query", "how", "where", "when")):
        concepts["query"] = 0.7
    # P0 意图分类泛化（2026-12-03）：业务/查询类意图词，避免落入 chitchat。
    # 关键：这些词让 SNN 从文本自分类意图（非强制 chitchat）。
    # query 类：天气/进度/流程/怎么/为什么/什么/多少/何时/哪里/如何/汇报
    if any(k in t for k in ("天气", "气温", "温度", "预报", "weather", "temperature",
                            "进度", "进展", "progress", "status", "流程", "步骤",
                            "怎么", "怎样", "如何", "什么", "多少", "几点",
                            "何时", "什么时候", "哪里", "哪", "为什么", "原因",
                            "汇报", "报告", "总结", "summary", "report", "list")):
        concepts["query"] = max(concepts.get("query", 0.0), 0.7)
    # ── query 子类型（2026-12-09）：同一 query 意图下的主题区分 ──
    # 天气/会议/时间/状态都是 query，但应回复不同语块。
    # 子类型概念叠加在 query 之上，供 SNN 选专属语块。
    if any(k in t for k in ("天气", "气温", "温度", "预报", "weather", "temperature")):
        concepts["query_weather"] = max(concepts.get("query_weather", 0.0), 0.75)
    # 城市/地点识别（2026-12-10）：SNN 要表达含地点的天气（LLM 老师持续引导
    # 「补城市」），必须先感知到具体地点——此前 _text_to_concepts 完全不识别
    # 城市，「北京今天天气怎么样」与「今天天气怎么样」概念完全相同，SNN 无从
    # 区分，永远只能回无地点语块「今天多云转晴」。开放集概念 city:<名> +
    # 通用 location，供 SNN 经群聊反馈学会选含地点语块。
    for _city in ("北京", "上海", "广州", "深圳", "成都", "杭州", "武汉",
                  "西安", "南京", "重庆", "天津", "苏州", "青岛", "厦门",
                  "长沙", "郑州", "沈阳", "大连", "宁波", "佛山", "杭州"):
        if _city in text:
            concepts[f"city:{_city}"] = 0.8
            concepts["location"] = max(concepts.get("location", 0.0), 0.7)
            break
    if any(k in t for k in ("会议", "开会", "日程", "议程", "meeting", "schedule", "calendar")):
        concepts["query_meeting"] = max(concepts.get("query_meeting", 0.0), 0.75)
    if any(k in t for k in ("几点", "时间", "什么时候", "何时", "time", "when", "钟")):
        concepts["query_time"] = max(concepts.get("query_time", 0.0), 0.75)
    if any(k in t for k in ("进度", "进展", "状态", "完成", "写完", "finished", "done",
                            "progress", "status", "报告", "report", "总结", "summary")):
        concepts["query_status"] = max(concepts.get("query_status", 0.0), 0.75)
    # P3 回复质量：疑问评估句式（能报吗/合理吧/是否/能否）→ query。
    # 不用裸"吗"（会误伤 chitchat "在吗"），用更精确的疑问评估标记。
    if any(k in t for k in ("能否", "是否", "能报", "报吗", "合理", "可以吗",
                            "行吗", "行不行", "好使吗", "能用吗", "能批", "批吗")):
        concepts["query"] = max(concepts.get("query", 0.0), 0.7)
    # novelty 类：新/方案/想法/建议/介绍（信息增量）
    if any(k in t for k in ("新", "方案", "建议", "想法", "介绍", "计划",
                            "new", "plan", "suggest", "proposal", "idea")):
        concepts["novelty"] = 0.75
    # escalation 类：上报/升级/紧急/转交/处理
    if any(k in t for k in ("上报", "升级", "转交", "处理", "跟进", "尽快",
                            "尽快处理", "escalate", "handoff")):
        concepts["escalation"] = max(concepts.get("escalation", 0.0), 0.8)
    # rejection 类：不喜欢/不同意/反对/无法/不行
    if any(k in t for k in ("不喜欢", "不同意", "反对", "不赞同", "无法",
                            "不能", "不行", "拒绝", "reject", "dislike")):
        concepts["rejection"] = max(concepts.get("rejection", 0.0), 0.8)
    # P1 开放集业务名词：常见业务词映射到意图（报销/请假→approval，
    # 库存/采购→query）。这些词让 SNN 从文本识别业务意图，非落空。
    if any(k in t for k in ("报销", "发票", "请款", "报销单", "借款", "reimburse",
                            "请假", "休假", "年假", "事假", "病假", "leave")):
        concepts["approval"] = max(concepts.get("approval", 0.0), 0.75)
    if any(k in t for k in ("库存", "采购", "订货", "补货", "仓库", "inventory",
                            "采购单", "请购", "stock")):
        concepts["query"] = max(concepts.get("query", 0.0), 0.7)
    if any(k in t for k in ("hello", "hi", "你好", "哈哈", "呵呵", "nice", "great",
                           "早上好", "早安", "上午好", "下午好", "晚上好", "晚安",
                           "在吗", "在嘛", "哈喽", "哈啰", "你好呀", "嗨",
                           "谢谢", "感谢", "多谢", "拜拜", "再见", "嗯嗯", "好的")):
        concepts["chitchat"] = 0.7

    # ── chitchat 细粒度子概念（2026-12-17）──
    # 单一 chitchat 概念导致先验泛化：任何聊天文本召回同一批结构候选。
    # 拆 greeting/thanks/farewell 三子概念，保留 chitchat（业务拦截放行依赖），
    # 让图记忆召回可区分问候/道谢/告别语义，提升细粒度精度。
    if any(k in t for k in ("hello", "hi", "你好", "早上好", "早安", "上午好",
                           "下午好", "晚上好", "晚安", "在吗", "在嘛", "哈喽",
                           "哈啰", "你好呀", "嗨")):
        concepts["greeting"] = max(concepts.get("greeting", 0.0), 0.8)
    if any(k in t for k in ("谢谢", "感谢", "多谢", "thank", "thanks")):
        concepts["thanks"] = max(concepts.get("thanks", 0.0), 0.8)
    if any(k in t for k in ("拜拜", "再见", "bye", "goodbye", "告辞")):
        concepts["farewell"] = max(concepts.get("farewell", 0.0), 0.8)

    # ── 通用结构化逻辑：数学计算（非业务特化，用户 2026-12-09）──
    # 数学是通用逻辑，与报销/审批等单个业务实例无关。
    # SNN 识别「这是算术题」意图（通用），精确计算由规则层执行。
    # 子类型：add/sub/mul/div/sqrt/compare，供 SNN 区分算子意图。
    import re as _re
    _m_nums = _re.findall(r"\d+(?:\.\d+)?", t)
    _m_ops = [op for op in ("+", "-", "*", "/", "×", "÷", "加", "减", "乘", "除",
                           "乘以", "除以", "等于", "平方根", "开方", "大于", "小于") if op in t]
    # 「3和5一共是多少」「2和3总共多少」（2027-01-02 §8.21）：数-和/与/跟/同-数
    # + 加法线索词 → 加法（与 arithmetic.is_arithmetic 同一口径；要求「和」两侧
    # 都是数字，不误伤「我和同事一共 3 人」这类业务句）。
    _m_sum_cue = bool(
        not _m_ops and _re.search(r"\d\s*(?:和|与|跟|同)\s*\d", t)
        and _re.search(r"相加|加起来|的和|之和|一共|总共|合计|求和|加总", t))
    if _m_sum_cue:
        _m_ops = ["加"]
    if _m_nums and _m_ops:
        concepts["arithmetic"] = max(concepts.get("arithmetic", 0.0), 0.85)
        # 算子子类型（概念名，供 SNN 子类型区分）
        if _m_sum_cue or any(op in t for op in ("+", "加", "加上")):
            concepts["math_add"] = 0.85
        if any(op in t for op in ("-", "减", "减去")):
            concepts["math_sub"] = 0.85
        if any(op in t for op in ("*", "×", "乘", "乘以")):
            concepts["math_mul"] = 0.85
        if any(op in t for op in ("/", "÷", "除", "除以")):
            concepts["math_div"] = 0.85
        if any(op in t for op in ("平方根", "开方", "sqrt", "根号")):
            concepts["math_sqrt"] = 0.85
        if any(op in t for op in ("大于", "小于", "比较", ">", "<")):
            concepts["math_compare"] = 0.85
        # 算术题是明确的通用查询意图，不应同时归 chitchat
        concepts.pop("chitchat", None)

    # ── 组合极性调制（推理路径）──
    # 字典规则无法表达组合语义：「我不喜欢」与「我喜欢」原始命中相同。
    # 用否定/程度结构对已提取概念做保守调制——组合语义的推理侧通路，
    # 使 _text_to_features 的组合特征在 reason() 也能体现（此前仅训练路径生效）。
    _neg = any(k in t for k in ("不", "没", "别", "莫", "勿", "非", "not", "no "))
    _pos = any(k in t for k in ("喜欢", "爱", "赞", "满意", "高兴", "好", "优秀",
                                "love", "like", "great", "good", "happy"))
    if _neg and _pos:
        # 否定 + 肯定词共存（「不喜欢」「不满意」）：提升 rejection 而非 chitchat，
        # 让表达真实情感立场的句子不被误当闲聊。
        concepts["rejection"] = max(concepts.get("rejection", 0.0), 0.8)
        concepts.pop("chitchat", None)
    elif _pos and not _neg:
        # 纯肯定（「喜欢」「满意」）：若已命中业务概念则保留，仅空集时补 chitchat，
        # 避免「谢谢」「好的」被重复覆盖。
        if not concepts:
            concepts["chitchat"] = 0.7
    # 程度副词放大已提取的业务概念（与 _text_to_features 侧强度调制对称）
    if any(k in t for k in ("非常", "很", "太", "极", "极其", "超", "非常地",
                            "非常非常", "very", "extremely", "so ")):
        for _k in ("danger", "urgency", "escalation"):
            if _k in concepts:
                concepts[_k] = min(1.0, concepts[_k] + 0.1)

    return concepts


def _text_to_features(text: str) -> Dict[str, float]:
    """文本 → 低层语义特征（非概念，供 text_snn 编码）。

    提取低层语义指示器：紧急/风险/数值/疑问/审批/拒绝/问候/苹果。
    这些是原始信号（非概念），SNN 学习特征→概念推理。
    """
    feats: Dict[str, float] = {}
    if not text:
        return feats
    t = text.lower()
    if any(k in t for k in ("紧急", "立即", "马上", "加急", "urgent", "asap")):
        feats["urgent_marker"] = 0.9
    if any(k in t for k in ("危险", "风险", "违规", "danger", "risk", "critical")):
        feats["risk_marker"] = 0.9
    if any(k in t for k in ("?", "？", "查询", "请问", "query", "how", "where", "when")):
        feats["query_marker"] = 0.7
    if any(k in t for k in ("批准", "同意", "通过", "审批", "approve", "approved", "ok")):
        feats["approval_marker"] = 0.8
    if any(k in t for k in ("拒绝", "驳回", "reject", "deny")):
        feats["rejection_marker"] = 0.8
    if any(k in t for k in ("hello", "hi", "你好", "哈哈", "呵呵", "nice", "great")):
        feats["greeting_marker"] = 0.7
    if any(k in t for k in ("苹果", "apple")):
        feats["apple_marker"] = 0.9
    # P0 意图分类泛化：低层特征，供 SNN 学习新意图（query/novelty/escalation）
    if any(k in t for k in ("天气", "气温", "温度", "预报", "weather", "temperature",
                            "进度", "进展", "progress", "status", "流程", "步骤",
                            "怎么", "怎样", "如何", "什么", "多少", "几点",
                            "何时", "什么时候", "哪里", "为什么", "原因",
                            "汇报", "报告", "总结", "summary", "report")):
        feats["query_marker"] = max(feats.get("query_marker", 0.0), 0.7)
    if any(k in t for k in ("新", "方案", "建议", "想法", "介绍", "计划",
                            "new", "plan", "suggest", "proposal", "idea")):
        feats["novelty_marker"] = 0.75
    if any(k in t for k in ("上报", "升级", "转交", "处理", "跟进", "尽快", "escalate")):
        feats["escalation_marker"] = 0.8
    if any(k in t for k in ("不喜欢", "不同意", "反对", "不赞同", "无法", "不能", "不行", "dislike")):
        feats["rejection_marker"] = max(feats.get("rejection_marker", 0.0), 0.8)
    # ── 组合极性特征（Phase: 语义表征缺口）──
    # 字典特征无法表达组合语义：「我喜欢」vs「我不喜欢」的原始特征相同，
    # SNN 无法区分——这是真实的语义学习缺口。否定/肯定/程度是句法结构，
    # 不是词汇表，故作为独立组合特征供 SNN 学习映射。
    _negated = any(k in t for k in ("不", "没", "别", "莫", "勿", "非", "not", "no "))
    _positive = any(k in t for k in ("喜欢", "爱", "赞", "满意", "高兴", "好", "优秀",
                                    "love", "like", "great", "good", "happy"))
    # negation_pol：否定词 + 有实质内容（避免「不是问题」这类无意义否定误判）
    if _negated and len(t) > 2:
        feats["negation_pol"] = 0.8
    # positive_pol：肯定极性（无否定词时才计——「不喜欢」不应触发 positive）
    if _positive and not _negated:
        feats["positive_pol"] = 0.8
    # negated_affirm：否定 + 肯定词共存（「不喜欢」「不满意」）——最高判别力
    if _negated and _positive:
        feats["negated_affirm"] = 0.9
    # intensity：程度副词（强化现有特征的强度，非独立语义）
    _intensity = any(k in t for k in ("非常", "很", "太", "极", "极其", "超",
                                       "非常地", "非常非常", "very", "extremely", "so "))
    if _intensity:
        feats["intensity"] = 0.7
        # 程度副词放大已触发的风险/紧急特征（组合调制）
        for _k in ("risk_marker", "urgent_marker", "escalation_marker"):
            if _k in feats:
                feats[_k] = min(1.0, feats[_k] + 0.1)
    # 数值存在（金额/数量）
    import re
    if re.search(r"\d", text):
        feats["has_number"] = 0.6
    # ── 通用结构化逻辑：数学计算（非业务特化）──
    # 数学是通用逻辑，不依赖任何业务实例。SNN 识别「这是算术题」意图，
    # 精确计算由规则层执行（SNN 是脉冲网络，不适合做数值精度运算）。
    # 特征：有数字 + 运算符/算式句式 → 数学意图信号。
    _nums = re.findall(r"\d+(?:\.\d+)?", text)
    _math_ops = [op for op in ("+", "-", "*", "/", "×", "÷", "加", "减", "乘", "除", "乘以", "除以", "等于", "多少", "平方根", "开方", "大于", "小于", "比较") if op in t]
    _math_signal = bool(_nums) and bool(_math_ops)
    if _math_signal:
        feats["math_marker"] = 0.85
        # 运算符子类型（供 SNN 区分加/减/乘/除/比较）
        if any(op in t for op in ("+", "加", "加上")):
            feats["math_add"] = 0.9
        if any(op in t for op in ("-", "减", "减去")):
            feats["math_sub"] = 0.9
        if any(op in t for op in ("*", "×", "乘", "乘以")):
            feats["math_mul"] = 0.9
        if any(op in t for op in ("/", "÷", "除", "除以")):
            feats["math_div"] = 0.9
        if any(op in t for op in ("平方根", "开方", "sqrt", "根号")):
            feats["math_sqrt"] = 0.9
        if any(op in t for op in ("大于", "小于", "比较", ">", "<", "是否")):
            feats["math_compare"] = 0.9
    return feats


def _audio_to_concepts(audio_features: Dict[str, float]) -> Dict[str, float]:
    """音频特征 → 概念假设（规则式，Phase 1）。"""
    concepts: Dict[str, float] = {}
    loudness = audio_features.get("loudness", 0.0)
    pitch = audio_features.get("pitch", 0.0)

    alarm = loudness * pitch
    if alarm > 0.2:
        concepts["danger"] = min(1.0, alarm)
        concepts["urgency"] = min(1.0, alarm * 0.8)

    return concepts


# ── 多模态对齐 ──
class CognitiveCoder:
    """多模态认知编码器：各模态特征 → 统一概念空间。

    职责：
    1. 接收多模态原始特征（视觉/文本/音频）
    2. 每模态独立编码为概念假设
    3. 对齐层融合（对比学习收敛到统一概念）
    4. 输出 ConceptVector（统一概念向量）

    Phase 1：规则式编码 + 加权融合（可学习）。
    Phase 2：模态专用 SNN 编码（ModalSNNEncoder）+ 蒸馏/对比学习。
    """

    def __init__(self):
        self._stats = {
            "encode_calls": 0,
            "alignment_strength": 0.0,
            "distill_calls": 0,
        }
        # 概念空间开放集注册表（视觉/音频 SNN 共享）
        self.registry = ConceptRegistry()
        # 模态权重（可学习，Phase 2 自动调整）
        self.modality_weights: Dict[str, float] = {
            "visual": 1.0,
            "text": 1.0,
            "audio": 1.0,
        }
        # 模态专用 SNN 编码器（Phase 2，共享概念注册表）
        self.visual_snn = ModalSNNEncoder("visual", VISUAL_FEATURES, _VISUAL_CONCEPT_PRIOR, registry=self.registry)
        self.audio_snn = ModalSNNEncoder("audio", AUDIO_FEATURES, _AUDIO_CONCEPT_PRIOR, registry=self.registry)
        # 文本模态 SNN（三模态对称）：低层语义特征 → 概念
        self.text_snn = ModalSNNEncoder("text", TEXT_FEATURES, _TEXT_CONCEPT_PRIOR, registry=self.registry)
        # 主动感知 Phase 1：视觉注意力扫描器（扫视策略 + 路径融合）
        # 组合 window 特征提取 + 逐窗口注入视觉 SNN + 探索-利用扫视
        self.perceiver = SaccadePerceiver(visual_encoder=self.visual_snn,
                                         audio_encoder=self.audio_snn)
        # Phase 2 开关：默认用 SNN 编码（有先验初始化，冷启动可用）
        self.use_snn_encoding = True
        # 移植回路记录（_port_nearest_centroid 产出）：
        # [{neuron_id, concept, provenance, edges}]，供 ported_readout / 发育修剪清单使用
        self.ported_records: List[Dict[str, Any]] = []        # 真实标注训练样本积累（方向3：反馈驱动）
        self._pending_training_samples: List[Dict[str, Any]] = []
        self._training_batch_size: int = 10
        self._training_eta: float = 0.05
        # 方向2：训练样本持久化钩子（注入 db 后跨重启保留）
        self._db = None
        self._pending_memory_key = "training_samples"
        # 自适应视觉参考（主动感知 Phase 1）：动态更新归一化系数+质心，
        # 让判别适应当前场景分布（FA 形状混杂 vs 增强集形状统一，分布不同）。
        # 固定参考（增强集核心）对 FA 不适用（37.2%），需动态适应。
        # 样本缓冲：{label: [特征向量,...]}，累积后更新参考质心。
        self._visual_ref_samples: Dict[str, List[Dict[str, float]]] = {}
        self._visual_ref_threshold: int = 3  # 每概念 ≥3 样本才更新
        # 当前生效的自适应参考（初始=增强集核心）
        self._visual_centroids: Dict[str, Dict[str, float]] = dict(_VISUAL_ADAPTIVE_CENTROIDS)
        self._visual_means: Dict[str, float] = dict(_VISUAL_ADAPTIVE_MEANS)
        self._visual_stds: Dict[str, float] = dict(_VISUAL_ADAPTIVE_STDS)
        # A5 增量 EMA 参数：新样本权重（小=平滑抗抖，不过拟合）
        self._visual_ref_ema_alpha: float = 0.15
        self._visual_ref_updates: int = 0
        self._visual_ref_min_conf: float = 0.6  # 置信门控：低于此不更新参考
        self._load_pending_samples()

    def update_visual_reference(self, features: Dict[str, float], label: str,
                                confidence: float = 0.5) -> None:
        """动态更新视觉自适应参考：增量 EMA（指数滑动平均）+ 置信门控。

        改进（A5）：
        - 原实现是'达阈值才重算+清空缓冲'，小样本质心抖动、过拟合。
        - 增量 EMA 每个样本到达就平滑更新，无缓冲无清空。
        - 置信门控：只有判别置信度≥阈值才更新——噪声样本不污染参考。
          这是关键：FA 本质不可分（kNN 49% 上限），单样本盲目更新会
          把质心拉向噪声，反而降判别（上次实测动态参考下降的根因）。
        - 置信越高越该采信（标签可靠的样本才值得改参考）。

        Args:
            features: 视觉特征 {bright, edge, dark, round, ...}
            label: 概念标签（如 "danger"）
            confidence: 置信度 0~1（低于阈值不更新，防噪声污染）
        """
        if not features or not label:
            return
        if label not in ("danger", "approval", "query", "urgency"):
            return
        if confidence < self._visual_ref_min_conf:
            return  # 置信门控：低置信样本不更新参考
        alpha = self._visual_ref_ema_alpha
        # 置信缩放：高置信→更大 alpha（更敢采信），低置信→小步长
        alpha = alpha * (0.5 + confidence)
        cen = self._visual_centroids.setdefault(label, {})
        for f in _VISUAL_ADAPTIVE_FEATS:
            v = float(features.get(f, 0.0))
            if f in cen:
                cen[f] = (1 - alpha) * cen[f] + alpha * v
            else:
                cen[f] = v
        all_cents = [c for c in self._visual_centroids.values() if c]
        if all_cents:
            for f in _VISUAL_ADAPTIVE_FEATS:
                vals = [c.get(f, 0.0) for c in all_cents]
                m = sum(vals) / len(vals)
                if f in self._visual_means:
                    self._visual_means[f] = (1 - alpha) * self._visual_means[f] + alpha * m
                else:
                    self._visual_means[f] = m
                var = sum((v - m) ** 2 for v in vals) / len(vals)
                s = max(0.05, var ** 0.5)
                if f in self._visual_stds:
                    self._visual_stds[f] = (1 - alpha) * self._visual_stds[f] + alpha * s
                else:
                    self._visual_stds[f] = s
        self._visual_ref_updates = getattr(self, "_visual_ref_updates", 0) + 1

    def _recompute_visual_reference(self) -> None:
        """旧实现保留（兼容）：从缓冲样本全量重算。"""
        import statistics
        feats = list(_VISUAL_ADAPTIVE_FEATS)
        all_pts = []
        for label, samples in self._visual_ref_samples.items():
            for s in samples:
                all_pts.append([s.get(f, 0.0) for f in feats])
        if not all_pts:
            return
        means = {}
        stds = {}
        for i, f in enumerate(feats):
            vals = [p[i] for p in all_pts]
            means[f] = statistics.mean(vals)
            stds[f] = statistics.stdev(vals) if len(vals) > 1 else 1.0
        cents = {}
        for label, samples in self._visual_ref_samples.items():
            pts = [[s.get(f, 0.0) for f in feats] for s in samples]
            cents[label] = {f: sum(p[i] for p in pts) / len(pts) for i, f in enumerate(feats)}
        self._visual_means = means
        self._visual_stds = stds
        self._visual_centroids = cents

    def _ensure_visual_port(self) -> None:
        """懒加载：首次视觉感知时构建移植回路（结构先验接入 SNN）。

        把规则教师的最近质心判别移植为神经回路（累加器入边权重 = z-score
        质心分量，膜电位 = q·x 亲和点积）。懒加载避免初始化开销，
        且质心可能在初始化后才被 update_visual_reference 重算。

        幂等：已构建则跳过（不重复 add_neuron 破坏布局）。
        """
        vis = self.visual_snn
        if getattr(vis, "ported_records", None):
            return
        if not self._visual_centroids or not self._visual_means:
            return
        try:
            recs = vis._port_nearest_centroid(
                self._visual_centroids, self._visual_means, self._visual_stds,
                features=VISUAL_FEATURES)
            if recs:
                vis.ported_records = recs
        except Exception as e:
            logger.debug(f"cognitive: visual port build failed: {e}")

    def register_concept(self, name: str, prior_features: Optional[Dict[str, List[str]]] = None,
                         aliases: Optional[List[str]] = None) -> int:
        """动态注册新概念（开放集）。

        新概念在视觉/音频 SNN 中同步注册，分配新维度。

        Args:
            name: 概念名（如 banana）
            prior_features: 各模态先验特征 {"visual": [...], "audio": [...]}
            aliases: 概念别名（如 ["香蕉"]），用于多语言匹配

        Returns:
            新概念维度索引
        """
        idx = self.registry.register(name, aliases=aliases)
        # 视觉 SNN 同步注册（先注册未知特征，再注册概念）
        vis_priors = (prior_features or {}).get("visual")
        if vis_priors:
            for feat in vis_priors:
                if feat not in self.visual_snn.feature_names:
                    self.visual_snn.register_feature(feat)
        self.visual_snn.register_concept(name, vis_priors)
        # 音频 SNN 同步注册
        aud_priors = (prior_features or {}).get("audio")
        if aud_priors:
            for feat in aud_priors:
                if feat not in self.audio_snn.feature_names:
                    self.audio_snn.register_feature(feat)
        self.audio_snn.register_concept(name, aud_priors)
        # 文本 SNN 同步注册
        txt_priors = (prior_features or {}).get("text")
        if txt_priors:
            for feat in txt_priors:
                if feat not in self.text_snn.feature_names:
                    self.text_snn.register_feature(feat)
        self.text_snn.register_concept(name, txt_priors)
        self._stats["registered_concepts"] = self._stats.get("registered_concepts", 0) + 1
        return idx

    def register_feature(self, modality: str, name: str) -> int:
        """动态注册新感知特征（开放集）。

        Args:
            modality: 模态（visual/audio）
            name: 特征名（如 yellow/curved）

        Returns:
            特征索引
        """
        if modality == "visual":
            return self.visual_snn.register_feature(name)
        elif modality == "audio":
            return self.audio_snn.register_feature(name)
        raise ValueError(f"unknown modality: {modality}")

    def _early_bind(self, visual=None, audio=None) -> Dict[str, float]:
        """跨模态早期融合（多感觉联合区）。

        在感知特征层检测视听一致/冲突，产生融合概念（binding concepts）。
        与 encode 的决策层融合区别：此处是**感知特征层**早期绑定——
        视觉特征 + 听觉特征直接交互，而非等各模态独立编码成概念后合并。

        生物脑对照（多感觉联合区）：
        - 视听一致（红+警报）→ 威胁绑定 danger
        - 视听冲突（苹果视觉 + 危险听觉）→ conflict 标记
        - 无冲突跨模态（苹果+音乐）→ 不误报

        Args:
            visual: 视觉特征 {red, green, blue, round, ...}
            audio: 音频特征 {loudness, pitch, alarm, ...}

        Returns:
            融合概念 {danger: w, conflict: w, ...}，空表示无绑定
        """
        if not visual and not audio:
            return {}
        binding: Dict[str, float] = {}

        # ── 视听一致→威胁绑定 ──
        # 视觉暗红（danger 视觉特征）+ 听觉警报（loudness/pitch 高）
        vis_red = float(visual.get("red", 0.0)) if visual else 0.0
        vis_dark = float(visual.get("dark", 0.0)) if visual else 0.0
        vis_green = float(visual.get("green", 0.0)) if visual else 0.0
        vis_round = float(visual.get("round", 0.0)) if visual else 0.0

        aud_alarm = float(audio.get("alarm", 0.0)) if audio else 0.0
        aud_loud = float(audio.get("loudness", 0.0)) if audio else 0.0
        aud_pitch = float(audio.get("pitch", 0.0)) if audio else 0.0

        # 威胁视觉：暗红主导（red 高、green 低、dark 高）
        # 红减绿项：red 高 green 低本身即威胁色（无 dark 时也成立）
        vis_threat = (vis_red * 0.45 + vis_dark * 0.3
                      + max(0.0, vis_red - vis_green) * 0.4)
        # 威胁听觉：警报/响/高音
        aud_threat = aud_alarm * 0.6 + aud_loud * 0.2 + aud_pitch * 0.2

        # 视觉苹果：红圆彩（apple 视觉特征，非暗红）
        vis_apple = vis_red * 0.4 + vis_round * 0.4 - vis_dark * 0.5

        # 圆度高 → 苹果（非暗红），优先于威胁判定
        if vis_apple > 0.5 and aud_threat > 0.5:
            # 视觉苹果 + 听觉威胁 → 冲突（感官信息矛盾）
            binding["conflict"] = min(1.0, 0.5 + vis_apple * 0.25 + aud_threat * 0.25)
        elif vis_threat > 0.5 and aud_threat > 0.5:
            # 视听一致威胁 → danger 绑定
            binding["danger"] = min(1.0, 0.6 + vis_threat * 0.2 + aud_threat * 0.2)

        return binding

    def encode(
        self,
        text: str = "",
        visual: Optional[Dict[str, float]] = None,
        audio: Optional[Dict[str, float]] = None,
        payload: Optional[Dict[str, Any]] = None,
        timesteps: Optional[Dict[str, float]] = None,
    ) -> ConceptVector:
        """多模态输入 → 统一概念向量。

        Args:
            text: 文本输入
            visual: 视觉特征 {red, green, blue, round, square, ...}
            audio: 音频特征 {loudness, pitch, rhythm, ...}
            payload: 原始信号 payload（含结构化字段）
            timesteps: 各模态激活时序（Phase 3 跨感官串行绑定）。
                小 timestep=先激活（视频帧最密 0.1s，文本 0.5s，事件 1.0s）。
                先激活模态作为"引导"（通感绑定）：同概念跨模态时先激活者权重高。

        Returns:
            ConceptVector（统一概念表征）
        """
        self._stats["encode_calls"] += 1
        payload = payload or {}
        timesteps = timesteps or {}

        # ── 1. 各模态独立编码 ──
        modal_concepts: Dict[str, Dict[str, float]] = {}

        # 文本模态（Phase 2：SNN 编码，三模态对称）
        text_src = text or str(payload.get("question", "")) or str(payload.get("description", ""))
        if text_src:
            # 规则式概念提取（含动态概念）
            rule_concepts = self._text_to_concepts_registry(text_src)
            if self.use_snn_encoding:
                # SNN 编码：低层语义特征 → 概念
                text_feats = _text_to_features(text_src)
                if text_feats:
                    snn_concepts = self.text_snn.encode(text_feats)
                    # 融合：同概念取高（SNN 学习 + 规则式先验）
                    merged = dict(rule_concepts)
                    for c, v in snn_concepts.items():
                        merged[c] = max(merged.get(c, 0.0), v)
                    modal_concepts["text"] = merged
                else:
                    modal_concepts["text"] = rule_concepts
            else:
                modal_concepts["text"] = rule_concepts

        # 视觉模态（Phase 2：SNN 编码）
        if visual:
            if self.use_snn_encoding:
                # 自适应参数视觉判别（主动感知 Phase 1）。
                # 固定阈值（_visual_to_concepts 的 bright 区间链）无法适配不同数据集分布：
                # 增强集核心形状 bright 整体偏高（0.69-0.96）落错区间。
                # 自适应方案：z-score 归一化 + 最近质心，对形状统一数据 88.5%。
                # 分工：自适应管业务概念（danger/approval/query/urgency），
                # SNN 补充管 apple/novelty（彩色演示 + 开放集）。
                # apple 的 saturation 闸门：仅当显式单色（saturation<0.15 明确传值）
                # 才过滤；缺省（未传）不过滤——测试传 {red,round} 无 saturation 需激活 apple。
                rule_vis = _visual_to_concepts_adaptive(
                    visual,
                    centroids=self._visual_centroids,
                    means=self._visual_means,
                    stds=self._visual_stds,
                )
                if not rule_vis:
                    # 自适应无输出（特征超参考范围/部分特征如 {dark,red} 模拟危险色）：
                    # 回退规则教师业务判别（dark+red→danger 兑底）。
                    rule_vis = {c: v for c, v in _visual_to_concepts(visual).items()
                                if c in ("danger", "approval", "query", "urgency")}
                snn_vis = self.visual_snn.encode(visual)
                merged_vis = dict(rule_vis)
                # ── 移植回路作为独立证据（SNN 自身判别，非规则教师）──
                # 移植最近质心为神经回路（累加器入边权重 = z-score 质心分量），
                # 膜电位读出 = q·x 亲和点积。与规则教师（外部代码判别）独立，
                # 两者一致→置信提升；教师空→移植兜底（教师 3σ/5σ 门控拒收时）。
                # 不替换教师主判：移植回路精度低于教师（holdout 65% vs 89%），
                # 仅作互补信号与可解释性回路，不降低既有精度。
                try:
                    self._ensure_visual_port()
                    if self.visual_snn.ported_records:
                        ported_vis = self.visual_snn.ported_readout_potential()
                        for pc, pv in ported_vis.items():
                            if pc in ("danger", "approval", "query", "urgency"):
                                if pc in merged_vis:
                                    # 独立证据一致：置信提升（两路印证）
                                    merged_vis[pc] = min(1.0, merged_vis[pc] + 0.1)
                                elif pc not in rule_vis:
                                    # 教师未判（门控拒收）：移植兜底
                                    merged_vis[pc] = pv
                except Exception as e:
                    logger.debug(f"cognitive: visual port evidence skipped: {e}")
                sat = visual.get("saturation", None)
                # 业务概念（danger/approval/query/urgency）统一由自适应判别，
                # SNN 布尔先验（bright 单特征）只是粗糙初始化，在业务图标上
                # 恒误激活（bright>0.5 全触发），不可信——SNN 补充跳过所有业务概念。
                # SNN 补充只加非业务（apple/novelty）：apple 需非显式单色，
                # novelty 仅当自适应未判业务概念时（避免高亮兜底抢业务）。
                has_business = any(c in merged_vis for c in ("danger", "approval", "query", "urgency"))
                for c, v in snn_vis.items():
                    if c in merged_vis:
                        continue  # 业务概念已被自适应判别，不覆盖
                    if c in ("danger", "approval", "query", "urgency"):
                        continue  # 业务概念：SNN 布尔先验不可信，由自适应统一判
                    if has_business and c == "novelty":
                        continue  # 业务概念已判：不加 novelty（高亮兜底会抢）
                    if c == "apple" and sat is not None and sat < 0.15:
                        continue  # 显式单色：抑制 SNN 布尔先验的 apple 误激活
                    merged_vis[c] = v
                # 规则教师补 apple/novelty（自适应只管业务概念）
                rule_full = _visual_to_concepts(visual)
                for c, v in rule_full.items():
                    if c not in merged_vis and c not in ("danger", "approval", "query", "urgency"):
                        merged_vis[c] = v
                modal_concepts["visual"] = merged_vis
            else:
                modal_concepts["visual"] = _visual_to_concepts(visual)

        # 音频模态（Phase 2：SNN 编码）
        if audio:
            if self.use_snn_encoding:
                modal_concepts["audio"] = self.audio_snn.encode(audio)
            else:
                modal_concepts["audio"] = _audio_to_concepts(audio)

        # 结构化字段 → 概念（金额/风险注入）
        struct_concepts = self._payload_to_concepts(payload)
        if struct_concepts:
            modal_concepts["structured"] = struct_concepts

        # 开放集概念注入：payload 显式传入的 _concept_vector（上游/用户注入的
        # 任意概念，如 banana/fire）应与规则式提取合并（取高），而非被覆盖。
        # 这样概念槽（220+）能感知到开放集概念，而非只有预定义语义概念。
        injected_cv = payload.get("_concept_vector")
        if isinstance(injected_cv, dict) and injected_cv:
            modal_concepts["injected"] = {
                str(k): float(v)
                for k, v in injected_cv.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }

        # ── 2. 对齐层融合（协同推理：多模态交叉验证） ──
        unified: Dict[str, float] = {}
        sources: Dict[str, List[str]] = {}
        # ── 跨模态早期融合（多感觉联合区）──
        # 在决策层融合之前，从感知特征层直接绑定视听一致/冲突。
        # 生物脑多感觉联合区：视觉特征 + 听觉特征直接交互，
        # 而非等各模态独立编码成概念后合并。
        early_binding = self._early_bind(visual=visual, audio=audio)
        if early_binding:
            modal_concepts["binding"] = early_binding
        # ── 跨模态预测编码闭环（预测→比较→修正）──
        # 生物脑预测处理：视觉预测音频、音频预测视觉。
        # 每次 encode 都 observe（在线学习修正预测器），
        # 预测不中→ mismatch（需注意）、预测中→ expect（习惯化）。
        # 与早期绑定（_early_bind，视觉暗红+警报→danger）区别：
        # 绑定是特征组合，预测是时序规律（红视觉预测警报）。
        if visual and audio:
            try:
                from services.brain.prediction_engine import prediction_engine
                prediction_engine.observe(visual=visual, audio=audio)
                for pc in prediction_engine.check(visual=visual, audio=audio):
                    early_binding[pc] = early_binding.get(pc, 0.7)
                if early_binding:
                    modal_concepts["binding"] = early_binding
            except Exception:
                pass
        # Phase 3 跨感官串行绑定：时序权重。
        # 先激活模态（timestep 小）作为"引导"：同概念跨模态时先激活者贡献更高
        # （通感绑定——视觉先看到红色，再听到警报，绑定为 danger 时视觉主导）。
        # 无 timesteps 时退化为静态并行（全部权重 1.0，不引导）。
        ts = timesteps or {}
        for modality, concepts in modal_concepts.items():
            # 时序引导系数：先激活（ts 小）→ 高系数；无 ts → 中性 1.0
            t_guide = 1.0
            if ts:
                t_val = ts.get(modality)
                if t_val is not None and t_val > 0:
                    # 归一化：最小 ts=1.0（最先行），最大 ts 衰减到 0.7
                    t_min = min(ts.values()) if ts else 1.0
                    t_guide = max(0.7, 1.0 - 0.3 * (t_val / t_min - 1) / 3)
            w = self.modality_weights.get(modality, 1.0) * t_guide
            for concept, strength in concepts.items():
                contrib = strength * w
                if concept not in unified:
                    sources[concept] = []
                    unified[concept] = contrib
                elif contrib > unified[concept]:
                    unified[concept] = contrib
                sources[concept].append(modality)

        # ── 3. 协同推理：多模态交叉验证 ──
        # 同概念多模态激活 → 共识提升置信（2 模态 +10%，3 模态 +20%）
        # 冲突（不同模态强度差异大）保持取高，不刻意压制（保留多模态信息）
        for concept in unified:
            n = len(sources.get(concept, []))
            if n > 1:
                unified[concept] = min(1.0, unified[concept] * (1 + 0.1 * (n - 1)))

        # ── 4. 归一化 ──
        for concept in unified:
            unified[concept] = min(1.0, unified[concept])

        # 对齐强度：多模态同概念激活越多，对齐越强
        multi_modal = sum(1 for s in sources.values() if len(s) > 1)
        self._stats["alignment_strength"] = multi_modal / max(1, len(unified))

        from datetime import datetime, timezone
        return ConceptVector(
            concepts=unified,
            modality_sources=sources,
            aligned_at=datetime.now(timezone.utc).isoformat(),
            activation_order=dict(ts),
        )

    def distill(self, samples: List[Dict[str, Any]], eta: float = 0.05) -> Dict[str, int]:
        """蒸馏训练：优先用真实标签，否则回退规则式编码作教师。

        Args:
            samples: 训练样本列表，每个含 visual/audio 特征；
                可选 "concept"（单标签）或 "concepts"（多标签 {name: 0~1}）
            eta: 学习率

        Returns:
            {visual_distill: n, audio_distill: n, text_distill: n}
        """
        stats = {"visual_distill": 0, "audio_distill": 0, "text_distill": 0}
        for sample in samples:
            visual = sample.get("visual")
            if visual:
                # 真实标签优先：规则式教师在单色图标上会误触发演示概念
                # （实测 icon-document 被判成 apple），蒸馏会忠实学到错误。
                teacher = _labeled_teacher(sample)
                if teacher is None:
                    teacher = _visual_to_concepts(visual)
                self.visual_snn.distill_step(visual, teacher, eta)
                stats["visual_distill"] += 1
            audio = sample.get("audio")
            if audio:
                teacher = _audio_to_concepts(audio)
                self.audio_snn.distill_step(audio, teacher, eta)
                stats["audio_distill"] += 1
            text = sample.get("text")
            if text:
                text_feats = _text_to_features(text)
                if text_feats:
                    teacher = _text_to_concepts(text)
                    self.text_snn.distill_step(text_feats, teacher, eta)
                    stats["text_distill"] += 1
        self._stats["distill_calls"] += len(samples)
        return stats

    def train_supervised(self, samples: List[Dict[str, Any]], eta: float = 0.05) -> Dict[str, int]:
        """有监督训练：用真实标注（concepts 标签）训练模态 SNN。

        区别于 distill（规则式教师），train_supervised 用**真实标注**
        作为教师——接收人工标注或外部知识库的概念标签，直接驱动
        模态 SNN 学习（真实数据训练）。

        Args:
            samples: 训练样本列表，每个含 visual/audio + concepts 标签
                {"visual": {...}, "concepts": {"apple": 0.9, ...}}
            eta: 学习率

        Returns:
            {visual: n, audio: n} 训练步数
        """
        stats = {"visual": 0, "audio": 0, "text": 0}
        for sample in samples:
            concepts = sample.get("concepts")
            if not isinstance(concepts, dict) or not concepts:
                continue
            visual = sample.get("visual")
            if visual:
                # 真实标注 concepts 作为教师
                self.visual_snn.distill_step(visual, concepts, eta)
                # 同步更新视觉参考质心（方向1：有监督训练时让参考具代表性）。
                # EMA + 置信门控：用 concepts 标签的 argmax 概念作 label、
                # 其激活值作置信度，喂给 update_visual_reference。
                # 这样生产训练路径能持续改善判别（全量质心实测 99% vs 核心4张 49%）。
                try:
                    if concepts:
                        label = max(concepts, key=concepts.get)
                        conf = float(concepts.get(label, 0.0))
                        if label in ("danger", "approval", "query", "urgency"):
                            self.update_visual_reference(visual, label, confidence=conf)
                except Exception:
                    pass
                stats["visual"] += 1
            audio = sample.get("audio")
            if audio:
                self.audio_snn.distill_step(audio, concepts, eta)
                stats["audio"] += 1
            text = sample.get("text")
            if text:
                text_feats = _text_to_features(text)
                if text_feats:
                    self.text_snn.distill_step(text_feats, concepts, eta)
                    stats["text"] += 1
        self._stats["supervised_calls"] = self._stats.get("supervised_calls", 0) + len(samples)
        return stats

    def contrastive_align(self, samples: List[Dict[str, Any]], eta: float = 0.05) -> Dict[str, int]:
        """对比学习对齐：跨模态互信息对齐（InfoNCE 风格）。

        不是机械模仿规则式教师，而是让模态 SNN 通过**跨模态一致性**
        学习对齐——同一概念在不同模态下应激活同一维度。

        对每个多模态样本：
        1. 各模态独立编码出概念激活
        2. 正对：跨模态同概念 → 加强双方该概念路径（拉近）
        3. 负对：跨模态不同概念 → 削弱误激活路径（推远）

        用其他模态作为"软教师"：当其他模态对某概念激活强而本模态弱时，
        加强本模态该概念路径（跨模态拉近），实现真实的对齐学习。

        Args:
            samples: 多模态样本列表，每个含 visual/audio/text 特征
            eta: 学习率

        Returns:
            {visual: n, audio: n, text: n} 对齐步数
        """
        stats = {"visual": 0, "audio": 0, "text": 0}

        for sample in samples:
            # 各模态独立编码
            modal_acts: Dict[str, Dict[str, float]] = {}
            if sample.get("visual"):
                modal_acts["visual"] = self.visual_snn.encode(sample["visual"])
            if sample.get("audio"):
                modal_acts["audio"] = self.audio_snn.encode(sample["audio"])
            if sample.get("text"):
                modal_acts["text"] = _text_to_concepts(sample["text"])

            # 逐模态对比学习：用其他模态作为软教师
            modals = list(modal_acts.keys())
            for m in modals:
                # 其他模态对本概念的最大激活（软教师）
                teacher: Dict[str, float] = {}
                for other in modals:
                    if other == m:
                        continue
                    for concept, strength in modal_acts[other].items():
                        teacher[concept] = max(teacher.get(concept, 0), strength)

                # 无其他模态 → 无法对比，跳过
                if not teacher:
                    continue

                # 用软教师更新本模态 SNN
                if m == "visual":
                    self.visual_snn.distill_step(sample["visual"], teacher, eta)
                    stats["visual"] += 1
                elif m == "audio":
                    self.audio_snn.distill_step(sample["audio"], teacher, eta)
                    stats["audio"] += 1

        self._stats["contrastive_calls"] = self._stats.get("contrastive_calls", 0) + len(samples)
        return stats


    def _text_to_concepts_registry(self, text: str) -> Dict[str, float]:
        """文本 → 概念（含动态注册概念检测）。

        先跑模块级关键词规则（固定概念），再检测 registry 中
        动态注册的概念名是否出现在文本（开放集）。

        P1 开放集：领域业务名词（报销/请假/库存/采购等）首次出现
        时注册为开放集概念（concept_registry），使 SNN 能建立
        概念→语块连接（_ensure_concept_channel → _ensure_concept_lexeme_connection）。
        """
        concepts = _text_to_concepts(text)
        t = text.lower()
        # P1 开放集领域名词：首次出现注册为概念（幂等），激活。
        # 这些词让开放集概念进 registry，SNN 建立自己的语块。
        for word in _OPEN_SET_BUSINESS_TERMS:
            if word in t:
                try:
                    self.registry.register(word)
                except Exception:
                    pass
                concepts.setdefault(word, max(concepts.get(word, 0.0), 0.75))
        # 动态注册概念：概念名/别名出现在文本 → 激活
        for name in self.registry.all():
            if name in concepts:
                continue
            if name in t:
                concepts[name] = 0.9
                continue
            # 别名匹配（中文等）
            for alias, canonical in self.registry.aliases.items():
                if canonical == name and alias in text:
                    concepts[name] = 0.9
        return concepts

    def _payload_to_concepts(self, payload: Dict[str, Any]) -> Dict[str, float]:
        """结构化 payload 字段 → 概念。

        金额/风险/紧急度等结构化字段映射到概念空间。
        """
        concepts: Dict[str, float] = {}

        amount = payload.get("amount")
        if amount is None:
            amount = payload.get("price") or payload.get("value") or payload.get("total")
        if isinstance(amount, (int, float)) and amount > 0:
            if amount >= 50000:
                concepts["escalation"] = min(1.0, concepts.get("escalation", 0) + 0.7)
                concepts["danger"] = min(1.0, concepts.get("danger", 0) + 0.4)

        risk = str(payload.get("risk_level", "") or payload.get("risk", "")).lower()
        if risk and any(k in risk for k in ("critical", "high", "严重", "高风险", "紧急")):
            concepts["danger"] = 0.9
            concepts["urgency"] = 0.9

        deadline = str(payload.get("deadline", "")).lower()
        if deadline and any(k in deadline for k in ("today", "今天", "immediate", "立即", "now")):
            concepts["urgency"] = 0.9

        return concepts

    def learn_from_feedback(self, visual: Optional[Dict[str, float]] = None,
                            audio: Optional[Dict[str, float]] = None,
                            correct_decision: str = "",
                            eta: float = 0.05) -> Dict[str, int]:
        """概念层持续学习：根据决策反馈更新模态 SNN。

        反馈的正确决策 → 概念教师（approve→approval, reject→rejection,
        escalate→escalation），用蒸馏更新视觉/音频 SNN 的概念路径。

        这样当系统学到"视觉红+亮应升级"时，视觉 SNN 的 escalation
        概念路径被加强（跨模态对齐的持续学习）。

        Args:
            visual: 视觉特征（如 {red:0.9, round:0.9}）
            audio: 音频特征
            correct_decision: 正确决策（approve/reject/escalate/flag/no_action）
            eta: 学习率

        Returns:
            {visual: n, audio: n} 更新步数
        """
        # 决策 → 概念教师映射
        decision_concept = {
            "auto_approve": "approval",
            "approve": "approval",
            "reject": "rejection",
            "escalate": "escalation",
            "flag": "escalation",
            "no_action": "novelty",
            "chat": "chitchat",
        }.get(correct_decision, "")

        stats = {"visual": 0, "audio": 0}
        if not decision_concept:
            return stats

        teacher: Dict[str, float] = {decision_concept: 0.9}

        if visual:
            self.visual_snn.distill_step(visual, teacher, eta)
            stats["visual"] += 1
        if audio:
            self.audio_snn.distill_step(audio, teacher, eta)
            stats["audio"] += 1

        # 真实标注数据积累：feedback 的正确决策作为教师，
        # 积累样本供批量有监督训练（方向3：真实标注数据积累）
        self._accumulate_feedback_sample(visual, audio, decision_concept)

        self._stats["learn_feedback_calls"] = self._stats.get("learn_feedback_calls", 0) + 1
        return stats

    # ── 方向2：训练样本持久化（DB 钩子，跨重启保留） ──
    def set_db(self, db):
        """注入 DB 会话（异步）。有 db 时训练样本持久化到 brain_memory。"""
        self._db = db
        self._load_pending_samples()

    def _load_pending_samples(self):
        """从 brain_memory 加载持久化训练样本（跨重启保留）。"""
        if not self._db:
            return
        try:
            import asyncio
            entry = asyncio.run(self._db_load())
            if entry and entry.get("value"):
                # memory_get 返回 value 为 json 字符串（value_json），需解析
                import json as _json
                value = entry["value"]
                if isinstance(value, str):
                    value = _json.loads(value)
                if isinstance(value, dict):
                    samples = value.get("samples", [])
                    if isinstance(samples, list) and samples:
                        self._pending_training_samples = samples
        except Exception:
            pass

    async def _db_load(self):
        from services.brain.memory import memory_get
        return await memory_get(self._db, "cognitive_pending", "training", self._pending_memory_key)

    async def _db_persist(self):
        from services.brain.memory import memory_set
        await memory_set(self._db, {
            "type": "cognitive_pending",
            "module": "training",
            "key": self._pending_memory_key,
            "value": {"samples": self._pending_training_samples},
            "confidence": 1.0,
            "hit_count": 0,
            "miss_count": 0,
        })

    async def _db_clear(self):
        from services.brain.memory import memory_delete
        await memory_delete(self._db, "cognitive_pending", "training", self._pending_memory_key)

    def _persist_pending_sync(self):
        """持久化当前训练样本（有 db 时同步落库）。"""
        if not self._db:
            return
        try:
            import asyncio
            asyncio.run(self._db_persist())
        except Exception:
            pass

    def _clear_pending_sync(self):
        """清空持久化训练样本。"""
        if not self._db:
            return
        try:
            import asyncio
            asyncio.run(self._db_clear())
        except Exception:
            pass

    def _accumulate_feedback_sample(self, visual: Optional[Dict[str, float]] = None,
                                    audio: Optional[Dict[str, float]] = None,
                                    decision_concept: str = "",
                                    text: Optional[str] = None) -> Dict[str, int]:
        """积累真实标注训练样本（反馈驱动）。

        把 learn 反馈的正确决策作为真实标签，积累样本。
        达到批量阈值后自动调用 train_supervised（有监督训练）。

        Args:
            visual: 视觉特征
            audio: 音频特征
            decision_concept: 正确决策对应概念
            text: 文本（可选）

        Returns:
            {accumulated: n, trained: n}
        """
        if not decision_concept:
            return {"accumulated": len(self._pending_training_samples), "trained": 0}
        sample: Dict[str, Any] = {"concepts": {decision_concept: 0.9}}
        if visual:
            sample["visual"] = visual
        if audio:
            sample["audio"] = audio
        if text:
            sample["text"] = text
        self._pending_training_samples.append(sample)
        self._persist_pending_sync()  # 方向2：持久化（跨重启保留）
        result = {"accumulated": len(self._pending_training_samples), "trained": 0}
        # 批量阈值：达到后自动训练
        if len(self._pending_training_samples) >= self._training_batch_size:
            stats = self.train_supervised(self._pending_training_samples, eta=self._training_eta)
            result["trained"] = stats.get("visual", 0) + stats.get("audio", 0) + stats.get("text", 0)
            self._pending_training_samples.clear()
            self._clear_pending_sync()  # 方向2：训练后清空持久化
        return result

    def to_sentience_input(self, concept_vector: ConceptVector) -> Dict[str, float]:
        """概念向量 → 感受层输入映射。

        统一概念 → 感受维度的桥接。不同模态对同一概念激活，
        感受层对概念响应（如 apple 概念 → familiarity）。
        """
        c = concept_vector.concepts
        sentience_input: Dict[str, float] = {}
        sentience_input["familiarity"] = min(1.0, c.get("familiarity", 0) + c.get("apple", 0) * 0.5)
        sentience_input["threat"] = c.get("danger", 0.0)
        sentience_input["urgency"] = c.get("urgency", 0.0)
        sentience_input["confusion"] = c.get("query", 0.0) * 0.6
        sentience_input["safety"] = c.get("chitchat", 0.0) * 0.7
        sentience_input["interest"] = min(1.0, c.get("novelty", 0) + c.get("query", 0) * 0.3)
        return sentience_input


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# ══════════════════════════════════════════════════════════════
# 主动感知 Phase 1：视觉注意力扫描（Saccade Perceiver）
# ══════════════════════════════════════════════════════════════
# 用户洞察（2026-11-28）：SNN 自主建立"类 CNN 但非全图处理"的机制——
# 每次只看主要部分，判断后再看其他部分（眼球注意力，非固定网格）。
# 与发育式 SNN 同构：先广泛扫视（探索），再聚焦高显著性（利用）。
#
# 设计文档：docs/active_perception_phase1.md
# 务实原则：一次验证一个假设。本类只做"窗口化 → 扫视 → 融合"，
# 不叠加连续权重改造（那是最佳独立改进，后续再做）。
#
# 四层组件：
#   - 窗口编码器：image_window() 提取窗口局部特征（已就位）
#   - 注意力控制器：下个窗口看哪里（发育式探索-利用）
#   - 视觉 SNN：逐窗口脉冲 → 窗口概念激活（ModalSNNEncoder.encode_windowed）
#   - 路径融合：多窗口概念加权 → 全局概念
#   - 显著性估计：SNN 响应强度（内在动机，非人工公式）
#
# 关键设计决策（对照 active_perception_phase1.md §10）：
#   - 窗口 2-4 个，扫视路径 3-5 步（LIF 衰减 0.95/步，>5 步自我淹没）
#   - 显著性 = SNN 对窗口的响应强度（自组织，非预定义特征公式）
#   - 扫视用发育式探索-利用 + 内在动机，不用 RL（奖励稀疏不稳）
#   - 内容特征进视觉 SNN 判概念；位置/尺度进注意力控制器（不混）
#   - 概念判别用内容，注意力调度用位置/尺度（空间坐标不塞特征向量）
# ══════════════════════════════════════════════════════════════


def _simple_text_concepts(text: str) -> Dict[str, float]:
    """简单文本概念提取（Phase 4 跨感官调度兜底）。

    SaccadePerceiver 不持有 CognitiveCoder 实例，无法调用实例方法
    _text_to_concepts_registry。这里做轻量关键词规则概念提取，
    让 scan_multi 能对文本做跨模态绑定。
    """
    concepts: Dict[str, float] = {}
    t = (text or "").lower()
    # 危险：危险/紧急/红色/警报
    if any(k in t for k in ("危险", "紧急", "警报", "红色", "danger", "urgent")):
        concepts["danger"] = max(concepts.get("danger", 0.0), 0.7)
    # 审批：审批/批准/通过/approve
    if any(k in t for k in ("审批", "批准", "通过", "approve", "同意")):
        concepts["approval"] = max(concepts.get("approval", 0.0), 0.7)
    # 查询：查询/搜索/查/query/search
    if any(k in t for k in ("查询", "搜索", "查", "query", "search")):
        concepts["query"] = max(concepts.get("query", 0.0), 0.6)
    # 紧急：立即/马上/now/立刻
    if any(k in t for k in ("立即", "马上", "立刻", "now", "asap")):
        concepts["urgency"] = max(concepts.get("urgency", 0.0), 0.6)
    return concepts


class SaccadePerceiver:
    """视觉注意力扫描器（主动感知 Phase 1）。

    组合窗口化特征提取 + 视觉 SNN 逐窗口编码 + 扫视策略 + 路径融合。
    让 SNN 自主"看哪里、看什么、融合成什么"——而非全图被动统计。

    用法：
        perc = SaccadePerceiver(visual_snn)
        result = perc.scan_image(path, n_windows=3)
        result["fused_concepts"]   # 全局概念（多窗口融合）
        result["path"]             # 扫视路径 [{window, concepts, saliency}]
    """

    # 窗口尺度池（离散档，非连续调焦——SNN 强项是离散选择）
    SCALE_POOL = (0.5, 0.35, 0.2)  # 大/中/小窗口半径

    def __init__(self, visual_encoder: Optional["ModalSNNEncoder"] = None,
                 max_windows: int = 4, max_steps: int = 5,
                 exploration: float = 0.3, decay: float = 0.95):
        """初始化。

        Args:
            visual_encoder: 视觉 ModalSNNEncoder（逐窗口注入目标）
            max_windows: 扫视窗口上限（2-4，LIF 衰减限制）
            max_steps: 扫视路径步数上限（3-5，>5 步自我淹没）
            exploration: 探索-利用平衡（探索=随机扰动，利用=聚焦高显著）
            decay: 膜电位衰减（路径融合权重随步数衰减）
        """
    def __init__(self, visual_encoder: Optional["ModalSNNEncoder"] = None,
                 max_windows: int = 4, max_steps: int = 5,
                 exploration: float = 0.3, decay: float = 0.95,
                 use_teacher: bool = True,
                 audio_encoder: Optional["ModalSNNEncoder"] = None):
        """初始化。

        Args:
            visual_encoder: 视觉 ModalSNNEncoder（逐窗口注入目标）
            max_windows: 扫视窗口上限（2-4，LIF 衰减限制）
            max_steps: 扫视路径步数上限（3-5，>5 步自我淹没）
            exploration: 探索-利用平衡（探索=随机扰动，利用=聚焦高显著）
            decay: 膜电位衰减（路径融合权重随步数衰减）
            use_teacher: 用规则教师判别窗口概念（主动感知 Phase 1 务实版——
                先验证扫视路径机制，连续权重 SNN 是独立改进，勿叠加）。
            audio_encoder: 音频 ModalSNNEncoder（Phase 4 并串混合用）
        """
        self.visual_encoder = visual_encoder
        self.audio_encoder = audio_encoder
        self.max_windows = max_windows
        self.max_steps = max_steps
        self.exploration = exploration
        self.decay = decay
        self.use_teacher = use_teacher
        # 扫视历史（发育式：从广泛扫视逐渐收敛到聚焦）
        self._history: List[Dict[str, Any]] = []
        # 窗口显著性记忆（内在动机：高响应窗口值得回访）
        self._saliency_memory: Dict[str, float] = {}

    def _candidate_windows(self, path: str) -> List[Dict[str, Any]]:
        """候选窗口（注意力控制器的采样空间）。

        初始：均匀网格采样（探索，无先验看哪里）。
        后续：基于显著性记忆排序（利用，聚焦高响应区）。

        Returns:
            候选窗口列表 [{center_x, center_y, radius}]
        """
        # 网格候选（3×3 覆盖全图，探索空间）
        grid = []
        for gx in (0.25, 0.5, 0.75):
            for gy in (0.25, 0.5, 0.75):
                grid.append({"center_x": gx, "center_y": gy, "radius": self.SCALE_POOL[0]})
        return grid

    def _pick_window(self, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        """选择下一个窗口（发育式探索-利用）。

        探索：随机采样候选（先广泛看）。
        利用：选显著性记忆最高者（聚焦已知信息区）。
        """
        if not candidates:
            return {"center_x": 0.5, "center_y": 0.5, "radius": self.SCALE_POOL[0]}
        # 显著性记忆按位置键排序
        best = None
        best_score = -1.0
        for c in candidates:
            key = self._window_key(c)
            score = self._saliency_memory.get(key, 0.0)
            if score > best_score:
                best_score = score
                best = c
        # 探索概率：随机选（广泛扫视）
        if best is None or (self._history and self._history[-1].get("saliency", 0.0) < 0.3):
            # 前几个窗口探索（无显著信息 → 继续探索）
            import random
            return random.choice(candidates)
        return best

    @staticmethod
    def _window_key(win: Dict[str, Any]) -> str:
        """窗口位置键（显著性记忆索引）。"""
        return f"{win['center_x']:.2f}_{win['center_y']:.2f}_{win.get('radius', 0.35):.2f}"

    def _run_window(self, path: str, win: Dict[str, Any]) -> Dict[str, Any]:
        """单个窗口：提取局部特征 → 概念判别 → 显著性估计。

        概念判别（务实版）：规则教师区间判别（_visual_to_concepts）为主，
        因为视觉 SNN 布尔先验判别力弱（蒸馏恒 4% 机制性根因），连续权重
        改造是独立改进，不与窗口化叠加（active_perception_phase1.md §10.4）。

        显著性 = SNN 响应强度（内在动机，非人工公式）。

        Returns:
            {features, concepts, saliency}
        """
        from services.brain.multimodal_features import MultimodalExtractor
        feats = MultimodalExtractor.image_window(
            path, win["center_x"], win["center_y"], win.get("radius", 0.35))
        concepts = {}
        saliency = 0.0
        if feats:
            # 规则教师区间判别（业务概念）
            if self.use_teacher:
                try:
                    from services.brain.cognitive_coder import _visual_to_concepts
                    concepts = _visual_to_concepts(feats)
                except Exception:
                    concepts = {}
            # SNN 响应强度作为显著性（内在动机：SNN 觉得有意思才聚焦）
            if self.visual_encoder is not None:
                try:
                    snn_act = self.visual_encoder.encode(feats)
                    saliency = sum(snn_act.values()) if snn_act else 0.0
                except Exception:
                    saliency = 0.0
        return {"features": feats, "concepts": concepts, "saliency": saliency}

    def _window_edge_bins(self, path: str, win: Dict[str, Any], grid: int) -> List[float]:
        """窗口内边缘的空间分布 → grid×grid 分箱（V1 内容相关激活）。

        与 DVS 逐帧事件质心的差异：图像窗口是空间采样的静态内容，
        注入「窗口内边缘梯度分布」（DoG 式响应）而非固定扫视位置。
        固定位置与内容无关（实测 4 类图标全同）；边缘分布是内容相关的。

        Returns:
            grid×grid 归一化密度列表（非空分箱 >2% 注入 V1）。
        """
        try:
            from PIL import Image
        except Exception:
            return [0.0] * (grid * grid)
        try:
            from services.brain.multimodal_features import MultimodalExtractor
            px, w, h = MultimodalExtractor._load_rgba(path)
        except Exception:
            return [0.0] * (grid * grid)
        # 窗口边界（与 image_window 一致）
        cx, cy = win.get("center_x", 0.5), win.get("center_y", 0.5)
        radius = win.get("radius", 0.35)
        ccx = int(max(0, min(1, cx)) * w)
        ccy = int(max(0, min(1, cy)) * h)
        rr = max(1, int(max(0, min(1, radius)) * min(w, h)))
        x0, x1 = max(0, ccx - rr), min(w, ccx + rr)
        y0, y1 = max(0, ccy - rr), min(h, ccy + rr)
        if x1 <= x0 or y1 <= y0:
            return [0.0] * (grid * grid)
        # 窗口灰度网格（行优先）
        gw, gh = x1 - x0, y1 - y0
        gray = []
        for y in range(y0, y1):
            row = []
            for x in range(x0, x1):
                p = px[y * w + x]
                lum = 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2]
                row.append(lum / 255.0)
            gray.append(row)
        # 边缘梯度（|dx|+|dy|，简单梯度）——DoG 边缘响应近似
        edge = [[0.0] * gw for _ in range(gh)]
        for y in range(gh):
            for x in range(gw):
                gx_ = gray[y][x] - gray[y][x - 1] if x > 0 else 0.0
                gy_ = gray[y][x] - gray[y - 1][x] if y > 0 else 0.0
                edge[y][x] = abs(gx_) + abs(gy_)
        mx = max(max(row) for row in edge) if edge else 0.0
        if mx < 1e-9:
            return [0.0] * (grid * grid)
        # 量化到 grid×grid 分箱（归一化边缘密度）
        bins = [0.0] * (grid * grid)
        for y in range(gh):
            for x in range(gw):
                b = edge[y][x] / mx
                if b <= 0.02:
                    continue
                by = min(int(y / gh * grid), grid - 1)
                bx = min(int(x / gw * grid), grid - 1)
                bins[by * grid + bx] += b
        total = sum(bins)
        if total < 1e-9:
            return [0.0] * (grid * grid)
        return [b / total for b in bins]

    def _v1_dog_filter(self, img: Any, sigma: float = 1.5) -> Any:
        """numpy DoG（高斯差分）——生物 V1 样边缘检测，无 scipy 依赖。

        ZZCC8 候选4：生产容器无 scipy，`SNNRegion._v1_dog_response` 原实现回退零矩阵，
        导致 DoG 稀疏注入在生产完全失效（方法B 唯一模式 1）。此处纯 numpy 实现，
        scipy 可用时走 scipy（更快），否则 numpy 高斯核 + reflect 卷积。

        Returns:
            与 img 同形状的边缘响应（0-1 归一化）。
        """
        import numpy as _np
        img = _np.asarray(img, dtype=float)
        try:
            from scipy import ndimage as _ndi
            r = (_ndi.gaussian_filter(img, sigma)
                 - _ndi.gaussian_filter(img, sigma * 1.6))
        except ImportError:
            def gauss_1d(s: float) -> Any:
                half = 2
                cs = (_np.arange(half * 2 + 1) - half).astype(float)
                g = _np.exp(-(cs ** 2) / (2 * s * s))
                return g / g.sum()

            def conv(a: Any, k: Any) -> Any:
                kh = k.shape[0] // 2
                p = _np.pad(a, kh, mode="reflect")
                out = _np.zeros_like(a)
                for i in range(k.shape[0]):
                    for j in range(k.shape[1]):
                        out += k[i, j] * p[i:i + a.shape[0], j:j + a.shape[1]]
                return out

            g_s = gauss_1d(sigma)
            g_b = gauss_1d(sigma * 1.6)
            r = conv(img, _np.outer(g_s, g_s)) - conv(img, _np.outer(g_b, g_b))
        r = _np.abs(r)
        mx = float(r.max())
        return r / mx if mx > 1e-9 else r

    def _v1_dog_sparse_frame(self, img: Any, grid: int = 28,
                             strength: float = 0.6, k: int = 2) -> Dict[int, float]:
        """ZZCC8 候选4：图像 → 下采样 grid×grid → DoG 边缘 → top-k% 稀疏 V1 注入。

        与现状 >2% 密度直连的差异：密度直连注入「事件分布」，DoG 稀疏注入
        「边缘响应」——后者是生物 V1 的核心功能（中心-环绕感受野），且稀疏度
        （top-k%）让 V2 聚焦最显著边缘，不泛激活。

        Args:
            img: 灰度数组（任意尺寸，内部下采样到 grid×grid）。
            grid: V1 网格边长（默认 28，与 _V1_GRID 一致）。
            strength: 注入强度（默认 _V1_STRENGTH=0.6，>阈值/decay=0.526 保证放电）。
            k: top-k%（默认 2，生物 V1 稀疏激活 2-5%）。

        Returns:
            {V1_nid: strength}。
        """
        import numpy as _np
        if img is None:
            return {}
        img = _np.asarray(img, dtype=float)
        if img.size == 0 or img.ndim != 2:
            return {}
        h, w = img.shape
        if h != grid or w != grid:
            small = _np.zeros((grid, grid))
            for i in range(grid):
                for j in range(grid):
                    y0, y1 = int(i * h / grid), max(int((i + 1) * h / grid), int(i * h / grid) + 1)
                    x0, x1 = int(j * w / grid), max(int((j + 1) * w / grid), int(j * w / grid) + 1)
                    small[i, j] = img[y0:y1, x0:x1].mean()
            img = small
        resp = self._v1_dog_filter(img)
        flat = resp.flatten()
        if flat.size == 0:
            return {}
        thr = float(_np.percentile(flat, 100 - k))
        # 固定强度（不用 DoG 值缩放）：稀疏度由 top-k% 保证，强度统一 strength
        # 保证全部放电。实测缩放（val×0.6）有 <0.526 阈值不放电的（top-2% 的 DoG
        # 响应并非都近 1，实测 0.4444-0.6000），固定强度避免失效。
        frame: Dict[int, float] = {}
        for pos, val in enumerate(flat):
            if val > thr and val > 0.1:
                frame[int(pos)] = float(strength)
        return frame

    def _fuse(self, path_results: List[Dict[str, Any]]) -> Dict[str, float]:
        """路径融合：多窗口概念加权 → 全局概念。

        加权：窗口概念激活 × 显著性 × 步数衰减（LIF 残留记忆）。
        后扫的窗口权重低（膜电位衰减），先扫的关键窗口保留。
        """
        fused: Dict[str, float] = {}
        n = len(path_results)
        for i, pr in enumerate(path_results):
            w = (self.decay ** i) * (1.0 + pr.get("saliency", 0.0))
            for concept, act in (pr.get("concepts") or {}).items():
                fused[concept] = fused.get(concept, 0.0) + act * w
        return fused

    def scan_dvs_events(self, events: Any, n_frames: int = 16,
                     frame_dir: Optional[str] = None,
                     spatial_route: str = "auto",
                     spatial_grid: Optional[int] = None) -> Dict[str, Any]:
        """主动感知扫视 DVS 事件流（事件相机数据）。

        与 scan_image 的区别：图像是静止的，扫视窗口在空间上移动；
        事件流是动态的，扫视窗口应跟着「运动焦点」移动。本方法用每帧
        事件的质心作为窗口中心——对应「眼睛跟随运动目标」的生理机制，
        而非固定网格采样。

        帧重建与 scan_image 共享的特征/概念/显著性管线一致，保证两类视觉
        输入（静态图 / 事件流）在 SNN 侧走同一概念通道，不引入分叉。

        Args:
            events: (N,4) 事件数组，列序 [x, y, p, t]（DVS 标准格式）。
                x/y 为传感器坐标，p∈{0,1} 为极性，t 为时间戳（单调非递减）。
            n_frames: 重建帧数（同时即扫视窗口数）
            frame_dir: 重建帧 PNG 落盘目录；None 时用临时目录（自动清理）
            spatial_route: spatial_bin 空间表征的路由方式。
                - "concept"：空间分箱注册为 spatial_bin_N 概念名，走概念通道
                  （经概念槽，受概念槽上限与 WTA 边数限制）
                - "v1"：空间分箱直接注入 V1 层 nid（int 键），绕开概念槽与
                  规则教师，走 V1→V2 空间表征通路（2026-12-22 ZZCC7）
                - "auto"：BRAIN_V1_LAYER=1 时用 "v1"，否则 "concept"
                为什么需要 v1：概念槽 320 上限在高分辨率下被 99 个概念占满，
                剩余 bin 回退哈希碰撞；而把 WTA 扩到概念区全量会生成 10 万条
                相互抑制边（边暴涨 7.5 倍）。V1 直连两者都绕开。
            spatial_grid: 空间分箱分辨率（默认 8，可配 16）。仅 v1 路由生效；
                concept 路由保持 8×8（避免撑爆概念槽）。

        Returns:
            与 scan_image 同构：
            {"fused_concepts", "path", "dominant_concept"}
        """
        import numpy as np
        from PIL import Image
        import tempfile
        import shutil
        # ── 空间路由决定（ZZCC7 概念槽阻塞修复）──
        if spatial_route == "auto":
            spatial_route = "v1" if os.environ.get("BRAIN_V1_LAYER") == "1" else "concept"
        # DVS 事件流：v1 路由默认 16×16 空间直方图（ZZCC8 判别力对比：
        # 16×16 类间 Jaccard 0.165 vs DoG 0.300 vs 8×8 0.742，16×16 最可分，
        # 与 KNN 69.7% 跨用户一致）。DoG 是图像边缘检测（scan_image 有意义），
        # DVS 事件流天然稀疏，空间直方图更合适。
        grid = spatial_grid if spatial_route == "v1" else 8
        if spatial_route == "v1" and spatial_grid is None and not os.environ.get("BRAIN_SPATIAL_GRID"):
            grid = 16
        grid = int(os.environ.get("BRAIN_SPATIAL_GRID") or grid or 8)
        # V1 直连需要 V1 nid 基址；延迟导入避免与 snn_region 循环依赖
        v1_base: Optional[int] = None
        v1_grid: int = 28
        v1_strength: float = 0.5
        if spatial_route == "v1":
            from services.brain import snn_region as _sr
            v1_base = _sr._V1_BASE
            v1_grid = _sr._V1_GRID
            v1_strength = _sr._V1_STRENGTH
            spatial_grid_eff = min(grid, v1_grid)  # 分箱不超 V1 位置粒度

        events = np.asarray(events)
        # 空/None/维度错误/列数不足 → 统一 error 兜底（与 scan_image 一致）
        if events.ndim != 2 or events.shape[0] == 0 or events.shape[1] < 4:
            return {"fused_concepts": {}, "path": [], "dominant_concept": None,
                    "error": "invalid events"}

        x, y, p, t = (events[:, 0].astype(float), events[:, 1].astype(float),
                      events[:, 2].astype(float), events[:, 3].astype(float))
        sensor = 128
        # 方向2（2026-12-24）：V1 连续强度直连（BRAIN_V1_CONT=1）。
        # 现状 v1 注入二值 v1_strength（每 bin >2% 密度），丢连续密度梯度
        # （直方图 0.470 → V1 二值 0.200）。连续强度 = 全事件累计密度 × gain，
        # V1 放电 ∝ 密度（多帧累积），恢复梯度（实测 V1 连续 256 维 0.350）。
        # 累计密度（非每帧）避免 8 帧分割稀释（帧密度 max 仅 0.0719）。
        # 默认关（零回归）。
        cont_code = os.environ.get("BRAIN_V1_CONT", "0") == "1"
        cont_gain = float(os.environ.get("BRAIN_V1_CONT_GAIN", "8.0"))
        cum_hist: Optional["np.ndarray"] = None
        if cont_code and spatial_route == "v1" and len(events) > 0:
            _gx = np.clip((events[:, 0].astype(float) / sensor * grid).astype(int),
                          0, grid - 1)
            _gy = np.clip((events[:, 1].astype(float) / sensor * grid).astype(int),
                          0, grid - 1)
            _ch = np.bincount(_gy * grid + _gx, minlength=grid * grid).astype(float)
            _cs = _ch.sum()
            cum_hist = (_ch / _cs) if _cs > 0 else _ch
        t_min, t_max = float(t.min()), float(t.max())
        if t_max - t_min < 1e-9:
            t_norm = np.zeros(len(t), dtype=float)
        else:
            t_norm = (t - t_min) / (t_max - t_min)
        frame_idx = np.clip((t_norm * n_frames).astype(int), 0, n_frames - 1)

        tmp = frame_dir
        own_tmp = False
        if tmp is None:
            tmp = tempfile.mkdtemp(prefix="dvs_frames_")
            own_tmp = True
        else:
            os.makedirs(tmp, exist_ok=True)

        path_results: List[Dict[str, Any]] = []
        radius = self.SCALE_POOL[0]
        try:
            for i in range(n_frames):
                mask = frame_idx == i
                sel = events[mask]
                acc = np.zeros((sensor, sensor), dtype=np.float32)
                if len(sel) > 0:
                    for xi, yi, pi in zip(sel[:, 0].astype(int),
                                         sel[:, 1].astype(int), sel[:, 2]):
                        acc[yi, xi] += 1.0 if pi >= 0.5 else -1.0
                mx = float(np.abs(acc).max())
                img_arr = (acc / mx * 127.5 + 127.5).astype(np.uint8) if mx > 0 else acc.astype(np.uint8)
                frame_path = os.path.join(tmp, f"dvs_frame_{i:03d}.png")
                Image.fromarray(img_arr, mode="L").save(frame_path)

                # 眼睛跟随运动焦点：窗口中心 = 该帧事件质心（无事件 → 全图中心）
                if len(sel) > 0:
                    cx = float(sel[:, 0].mean()) / sensor
                    cy = float(sel[:, 1].mean()) / sensor
                    # 空间分布直方图（grid×grid 分箱）——绕过规则教师直连的原始空间信息。
                    # concept 路由固定 8×8（概念槽容量）；v1 路由可提至 16×16
                    # （V1 直连不吃概念槽，但分箱过细则单帧事件密度稀释、
                    # spatial_bin 强度低于阈值 0.05 被丢弃，16×16 为探针实测上限）。
                    gx = np.clip((sel[:, 0] / sensor * grid).astype(int), 0, grid - 1)
                    gy = np.clip((sel[:, 1] / sensor * grid).astype(int), 0, grid - 1)
                    sp_hist = np.bincount(gy * grid + gx, minlength=grid * grid).astype(float)
                    sp_hist = sp_hist / (sp_hist.sum() + 1e-9)
                    # 极性比例（on/off 不对称——运动方向/速度的弱线索）
                    pol = float(np.mean(sel[:, 2] >= 0.5))
                    spatial = {
                        "hist": sp_hist.tolist(),
                        "cx": cx,
                        "cy": cy,
                        "pol": pol,
                        "n": int(len(sel)),
                    }
                else:
                    cx, cy = 0.5, 0.5
                    spatial = {"hist": [], "cx": 0.5, "cy": 0.5, "pol": 0.5, "n": 0}
                win = {"center_x": cx, "center_y": cy, "radius": radius}
                pr = self._run_window(frame_path, win)
                pr["window"] = win
                pr["frame_index"] = i
                pr["spatial"] = spatial
                # 空间分箱概念直连（绕过规则教师）：
                # _run_window 的 concepts 对 DVS 灰度帧（red=green=blue、
                # saturation≈0、edge≈0）全落 default 判 danger，抹平 8×8
                # 空间信息（2026-12-20 诊断：4 个手势样本概念序列完全相同）。
                # 改为把非空分箱作为空间概念名注入 concepts——_scan_temporal_from_path
                # 展开后 _ensure_concept_channel 将其注册为概念通道，
                # 空间分布以连续强度进入概念通道 nid，不经过 _visual_to_concepts。
                c = pr.get("concepts") or {}
                if not isinstance(c, dict):
                    c = {}
                hist = spatial.get("hist") or []
                if spatial_route == "v1":
                    # V1 直连路由：spatial_bin 直接注入 V1 层 nid（int 键），
                    # 不走概念槽（320 上限已满）、不经规则教师（DVS 灰度帧
                    # 全判 danger 抹平空间信息）。
                    # 强度亚阈值（v1_strength=0.5），保证 V1 不广泛放电；
                    # 非空分箱 >2% 密度才注入，保持稀疏（区分度关键）。
                    # ZZCC8 候选4（BRAIN_V1_TOP_K>0）：只注入 top-k 最强密度
                    # 分箱（稀疏化，聚焦最显著空间区域）。V2 泛激活（每类
                    # 19-39/52，KNN 仅 27.3%）限制判别——稀疏化让 V2 聚焦，
                    # 提升手势判别力。默认 0=关闭（保持全部 >2% 注入，零回归）。
                    top_k = int(os.environ.get("BRAIN_V1_TOP_K", "0") or 0)
                    if False:  # DVS 事件流不走 DoG（ZZCC8：DoG 是图像边缘检测，
                        # DVS 稀疏事件直方图更合适，16×16 类间 Jaccard 0.165
                        # vs DoG 0.300。DoG 仅保留给 scan_image。)
                        _frame = self._v1_dog_sparse_frame(
                            img_arr.astype(float) / 255.0 if img_arr.max() > 0 else img_arr,
                            grid=v1_grid, strength=v1_strength)
                        for _nid, _s in _frame.items():
                            c[int(v1_base + _nid)] = _s
                    elif top_k > 0:
                        # 按密度降序取 top-k（保留 >2% 的最强分箱）
                        idxs = sorted(range(len(hist)), key=lambda i: hist[i], reverse=True)
                        picked = [i for i in idxs if hist[i] > 0.02][:top_k]
                        for idx in picked:
                            c[int(v1_base + idx)] = float(v1_strength)
                    else:
                        if cont_code and cum_hist is not None:
                            # 方向2：V1 连续强度 = 累计密度 × gain。
                            # 非二值（每 bin >2% 才注入），低密度 bin 也注入
                            # （携带梯度）。V1 放电 ∝ 密度（多帧累积）。
                            # 实测 256 维连续 0.350（vs V1 二值 0.300）。
                            for idx, density in enumerate(cum_hist):
                                if density > 0.001:
                                    c[int(v1_base + idx)] = min(
                                        3.0, float(density) * cont_gain)
                        else:
                            for idx, density in enumerate(hist):
                                if density > 0.02:
                                    c[int(v1_base + idx)] = float(v1_strength)
                    # ZZCC8 方向A：bin→V1 均匀铺满（BRAIN_V1_SPREAD=1 启用）。
                    # 现状：bin 索引 0-255 直接注入 V1 位置 0-255，只覆盖 V1 28×28
                    # 网格的左上 16×16 子区（行 0-15×列 0-15），空间信息部分丢失
                    # （V1 放电全落行 2-9、列 0-27）。均匀铺满把 bin 映射到 784
                    # 位置的中心，恢复全网格空间。实测（真实 DVS）：
                    #   基线 bin 直连 V2(52)=0.5379 → bin 铺满 0.4093（改善）。
                    # 默认关闭（BRAIN_V1_SPREAD=1 启用），零回归。
                    if os.environ.get("BRAIN_V1_SPREAD", "0") == "1":
                        from services.brain import snn_region as _sr2
                        _v1_grid = _sr2._V1_GRID
                        _v1_base2 = _sr2._V1_BASE
                        new_c = {}
                        for k, v in c.items():
                            if isinstance(k, int) and k >= _v1_base2:
                                pos = k - _v1_base2
                                if pos < grid * grid:
                                    gr = pos // grid
                                    gc = pos % grid
                                    row = (gr * _v1_grid + grid // 2) // grid
                                    col = (gc * _v1_grid + grid // 2) // grid
                                    new_c[_v1_base2 + row * _v1_grid + col] = v
                                else:
                                    new_c[k] = v
                            else:
                                new_c[k] = v
                        c = new_c
                    # DVS 灰度帧（red=green=blue、saturation≈0）不携带业务
                    # 语义，规则教师会把每帧判成 danger——移除该污染，
                    # 让 V1 空间表征独占空间通道，不被 danger 噪声掩盖。
                    c.pop("danger", None)
                    c.pop("novelty", None)
                else:
                    for idx, density in enumerate(hist):
                        if density > 0.02:  # 非空分箱（>2% 事件密度）才注册
                            c[f"spatial_bin_{idx}"] = min(1.0, float(density) * 1.5)
                pr["concepts"] = c
                path_results.append(pr)
                self._saliency_memory[self._window_key(win)] = max(
                    self._saliency_memory.get(self._window_key(win), 0.0), pr["saliency"])
            fused = self._fuse(path_results)
            dominant = max(fused, key=fused.get) if fused else None
            return {
                "fused_concepts": fused,
                "path": path_results,
                "dominant_concept": dominant,
                "n_frames": n_frames,
                "motion_focus": [(pr["window"]["center_x"], pr["window"]["center_y"])
                                 for pr in path_results],
            }
        finally:
            if own_tmp and tmp and os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)

    def scan_image(self, path: str, n_windows: Optional[int] = None,
                   spatial_route: str = "auto") -> Dict[str, Any]:
        """主动感知扫视一张图。

        流程：候选窗口 → 探索-利用选窗口 → 逐窗口编码 → 路径融合。
        返回融合概念 + 扫视路径明细。

        Args:
            path: 图像路径
            n_windows: 扫视窗口数（默认用 max_windows，上限 4）
            spatial_route: 空间表征路由。auto=跟随 BRAIN_V1_LAYER（v1 直连
                或 concept）；v1=窗口中心位置直连 V1 层（空间扫视轨迹）；
                concept=空间分箱概念（默认，兼容旧行为）

        Returns:
            {
                "fused_concepts": {concept: strength},  # 全局概念
                "path": [{window, features, concepts, saliency}],
                "dominant_concept": str|None,
            }
        """
        from services.brain.multimodal_features import MultimodalExtractor
        # 基础：图像必须存在
        try:
            import os
            if not os.path.exists(path):
                return {"fused_concepts": {}, "path": [], "dominant_concept": None,
                        "error": "image not found"}
        except Exception:
            pass

        if spatial_route == "auto":
            spatial_route = "v1" if os.environ.get("BRAIN_V1_LAYER") == "1" else "concept"
        grid = int(os.environ.get("BRAIN_SPATIAL_GRID") or 8)
        v1_base: Optional[int] = None
        v1_grid: int = 28
        v1_strength: float = 0.5
        if spatial_route == "v1":
            from services.brain import snn_region as _sr
            v1_base = _sr._V1_BASE
            v1_grid = _sr._V1_GRID
            v1_strength = _sr._V1_STRENGTH
            grid = min(grid, v1_grid)

        n = min(n_windows or self.max_windows, self.max_windows, self.max_steps)
        candidates = self._candidate_windows(path)
        path_results: List[Dict[str, Any]] = []
        visited: set = set()

        for _ in range(n):
            win = self._pick_window(candidates)
            key = self._window_key(win)
            if key in visited:
                # 已看过 → 换一个候选（避免重复扫同区）
                alt = [c for c in candidates if self._window_key(c) not in visited]
                if not alt:
                    break
                win = alt[0]
                key = self._window_key(win)
            visited.add(key)
            pr = self._run_window(path, win)
            pr["window"] = win
            # 空间扫视轨迹：窗口中心 → grid×grid 分箱（空间位置直连 V1）。
            # 与 DVS 逐帧事件质心同构：DVS 是时间轴，scan_image 是空间轴。
            if spatial_route == "v1" and v1_base is not None:
                cx, cy = win.get("center_x", 0.5), win.get("center_y", 0.5)
                # 关键：V1 是样视网膜，激活必须内容相关。注入「窗口内边缘的
                # 空间分布」（DoG 式梯度 → grid 分箱），不是固定扫视位置。
                # 固定位置与内容无关（实测 4 类图标全同）——V1 是空间表征层，
                # 不是轨迹记忆层。
                v1_grid_eff = v1_grid  # 28
                _c = pr.get("concepts") or {}
                if not isinstance(_c, dict):
                    _c = {}
                _c_int = {k: v for k, v in _c.items() if isinstance(k, int)}
                if os.environ.get("BRAIN_V1_DOG", "0") == "1":
                    # ZZCC8 候选4：DoG top-k% 稀疏注入替代 >2% 密度直连。
                    # 图像窗口 → 灰度 → DoG 边缘 → top-k% 位置 V1 注入。
                    try:
                        from services.brain.multimodal_features import MultimodalExtractor as _me
                        _px, _w, _h = _me._load_rgba(path)
                        # 窗口灰度下采样（_window_edge_bins 同款窗口裁剪）
                        ccx = int(max(0, min(1, cx)) * _w)
                        ccy = int(max(0, min(1, cy)) * _h)
                        rr = max(1, int(max(0, min(1, win.get("radius", 0.35))) * min(_w, _h)))
                        x0, x1 = max(0, ccx - rr), min(_w, ccx + rr)
                        y0, y1 = max(0, ccy - rr), min(_h, ccy + rr)
                        if x1 > x0 and y1 > y0:
                            import numpy as _np
                            gray = _np.zeros((y1 - y0, x1 - x0))
                            for _y in range(y0, y1):
                                for _x in range(x0, x1):
                                    _p = _px[_y * _w + _x]
                                    gray[_y - y0, _x - x0] = (0.299 * _p[0] + 0.587 * _p[1] + 0.114 * _p[2]) / 255.0
                            _frame = self._v1_dog_sparse_frame(gray, grid=v1_grid_eff, strength=v1_strength)
                            for _nid, _s in _frame.items():
                                _c_int[v1_base + _nid] = _s
                            bins = [float(_s) for _s in _frame.values()]
                            pr["spatial"] = {"hist": bins, "cx": cx, "cy": cy, "n": len(bins)}
                    except Exception as _e:
                        # DoG 失败回退 >2% 密度直连（保底）
                        bins = self._window_edge_bins(path, win, v1_grid_eff)
                        for idx, density in enumerate(bins):
                            if density > 0.02:
                                _c_int[v1_base + idx] = v1_strength
                        pr["spatial"] = {"hist": bins, "cx": cx, "cy": cy, "n": int(sum(b > 0.02 for b in bins))}
                else:
                    bins = self._window_edge_bins(path, win, v1_grid_eff)
                    # 非空分箱 >2% 密度 → 注入 V1 nid，强度亚阈值（v1_strength=0.5）。
                    for idx, density in enumerate(bins):
                        if density > 0.02:
                            _c_int[v1_base + idx] = v1_strength
                    pr["spatial"] = {"hist": bins, "cx": cx, "cy": cy, "n": int(sum(b > 0.02 for b in bins))}
                pr["concepts"] = _c_int
                pr["spatial_route"] = "v1"
            path_results.append(pr)
            # 更新显著性记忆（内在动机：高响应值得回访）
            self._saliency_memory[key] = max(
                self._saliency_memory.get(key, 0.0), pr["saliency"])

        fused = self._fuse(path_results)
        dominant = max(fused, key=fused.get) if fused else None
        return {
            "fused_concepts": fused,
            "path": path_results,
            "dominant_concept": dominant,
            "spatial_route": spatial_route,
        }

    def scan_multi(self, image_path: Optional[str] = None,
                   text: str = "", audio_path: Optional[str] = None,
                   schedule: Optional[List[str]] = None) -> Dict[str, Any]:
        """Phase 4 并串混合：多感官并行接收 + 注意力串行聚焦。

        并行接收（Phase 2 基础）：视觉/文本/音频各模态独立编码。
        串行聚焦（Phase 4 新增）：注意力控制器按 schedule 逐感官调度，
        先激活感官（调度前）作为"引导"，后激活感官被跨模态绑定增强。
        通感基础：视觉看到 + 文本描述 + 音频听到 → 绑定同一概念。

        Args:
            image_path: 视觉图像路径（可选）
            text: 文本输入（可选）
            audio_path: 音频文件路径（可选）
            schedule: 注意力调度顺序（默认 [visual, text, audio]，
                先激活者引导；仅列出实际提供的模态）

        Returns:
            {
                "fused_concepts": {concept: strength},  # 跨模态融合概念
                "modal_results": {modality: {concepts, source}},
                "attention_order": [modality...],  # 串行聚焦顺序
                "dominant_concept": str|None,
            }
        """
        from services.brain.multimodal_features import MultimodalExtractor
        modal_results: Dict[str, Dict[str, Any]] = {}

        # ── 并行接收：各模态独立感知/编码 ──
        if image_path:
            try:
                img_feats = MultimodalExtractor.image(image_path)
                if img_feats and self.visual_encoder is not None:
                    # 视觉：规则教师判别 + SNN 编码
                    from services.brain.cognitive_coder import _visual_to_concepts
                    concepts = _visual_to_concepts(img_feats)
                    snn_act = self.visual_encoder.encode(img_feats)
                    for c, v in snn_act.items():
                        if c not in concepts:
                            concepts[c] = v
                    modal_results["visual"] = {"concepts": concepts, "source": img_feats}
            except Exception as e:
                modal_results["visual"] = {"concepts": {}, "source": None, "error": str(e)}

        if text:
            # 文本：规则式概念提取（_text_to_concepts_registry 是实例方法）
            try:
                from services.brain.cognitive_coder import CognitiveCoder
                # SaccadePerceiver 不持有 CognitiveCoder，用模块级概念提取兜底
                # 或直接对文本做简单规则概念提取（危险/紧急/审批等关键词）
                concepts = _simple_text_concepts(text)
                modal_results["text"] = {"concepts": concepts, "source": text}
            except Exception:
                modal_results["text"] = {"concepts": {}, "source": text}

        if audio_path:
            try:
                aud_feats = MultimodalExtractor.audio(audio_path)
                if aud_feats and self.audio_encoder is not None:
                    concepts = self.audio_encoder.encode(aud_feats)
                    modal_results["audio"] = {"concepts": concepts, "source": aud_feats}
            except Exception as e:
                modal_results["audio"] = {"concepts": {}, "source": None, "error": str(e)}

        if not modal_results:
            return {"fused_concepts": {}, "modal_results": {}, "attention_order": [],
                    "dominant_concept": None}

        # ── 注意力串行调度：确定聚焦顺序 ──
        # 默认：视觉→文本→音频（视觉最主导），仅含实际提供的模态
        if schedule is None:
            schedule = [m for m in ("visual", "text", "audio") if m in modal_results]
        else:
            schedule = [m for m in schedule if m in modal_results]

        # ── 跨模态绑定融合（Phase 3 时序绑定）──
        # 先调度（schedule 前）作为引导，后激活被跨模态共识增强。
        fused: Dict[str, float] = {}
        sources: Dict[str, List[str]] = {}
        for idx, mod in enumerate(schedule):
            # 时序引导：先调度权重高（0.9 + 0.1*衰减），后调度被共识增强
            t_guide = 1.0 - 0.1 * idx / max(1, len(schedule) - 1)
            for concept, act in (modal_results[mod].get("concepts") or {}).items():
                contrib = act * t_guide
                if concept not in fused:
                    sources[concept] = []
                    fused[concept] = contrib
                elif contrib > fused[concept]:
                    fused[concept] = contrib
                sources[concept].append(mod)
        # 跨模态共识：同概念多模态 → +10%*（n-1）
        for concept in fused:
            n = len(sources.get(concept, []))
            if n > 1:
                fused[concept] = min(1.0, fused[concept] * (1 + 0.1 * (n - 1)))

        dominant = max(fused, key=fused.get) if fused else None
        return {
            "fused_concepts": fused,
            "modal_results": modal_results,
            "attention_order": schedule,
            "dominant_concept": dominant,
        }
