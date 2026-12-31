"""
SNN 基底模块 - 带延迟的结构可塑脉冲神经网络。

核心设计:
- 步进式时间(整数计数器,非真实时间)
- 稀疏连接矩阵(只存非零边)
- Hebbian 学习(同步放电加强,不同步减弱)
- 结构可塑(增删神经元/连接)

时间模型:
    t=0:   neuron_A 激活
    t=3:   信号到达 neuron_B(延迟3步)
    t=4:   neuron_B 激活(如果阈值满足)
    ...

每个 step() 推进一个时间步,不需要 sleep 或真实等待。
"""

from __future__ import annotations
import logging
import random
import time
from collections import defaultdict
import heapq
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

logger = logging.getLogger("brain.snn")

# 六槽时间轨迹采集（F1/F6 读出的数据源）。
# 延迟导入而非模块级：snn.py 是包内最底层模块，`trajectory_readout` 又
# 需要 import snn 的兄弟模块，模块级相对导入会在包初始化早期形成循环。
# 采集点已用 `_capture_trajectory_enabled()` 做开关判断，未开启时根本不
# 触碰该模块，延迟导入的首次开销只落在开启采集的调用上。
_TRAJ_MOD = None


def _traj_mod():
    """惰性获取 trajectory_readout 模块。"""
    global _TRAJ_MOD
    if _TRAJ_MOD is None:
        try:
            from . import trajectory_readout as _m
            _TRAJ_MOD = _m
        except Exception:
            _TRAJ_MOD = False
    return _TRAJ_MOD or None


def _capture_trajectory_enabled() -> bool:
    """是否采集六槽时间轨迹（BRAIN_CAPTURE_TRAJECTORY=1）。"""
    m = _traj_mod()
    if m is None:
        return False
    try:
        return m.capture_enabled()
    except Exception:
        return False


def _shadow_mode_int(vals):
    """整数列表的众数（并列取较小值）；空列表 → None。

    影子观测用：时钟周期 = 同一 persist 神经元相邻放电 tick 差的众数；
    节拍 = P 放电 tick 并集相邻差的众数（逐拍轮转时恒为 1）。
    """
    if not vals:
        return None
    cnt = {}
    for v in vals:
        cnt[v] = cnt.get(v, 0) + 1
    return max(sorted(cnt), key=lambda k: cnt[k])


# ─── 神经元类型 ───────────────────────────────────────────────
class NeuronType(Enum):
    INPUT = "input"        # 输入端:被动接收外部信号
    EXCITATORY = "exc"    # 兴奋性计算:汇总入边,达到阈值后 fire
    INHIBITORY = "inh"    # 抑制性计算:fire 时抑制下游
    MODULATORY = "mod"    # 调节型:改变其他神经元的阈值/学习率
    OUTPUT = "output"     # 输出端:将结果输出到外部


@dataclass
class Neuron:
    """单个神经元状态"""
    id: int
    neuron_type: NeuronType = NeuronType.EXCITATORY
    threshold: float = 1.0           # 激活阈值
    membrane: float = 0.0            # 膜电位(累积输入)
    decay: float = 0.95              # 膜电位衰减率
    refractory: int = 3              # 不应期步数
    refractory_until: int = -1       # 不应期截止时间
    last_fire_time: int = -999       # 上次激活时间
    gain: float = 1.0                 # 本次放电的传播增益(连续调制)
    bias: float = 0.0                # 偏置
    is_firing: bool = False          # 当前步是否激活
    fire_count: int = 0              # 总激活次数
    # ── 对外分享标记（双向非强制）──
    # SNN 自决：满足判据（高EWC/高活跃度/桥接角色）才标记，不是外部猜。
    # 外部指认只作证据（evidence），不强制改权重；SNN 按 readiness 决定采信度。
    disclosed: bool = False
    disclosure_reason: str = ""       # 为什么值得分享（high_ewc/high_activity/bridge）
    disclosure_label: str = ""       # 人类可读语义（外部回填，SNN 决定采信与否）
    disclosure_evidence: float = 0.0  # 外部证据分（0~1，决定是否采信）
    # ── 对外分享优先级（SNN 主动标记，流输出）──
    # 高EWC/高活跃度/桥接角色 → 高优先级（类似 IEG/c-Fos 标记印迹细胞）。
    # 外部据此优先消费该神经元的放电活动（活动流），而非均匀看全图。
    share_priority: float = 0.0
    # ── 抑制亚型（设计项第 4 点：抑制分化）──
    # 生物脑皮质 GABA 能中间神经元亚型：PV 快 / SST 慢 / VIP 去抑制。
    # 决定出边参数（step/weight/target）：PV 快强、SST 慢调制、VIP 去抑制。
    inh_subtype: str = "pv"

    # ── 子网归属（按子网隔离的静息契约，2026-12-31）──
    # 空串 = 主网。子网的静息模式/放电适应记在 SNN.subnet_rest / SNN.subnet_ahp
    # （按名字索引），神经元只记名字。
    # 落盘（2026-12-31）：to_dict 仅对 subnet != "" 的神经元写 "subnet" 键
    # （不写空串，避免 45k 神经元存档膨胀）；旧存档无此键 → 默认 ""。
    # bin 存档（2026-12-31 补）：定长记录装不下这些字段 → meta 顶层旁表
    # "neuron_meta"（SNN._neuron_meta_to_dict）带上 subnet/AHP/adapt。
    subnet: str = ""

    # ── 放电适应（AHP / spike-frequency adaptation，2026-12-31）──
    # 生物对应：放电后慢后超极化电流（K(Ca) 等）使阈值上抬，按 tau 回落；
    # 高频放电的节点自己"累"，回路跑几拍自然熄火——让静默成为网络自己
    # 收敛到的状态，而不是靠外部 reset 擦除。
    # 纯阈值偏移，不改权重/拓扑；ahp_u=0 时完全关闭（零行为变化）。
    adapt: float = 0.0         # 当前阈值上抬量
    ahp_u: float = 0.0         # 每次放电的阈值上抬量（0=关闭）
    ahp_tau: int = 15          # 适应回落时间常数（tick）
    ahp_max: float = 0.9       # 上抬上限

    def reset_state(self):
        self.membrane = 0.0
        self.is_firing = False
        self.refractory_until = -1
        self.last_fire_time = -1
        self.gain = 1.0
        self.adapt = 0.0

    def add_input(self, weight: float, t: int = -1):
        """接收一个输入信号(累加膜电位)。

        t: 当前时间步。不应期判断需要绝对时间比较——
        用 refractory_until > t(而非 > 0) 才能让神经元在不应期
        过后恢复接收输入,否则放电一次后永久失能(只能单脉冲)。
        """
        if self.refractory_until > t:
            return  # 不应期内不接收
        self.membrane += weight

    def set_gain(self, gain: float):
        """设置本次放电的传播增益。

        连续调制的核心:注入强度不再只影响"是否放电",
        还影响放电后向下游传播的量(gain × conn.weight)。
        没有 gain,脉冲模型是二元的--连续强度会在第一步传播后丢弃,
        这是 SNN 无法表达"具体多大/多急"的架构根源。
        """
        self.gain = max(0.0, float(gain))

    def step(self, t: int):
        """推进一个时间步"""
        self.membrane *= self.decay  # 衰减
        if self.ahp_u > 0.0 and self.adapt > 0.0:
            # 适应量按 tau 指数回落（每 tick 一次）
            self.adapt *= max(0.0, 1.0 - 1.0 / max(1, int(self.ahp_tau)))

    def update_firing(self, t: int, inhibitory_input: float = 0.0):
        """更新激活状态,返回是否激活"""
        self.is_firing = False
        if self.refractory_until > t:
            return False
        # 兴奋性输入 vs 抑制性输入
        effective = self.membrane - inhibitory_input
        if effective >= self.threshold + self.adapt:
            self.is_firing = True
            self.refractory_until = t + self.refractory
            self.last_fire_time = t
            self.fire_count += 1
            if self.ahp_u > 0.0:
                self.adapt = min(self.ahp_max, self.adapt + self.ahp_u)
            # 放电后清零膜电位,但保留 gain:
            # gain 是传播增益(本步刚放电,下游将在后续步收到 gain×weight),
            # 若在此清零,连续强度会在传播前丢失--脉冲模型退化为二元。
            self.membrane = 0.0
            return True
        return False


# ─── 连接 ────────────────────────────────────────────────────
@dataclass
class Connection:
    """神经元之间的有向连接"""
    source: int      # 源神经元
    target: int      # 目标神经元
    weight: float = 1.0   # 权重(正=兴奋,负=抑制)
    step: int = 1         # 传播步长(信号到达目标所需时间步数)
    # 突触身份与重要性（结构移植用）：
    # provenance: 原生=原生生长；ported:<算法>:<概念> = 从算法移植的回路（如最近质心）。
    #   移植内容不豁免修剪门控——权重同样参与发育式修剪，但 Hebbian 更新受 EWC 缩放。
    # ewc: 固化重要性（0=完全可塑, 1=完全固化），移植突触默认高值防打穿。
    provenance: str = "native"
    ewc: float = 0.0
    # ── 内禀可塑性参考（BCM 元可塑性，阶段 1）──
    # 突触自己维护的"近期平均放电水平"慢变量，作为可塑性的参考水平。
    # 生物对应：BCM 阈值的慢变量——突触不依赖外部算法，
    # 从自身放电历史中涌现出"我有多重要"。
    #
    # 单累加器 + 双时间尺度（阶段 1 修订）：
    # 原双 EMA 级联（theta_ref 再平均 fire_rate_ema）在生产真实模式下
    # 收敛卡死在 ~0.01——两个 EMA 级联速度约 tau^2，而生产的真实模式是
    # "每次推理放电一次、dt=10"（不应期+单次注入），非连续 dt=1。
    # 修订为单累加器：放电+1/tau_hot，冷期按 tau_cold 衰减。
    # fire_rate_ema: 近期放电率平滑（观察量，与 theta_ref 同律但保留供诊断）
    # theta_ref: 内禀参考水平（0~1），重要性直接来源
    # tau_ref: 热积累时间常数（放电事件数），小=固化快
    # tau_cold_ref: 冷遗忘时间常数（时间步），大=忘得慢
    fire_rate_ema: float = 0.0
    theta_ref: float = 0.0
    tau_ref: int = 40          # 每次推理放电一次→约 16 次推理饱和（dt=10）
    tau_cold_ref: int = 500    # 冷边遗忘半衰期≈721 步≈72 次推理
    _last_ref_t: int = -1

    # ── 短时程可塑性 STP（Short-Term Plasticity，阶段 1）──
    # 生物对应：前突触残余 Ca²⁺ 累积改变后续脉冲的释放概率。
    #   dep（短时程抑制）：快速动力学，高频脉冲→释放量下降（抗饱和）
    #   fac（短时程易化）：慢速动力学，残余 Ca²⁺ 累积→后续释放增强
    #
    # 与 theta_ref（长时程 EWC 保护）的区别：
    #   theta_ref 是慢变量（跨推理周期持久化，保护已固化知识）；
    #   STP 是瞬时态（每次推理周期重置，反映"这条突触刚被用了多少次"）。
    # 不持久化：重启后从零开始，符合生物「短时程」语义。
    # 记忆梯度（Phase 5）：0=fLTP（刚学，低保护）/ 1=sLTP（短时，中保护）/ 2=cLTP（永久，高保护）。
    # 由 theta_ref（慢通道放电率）与 consolidate_now（快通道反馈确认）联合涌现，
    # 替代单一 ewc_importance 标量——区分「刚学到」vs「持续巩固」vs「反馈固化」。
    memory_stage: int = 0
    st_dep: float = 0.0        # 抑制累积 0~st_max_dep
    st_fac: float = 0.0        # 易化累积 0~st_max_fac
    st_last_fire: int = -1     # 上次放电的时间步

    # STP 动力学参数（默认值；SNN 实例化后覆盖为 SNN._stp_* 的值）
    _stp_u_dep: float = 0.02
    _stp_u_fac: float = 0.05
    _stp_max_dep: float = 0.70
    _stp_max_fac: float = 0.60
    _stp_tau_dep: int = 2
    _stp_tau_fac: int = 8

    # ── 神经调质受体分化（Phase 4）──
    # 生物对应：同一调质信号，D1 受体促进 LTP/传递、D2 受体抑制——
    # 一个信号，多种相反效应，取决于突触装了哪种受体亚型。
    # 受体亚型是突触的结构属性（静态分化），不是实时信号。
    # "d1"=促进传递（因子>1），"d2"=抑制传递（因子<1），"none"=无分化。
    # 纯静态乘法调制，不改拓扑/权重——与 STP（瞬时）正交，
    # 支持「情境依赖的行为切换」（同一调质信号对不同突触产生分化效应）。
    receptor_type: str = "none"

    # 受体亚型调制因子（类级默认；实例可覆盖）
    _receptor_d1_factor: float = 1.0
    _receptor_d2_factor: float = 1.0

    # 惰性 STP 重置标记（2026-12-28）：本推理周期该边是否被传播触达。
    # reset_stp 只重置 touched 边；标记避免同一窗口内重复 append。
    _stp_touched: bool = False

    def receptor_factor(self) -> float:
        """受体亚型调制因子（静态）。

        d1 促进传递（>1），d2 抑制传递（<1），none 无调制（=1）。
        与 STP 正交：STP 是瞬时态（每次推理周期重置），
        受体分化是结构属性（持久，跨周期保留）。

        Returns:
            传递效率因子（1.0 = 无调制，>1 促进，<1 抑制）
        """
        if self.receptor_type == "d1":
            return self._receptor_d1_factor
        if self.receptor_type == "d2":
            return self._receptor_d2_factor
        return 1.0

    def stp_factor(self, t: int) -> float:
        """返回突触当前传递效率因子，并推进 dep/fac 状态（放电时调用）。

        生物 STP 双机制：
        - dep（短时程抑制）：快速累积、快速衰减。高频脉冲→传递量下降，抗饱和。
        - fac（短时程易化）：慢速累积、慢速衰减。残余 Ca²⁺ 累积→传递量增强，
          让弱输入通过重复累积变强（工作记忆的物理基础）。

        因子 = (1 - dep) × (1 + fac)：dep 下限钳制，fac 上限钳制。
        状态每次推理周期由 SNN.reset_stp() 清零，不跨周期残留。

        Returns:
            传递效率因子（1.0 = 无调制，<1 抑制，>1 易化）
        """
        # 延迟衰减：只在放电时碰该边，非放电步用时间差补偿（O(放电边数)）
        if self.st_last_fire >= 0:
            dt = max(0, t - self.st_last_fire)
            if dt > 0:
                _tau_dep = max(1, self._stp_tau_dep)
                _tau_fac = max(1, self._stp_tau_fac)
                self.st_dep *= (1.0 - 1.0 / _tau_dep) ** dt
                self.st_fac *= (1.0 - 1.0 / _tau_fac) ** dt
        # 先计算本次放电时刻的传递因子（基于当前累积状态），再累积本次放电。
        # 顺序关键：首次放电（无累积）因子=1.0；第二次起才有 fac/dep 效应。
        factor = (1.0 - self.st_dep) * (1.0 + self.st_fac)
        self.st_last_fire = t
        # 阶跃累积（上限钳制）
        _u_dep = self._stp_u_dep
        _u_fac = self._stp_u_fac
        _max_dep = self._stp_max_dep
        _max_fac = self._stp_max_fac
        self.st_dep = min(_max_dep, self.st_dep + _u_dep)
        # fac 累积带饱和项：接近上限时增量趋零，防无限放大
        self.st_fac = min(_max_fac, self.st_fac + _u_fac * (1.0 - self.st_fac))
        return factor

    def update_fire_reference(self, t: int, firing: bool = True) -> float:
        """突触自己更新可塑性参考（BCM 元可塑性核心）。

        延迟衰减：只在放电时碰该边，非放电步用时间差补偿衰减，
        避免每步全图遍历（O(放电边数) 而非 O(全图边数)）。

        语义（BCM 元可塑性）：
        - 热积累：放电一次 → theta_ref += 1/tau_ref，上限 1.0（饱和固化）
        - 冷遗忘：不放电 → theta_ref 按 tau_cold_ref 指数衰减回 0
        - 二者动态平衡：常放电边→1.0（重要/固化），偶尔放电→低位，冷边→0

        校准（生产真实模式 dt=10，即每次推理放电一次）：
        - tau_ref=40 + tau_cold=500：约 16 次推理饱和到 1.0
        - 冷边半衰期 ≈721 步≈72 次推理
        - 偶尔放电（每 50 次推理一次）→稳态≈0.04（低重要性）

        Returns:
            更新后的 theta_ref
        """
        tau_hot = max(1, self.tau_ref)
        tau_cold = max(1, self.tau_cold_ref)
        dt = max(0, t - self._last_ref_t) if self._last_ref_t >= 0 else 0
        # 冷遗忘：按时间步指数衰减（exp 近似：小 dt/tau 时用线性衰减可接受，
        # 此处用 pow 保证大 dt 也单调收敛到 0，不越界负值）
        if dt > 0:
            _decay = (1.0 - 1.0 / tau_cold) ** dt
            self.theta_ref *= _decay
            self.fire_rate_ema *= _decay
        # 热积累：放电阶跃，上限 1.0（饱和固化，防单调冲顶）
        if firing:
            self.theta_ref = min(1.0, self.theta_ref + 1.0 / tau_hot)
            self.fire_rate_ema = min(1.0, self.fire_rate_ema + 1.0 / tau_hot)
        self._last_ref_t = t
        # 记忆梯度升级（Phase 5）：theta_ref 持续饱和 → 从 fLTP(0) 升 sLTP(1)。
        # cLTP(2) 由 consolidate_now（反馈确认）单独触发，不在放电路径。
        if self.memory_stage < 1 and self.theta_ref >= 0.5:
            self.memory_stage = 1
        return self.theta_ref

    def inherent_importance(self) -> float:
        """内禀重要性（0~1）：从突触自身放电统计涌现。

        稳态 theta_ref 高=重要（常放电的固化通路）；冷边趋向 0。
        与外置 EWC 计数器不同：这是突触自己算的，不依赖外部任务标记。
        """
        return self.theta_ref

    def consolidate_now(self, target_level: float) -> float:
        """快通道：一次性把内禀参考抬到目标水平（任务完成时固化）。

        与慢通道 update_fire_reference 的区别：
        慢通道靠放电率逐步积累（tau 级，数十次推理），
        快通道在任务成功时一步固化——生物对应多巴胺奖励信号把
        "刚学会的通路" 立即标记为重要，不等统计积累。

        只升不降（取 max）：已固化的突触不被单次失败事件回退，
        防抖动。返回新的 theta_ref。
        """
        level = max(0.0, min(1.0, float(target_level)))
        if level > self.theta_ref:
            self.theta_ref = level
            # 注意：不动 _last_ref_t——快速固化不重置慢通道的衰减计时，
            # 否则该边"被冷落即遗忘"的时间会从固化点重新起算而被拖延。
        # 记忆梯度升级（Phase 5）：快通道固化（反馈确认）→ 升 cLTP(2)。
        # 这是「经人工反馈确认 + 高位」的最强保护档——永久记忆。
        if level >= 0.9:
            self.memory_stage = 2
        elif level >= 0.5 and self.memory_stage < 2:
            self.memory_stage = max(self.memory_stage, 1)
        return self.theta_ref

    def to_dict(self) -> dict:
        return {
            "source": self.source, "target": self.target,
            "weight": self.weight, "step": self.step,
            "provenance": self.provenance,
            "ewc": self.ewc,
            "fire_rate_ema": self.fire_rate_ema,
            "theta_ref": self.theta_ref,
            "tau_ref": self.tau_ref,
            "tau_cold_ref": self.tau_cold_ref,
            "receptor_type": self.receptor_type,
            "memory_stage": self.memory_stage,
        }


# ─── SNN 网络 ────────────────────────────────────────────────
class SNN:
    """脉冲神经网络

    用法:
        net = SNN(num_neurons=10)
        net.add_neuron(0, NeuronType.INPUT)
        net.add_neuron(9, NeuronType.OUTPUT, threshold=0.5)
        net.connect(0, 1, weight=1.0, step=2)
        # 运行 100 个时间步
        for t in range(100):
            net.inject_input(0, 1.5)
            outputs = net.step()
    """

    TOPOLOGY_VERSION = 2  # v2: 输入层 0-15(信号类型+紧急度+金额分桶+详情)

    # ── 持久雪崩日志的规模/落盘取舍（2026-12-25 纳入持久化）──
    # 语义：_sustained_fire_log 是「不随 reset 清空、跨推理累积」的放电事件流，
    # 供 emergence_probe.compute_criticality 重建放电雪崩（alpha/branch_ratio）。
    # 它此前只活在进程内存里 → 冷启动后恒为空 → 临界性被结构性写死成 0.5。
    # 现在随 to_dict/from_dict 落盘，冷启动即可拿到真实雪崩样本。
    SUSTAINED_LOG_CAP = 50000          # 内存上限(事件数)；超限一次删旧 SUSTAINED_LOG_TRIM 条
    SUSTAINED_LOG_TRIM = 10000         # 超限时一次删除的旧事件数
    SUSTAINED_LOG_PERSIST_MAX = 20000  # 落盘上限（只保留最近 N 条）
    # ── 子网影子观测模式的规模（2026-12-31）──
    # 影子模式：persist 子网（P）→ 非 P 的读出边**全时刻**静音，子网照常运转；
    # 被丢弃的到达事件按来源子网记账（「如果放行会怎样」的读数）。
    # readout_ticks 保留最近 N 个到达 tick；windows 每子网保留最近 N 窗。
    SHADOW_TICKS_KEEP = 256
    SHADOW_WINDOWS_KEEP = 64
    # 决策槽（与 snn_region.SNNRegion._OUTPUT_NEURONS 同一组）。
    # 早停稳定判据只在这 6 个槽里选 top——若允许从全窗口放电集里选，top 会
    # 在决策槽与 body/output 区的几千个中间神经元之间乱跳，连续同 top 最长
    # 只有 1~2，N=2 永远攒不满 → 早停形同禁用（实测 N=2 与 N=0 逐位相同）。
    DECISION_SLOTS = frozenset((32, 33, 34, 35, 36, 37))
    # 体积实测(18504 神经元网络、t 达 1e6、json.dump(indent=2) 与 SNN.save 一致):
    #   50000 条 [(t,nid),...] 朴素序列化 → 1.39MB(占 18.4MB 存档 7.6%)
    #   50000 条 扁平整数数组            → 0.82MB
    #   20000 条 扁平整数数组            → 0.32MB  ← 采用
    # 取舍：日志是诊断数据不是权重，每步 _auto_save 都写它，1.4MB 的增量不值当；
    # 而探针的 reliable 阈值只需雪崩数 ≥5，20000 事件足以切出上百个雪崩，
    # 更早的旧样本对 alpha/branch_ratio 的估计没有增益 → 落盘只留尾部 20000。
    # 编码形态：[t0,n0,t1,n1,...]（扁平整数数组）。相对 [[t,n],...] 在 indent=2
    # 下省掉每对一个 [] 与换行，实测同数据量小约 40%。

    def __init__(self, num_neurons: int = 50):
        self.num_neurons = num_neurons
        self.neurons: list[Neuron] = [Neuron(id=i) for i in range(num_neurons)]

        # ── 停留参数（视觉停留/闪存的时间常数）──
        # decay 越高膜电位保持越久（刺激停止后残留信号越持久）；
        # refractory 越长不应期越长（一次放电后需要更久才能再响应）。
        # 这就是'视觉停留'：SNN 时间维度的持续性，不是结构层。
        # 全局默认，新神经元/重置时使用；可全局调整（改变时间常数=停留时长）。
        self.persistence_decay: float = 0.95   # 膜电位衰减率（1.0=永留，0.0=瞬灭）
        self.persistence_refractory: int = 3    # 不应期步数（0=无不应期，N=停留N步）

        # 出边: source -> {target: Connection}
        self.out_edges: dict[int, dict[int, Connection]] = defaultdict(dict)
        # 入边: target -> {source: Connection}
        self.in_edges: dict[int, dict[int, Connection]] = defaultdict(dict)

        # 待传播事件队列: (arrive_time, source, target, weight)
        self._pending_events: list = []  # heapq-based priority queue
        # ── NMDA 电压门控（Phase 2）：记录信号到达时目标的膜电位 ──
        # key=(src,tgt)，value=到达时刻目标的膜电位（在 add_input 前采样）。
        # _hebbian_update 用此判断"目标是否充分去极化"，决定 LTP 窗口宽窄。
        self.eta_minus: float = 0.05 # 不同步减弱率
        self.weight_decay: float = 0.0  # 全局权重衰减
        self.max_weight: float = 3.0

        # 输出历史(用于 Hebbian 回溯)
        self._fire_history: dict[int, list[int]] = defaultdict(list)
        self.history_window: int = 20  # 回溯窗口步数
        # 持久雪崩日志：不随 reset_learning_state 清空，跨推理累积。
        # 供 emergence_probe 临界性分析（雪崩统计需要跨多次推理的样本量）。
        # 规模与落盘取舍见 SNN.SUSTAINED_LOG_CAP 处的说明。
        self._sustained_fire_log: list[tuple[int, int]] = []

        # 实际放电路径（方案E，2026-12-24）：本次/最近推理实际放电的兴奋神经元集。
        # 供 _repair_dormant_inhibitory/_pick_inh_targets 把抑制接入**实际推理
        # 放电的兴奋**（而非 fire_count 排序的业务路径——业务路径 chitchat 不放电，
        # 导致抑制永远沉默）。由 snn_region.reason 主路径写入（active 里的 EXC）。
        self._actual_firing_exc: set[int] = set()

        self.time: int = 0
        self._inhibitory_inputs: defaultdict[int, float] = defaultdict(float)
        # 惰性 STP 重置（2026-12-28）：本推理周期被传播触达的边（reset_stp 只清这些）
        self._stp_touched: list = []
        # 上次 reset_stp 之后网络 STP 状态是否干净（True=无需全量扫描）
        self._stp_clean: bool = False

    # ── 结构操作 ─────────────────────────────────────────────

    def add_neuron(self, neuron_id: int, ntype: NeuronType = NeuronType.EXCITATORY,
                   threshold: float = 1.0, decay: float = 0.95,
                   registered_at: Optional[int] = None,
                   inh_subtype: str = "pv") -> Neuron:
        """添加一个神经元(结构可塑:增加)

        registered_at: 注册时间步（考察期判定）。默认用当前 time，
        防回收保护依赖它（_recycle_zero_neurons 用 reg_at 判考察期）。
        旧版从不写入 → 生产全空 → 考察期保护失效（刚补的抑制
        可能立即被回收），故此处固定记录。
        """
        if neuron_id >= self.num_neurons:
            self.num_neurons = neuron_id + 1
            while len(self.neurons) <= neuron_id:
                self.neurons.append(Neuron(id=len(self.neurons)))
        n = self.neurons[neuron_id]
        n.neuron_type = ntype
        n.threshold = threshold
        n.decay = decay
        n.inh_subtype = inh_subtype
        self._registered_at[neuron_id] = self.time if registered_at is None \
            else registered_at
        return n

    def remove_neuron(self, neuron_id: int) -> bool:
        """移除神经元(结构可塑:减少)"""
        if neuron_id >= self.num_neurons or neuron_id < 0:
            return False
        n = self.neurons[neuron_id]
        n.is_firing = False
        n.membrane = 0.0
        n.threshold = 99999  # 使其永不激活
        return True

    def connect(self, source: int, target: int, weight: float = 1.0, step: int = 1,
                provenance: str = "native", ewc: float = 0.0,
                receptor_type: str = "none") -> bool:
        """添加或修改连接"""
        if source < 0 or source >= self.num_neurons:
            return False
        if target < 0 or target >= self.num_neurons:
            return False
        if source == target:
            return False
        # 声明式删边（edges_drop，2026-12-31）：配置里明确删掉的边不允许被任何
        # 路径（发育重连 / 回放 / 撤销）重新连回来——线上实测 live 下旧实验入边
        # 22250/22251/22252/22254/22262→22234 会复活并把时钟环周期从 11 拉成 5–6。
        _forb = getattr(self, "_subnet_forbidden_edges", None)
        if _forb and (int(source), int(target)) in _forb:
            try:
                import traceback as _tb
                logger.warning(
                    "snn: 拒绝重建已声明删除的边 %d→%d（edges_drop）\n%s",
                    source, target, "".join(_tb.format_stack()[-8:-1]))
            except Exception:
                pass
            return False
        conn = Connection(source=source, target=target, weight=weight, step=step,
                          provenance=provenance, ewc=ewc,
                          receptor_type=receptor_type)
        # 下推 STP 短时程可塑性参数（与 SNN 实例参数一致，供 stp_factor 使用）
        conn._stp_u_dep = self.stp_u_dep
        conn._stp_u_fac = self.stp_u_fac
        conn._stp_max_dep = self.stp_max_dep
        conn._stp_max_fac = self.stp_max_fac
        conn._stp_tau_dep = self.stp_tau_dep
        conn._stp_tau_fac = self.stp_tau_fac
        conn._receptor_d1_factor = self.receptor_d1_factor
        conn._receptor_d2_factor = self.receptor_d2_factor
        self.out_edges[source][target] = conn
        self.in_edges[target][source] = conn
        return True

    def disconnect(self, source: int, target: int) -> bool:
        """断开连接"""
        if source < 0 or source >= self.num_neurons:
            return False
        if target < 0 or target >= self.num_neurons:
            return False
        if target in self.out_edges[source]:
            del self.out_edges[source][target]
            if source in self.in_edges[target]:
                del self.in_edges[target][source]
            return True
        return False

    def set_step(self, source: int, target: int, step: int) -> bool:
        """修改连接步长(路径长短调节)"""
        if source < 0 or source >= self.num_neurons:
            return False
        if target < 0 or target >= self.num_neurons:
            return False
        conn = self.out_edges.get(source, {}).get(target)
        if conn:
            conn.step = max(1, step)
            return True
        return False

    def set_weight(self, source: int, target: int, weight: float) -> bool:
        """修改连接权重"""
        if source < 0 or source >= self.num_neurons:
            return False
        if target < 0 or target >= self.num_neurons:
            return False
        conn = self.out_edges.get(source, {}).get(target)
        if conn:
            conn.weight = max(0, min(self.max_weight, weight))
            return True
        return False

    # ── 输入输出 ─────────────────────────────────────────────

    def reset(self):
        """重置所有神经元状态和待传播事件(用于训练后验证)"""
        for n in self.neurons:
            n.reset_state()
        self._pending_events.clear()
        self.time = 0
        self._inhibitory_inputs.clear()
        # 采样即清零的跨拍暂存（tick 基准随 time=0 归零，必须一起清）
        if getattr(self, "_clear_due", None):
            self._clear_due = {}
        # 清空激活历史（_recent_fire 同步清，防跨推理泄漏，v3）
        self._fire_history.clear()
        self._recent_fire.clear()

    def set_persistence(self, decay: Optional[float] = None,
                        refractory: Optional[int] = None) -> dict:
        """全局调整停留时间常数（视觉停留/闪存）。

        Args:
            decay: 膜电位衰减率（0.0~1.0，1.0=永留，0.0=瞬灭）
            refractory: 不应期步数（0=无不应期，N=停留N步）

        改变的是全局默认 + 应用到现有神经元：
        这就是'视觉停留'——刺激停止后膜电位保持几帧，
        让 SNN 有时间窗口整合时序信息。
        """
        if decay is not None:
            self.persistence_decay = max(0.0, min(1.0, float(decay)))
        if refractory is not None:
            self.persistence_refractory = max(0, int(refractory))
        self.apply_persistence()
        return {
            "decay": self.persistence_decay,
            "refractory": self.persistence_refractory,
        }

    def apply_persistence(self) -> dict:
        """把全局停留参数应用到所有神经元。"""
        applied = 0
        for n in self.neurons:
            if n.decay != self.persistence_decay:
                n.decay = self.persistence_decay
                applied += 1
            if n.refractory != self.persistence_refractory:
                n.refractory = self.persistence_refractory
                applied += 1
        return {"applied": applied,
                "decay": self.persistence_decay,
                "refractory": self.persistence_refractory}

    def inject_input(self, neuron_id: int, strength: float = 1.0):
        """注入外部输入到指定神经元(增益中性,不改变传播增益)"""
        if neuron_id < 0 or neuron_id >= self.num_neurons:
            return
        self.neurons[neuron_id].membrane += strength

    def inject_pattern(self, pattern: list[int], strength: float = 1.0):
        """注入一个模式到多个神经元"""
        for nid in pattern:
            self.inject_input(nid, strength)

    def inject_weighted(self, weights: Dict[int, float]) -> None:
        """按神经元独立强度注入(连续感知向量的输入方式)。

        与 inject_pattern 的区别:每个神经元有自己的强度,
        支持连续感知特征(如情感维度 0.0-1.0)按实际强度调制输入,
        而不是统一 strength 的二元激活。

        Args:
            weights: {neuron_id: 强度},负值视为抑制性输入
        """
        for nid, s in weights.items():
            if nid is None or s <= 0.0:
                continue
            if nid < 0 or nid >= self.num_neurons:
                continue
            n = self.neurons[nid]
            n.membrane += float(s)
            # 只有连续通道携带增益:档位槽保持 gain=1.0,
            # 避免 AND 门(阈值 1.5)被额外增益打破
            n.set_gain(1.0 + max(0.0, float(s)) * 0.55)

    def get_outputs(self) -> dict[int, bool]:
        """获取当前步的输出状态"""
        return {
            n.id: n.is_firing
            for n in self.neurons
            if n.neuron_type == NeuronType.OUTPUT
        }

    def get_active_neurons(self) -> list[int]:
        """获取当前步所有激活的神经元。

        persist_hidden=1（env BRAIN_SNN_PERSIST_HIDDEN）时排除 persist 子网（P）：
        P 是常驻内部时钟，其放电不是"本步对外活动"。只影响本方法及其
        调用方（get_state_dict 的 active 字段）；_fired_this_window /
        activity_trace / EWC 等其他读出路径不受影响。默认关闭（零行为变化）。
        """
        if getattr(self, "persist_hidden", False):
            P = self._persist_ids()
            if P:
                return [n.id for n in self.neurons
                        if n.is_firing and n.id not in P]
        return [n.id for n in self.neurons if n.is_firing]

    def get_state_dict(self) -> dict:
        """获取完整状态快照"""
        return {
            "time": self.time,
            "num_neurons": self.num_neurons,
            "fire_counts": {n.id: n.fire_count for n in self.neurons},
            "neuron_types": {n.id: n.neuron_type.value for n in self.neurons},
            "active": self.get_active_neurons(),
            "outputs": self.get_outputs(),
        }

    # ── 核心计算循环 ─────────────────────────────────────────

    def step(self) -> dict[int, bool]:
        """推进一个时间步。

        流程:
        1. 处理到达的事件(新信号累加到膜电位)
        2. 检查激活(阈值判断)
        3. 传播新激活信号到出边
        4. Hebbian 学习更新权重
        5. 膜电位衰减(为下一步准备)
        6. 记录历史

        关键顺序:事件先于衰减,确保新注入的信号以完整强度参与激活判断。
        衰减在最后执行,削弱旧信号但不影响本步刚到达的信号。

        返回:当前步的输出状态 {neuron_id: is_firing}
        """
        self.time += 1
        t = self.time

        # 1. 处理到达的事件(新信号累加)
        arrived = []
        while self._pending_events and self._pending_events[0][0] <= t:
            arrived.append(heapq.heappop(self._pending_events))

        # 清除上一步的抑制输入
        self._inhibitory_inputs.clear()

        # 清除上一推理周期的 NMDA 到达记录（若未清）
        # 注意：NMDA 记录是单步瞬态，每步开始时清空，
        # 只保留"本步到达"的门控信息（同步激活判据）
        self._nmda_arrivals.clear()

        # 沉降期静音时钟读出边：丢弃「源在 P 且目标不在 P」的在途事件
        # （_suppress_clock_out 仅在 settle_to_rest 期间为真；其余时刻为 None → 零变化）
        # 影子观测模式（shadow_mode=True，2026-12-31）：同一掩码**全时刻**生效
        # （不只沉降期），并在丢弃处记账（_shadow_on_drop）。默认关 → 零变化。
        _shadow = bool(getattr(self, "shadow_mode", False))
        _P_sup = None
        if getattr(self, "_suppress_clock_out", False) or _shadow:
            _P_sup = self._persist_ids() or None

        for _, src, tgt, weight in arrived:
            if _P_sup is not None and src in _P_sup and tgt not in _P_sup:
                if _shadow:
                    self._shadow_on_drop(src, tgt, t)
                continue
            src_neuron = self.neurons[src]
            tgt_neuron = self.neurons[tgt]

            if src_neuron.neuron_type == NeuronType.INHIBITORY:
                self._inhibitory_inputs[tgt] += abs(weight)
            else:
                # NMDA 电压门控：采样目标在接收本信号前的膜电位。
                # Mg²⁺ 阻塞解除需要目标充分去极化——高膜电位=通道打开。
                # 记录到 _nmda_arrivals，供 _hebbian_update 用。
                # 同一 (src,tgt) 多条边在本步到达时取峰值（max）——
                # 去极化判定应以最强去极化为准（NMDA 全开窗口）。
                _cur_mem = self._nmda_arrivals.get((src, tgt))
                if _cur_mem is None or tgt_neuron.membrane > _cur_mem:
                    self._nmda_arrivals[(src, tgt)] = tgt_neuron.membrane
                tgt_neuron.add_input(weight, t)

        # 2. 检查激活
        fired_this_step: set[int] = set()
        for n in self.neurons:
            inh = self._inhibitory_inputs.get(n.id, 0.0)
            if n.update_firing(t, inhibitory_input=inh):
                fired_this_step.add(n.id)
        # 影子观测（2026-12-31）：记录 P 神经元放电 tick（时钟周期 / 相位基准）。
        # 影子关 → 不进入（零开销、零状态变化）。
        if _shadow and _P_sup:
            self._shadow_on_fires(t, fired_this_step, _P_sup)

        # 3. 传播新激活信号
        # 连续调制:传播量 = gain × conn.weight
        # gain 承载注入强度(档位槽 gain=1.0 不变;连续通道 gain>1),
        # 否则连续强度会在第一步传播后丢弃--脉冲模型退化为二元。
        for n_id in fired_this_step:
            n = self.neurons[n_id]
            gain = n.gain
            for tgt, conn in self.out_edges.get(n_id, {}).items():
                arrive_time = t + conn.step
                # STP 短时程可塑性：突触传递效率随近期使用动态变化
                # （dep 抗饱和 / fac 让弱信号重复累积变强）。纯乘法调制，
                # 不碰权重/拓扑。
                # 惰性 STP 重置（2026-12-28）：标记本周期被传播触达的边，
                # reset_stp 只清 touched（原实现每次全量扫 12 万条边）。
                if not conn._stp_touched:
                    conn._stp_touched = True
                    self._stp_touched.append(conn)
                stp = conn.stp_factor(t)
                # 受体亚型分化（Phase 4）：同一调质信号对不同突触分化效应。
                # d1 促进传递 / d2 抑制传递 / none 无调制。纯静态乘法，
                # 与 STP（瞬时）正交，不改拓扑/权重。
                rec = conn.receptor_factor()
                eff_weight = conn.weight * gain * stp * rec
                heapq.heappush(self._pending_events, (arrive_time, n_id, tgt, eff_weight))
                # 内禀可塑性参考：源放电=这条边被使用，更新突触自身的参考水平。
                # 纯观测（不改权重），每边 O(1)，延迟衰减避免全图遍历。
                conn.update_fire_reference(t, firing=True)
            # 传播完成后立即清零增益:gain 只对本次放电有效,
            # 不清零会在后续时间步残留,造成跨步放大(学习漂移)
            n.gain = 1.0

        # 4. Hebbian 学习(仅在学习启用时;推理/sense 时禁用防意外削弱)
        if self.enable_hebbian:
            self._hebbian_update(t, fired_this_step)

        # 4a. iSTDP 抑制性可塑性（阶段1，默认关闭）
        # 与兴奋 STDP 严格分离：_hebbian_update 已跳过抑制源，
        # 抑制边仅由这里处理（反 Hebbian / 时序对称）。
        self._istdp_update(t, fired_this_step)

        # 4b. 最近放电历史（无条件记录，v3）
        # _recent_fire 原只在 _structural_plasticity_update 内填充（受
        # enable_structural_plasticity 门控）。生产推理时该开关为 False →
        # _recent_fire 恒空 → 步长演化（development_tick 的 _evolve_steps
        # 依赖放电时延）找不到证据 → step 永不演化（全 1）。
        # 现无条件记录，且必须在 _structural_plasticity_update **之前**——
        # 否则演化函数读到的历史不含本步放电（时延判据永远缺最新一拍）。
        for n_id in fired_this_step:
            self._recent_fire[n_id].append(t)
            if len(self._recent_fire[n_id]) > self.history_window:
                self._recent_fire[n_id].pop(0)

        # 4c. 结构可塑性(生长/修剪/步长演化,默认关闭,需显式启用)
        self._structural_plasticity_update(t, fired_this_step)

        # 4d. 丰度调控(homeostatic ratio,独立于结构可塑性开关)
        # 有自己的 enable_homeostatic_ratio 门控,不受 enable_structural_plasticity 影响。
        # 这样即使结构可塑性关闭,丰度调控仍可独立运行(用户 2026-11-24 需求)。
        self._homeostatic_ratio_control(t)

        # 5. 膜电位衰减(本步结束后,旧信号消退)
        for n in self.neurons:
            n.step(t)

        # 5b. 时钟沿清零（sample-and-clear，2026-12-31）：衰减之后执行，膜电位严格 0.0。
        # subnet_clear_on 为空 → 不进此分支（零行为变化）。
        if getattr(self, "subnet_clear_on", None) or getattr(self, "_clear_due", None):
            self._step_clear_edges(t, fired_this_step)

        # 6. 记录历史
        for n_id in fired_this_step:
            self._fire_history[n_id].append(t)
            if len(self._fire_history[n_id]) > self.history_window:
                self._fire_history[n_id].pop(0)
            # 持久雪崩日志（不随 reset 清，跨推理累积）
            self._sustained_fire_log.append((t, n_id))
            if len(self._sustained_fire_log) > self.SUSTAINED_LOG_CAP:
                del self._sustained_fire_log[:self.SUSTAINED_LOG_TRIM]
        # _recent_fire 已在 4b 步（结构可塑性之前）记录，此处不重复。

        # 6.5 阶段3：筛选规则可学钩子（region 注入，默认 None）
        if self.post_step_hook is not None:
            self.post_step_hook(t)

        return self.get_outputs()

    # ── 学习 ─────────────────────────────────────────────────

    def _nmda_window_for(self, src_id: int, target_id: int, conn) -> int:
        """NMDA 电压门控：返回 LTP 时间窗（额外步数，替换魔数 +2）。

        Mg²⁺ 阻塞解除需要目标神经元充分去极化。目标膜电位越高，
        通道打开越快，允许更长 gap 的"准同步"触发 LTP。

        物理语义：
        - target 在信号到达时膜电位 >= threshold（即将放电）
          → 完全去极化，NMDA 全开，窗口 = nmda_tau（最宽）
        - target 在信号到达时膜电位 = 0（静息）
          → Mg²⁺ 阻塞，NMDA 关闭，窗口 = 0（仅传播延迟，完全同步才 LTP）
        - 中间线性插值

        Args:
            src_id: 源神经元 ID
            target_id: 目标神经元 ID
            conn: 连接对象（含传播延迟 step）

        Returns:
            LTP 额外窗口步数（>=0）
        """
        # 信号到达时目标的膜电位（step() 里采样）
        mem = self._nmda_arrivals.get((src_id, target_id))
        if mem is None:
            # 目标未在本步收到该信号（可能目标已被其他输入触发放电，
            # 或该步无到达记录）——保守默认：仅同步传播延迟。
            return 0
        tgt = self.neurons[target_id]
        thr = max(1e-6, tgt.threshold)
        # 去极化比例：0=静息，1=达阈值（即将放电）
        depol = min(1.0, max(0.0, mem / thr))
        # 线性插值：静息→0 窗口，达阈值→nmda_tau 窗口
        return int(round(self.nmda_tau * depol))

    def _hebbian_update(self, t: int, fired_now: set[int]):
        """STDP (Spike-Timing-Dependent Plasticity) 学习

        在目标神经元激活时检查:源神经元是否在延迟窗口内先激活过?

        规则:
        - 目标激活,且源在 step+2 窗口内先激活 → LTP(加强)
        - 目标激活,但源太久没激活 → LTD(减弱)
        - 全局 weight decay 防止权重爆炸
        """
        for target_id in fired_now:
            tgt_neuron = self.neurons[target_id]
            tgt_fire_t = tgt_neuron.last_fire_time

            for src_id, conn in self.in_edges.get(target_id, {}).items():
                src_neuron = self.neurons[src_id]
                # ── 声明式子网边权重冻结（2026-12-31）──
                # 任一端点在子网（neurons[].subnet != ""：persist 时钟环 22234/22235、
                # readout 208、种子 22270）→ 不参与 STDP。这些边的权重由
                # snn_subnets.json 声明、承担时钟节律：离线实测 live 第 1 窗
                # STDP 就把 22235→22234 从 1.0 削到 0.95（< 阈值 1.0）→ 环停振、
                # 周期消失。冻结后环权重恒为声明值（1.0），节律可复现。
                if (getattr(src_neuron, "subnet", "")
                        or getattr(tgt_neuron, "subnet", "")):
                    continue
                # ── iSTDP 分离（阶段1）──
                # 抑制性源不参与兴奋性 STDP——否则负权重边会被 LTP/LTD 规则
                # 错误增强（向 0 方向）或错误削弱，与反 Hebbian 的 iSTDP 冲突。
                # 抑制边统一由 _istdp_update 处理（若 enable_istdp），
                # 否则保持静态（现状）。
                if src_neuron.neuron_type == NeuronType.INHIBITORY:
                    continue
                src_fire_t = src_neuron.last_fire_time

                if src_fire_t >= 0 and tgt_fire_t > src_fire_t:
                    gap = tgt_fire_t - src_fire_t
                    # ── NMDA 电压门控（Phase 2）──
                    # 替换硬编码魔数 +2：LTP 窗口从"目标是否充分去极化"涌现。
                    # Mg²⁺ 阻塞解除需要目标膜电位高——高膜电位→窗口更宽。
                    # 语义：gap 不仅取决于传播延迟 conn.step，还取决于
                    # 目标在信号到达时的去极化程度。
                    #   膜电位>=threshold（将放电）→ 窗口最宽（nmda_tau）
                    #   膜电位=0（静息）→ 窗口最窄（仅传播延迟，完全同步才 LTP）
                    # 中间线性插值。未记录（目标未在到达步采样）→ 保守默认 step。
                    nmda_window = self._nmda_window_for(
                        src_id, target_id, conn)
                    if gap <= conn.step + nmda_window:
                        # STDP LTP:源先激活,目标在窗口内跟随
                        # EWC 感知：移植突触（ewc 高）更新量缩放，防固化知识被打穿
                        # 用 _ewc_importance 而非 conn.ewc——后者从未从 EWC 表填充，恒为 0，
                        # 导致 EWC 保护失效（固化边被无差别增强/削弱）
                        _ewc = self._ewc_importance.get((src_id, target_id), 0.0)
                        scale = 1.0 / (1.0 + _ewc)
                        # 权重缩放饱和保护：增强量与剩余到上限的空间成正比，
                        # 接近 max_weight 时增量趋零——防止推理时单调漂移冲向封顶，
                        # 同时弱边（被用进后）增长快、强边（已强）增长慢，符合用进废退。
                        # 推理 LTP-only 用 eta_plus_inference（小值温和增强）。
                        _rate = self.eta_plus_inference if self._inference_ltp else self.eta_plus
                        room = max(0.0, self.max_weight - conn.weight)
                        eff = _rate * scale * (room / self.max_weight)
                        conn.weight = min(
                            self.max_weight,
                            conn.weight + eff,
                        )
                        # ── 兴奋侧权重归一化（全响应根因修复）──
                        # 概念区(220+)→隐藏层(40-199)的边被 STDP 失控强化到 2.93
                        # （设计值 0.3），是隐藏层全响应的兴奋侧根因。LTP 后钳回上限，
                        # 既修复当前，也防止复发。仅作用于概念区→隐藏层的广播边，
                        # 不触及枢纽边（17/18/20/21/26）与隐藏层内部级联。
                        if (
                            self.relay_clamp_enable
                            and src_id >= self.relay_concept_start
                            and 40 <= target_id < 200
                            and conn.weight > self.relay_concept_max_weight
                        ):
                            conn.weight = self.relay_concept_max_weight
                    elif self._inference_ltp:
                        # 推理 LTP-only：不跑 LTD（废退留给训练路径），
                        # 推理时削弱会破坏已学会的边——用进不废退。
                        pass
                    else:
                        # 源太久没激活,目标自行激活 → 减弱
                        # EWC 缩放 + 保号（移植的负权重是抑制性回路，不能抹平为 0）
                        _ewc = self._ewc_importance.get((src_id, target_id), 0.0)
                        scale = 1.0 / (1.0 + _ewc)
                        w = conn.weight - self.eta_minus * scale
                        if conn.weight < 0:
                            conn.weight = max(-self.max_weight, w)  # 负权重保持负
                        else:
                            conn.weight = max(0.0, w)
                elif src_fire_t >= 0 and not self._inference_ltp:
                    # 源激活过但目标先激活(异常)→ 减弱
                    _ewc = self._ewc_importance.get((src_id, target_id), 0.0)
                    scale = 1.0 / (1.0 + _ewc)
                    w = conn.weight - self.eta_minus * scale
                    if conn.weight < 0:
                        conn.weight = max(-self.max_weight, w)
                    else:
                        conn.weight = max(0.0, w)

        # 全局权重衰减(防止权重爆炸)
        # EWC 感知：移植突触衰减缩放；负权重保号
        if self.weight_decay > 0:
            _neurons = self.neurons
            _n_n = len(_neurons)
            for src in list(self.out_edges.keys()):
                _src_sub = getattr(_neurons[src], "subnet", "") if 0 <= src < _n_n else ""
                for tgt, conn in list(self.out_edges[src].items()):
                    # 声明式子网边不衰减（2026-12-31）：与 STDP 冻结同一条规则，
                    # 否则衰减会慢慢把环边权重磨到阈值以下。
                    if _src_sub or (0 <= tgt < _n_n
                                    and getattr(_neurons[tgt], "subnet", "")):
                        continue
                    _ewc = self._ewc_importance.get((src, tgt), 0.0)
                    scale = 1.0 / (1.0 + _ewc)
                    w = conn.weight - self.weight_decay * scale
                    if conn.weight < 0:
                        conn.weight = max(-self.max_weight, w)
                    else:
                        conn.weight = max(0.0, w)

    def _istdp_update(self, t: int, fired_now: set[int]):
        """iSTDP (inhibitory Spike-Timing-Dependent Plasticity)

        反 Hebbian / 时序对称规则（抑制边专用，与兴奋 STDP 严格分离）：
        - 抑制源放电 + 目标未放电（抑制成功压住）→ 增强抑制（权重更负）
        - 抑制源放电 + 目标放电（抑制失败）→ 减弱抑制（权重向 0，保护下游输出）
        - 权重夹取在 [-istdp_max_weight, 0]（抑制边保持负）

        用户 2026-12-20 架构提议：抑制权重可学是可学习注意力的前提。
        只处理本步放电的抑制神经元出边；兴奋边完全不受影响（_hebbian_update 管）。
        默认关闭（enable_istdp=False），显式启用才改变权重。
        """
        if not self.enable_istdp:
            return
        # 本步放电的抑制神经元（作为抑制源）
        fired_inh = [
            nid for nid in fired_now
            if self.neurons[nid].neuron_type == NeuronType.INHIBITORY
        ]
        if not fired_inh:
            return
        for inh_id in fired_inh:
            for tgt_id, conn in self.out_edges.get(inh_id, {}).items():
                # 声明式子网成员不做 iSTDP 靶点（2026-12-31）：抑制权重变化会
                # 改写子网放电时序（与 _hebbian_update 的冻结规则一致）。
                if (getattr(self.neurons[inh_id], "subnet", "")
                        or getattr(self.neurons[tgt_id], "subnet", "")):
                    continue
                # EWC 保护：固化突触（ewc 高）更新量缩放，防打断已固化知识
                _ewc = self._ewc_importance.get((inh_id, tgt_id), 0.0)
                scale = 1.0 / (1.0 + _ewc)
                if tgt_id in fired_now:
                    # 抑制失败：目标仍放电 → 减弱抑制（去抑制，权重向 0）
                    # 时序对称：抑制源放电而目标也放电，说明抑制未压住目标
                    conn.weight = min(0.0, conn.weight + self.eta_istdp * scale)
                else:
                    # 抑制成功：目标未放电 → 增强抑制（权重更负）
                    # 时序对称：抑制源放电且目标被压住，强化这条有效抑制回路
                    room = max(0.0, self.istdp_max_weight + conn.weight)
                    eff = self.eta_istdp * scale * (room / self.istdp_max_weight)
                    conn.weight = max(-self.istdp_max_weight, conn.weight - eff)

    def _structural_plasticity_update(self, t: int, fired_now: set[int]):
        """结构可塑性(独立于 STDP 的强度调节)。

        三大机制,区别于 _hebbian_update(只调 weight):
        1. 步长演化:按放电相关性调节 step(强相关→缩短,弱相关→加长)
        2. 修剪:权重跌破 min_weight_for_keep → 断开(突触修剪)
        3. 生长:协同放电且连接不存在 → 建连(突触发生)

        注:该阶段只作用于已存在的连接(修剪/步长),不新增神经元。
        神经元增删由外部拓扑管理负责(如 _learn_* 的 auto_create)。
        """
        if not self.enable_structural_plasticity:
            return

        # 最近放电历史已由 step() 主循环无条件记录（v3，2026-12-14），
        # 此处不再重复 append。裁剪逻辑保留（结构可塑性启用时窗口对齐）。
        cutoff = t - self.history_window
        for nid in list(self._recent_fire.keys()):
            hist = self._recent_fire[nid]
            while hist and hist[0] < cutoff:
                hist.pop(0)
            if not hist:
                del self._recent_fire[nid]

        # 1. 步长演化 + 2. 修剪:遍历现有连接
        for src in list(self.out_edges.keys()):
            for tgt, conn in list(self.out_edges[src].items()):
                # 核心区冻结:冻结 ID<40(固定拓扑) 和概念区(220+ 预训练种子),
                # 结构可塑性只作用于真正的探索区(40-219 动态输出/新概念槽)。
                # 防止扰动已收敛的 12/12 精确放电组合(MEMORY 教训)。
                if self.plasticity_core_freeze and (
                    (src < 40 or src >= self.concept_freeze_start)
                    or (tgt < 40 or tgt >= self.concept_freeze_start)
                ):
                    continue

                # 修剪:权重跌破下限
                if conn.weight < self.min_weight_for_keep:
                    self.disconnect(src, tgt)
                    continue

                # 步长演化 v3（2026-12-14 用户「步长绝大多数都是1，说明时间感知有问题」）：
                # 判据从「目标在源放电后 step+2 窗口内跟随 → 缩短，否则加长」
                # 二值化改为「实测放电时延 → 目标步长」连续判据。
                # 原判据对无放电证据的边一律加长（weight>=0.4 边界附近全被顶到
                # step_max），导致双端坍缩 {1: 10262, 8: 83}。
                src_hist = self._recent_fire.get(src, [])
                tgt_hist = self._recent_fire.get(tgt, [])
                # 目标无放电则连接无激活证据，不改步长（与原判据一致）。
                # 源无放电、目标有放电 → 无跟随证据 → 下方走「加长」分支。
                if not tgt_hist:
                    continue
                # 演化速率:固定速率或协同活跃度动态速率(二选一)
                evolve_rate = self._step_evolve_rate_for(src, tgt, conn.step)
                if evolve_rate <= 0 or random.random() > evolve_rate:
                    continue
                # 冷却期:同一边刚演化过,短期不再动(防止来回震荡)
                if t - self._step_change_time.get((src, tgt), -10**6) < self.step_evolve_cooldown:
                    continue
                # 实测时延：目标相对源的放电时延，取中位（抗离群），钳到 [step_min, step_max]
                lags = [tt - st for st in src_hist for tt in tgt_hist if 0 < tt - st]
                if lags:
                    lags.sort()
                    med = lags[len(lags) // 2]
                    new_step = max(self.step_min, min(self.step_max, med))
                else:
                    # 无跟随证据（源放电后目标未跟随 / 源未放电）→ 加长
                    # 时延路径变慢，与原判据「弱相关加长」语义一致。
                    new_step = min(self.step_max, conn.step + 1)
                if new_step != conn.step:
                    self.set_step(src, tgt, new_step)
                    self._step_change_time[(src, tgt)] = t
                    self._step_evolve_events += 1

        # 3. 生长:协同放电但无连接 → 建连
        # 只在显式学习上下文启用(奖励路径已用 auto_create,这里补通用生长)
        if not self.allow_synaptogenesis:
            return
        for src in fired_now:
            for tgt in fired_now:
                if src == tgt:
                    continue
                # 核心区冻结:不在核心区/概念区建连
                if self.plasticity_core_freeze and (
                    (src < 40 or src >= self.concept_freeze_start)
                    or (tgt < 40 or tgt >= self.concept_freeze_start)
                ):
                    continue
                if tgt not in self.out_edges.get(src, {}):
                    # 协同放电 → 突触发生(兴奋性,初始低权重)
                    self.connect(src, tgt, weight=0.1, step=self.step_min)

        # 丰度调控不在这里执行——由 step() 独立调用,不受结构可塑性开关门控。
        # (见 _homeostatic_ratio_control,它有独立的 enable_homeostatic_ratio 门控)


    def _homeostatic_ratio_control(self, t: int):
        """丰度调控 v3:区间丰度 + 活跃度缩放区间宽度 + 距离聚类 + 零度回收。

        核心思想(用户 2026-11-24 23:00 方案确认):
        1. 丰度是统计学概念,必须按群体算(逐节点无统计学意义)。
        2. 一级划分: ID 区间(输入/输出/概念不混);二级划分: 拓扑距离聚类细分群。
        3. 每群独立算局部密度区间,区间宽度 ∝ 群活跃度(稳定群窄,活跃群宽)。
        4. 零度节点(无入边无出边)过考察期后回收(开放集完整闭环:能加也能收)。

        与 v2 区别:
        - v2 单点 target_ratio + 固定 tolerance;v3 区间 [lo, hi] + 活跃度自适应宽度。
        - v2 只剪突触不碰神经元;v3 补零度节点回收(神经元数匹配边数)。
        - v3 用拓扑距离聚类,不依赖 ID 硬编码(功能群更真实)。

        Args:
            t: 当前时间步
        """
        # 未启用或非检测周期 → 跳过
        if not self.enable_homeostatic_ratio:
            return
        if t - self._last_homeostatic_check < self.homeostatic_check_interval:
            return
        self._last_homeostatic_check = t

        # 区域定义:[(start, end, target_ratio)]
        regions = self._get_homeostatic_regions()
        if not regions:
            return

        for start, end, target_ratio in regions:
            # 区域内活跃神经元(排除已回收)
            # 阶段2：排除抑制神经元——抑制由 _homeostatic_inhibitory_control 单独按亚型调控，
            # 不能被当普通兴奋节点混进兴奋区丰度（否则抑制边被按兴奋规则生长/修剪）。
            region_neurons = [nid for nid in range(start, end)
                              if nid < self.num_neurons and nid not in self._recycled
                              and self.neurons[nid].neuron_type != NeuronType.INHIBITORY]
            if not region_neurons:
                continue

            # 二级:拓扑距离聚类细分群(每群独立算密度)
            clusters = self._cluster_by_topology(region_neurons)
            for cluster in clusters:
                if not cluster:
                    continue
                # 群活跃度 → 区间宽度
                activity = self._region_activity(cluster, t)
                width = self._activity_to_width(activity)
                lo = target_ratio * (1.0 - width)
                hi = target_ratio * (1.0 + width)
                lo = max(0.1, lo)  # 下界保护

                # 群实际密度
                n_count = len(cluster)
                e_count = 0
                for src in cluster:
                    e_count += len(self.out_edges.get(src, {}))
                if n_count == 0:
                    continue
                actual_ratio = e_count / n_count

                # 区间判定(带滞回):低于 lo → 生长;高于 hi → 修剪;区间内不动
                # 生长/修剪只作用于本群(cluster)——局部丰度语义:
                # 一个群密度低只长该群,不影响其他群。群内零度节点不激活(留给回收)。
                if actual_ratio < lo:
                    self._homeostatic_grow(cluster, start, end, target_ratio)
                elif actual_ratio > hi:
                    self._homeostatic_prune(cluster, start, end, target_ratio)

            # 零度节点回收(神经元数匹配边数)
            if self.homeostatic_zero_recycle:
                self._recycle_zero_neurons(region_neurons, t)

        # 阶段2：抑制神经元丰度调控（按亚型独立，排除于兴奋区之外）
        self._homeostatic_inhibitory_control(t)

    def _homeostatic_inhibitory_control(self, t: int):
        """抑制神经元丰度调控（阶段2）。

        用户 2026-12-20 架构提议：抑制神经元纳入动态丰度调控（PV/SST/VIP 丰度自适应）。
        生物脑：抑制神经元局部投射、密度低于兴奋，按亚型独立调控突触:神经元比例。
        核心区抑制（28-31）固定拓扑不动（保护 12/12 精确放电组合）。
        默认关闭（homeostatic_inh_enable=False），显式启用才生效。
        """
        if not self.homeostatic_inh_enable:
            return
        # 按亚型分组（排除回收 + 核心区固定抑制）
        groups = defaultdict(list)
        for nid in range(self.num_neurons):
            if nid in self._recycled:
                continue
            n = self.neurons[nid]
            if n.neuron_type != NeuronType.INHIBITORY:
                continue
            if nid < 40:  # 核心区固定拓扑不动
                continue
            groups[n.inh_subtype].append(nid)
        if not groups:
            return
        for subtype, inh_ids in groups.items():
            if not inh_ids:
                continue
            # 密度 = 总出边数 / 神经元数（每个抑制神经元平均局部投射数）
            total_out = sum(len(self.out_edges.get(nid, {})) for nid in inh_ids)
            ratio = total_out / len(inh_ids)
            target = self.homeostatic_inh_target_ratio
            # v3 区间参数：lo/hi 系数（0.5/1.5），非固定 tolerance
            lo = target * self.homeostatic_interval_lo
            hi = target * self.homeostatic_interval_hi
            if ratio < lo:
                self._homeostatic_inh_grow(inh_ids, subtype)
            elif ratio > hi:
                self._homeostatic_inh_prune(inh_ids, subtype)

    def _homeostatic_inh_grow(self, inh_ids: list, subtype: str):
        """抑制群突触稀疏 → 生长：为抑制神经元建局部兴奋目标连接（负权重）。

        只连到 ID 距离窗口内的兴奋神经元（局部投射），初始权重 homeostatic_inh_new_weight。
        """
        grown = 0
        max_grow = self.homeostatic_grow_batch
        for inh in inh_ids:
            if grown >= max_grow:
                break
            existing = self.out_edges.get(inh, {})
            if len(existing) >= self.homeostatic_inh_target_ratio:
                continue
            # 局部兴奋目标：ID 距离窗口内、未连接、非回收
            lo = max(40, inh - self.homeostatic_inh_local_window)
            hi = min(self.num_neurons, inh + self.homeostatic_inh_local_window)
            candidates = [
                t for t in range(lo, hi)
                if t != inh and t not in existing
                and t not in self._recycled
                and self.neurons[t].neuron_type == NeuronType.EXCITATORY
            ]
            if not candidates:
                continue
            tgt = random.choice(candidates)
            self.connect(inh, tgt, weight=self.homeostatic_inh_new_weight,
                         step=self.step_min)
            grown += 1

    def _homeostatic_inh_prune(self, inh_ids: list, subtype: str):
        """抑制群突触过密 → 修剪：断开抑制源低权重出边。

        抑制边权重为负，修剪判据是「接近 0」（-0.05 ~ 0 视为弱抑制，可剪）。
        保护 EWC 高或权重强（更负）的边（重要抑制回路）。
        """
        pruned = 0
        max_prune = self.homeostatic_prune_batch
        for inh in inh_ids:
            for tgt, conn in list(self.out_edges.get(inh, {}).items()):
                if pruned >= max_prune:
                    break
                # 保护：核心区目标不剪（防止破坏 12/12）
                if self.plasticity_core_freeze and tgt < 40:
                    continue
                ewc = self._ewc_importance.get((inh, tgt), 0.0)
                if ewc >= 0.5:
                    continue  # EWC 高 → 固化保护
                # 弱抑制（接近 0）才可剪；强抑制（更负）保留
                if conn.weight > -self.homeostatic_prune_threshold:
                    self.disconnect(inh, tgt)
                    pruned += 1

    def _get_homeostatic_regions(self) -> list:
        """返回丰度调控区域列表 [(start, end, target_ratio)]。

        默认:动态输入区(40-99)与动态输出区(100-195)。
        目标比例可独立配置,体现需求导向(不同模态不同密度)。
        """
        regions = []
        if hasattr(self, 'homeostatic_regions') and self.homeostatic_regions:
            regions = self.homeostatic_regions
        else:
            regions = [
                (40, 100, self.homeostatic_target_ratio),
                (100, 196, self.homeostatic_target_ratio),
            ]
        return regions

    # ── 拓扑距离聚类(方案2二级划分)──

    def _cluster_by_topology(self, region_neurons: list) -> list:
        """按拓扑距离聚类区域内节点为群。

        用 BFS 跳数作为距离,<= homeostatic_cluster_hop 跳视为同群。
        群内节点通过图路径相连(功能群真实),不依赖 ID 硬编码。
        返回: 节点列表的列表(每群一组)。
        """
        if not region_neurons:
            return []
        region_set = set(region_neurons)
        unvisited = set(region_neurons)
        clusters = []
        hop = self.homeostatic_cluster_hop

        while unvisited:
            seed = min(unvisited)
            # BFS 从 seed 出发,收集 <= hop 跳可达的区域内节点
            # 邻居遍历不限于 region 内(边常连到 region 外输出节点,如 100+),
            # 但只有 region 内节点收进群——这样通过外部节点互连的 region 内节点算同群。
            queue = [(seed, 0)]
            cluster = set()
            visited = {seed}
            while queue:
                node, d = queue.pop(0)
                if d > hop:
                    continue
                if node in region_set:
                    cluster.add(node)
                if d == hop:
                    continue
                # 邻居(出边目标 + 入边源),不限于 region 内
                for nb in list(self.out_edges.get(node, {}).keys()):
                    if nb not in visited:
                        visited.add(nb)
                        queue.append((nb, d + 1))
                for nb in list(self.in_edges.get(node, {}).keys()):
                    if nb not in visited:
                        visited.add(nb)
                        queue.append((nb, d + 1))
            clusters.append(sorted(cluster))
            unvisited -= cluster

        return clusters

    def _region_activity(self, cluster: list, t: int) -> float:
        """群活跃度:窗口内平均放电次数。

        返回 0.0~1.0 归一化活跃度(每节点窗口内放电次数 / 窗口大小)。
        """
        if not cluster:
            return 0.0
        window = self.homeostatic_activity_window or self.history_window
        total_fires = 0
        for nid in cluster:
            hist = self._fire_history.get(nid, [])
            # 窗口内放电次数
            cnt = sum(1 for ft in hist if ft >= t - window)
            total_fires += cnt
        avg = total_fires / len(cluster)
        # 归一化:窗口内平均放电次数 / 窗口大小 → 0~1
        return min(1.0, avg / max(1, window))

    def _activity_to_width(self, activity: float) -> float:
        """活跃度 → 区间半宽。稳定群窄(0.15),活跃群宽(0.45),线性插值。"""
        stable = self.homeostatic_width_stable
        active = self.homeostatic_width_active
        thresh = self.homeostatic_active_threshold
        if activity <= thresh:
            return stable
        # 超过活跃阈值 → 向活跃宽度线性插值
        ratio = min(1.0, (activity - thresh) / max(0.1, 1.0 - thresh))
        return stable + (active - stable) * ratio

    def _step_evolve_rate_for(self, src: int, tgt: int, step: int) -> float:
        """协同活跃度 → 步长演化速率。活跃边快,惰性边慢,EWC 固化边减半。

        活跃度的代理信号:源/目标是否都有放电历史,以及源放电与目标
        放电能否对齐到 [step, step+2] 窗口内。

        与固定速率的关系:step_adaptive_rate=False 时退化为固定 step_evolve_rate,
        保持向后兼容(旧行为不变)。默认 True 启用动态。
        """
        if not self.step_adaptive_rate:
            return float(self.step_evolve_rate)

        src_hist = self._recent_fire.get(src, [])
        tgt_hist = self._recent_fire.get(tgt, [])

        # 惰性边:无任何放电历史,或只有目标放电但源从不在窗口内激活
        if not src_hist or not tgt_hist:
            activity = 0.0
        else:
            hits = 0
            total = 0
            for st in src_hist:
                for tt in tgt_hist:
                    total += 1
                    if 0 < tt - st <= step + 2:
                        hits += 1
            # hits/total 直接是"协同命中率",天然在 [0,1]
            activity = hits / max(1, total)

        # 线性插值:惰性→稳定速率, 完全协同→活跃速率
        # 与 _activity_to_width 同一范式,保证风格一致
        rate = self.step_rate_stable + (self.step_rate_active - self.step_rate_stable) * activity

        # 地板:step_evolve_rate 语义从"固定速率"变为"地板速率"。
        # 动态值在其上加速,同时保证任何边都有基础演化机会——
        # 弱相关边的"加长步长"本身就是有意义的演化方向(远离核心、降激活),
        # 不能被压到近零。防护靠 step_evolve_cooldown 而非压低惰性速率。
        rate = max(rate, self.step_evolve_rate)

        # EWC 固化保护:高重要性的边(已固化的重要知识)演化速率减半,
        # 防止动态速率把 EWC 想锁住的关键通路反复折腾
        ewc = self._ewc_importance.get((src, tgt), 0.0)
        if ewc >= self.step_adaptive_ewc_ceil:
            rate *= 0.5

        return float(min(max(rate, 0.0), 1.0))

    def _recycle_zero_neurons(self, region_neurons: list, t: int):
        """回收零度节点:无入边无出边且过考察期 → 回收(软回收,禁活)。

        开放集完整闭环:新概念能加(注册),多余能收(零度回收)。
        只收真正无功能的节点(零度),绝不误伤有连接的功能节点。
        考察期:新注册节点 homeostatic_recycle_grace 步内不回收(防误伤刚注册)。
        """
        if not self.homeostatic_zero_recycle:
            return
        recycled = 0
        max_recycle = self.homeostatic_recycle_batch
        for nid in region_neurons:
            if recycled >= max_recycle:
                break
            if nid in self._recycled:
                continue
            # 考察期保护:注册未满 grace 步不回收
            reg_at = self._registered_at.get(nid, 0)
            if reg_at and (t - reg_at) < self.homeostatic_recycle_grace:
                continue
            # 零度判定:无入边无出边
            in_deg = len(self.in_edges.get(nid, {}))
            out_deg = len(self.out_edges.get(nid, {}))
            if in_deg == 0 and out_deg == 0:
                self.remove_neuron(nid)
                self._recycled.add(nid)
                recycled += 1

    def _homeostatic_grow(self, region_neurons: list, start: int, end: int,
                          target_ratio: float):
        """突触稀疏 → 生长:为区域内活跃神经元建立新连接。

        只连接到区域内目标神经元,初始权重低(可被学习加强)。
        每次生长限制数量,防止一次性爆炸。
        """
        if not region_neurons:
            return
        # 从区域内随机挑选源,建立到区域目标的新连接
        # 只选有边的节点作为源(零度节点留给回收,不激活——用户 2026-11-24 方案:只回收零度)
        grown = 0
        max_grow = self.homeostatic_grow_batch
        candidates_src = [src for src in region_neurons
                          if src in self.out_edges or src in self.in_edges]
        if not candidates_src:
            return
        for src in candidates_src:
            if grown >= max_grow:
                break
            # 核心区冻结保护(动态区本身不触及 0-39)
            if self.plasticity_core_freeze and src < 40:
                continue
            # 找区域内可连接的目标(未连接且非自身)
            # 目标也排除零度节点(保持零度留给回收,不激活——用户方案:只回收零度)
            existing = self.out_edges.get(src, {})
            candidates = [t for t in region_neurons
                          if t != src and t not in existing
                          and (t in self.out_edges or t in self.in_edges)]
            if not candidates:
                continue
            # 随机选目标
            tgt = random.choice(candidates)
            # 目标应在同一语义区域(不跨到冻结区)
            if self.plasticity_core_freeze and (
                (tgt < 40 or tgt >= self.concept_freeze_start)
            ):
                continue
            self.connect(src, tgt, weight=self.homeostatic_new_weight,
                         step=self.step_min)
            grown += 1

    def _homeostatic_prune(self, region_neurons: list, start: int, end: int,
                           target_ratio: float):
        """突触过密 → 修剪:断开区域内低权重边。

        保护重要连接(EWC 重要性高或权重高的边不剪)。
        每次修剪限制数量,防止一次性破坏。
        """
        if not region_neurons:
            return
        pruned = 0
        max_prune = self.homeostatic_prune_batch
        # 收集区域内低权重边
        candidates = []
        for src in region_neurons:
            for tgt, conn in list(self.out_edges.get(src, {}).items()):
                # 目标应在探索区(40-219),不剪到核心区/概念区
                if self.plasticity_core_freeze and (
                    (tgt < 40 or tgt >= self.concept_freeze_start)
                ):
                    continue
                # 保护重要连接：权重高或 EWC 重要性高
                ewc = self._ewc_importance.get((src, tgt), 0.0)
                # 记忆梯度分级（Phase 5）：替代单一布尔豁免。
                #   cLTP(2) 永久记忆：完全豁免（不可剪）；
                #   sLTP(1) 短时：需权重更低才剪（更难剪）；
                #   fLTP(0) 刚学：现有条件（可剪）。
                if conn.memory_stage >= 2:
                    continue  # cLTP 完全豁免
                if conn.memory_stage >= 1:
                    # sLTP：权重阈值更严（需跌破更低权重才剪）
                    if conn.weight < self.homeostatic_prune_threshold * 0.5 and ewc < 0.5:
                        candidates.append((src, tgt))
                else:
                    # fLTP：现有条件
                    if conn.weight < self.homeostatic_prune_threshold and ewc < 1.0:
                        candidates.append((src, tgt))
        # 按权重升序剪(最弱的先剪)
        candidates.sort(key=lambda x: self.out_edges[x[0]][x[1]].weight)
        for src, tgt in candidates:
            if pruned >= max_prune:
                break
            # 再检查一次权重保护（按记忆梯度分级）
            conn = self.out_edges.get(src, {}).get(tgt)
            if conn and conn.weight < self.homeostatic_prune_threshold:
                # sLTP 需权重跌破更严阈值（threshold*0.5）才剪
                if conn.memory_stage >= 1 and conn.weight >= self.homeostatic_prune_threshold * 0.5:
                    continue
                self.disconnect(src, tgt)
                pruned += 1

    # ── 高级接口 ─────────────────────────────────────────────

    def run(self, steps: int = 100, input_fn=None) -> list[dict[int, bool]]:
        """运行多个时间步,返回每步的输出。

        input_fn: callable(t, snn) -> None,每步开始前调用以注入输入
        """
        outputs_history = []
        for t in range(steps):
            if input_fn:
                input_fn(t, self)
            outputs_history.append(self.step())
        return outputs_history

    def train_hebbian(self, pattern: list[int], steps: int = 50, strength: float = 1.0):
        """用 Hebbian 方式训练一个输入模式到输出。

        反复注入 pattern,让神经元之间建立同步放电模式。
        """
        for t in range(steps):
            self.inject_pattern(pattern, strength)
            self.step()

    def train_by_association(self, input_pattern: list[int],
                            output_neuron: int, steps: int = 50):
        """奖励调制 Hebbian 训练:建立输入模式 -> 输出关联。

        两阶段时序:
        1. 注入输入模式 → 输入神经元激活(t 步)
        2. 注入奖励信号 → 输出神经元激活(t+1 步)
        3. 奖励调制 STDP:回溯先激活的源,加强/创建到目标的连接

        时序分离是关键--STDP 需要源先于目标激活才能识别因果关系。
        效果:训练后输入模式无需奖励即可激活输出。
        """
        for _ in range(steps):
            # 阶段1:注入输入模式,激活输入神经元
            self.inject_pattern(input_pattern, 1.5)
            self.step()

            # 阶段2:注入奖励信号,激活输出神经元
            self.inject_input(output_neuron, 2.0)
            outputs = self.step()

            # 阶段3:奖励调制--加强所有先激活的源到目标的连接
            if outputs.get(output_neuron, False):
                self._reward_modulated_strengthen(
                    output_neuron, eta=0.05,
                    auto_create=True, auto_create_weight=0.15,
                )

    def _reward_modulated_strengthen(self, target_id: int, eta: float = 0.02,
                                     auto_create: bool = False,
                                     auto_create_weight: float = 0.1,
                                     restrict_to_hidden: bool = False,
                                     cap_weight: Optional[float] = None,
                                     consolidate_level: float = 0.6):
        """奖励调制加强:回溯所有先激活的神经元,加强到目标的连接。

        类比:动物大脑中多巴胺奖励机制--当结果被奖励时,
        所有先于结果发生的活动都得到加强。

        Args:
            target_id: 被奖励的目标神经元 ID
            eta: 每次加强的权重增量
            auto_create: 是否允许创建新的连接(突触发生)
            auto_create_weight: 新连接的初始权重
            restrict_to_hidden: 仅加强/创建隐藏层(16-31)→目标连接,
                不碰输入神经元→输出直连(避免非选择性直连,LTD 实验教训)
            cap_weight: 连接权重上限(默认 max_weight=3.0;动态输出用较低
                上限避免劫持共享路径,如 1.5)
            consolidate_level: 快通道固化强度(0~1)。任务完成时把本条因果链
                边的内禀参考(theta_ref)一次性抬到该水平——不等慢通道
                统计积累(数十次推理)。0 则禁用快通道。生物对应多巴胺
                奖励信号:把刚学会的通路立即标记为重要。
        """
        cap = cap_weight if cap_weight is not None else self.max_weight
        tgt_neuron = self.neurons[target_id]
        tgt_fire_t = tgt_neuron.last_fire_time
        if tgt_fire_t < 0:
            # 目标本次没放电 → 没有因果可加强。必须返回 int 0：
            # 调用方普遍是 `strengthened += ...`，返回 None 会 TypeError
            # （2026-12-30 工具层阶段② n=12 基线实测触发）。
            return 0

        # 目标冻结保护:概念区(220+) / plan 工作记忆区(240+) 不应作为
        # 奖励强化/突触发生的目标。这些是高价值内源回路,被外部随机
        # 驱动会污染内容(工作记忆语义)。只接受显式注入操作。
        if self.plasticity_core_freeze and target_id >= self.concept_freeze_start:
            return 0

        strengthened = 0
        for n in self.neurons:
            if n.id == target_id:
                continue
            if n.last_fire_time >= 0 and n.last_fire_time < tgt_fire_t:
                # 限制只处理隐藏层源(避免输入→输出非选择性直连)
                if restrict_to_hidden and not (16 <= n.id < 32):
                    continue
                # 源先激活,目标后被奖励 → 因果关系成立
                conn = self.out_edges.get(n.id, {}).get(target_id)
                if conn:
                    old_w = conn.weight
                    conn.weight = min(cap, conn.weight + eta)
                    # 快通道固化:任务完成时,因果链边一次性标记为重要。
                    # 只升不降(consolidate_now 内部 max),不受单次失败回退。
                    if consolidate_level > 0:
                        new_ref = conn.consolidate_now(consolidate_level)
                        # 同步外置 EWC 表(派生视图)：否则 _get_ewc_multiplier /
                        # _homeostatic_prune 看不到快通道结果,固化等于没发生。
                        # 取 max 防回退(慢通道已有更高计数时不被覆盖)。
                        _k = (n.id, target_id)
                        _old = self._ewc_importance.get(_k, 0.0)
                        self._ewc_importance[_k] = min(
                            self.ewc_importance_cap, max(_old, new_ref)
                        )
                    strengthened += 1
                elif auto_create:
                    # 突触发生:创建新的直接连接
                    self.connect(n.id, target_id, weight=auto_create_weight, step=1)
                    strengthened += 1

                # LTD 实验结论:竞争性 LTD 在当前架构下反效果。
                # auto_create 的 input→output 直连是非选择性通道,
                # LTD 削弱 hidden→output 后只剩非选择性直连,准确率暴减。
                # 解决方案待定:需 winner-take-all 隐藏层或竞争性学习机制。

        return strengthened

    # ── 调试 / 可视化 ────────────────────────────────────────

    # ── 持续学习循环 ──────────────────────────────────────

    # EWC (Elastic Weight Consolidation) 参数
    # 类属性为默认值;__init__ 提升为实例属性并持久化(可被 readiness 自适应覆盖)。
    EWC_ALPHA = 100.0       # 重要性权重系数(越大越保护)
    EWC_IMPORTANCE_DECAY = 0.99  # 重要性衰减(防全部饱和)

    # 探索参数(混乱权利)
    EXPLORATION_BASE_RATE = 0.1   # 基础探索率 10%
    EXPLORATION_DECAY = 0.95      # 稳定性衰减(连续正确决策后探索率降低)
    EXPLORATION_BOOST = 0.3       # 边界探测增强率(决策翻转时提升探索率)

    def __init__(self, num_neurons: int = 50):
        self.num_neurons = num_neurons
        self.neurons: list[Neuron] = [Neuron(id=i) for i in range(num_neurons)]

        # ── 停留参数（视觉停留/闪存的时间常数）──
        # 主类真正生效的 __init__（1039 覆盖 153）。
        # decay 越高膜电位保持越久；refractory 越长不应期越长。
        self.persistence_decay: float = 0.95
        self.persistence_refractory: int = 3

        # 出边: source -> {target: Connection}
        self.out_edges: dict[int, dict[int, Connection]] = defaultdict(dict)
        # 入边: target -> {source: Connection}
        self.in_edges: dict[int, dict[int, Connection]] = defaultdict(dict)

        # 待传播事件队列: (arrive_time, source, target, weight)
        self._pending_events: list = []  # heapq-based priority queue
        # ── NMDA 电压门控（Phase 2）：记录信号到达时目标的膜电位 ──
        # key=(src,tgt)，value=到达时刻目标的膜电位（在 add_input 前采样）。
        # _hebbian_update 用此判断"目标是否充分去极化"，决定 LTP 窗口宽窄。
        # 注意：SNN 类体有两个 __init__（298 死代码 / 本处生效），
        # 必须在生效的 __init__ 里初始化，否则 step() 采样时报 AttributeError。
        self._nmda_arrivals: dict[tuple[int, int], float] = {}

        # 学习参数
        self.eta_plus: float = 0.2   # 同步放电增强率
        self.eta_minus: float = 0.05 # 不同步减弱率
        self.weight_decay: float = 0.0  # 全局权重衰减
        self.max_weight: float = 3.0
        # Hebbian 学习开关:推理(sense)时禁用,防止意外削弱权重
        self.enable_hebbian: bool = True
        # 推理 LTP-only 模式：推理时只跑 LTP（用进）不跑 LTD（废退），
        # 用小 eta_plus_inference 温和增强——"用进废退"的用进侧在推理时生效，
        # 但不削弱（LTD 留给训练路径），避免推理时意外削弱已学会的边。
        self._inference_ltp: bool = False
        self.eta_plus_inference: float = 0.02  # 推理 LTP 速率（比训练小一个量级）

        # ── iSTDP（抑制性突触可塑性，阶段1）──
        # 反 Hebbian / 时序对称规则：抑制边的更新方向与兴奋 STDP 相反。
        #   抑制源放电 + 目标未放电（抑制成功）→ 增强抑制（权重更负）
        #   抑制源放电 + 目标放电（抑制失败）→ 减弱抑制（权重向 0，保护下游输出）
        # 与兴奋 STDP 严格分离：_hebbian_update 跳过抑制源，仅由本规则处理抑制边。
        # 用户 2026-12-20 架构提议：抑制权重可学是可学习注意力的前提。
        # 默认关闭：不改变现有行为，需显式启用（BRAIN_ISTDP=1 或 enable_istdp=True）。
        import os as _os
        self.enable_istdp: bool = (
            _os.environ.get("BRAIN_ISTDP", "0") == "1"
        )
        self.eta_istdp: float = 0.02        # 抑制可塑性速率（保守，小于一阶）
        self.istdp_window: int = 2          # 时序对称窗口（步）
        self.istdp_max_weight: float = 2.0  # 抑制权重下限（绝对值上限，防过度抑制）

        # ── 兴奋侧权重归一化（全响应根因修复）──
        # 概念区(220+)→隐藏层(40-199)出边权重被 STDP 失控强化到 2.93（设计值 0.3），
        # 造成隐藏层全响应（85/160 激活、Jaccard 0.98）。钳制回上限后隐藏层
        # 激活降至 12-42、Jaccard 降至 0.83-0.90。
        # 默认关闭：不改变现有行为，需显式启用（BRAIN_RELAY_CLAMP=1）。
        self.relay_clamp_enable: bool = (
            _os.environ.get("BRAIN_RELAY_CLAMP", "0") == "1"
        )
        self.relay_concept_start: int = 220      # 概念区起点（snn_region 的 _CONCEPT_NEURON_BASE）
        self.relay_concept_max_weight: float = 0.1  # 概念区→隐藏层权重上限（防 STDP 失控强化）

        # 阶段3：筛选规则可学钩子（region 注入，step 末尾回调）
        self.post_step_hook = None

        # ── 结构可塑性(生长/修剪/步长演化)──
        # 默认关闭:不改变现有行为,需显式启用。
        # 可用环境变量 BRAIN_STRUCTURAL_PLASTICITY=1 全局开启(生产运维开关)。
        self.enable_structural_plasticity: bool = (
            _os.environ.get("BRAIN_STRUCTURAL_PLASTICITY", "0") == "1"
        )
        self.min_weight_for_keep: float = 0.05   # 权重低于此值→修剪(断开)
        self.step_evolve_rate: float = 0.01      # 步长演化速率(每步)
        self.step_min: int = 1                   # 步长下限
        self.step_max: int = 5                   # 步长上限

        # ── 步长演化速率动态调整(协同活跃度驱动)──
        # 固定速率的问题:稀疏反馈下"几乎永远看不到边长短改变"。
        # 人脑启发:被协同激活的突触(强相关放电)应快速重塑通路,
        # 长期闲置的突触保持惰性。故速率随边的放电活跃度自适应。
        # 速率=协同活跃度插值:active_rate(活跃) ~ stable_rate(惰性)
        #   rate = stable + (active - stable) * ratio
        # 与丰度调控的 _activity_to_width 同一套插值范式(稳定窄/活跃宽)。
        self.step_adaptive_rate: bool = True      # 动态速率开关
        self.step_rate_active: float = 0.20      # 活跃边演化速率上限
        self.step_rate_stable: float = 0.02      # 惰性边演化速率下限(受地板限制)
        self.step_evolve_cooldown: int = 50     # 同一边两次演化最小时间步间隔(防震荡)
        self.step_adaptive_ewc_ceil: float = 1.0  # EWC≥此值固化,速率减半(护住重要知识)
        self._step_change_time: dict[tuple[int, int], int] = {}
        self._step_evolve_events: int = 0         # 累计演化次数(可观测)
        self.allow_synaptogenesis: bool = False  # 生长(协同放电建连)开关,默认关
        self.plasticity_core_freeze: bool = True  # 冻结核心区(0-39)防扰动 12/12
        self.concept_freeze_start: int = 220  # 概念区冻结起点(220+ 概念预训练种子)
        self._recent_fire: dict[int, list[int]] = defaultdict(list)  # 最近放电历史(结构可塑性用)

        # ── 丰度调控(homeostatic ratio)──
        # 神经元总数与神经元:突触比例存在关系(类似生态丰度)。
        # 按区域维持目标突触:神经元比例,需求导向(图像/文字/音频各自独立)。
        # 默认关闭:不改变现有行为,需显式启用。
        self.enable_homeostatic_ratio: bool = (
            _os.environ.get("BRAIN_HOMEOSTATIC_RATIO", "0") == "1"
        )
        self.homeostatic_target_ratio: float = 2.0  # 目标突触:神经元比例(每神经元平均扇出)
        self.homeostatic_tolerance: float = 0.8    # 容忍窗口(低于 0.8×目标→生长,高于 1.25×→修剪)
        self.homeostatic_check_interval: int = 50  # 每多少步检测一次
        self.homeostatic_grow_batch: int = 3       # 每次生长最多建连数
        self.homeostatic_prune_batch: int = 3      # 每次修剪最多断开数
        self.homeostatic_new_weight: float = 0.1   # 新生长连接初始权重
        self.homeostatic_prune_threshold: float = 0.3  # 低于此权重才可修剪(保护中等以上连接)
        self.homeostatic_regions: list = []        # 自定义区域 [(start,end,target)],空用默认
        self._last_homeostatic_check: int = 0      # 上次检测时间
        # ── 抑制神经元丰度调控（阶段2）──
        # 用户 2026-12-20 架构提议：抑制神经元纳入动态丰度调控（PV/SST/VIP 丰度自适应）。
        # 现有 _homeostatic_ratio_control 只管理兴奋区，抑制神经元分散在扩展区
        # 被当成兴奋处理。本配置为抑制亚型独立丰度目标。
        # 默认关闭：不改变现有行为，需显式启用（BRAIN_INH_HOMEOSTATIC=1）。
        self.homeostatic_inh_enable: bool = (
            _os.environ.get("BRAIN_INH_HOMEOSTATIC", "0") == "1"
        )
        # 抑制亚型目标突触:神经元比例（每抑制神经元平均出边数，局部化投射密度低）
        self.homeostatic_inh_target_ratio: float = 2.0
        self.homeostatic_inh_new_weight: float = -0.1  # 新抑制连接初始权重（负）
        self.homeostatic_inh_local_window: int = 200   # 抑制生长目标 ID 距离（局部投射）
        # 睡眠大规模修剪（独立门控，默认跟随丰度调控）
        # 对应人脑睡眠突触稳态（SHY）——清醒细水长流，睡眠集中修剪
        self.enable_sleep_prune: bool = (
            _os.environ.get("BRAIN_SLEEP_PRUNE", "0") == "1"
        )

        # ── 丰度调控 v3: 区间丰度 + 活跃度缩放 + 距离聚类 + 零度回收 ──
        # 用户 2026-11-24 23:00 方案确认:
        # 丰度是统计概念,按群体算(逐节点无统计学意义)。
        # 一级: ID 区间划分(输入/输出/概念不混);二级: 拓扑距离聚类细分群。
        # 每群独立算局部密度区间,区间宽度 ∝ 群活跃度(稳定群窄,活跃群宽)。
        # 零度节点(无入边无出边)过考察期后回收。
        self.homeostatic_interval_lo: float = 0.5      # 区间下界比例系数(基准 target 的倍数)
        self.homeostatic_interval_hi: float = 1.5      # 区间上界比例系数
        self.homeostatic_width_stable: float = 0.15    # 稳定群区间半宽(窄)
        self.homeostatic_width_active: float = 0.45    # 活跃群区间半宽(宽)
        self.homeostatic_active_threshold: float = 0.2  # 活跃度阈值(平均放电次数/窗口,超此→活跃群)
        self.homeostatic_activity_window: int = 20      # 活跃度统计窗口(复用 history_window)
        self.homeostatic_cluster_hop: int = 2           # 拓扑距离聚类跳数(≤此跳视为同群)
        self.homeostatic_zero_recycle: bool = True      # 零度节点回收开关
        self.homeostatic_recycle_grace: int = 100       # 新节点考察期(步数,期内不回收)
        self.homeostatic_recycle_batch: int = 2         # 每轮最多回收节点数
        # 双向稳态：低活性抑制回收（抑制过量时回收“有边但不放电”的抑制）
        self.homeostatic_lowact_inh_recycle: bool = True  # 开关
        self.homeostatic_inh_fire_floor: float = 0.0   # 活跃抑制的最低放电数
        self._registered_at: dict[int, int] = {}        # 节点注册时间(考察期判定)
        self._recycled: set[int] = set()                # 已回收节点(不参与比例计算)

        # 输出历史(用于 Hebbian 回溯)
        self._fire_history: dict[int, list[int]] = defaultdict(list)
        self.history_window: int = 20  # 回溯窗口步数
        # 持久雪崩日志：不随 reset_learning_state 清空，跨推理累积。
        # 供 emergence_probe 临界性分析（雪崩统计需要跨多次推理的样本量）。
        # 规模与落盘取舍见 SNN.SUSTAINED_LOG_CAP 处的说明。
        self._sustained_fire_log: list[tuple[int, int]] = []

        # 实际放电路径（方案E，2026-12-24）：本次/最近推理实际放电的兴奋神经元集。
        # 供 _repair_dormant_inhibitory/_pick_inh_targets 把抑制接入**实际推理
        # 放电的兴奋**（而非 fire_count 排序的业务路径——业务路径 chitchat 不放电，
        # 导致抑制永远沉默）。由 snn_region.reason 主路径写入（active 里的 EXC）。
        self._actual_firing_exc: set[int] = set()

        self.time: int = 0
        self._inhibitory_inputs: defaultdict[int, float] = defaultdict(float)
        # 惰性 STP 重置（2026-12-28）：本推理周期被传播触达的边（reset_stp 只清这些）
        self._stp_touched: list = []
        # 上次 reset_stp 之后网络 STP 状态是否干净（True=无需全量扫描）
        self._stp_clean: bool = False

        # ── 持续学习状态 ──
        self._ewc_importance: dict[tuple[int, int], float] = defaultdict(float)

        # EWC 参数提升为实例属性(原为类属性,写死;现可自适应+持久化)
        self.ewc_alpha: float = float(self.EWC_ALPHA)
        self.ewc_importance_decay: float = float(self.EWC_IMPORTANCE_DECAY)

        # ── EWC 固化参数随 readiness 自适应 ──────────────────
        # 学生未成熟(teacher_led) → 强固化: 保护教师蒸馏成果, 遗忘慢(累积快)
        # 学生成熟(autonomous)   → 弱固化: 保留可塑, 遗忘快, 允许持续自我更新
        # 类比人脑: 学新知时强巩固防遗忘, 精通后灵活应用。
        # 默认关闭: 不改变现有行为, 显式启用后由 readiness_score 驱动。
        self.ewc_adaptive: bool = (
            _os.environ.get("BRAIN_EWC_ADAPTIVE", "0") == "1"
        )
        self.ewc_alpha_hi: float = 100.0  # 未成熟端(强保护)
        self.ewc_alpha_lo: float = 10.0   # 成熟端(弱保护, 保可塑)
        self.ewc_decay_slow: float = 0.998  # 未成熟端遗忘慢(稳态重要性 ~5)
        self.ewc_decay_fast: float = 0.990  # 成熟端遗忘快(稳态重要性 ~1)
        # 稳态上界封顶, 防固化指标被过度堆高(避免学生"刷指标")
        self.ewc_importance_cap: float = 10.0
        self._last_ewc_adapt: float = 0.0  # 上次生效的 readiness
        self._exploration_rate: float = self.EXPLORATION_BASE_RATE

        # ── STP 短时程可塑性参数（生产真实模式 dt=10 + 不应期校准）──
        # 每次推理每神经元至多放电一次，tau 以"推理次数"为时间单位。
        # fac 让弱信号通过重复累积变强（工作记忆的物理基础）；
        # dep 让高频输入衰减（抗饱和）。两者是传递效率的乘性调制。
        self.stp_u_dep: float = float(_os.environ.get("SNN_STP_U_DEP", "0.02"))
        self.stp_u_fac: float = float(_os.environ.get("SNN_STP_U_FAC", "0.05"))
        self.stp_max_dep: float = float(_os.environ.get("SNN_STP_MAX_DEP", "0.70"))
        self.stp_max_fac: float = float(_os.environ.get("SNN_STP_MAX_FAC", "0.60"))
        self.stp_tau_dep: int = int(_os.environ.get("SNN_STP_TAU_DEP", "2"))
        self.stp_tau_fac: int = int(_os.environ.get("SNN_STP_TAU_FAC", "8"))
        # ── NMDA 电压门控参数（Phase 2）──
        # nmda_tau：目标充分去极化时的最大 LTP 额外窗口（步数）。
        # 生产 dt=10 模式，源放电后目标在 conn.step 延迟后收到信号，
        # 若目标恰好同步放电（gap≈conn.step），这是"同时激活"。
        # nmda_tau 给"准同步"一个容差：目标已因其他输入去极化时，
        # 即使 gap 略大于 step 仍算同步（NMDA 通道已打开）。
        self.nmda_tau: int = int(_os.environ.get("SNN_NMDA_TAU", "2"))
        # ── P3 预测误差学习率（Phase 3 第二阶段）──
        # 概念中继→输出预测层边的学习率。保守默认 0.005（只调预测层边，
        # 不碰核心区）。env 可覆盖（SNN_PRED_LEARNING_RATE），0=禁用预测学习。
        self.pred_learning_rate: float = float(_os.environ.get("SNN_PRED_LEARNING_RATE", "0.005"))
        # ── 受体分化因子（Phase 4）──
        # d1 促进传递（>1），d2 抑制传递（<1）。默认 1.0（无分化，零行为变化）。
        # 激活时设为偏离 1.0（如 d1=1.05/d2=0.95）——受控验证后才启用，
        # 避免破坏精确放电组合（12/12 eval）。
        self.receptor_d1_factor: float = float(_os.environ.get("SNN_RECEPTOR_D1", "1.0"))
        self.receptor_d2_factor: float = float(_os.environ.get("SNN_RECEPTOR_D2", "1.0"))
        # 已有边批量下推（新边由 connect() 下推）
        self._sync_stp_params_to_edges()

        # ── 放电适应（AHP，2026-12-31）──
        # 默认关闭（ahp_u=0 → 零行为变化）；env 可开：
        #   BRAIN_SNN_AHP_U   每次放电阈值上抬量（默认 0）
        #   BRAIN_SNN_AHP_TAU 回落时间常数 tick（默认 15）
        #   BRAIN_SNN_AHP_MAX 上抬上限（默认 0.9）
        self.ahp_u: float = float(_os.environ.get("BRAIN_SNN_AHP_U", "0") or 0)
        self.ahp_tau: int = int(_os.environ.get("BRAIN_SNN_AHP_TAU", "15") or 15)
        self.ahp_max: float = float(_os.environ.get("BRAIN_SNN_AHP_MAX", "0.9") or 0.9)
        self._apply_ahp()

        # ── 静息契约（rest_mode，2026-12-31）──
        # reset  : 每次推理前强制清状态（现状，兜底）
        # relax  : 不清，先跑零输入沉降直到静默（膜电位≈0、无在途脉冲、
        #          无不应期）再开窗；超 max_rest_ticks 才兜底强制清
        # persist: 同 relax，但保留态（留给以后持久子网/振荡器）
        #   rest_leak: 沉降阶段额外的"静息漏电"倍率（<1 表示静息时漏得更快；
        #          实测膜电位 1.59 靠 0.95 漏电要 ~99 tick 才到 0.01，
        #          加 0.8 倍额外漏电后 ~19 tick —— 否则 relax 每轮都会触发兜底强清）
        self.rest_mode: str = (_os.environ.get("BRAIN_SNN_REST_MODE", "reset") or "reset").strip().lower()
        self.rest_eps: float = float(_os.environ.get("BRAIN_SNN_REST_EPS", "0.01") or 0.01)
        self.rest_leak: float = float(_os.environ.get("BRAIN_SNN_REST_LEAK", "0.8") or 0.8)
        self.max_rest_ticks: int = int(_os.environ.get("BRAIN_SNN_MAX_REST_TICKS", "60") or 60)
        #   rest_quench: 决策后"主动熄灭"（2026-12-31）——relax 开窗前若网络非静默，
        #          先施加一次全局抑制脉冲，把全部膜电位一次性乘 rest_quench
        #          （如 0.2 = 压到 20%），再走原来的零输入沉降。
        #          默认 0=关闭（零行为变化）；仅 (0,1) 有效；reset/persist 不受影响。
        self.rest_quench: float = self._parse_rest_quench(_os.environ.get("BRAIN_SNN_REST_QUENCH", "0"))
        self._last_rest_info: dict = {"mode": self.rest_mode, "settle_ticks": 0, "fallback_reset": False}

        # ── 按子网隔离的静息契约（2026-12-31）──
        # subnet_rest: 子网名 → 静息模式（目前只有 "persist" 有隔离语义：
        #              该子网不被沉降/漏电/quench/兜底强清触碰，可当内部时钟）
        # subnet_ahp : 子网名 → 该子网每次放电的阈值上抬量（ahp_u=0 → 不自熄）
        # 默认两个 dict 都为空 → 所有路径逐位走原逻辑（零行为变化）。
        self.subnet_rest: Dict[str, str] = {}
        self.subnet_ahp: Dict[str, float] = {}
        # subnet_out_allow: 子网名 → 允许的出边目标集合（2026-12-31 时钟读出边）。
        # persist 子网默认不得有指向子网外的出边；allow_out_to 里列出的目标
        # 是「专用读出边」的落点。沉降期（_suppress_clock_out=True）这些出边的
        # 在途事件在到达时被丢弃（时钟照走但不污染主网）；窗口内照常传递。
        # 默认空 dict → 所有路径逐位走原逻辑（零行为变化）。
        self.subnet_out_allow: Dict[str, frozenset] = {}
        # subnet_clear_on: 子网名 → 触发 id 集合（2026-12-31 采样即清零原语）。
        # 语义：当集合里任一神经元在 t 拍放电时，该子网的全部神经元在 **t+1 拍末**
        # （衰减之后）膜电位被清零。等价于一条 step=1 的「清零沿」：
        # 先在本拍让目标神经元照常判阈/放电（采样），下一拍把残留清掉（清零），
        # 于是跨窗不累积。未声明的子网 → 空 dict → 全路径零行为变化。
        self.subnet_clear_on: Dict[str, frozenset] = {}
        self._clear_map_cache: Optional[Dict[int, frozenset]] = None
        # _clear_due: tick → 该拍末待清零的目标神经元 id 集合（跨拍暂存，落盘）
        self._clear_due: Dict[int, set] = {}
        # 沉降期丢弃「源在 P 且目标不在 P」的在途事件（仅 settle_to_rest 期间为真）
        self._suppress_clock_out: bool = False
        self._persist_ids_cache: Optional[frozenset] = None
        # ── 子网影子观测模式（2026-12-31）──
        # env BRAIN_SNN_SUBNET_SHADOW=1 开启：persist 子网（P）→ 非 P 的读出边在
        # **所有时刻**静音（不只沉降期）——子网照常运转、主网不受影响；被丢弃的
        # 到达事件按来源子网记账（「如果放行会怎样」的读数）。默认 "0"=关 →
        # 全路径零行为变化。运行期观测开关，不落盘（to_dict 不写 shadow 键）。
        self.shadow_mode: bool = str(
            _os.environ.get("BRAIN_SNN_SUBNET_SHADOW", "0") or "0"
        ).strip().lower() in ("1", "true", "yes", "on")
        self._shadow_stats: Dict[str, dict] = {}        # 子网名 → 累计统计
        self._shadow_window_cur: Optional[dict] = None  # 当前推理窗累加器
        self._shadow_last_fire: Dict[int, int] = {}     # P 神经元 → 最近放电 tick
        # P 神经元 → 上一窗最后一次放电 tick（跨窗周期样本：窗口短于时钟周期时
        # 同窗内每个 P 神经元只放一次，窗内样本为空 → 周期算不出来）
        self._shadow_prev_window_fire: Dict[int, int] = {}
        # persist_hidden：active 读出（get_active_neurons）是否隐藏 persist 子网。
        # env BRAIN_SNN_PERSIST_HIDDEN，默认 "0"=关闭（零行为变化）。运行期显示开关，
        # 不落盘；只影响 get_active_neurons，其他读出路径不动。
        self.persist_hidden: bool = str(
            _os.environ.get("BRAIN_SNN_PERSIST_HIDDEN", "0") or "0"
        ).strip().lower() in ("1", "true", "yes", "on")

        # 探索元参数提升为实例属性(原为类属性/硬编码字面量, 写死; 现可自适应+持久化)
        self.exploration_decay: float = float(self.EXPLORATION_DECAY)
        self.exploration_boost: float = float(self.EXPLORATION_BOOST)
        # 上下限原为 _adjust_exploration_rate 内的硬编码字面量, 现为实例属性
        self.exploration_floor: float = 0.02   # 探索率下限(防归零)
        self.exploration_ceil: float = 0.5    # 探索率上限(防失控)

        # ── 探索率随成熟度自适应 ─────────────────────────────
        # 关键防自反馈: explore_converged 本身就是 readiness 的分量(权重 0.15),
        # 若用完整 readiness 驱动探索率, 会形成
        # "降探索→探索收敛分变高→readiness 变高→进一步压探索" 的正反馈——
        # 学生刷自己的指标。故驱动信号只用与探索无关的分量:
        #   maturity = (teacher_aligned + representation_stable
        #             + self_consistent) / 3
        # 也排除 ewc_consolidated(与第一组 EWC 参数解耦, 避免两组互相纠缠)。
        # 语义: 越成熟 → 探索下限越低(竞争收敛彻底)、衰减越快、
        #       边界探测强度越小(避免被单次错误大幅扰动)。
        self.exploration_adaptive: bool = (
            _os.environ.get("BRAIN_EXPLORATION_ADAPTIVE", "0") == "1"
        )
        self.exploration_floor_hi: float = 0.06  # 未成熟端: 保持较高探索
        self.exploration_floor_lo: float = 0.015 # 成熟端: 竞争收敛彻底
        self.exploration_decay_hi: float = 0.90   # 未成熟端: 收敛慢, 给更多探索
        self.exploration_decay_lo: float = 0.98   # 成熟端: 收敛快
        self.exploration_boost_hi: float = 0.30   # 未成熟端: 边界探测强
        self.exploration_boost_lo: float = 0.15  # 成熟端: 探测精准不过度

        # ── Hebbian 内源自适应(随成熟度退火)──
        # enable_hebbian 原本是死开关: reason/train/snn_iterate 三条路径
        # 全部强制 False(1036/1332/1858), 改它没有任何落点。
        # 真正的落点是 snn_iterate(内源自主迭代, 无真实反馈、不产出决策),
        # 对应人脑"清醒期突触也在生长(以生长为主)"。
        # 实验 tools/experiment_hebbian_iterate.py 证实: 启用后 200 次迭代
        # eval 仍 12/12, 零边膨胀(Hebbian 只调权重不建连, 667 边暴涨
        # 前科来自结构可塑性 allow_synaptogenesis, 不是 STDP)。
        # 退火: readiness 越高 → 内源自主生长强度越大(学生成熟后自己巩固)。
        self.hebbian_annealing: bool = (
            _os.environ.get("BRAIN_HEBBIAN_ANNEALING", "0") == "1"
        )
        self.hebbian_anneal_lo: float = 0.0   # 未成熟端: 完全靠教师训练
        self.hebbian_anneal_hi: float = 1.0  # 成熟端: 内源生长全开
        self._hebbian_autonomy: float = 0.0  # 当前生效的内源自主生长强度

        self._consecutive_correct: int = 0
        self._total_decisions: int = 0
        self._recent_decisions: list[bool] = []  # True=正确, False=错误

        # ── 决策稳定早停（2026-12-25 修复）──────────────────────────
        # 旧条件 `fired_outputs and step >= 3`：只看「有没有任何输出槽放电」，
        # 不看「是不是正确的槽」，也不看决策是否稳定。
        # 实测后果（63 条真实生产 len20 输入，36 号槽 no_action 命中率）：
        #   禁早停跑满 10 步 → 63/63 = 100.0%
        #   旧早停 step>=3   → 39/63 =  61.9%
        # 36 号槽首次放电步分布 {3:34, 4:3, 5:2, 8:2, 9:22}——46% 在 step 4 之后，
        # 旧早停在 step 3~4 就退出，抓不到。更荒谬的是：只注入 1 个神经元(nid=7)
        # 能让 36 号槽 100/100 命中（恰好在 step 3 放电赶上早停），而 20 点真实
        # 输入只有 61.9%——早停系统性把「1 个神经元」抬得比「20 点真实输入」还高。
        #
        # 新条件：同一 top 输出槽连续 N 步不变（决策稳定）才早停。
        #   N=0  禁用早停（跑满 n_steps）
        #   N=-1 恢复旧行为（step >= 3 就 break，保留回退能力）
        #   N=2  默认（决策稳定 2 步）
        # 环境变量 BRAIN_EARLY_STOP_STABLE_N 覆盖；非法值静默回退默认 2。
        self.early_stop_stable_n: int = self._parse_early_stop_stable_n(
            _os.environ.get("BRAIN_EARLY_STOP_STABLE_N", "2")
        )
        # 最近一次推理的稳定早停诊断（不改返回契约，纯观测）
        self._last_early_stop_info: dict = {}

    @staticmethod
    def _parse_early_stop_stable_n(raw) -> int:
        """解析早停稳定步数。非法/缺失 → 默认 2（-1 与 0 是合法语义值）。"""
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return 2

    def reset(self):
        """重置所有神经元状态和待传播事件(用于训练后验证)"""
        for n in self.neurons:
            n.reset_state()
        self._pending_events.clear()
        self.time = 0
        self._inhibitory_inputs.clear()
        # 采样即清零的跨拍暂存（tick 基准随 time=0 归零，必须一起清）
        if getattr(self, "_clear_due", None):
            self._clear_due = {}
        # 清空激活历史
        self._fire_history.clear()

    def _sync_stp_params_to_edges(self):
        """把当前 SNN 的 STP 参数下推到所有已存在的边。

        用于 __init__ 批量初始化、from_dict 恢复后同步，保证所有边
        使用一致的 STP 动力学参数（新边由 connect() 下推）。
        """
        for src_neuron in self.out_edges:
            for tgt, conn in self.out_edges[src_neuron].items():
                conn._stp_u_dep = self.stp_u_dep
                conn._stp_u_fac = self.stp_u_fac
                conn._stp_max_dep = self.stp_max_dep
                conn._stp_max_fac = self.stp_max_fac
                conn._stp_tau_dep = self.stp_tau_dep
                conn._stp_tau_fac = self.stp_tau_fac
                conn._receptor_d1_factor = self.receptor_d1_factor
                conn._receptor_d2_factor = self.receptor_d2_factor

    def reset_stp(self):
        """重置 STP 瞬时态（短时程可塑性）。

        STP 是短时程态——只在单次推理周期内有意义。
        跨周期残留会让多次连续推理无限累积 dep（全部边被抑制到底）。
        重置点：step_with_learning 每次调用开头（推理周期起点）。

        2026-12-28：惰性重置。只重置本周期被传播触达过的边
        （conn._stp_touched 标记，在传播循环里打标）。原实现每次全量遍历
        12 万条边（实测 6.9ms/推理，占一次推理耗时约 30%）。
        全量扫描仅在首次调用 / 外部直接改过 conn.st_*（测试场景）时执行一次。

        2026-12-31：persist 子网（P）内部边豁免——这些边是常驻振荡器，STP 瞬态
        跨窗保留（不因每窗重置而被打回"首次放电"）。豁免边保留 _stp_touched
        标记，不再重复入列。注意豁免只针对「源和靶都在 P」的内部边：P 的专用
        读出边（源在 P、靶在 allow_out_to，2026-12-31 时钟读出）按普通边重置。
        P 为空时逐位等于原实现。
        """
        P = self._persist_ids()
        touched = self._stp_touched
        if touched:
            for conn in touched:
                if P and conn.source in P and conn.target in P:
                    continue          # 豁免：保留 STP 态与 _stp_touched 标记
                conn.st_dep = 0.0
                conn.st_fac = 0.0
                conn.st_last_fire = -1
                conn._stp_touched = False
            touched.clear()
            self._stp_clean = True
            return
        if self._stp_clean:
            # 上次重置后无传播触达 → 状态本就干净，跳过全量扫描
            return
        # 兼容：首次调用 / 外部直接改 conn.st_*（测试/探针）→ 全量清一次
        for src_neuron, tgt_map in self.out_edges.items():
            for tgt, conn in tgt_map.items():
                if P and src_neuron in P and tgt in P:
                    continue
                conn.st_dep = 0.0
                conn.st_fac = 0.0
                conn.st_last_fire = -1
        self._stp_clean = True

    def reset_learning_state(self):
        """重置学习状态(不重置网络权重)。用于推理前清理。

        与 reset() 不同:保留权重和 EWC 重要性,只清理事件队列和神经元状态。
        这样学习历史可以跨推理保留,实现真正的持续学习。

        2026-12-31：persist 子网（P）不受此清理影响——不 reset_state、在途脉冲
        只保留「源在 P」的、放电历史只清非 P 键。P 为空时逐位等于原实现。
        """
        P = self._persist_ids()
        if not P:
            for n in self.neurons:
                n.reset_state()
            self._pending_events.clear()
            self._inhibitory_inputs.clear()
            self._fire_history.clear()
            self._recent_fire.clear()
            return
        for n in self.neurons:
            if n.id not in P:
                n.reset_state()
        self._keep_pending_events_from(P)
        self._inhibitory_inputs.clear()
        self._clear_fire_history(P)
        # 不清空 time,让学习计数器继续累积

    # ── 放电适应（AHP）与静息契约（2026-12-31）─────────────────
    @staticmethod
    def _parse_rest_quench(v) -> float:
        """解析 quench 倍率：仅 (0,1) 有效，其余（含非法/None）一律 0.0=关闭。"""
        try:
            q = float(v)
        except (TypeError, ValueError):
            return 0.0
        if q != q:      # NaN
            return 0.0
        return q if 0.0 < q < 1.0 else 0.0

    def set_rest_quench(self, q) -> float:
        """运行时设置决策后主动熄灭倍率（0=关闭；仅 (0,1) 有效）。"""
        self.rest_quench = self._parse_rest_quench(q)
        return self.rest_quench

    def set_ahp(self, u: float, tau: Optional[int] = None,
                ahp_max: Optional[float] = None) -> dict:
        """运行时设置放电适应（u=0 关闭）。"""
        self.ahp_u = max(0.0, float(u))
        if tau is not None:
            self.ahp_tau = max(1, int(tau))
        if ahp_max is not None:
            self.ahp_max = max(0.0, float(ahp_max))
        self._apply_ahp()
        return {"ahp_u": self.ahp_u, "ahp_tau": self.ahp_tau, "ahp_max": self.ahp_max}

    def _apply_ahp(self) -> int:
        u, tau, mx = float(self.ahp_u), int(self.ahp_tau), float(self.ahp_max)
        sub_ahp = getattr(self, "subnet_ahp", None) or {}
        changed = 0
        for neu in self.neurons:
            # 子网级 AHP 覆盖（subnet_ahp 为空时 nu 恒等于 u → 零行为变化）
            nu = float(sub_ahp.get(neu.subnet, u)) if sub_ahp else u
            if neu.ahp_u != nu or neu.ahp_tau != tau or neu.ahp_max != mx:
                neu.ahp_u = nu
                neu.ahp_tau = tau
                neu.ahp_max = mx
                changed += 1
        return changed

    # ── 按子网隔离的静息契约（2026-12-31）──────────────────────

    def _persist_ids(self, rest_map: Optional[Dict[str, str]] = None) -> frozenset:
        """返回 persist 子网的全部神经元 id（P）。无子网时恒为空集（快路径）。"""
        if rest_map is None:
            cache = getattr(self, "_persist_ids_cache", None)
            if cache is not None:
                return cache
            rest_map = getattr(self, "subnet_rest", None)
        if not rest_map:
            out = frozenset()
        else:
            out = frozenset(n.id for n in self.neurons
                            if rest_map.get(n.subnet) == "persist")
        if rest_map is getattr(self, "subnet_rest", None):
            self._persist_ids_cache = out
        return out

    def _clear_targets(self) -> Dict[int, frozenset]:
        """clear_on 反查表：触发神经元 id → 该触发放电时要清零的目标 id 集合。

        只在 subnet_clear_on 非空时被调用；结果缓存，set_subnet / from_dict 置空。
        """
        cache = getattr(self, "_clear_map_cache", None)
        if cache is not None:
            return cache
        cmap: Dict[int, set] = {}
        for sname, trig in (getattr(self, "subnet_clear_on", None) or {}).items():
            tgt_ids = {n.id for n in self.neurons if n.subnet == sname}
            if not tgt_ids:
                continue
            for tid in trig:
                cmap.setdefault(int(tid), set()).update(tgt_ids)
        out = {k: frozenset(v) for k, v in cmap.items()}
        self._clear_map_cache = out
        return out

    def _step_clear_edges(self, t: int, fired_this_step) -> set:
        """时钟沿清零（sample-and-clear，2026-12-31）。

        每拍末调用一次（衰减之后）：
        1. 执行本拍 (t) 到期的清零：目标膜电位严格置 0.0；
        2. 把本拍放电的触发者登记为 (t+1) 到期 —— 与 step=1 的边同拍到，
           所以「采样（目标放电）」与「清零」落在相邻两拍，互不吞掉。

        返回本拍被清零的 id 集合（向量化路径据此同步 _mem / dirty）。
        """
        due_map = getattr(self, "_clear_due", None)
        if due_map is None:
            due_map = self._clear_due = {}
        cleared = due_map.pop(int(t), None) or set()
        for nid in cleared:
            n = self.neurons[nid] if 0 <= nid < len(self.neurons) else None
            if n is not None:
                n.membrane = 0.0
        if fired_this_step and (getattr(self, "subnet_clear_on", None) or None):
            cmap = self._clear_targets()
            if cmap:
                nxt = None
                for fid in fired_this_step:
                    tg = cmap.get(fid)
                    if tg:
                        if nxt is None:
                            nxt = due_map.setdefault(int(t) + 1, set())
                        nxt.update(tg)
        return cleared

    def set_subnet(self, nids, name: str, rest_mode: Optional[str] = None,
                   ahp_u: Optional[float] = None,
                   allow_out_to=None, clear_on=None) -> dict:
        """把一组神经元划为一个子网，并可选地指定其静息模式 / 放电适应强度。

        - rest_mode: 记入 subnet_rest[name]。目前只有 "persist" 有隔离语义：
          该子网的神经元不被沉降/漏电/quench/兜底强清触碰（可当内部时钟）。
        - ahp_u: 逐个设 neu.ahp_u（记入 subnet_ahp[name]），ahp_tau/ahp_max 不变。
        - allow_out_to: 可迭代的神经元 id 集合（默认 None=空）。列出「专用读出边」
          的落点：persist 子网允许向这些目标保留出边（记入 subnet_out_allow[name]）。
          读出边在沉降期（settle_to_rest）被静音——在途事件到达时丢弃，时钟照走
          但不污染主网静默判定；窗口内（非沉降）照常传递。
        - clear_on: 可迭代的神经元 id 集合（默认 None=空）。采样即清零的触发者：
          其中任一神经元在 t 拍放电 → 本子网全部神经元在 t+1 拍末膜电位清零
          （记入 subnet_clear_on[name]）。传空列表/None 会清掉该子网的声明。
        - **隔离约束**：persist 子网不得有指向「非本子网且不在 allow_out_to」的
          出边——否则沉降期它的放电会把在途脉冲灌进主网、污染主网静默判定。
          检测到即 ValueError，且不改动任何状态（原子）。指向子网内部的边永远允许。
        """
        if not name:
            raise ValueError("set_subnet: 子网名不能为空")
        name = str(name)
        ids = [int(n) for n in nids]
        for nid in ids:
            if nid < 0 or nid >= len(self.neurons):
                raise ValueError("set_subnet: 神经元 id 越界: %s" % (nid,))
        rm = None
        if rest_mode is not None:
            rm = str(rest_mode).strip().lower()
            if rm not in ("reset", "relax", "persist"):
                raise ValueError("set_subnet: 不支持的 rest_mode: %r" % (rest_mode,))
        # 专用读出边的允许目标（默认空 = 旧语义：persist 子网不得有任何出边）
        allow = frozenset()
        if allow_out_to is not None:
            try:
                allow = frozenset(int(x) for x in allow_out_to)
            except (TypeError, ValueError):
                raise ValueError("set_subnet: allow_out_to 必须是整数 id 的可迭代集合")
        # 采样即清零的触发者（默认空 = 该子网无清零沿）
        clear = frozenset()
        if clear_on is not None:
            try:
                clear = frozenset(int(x) for x in clear_on)
            except (TypeError, ValueError):
                raise ValueError("set_subnet: clear_on 必须是整数 id 的可迭代集合")
        # 先算「划完之后」的 P 与出边，再落状态（校验失败不留半成品）
        rest_map = dict(getattr(self, "subnet_rest", {}) or {})
        if rm is not None:
            rest_map[name] = rm
        idset = set(ids)
        P = self._persist_ids(rest_map) if rest_map else frozenset()
        if idset:
            P = frozenset(
                n.id for n in self.neurons
                if rest_map.get(name if n.id in idset else n.subnet) == "persist")
        out_allow_map = dict(getattr(self, "subnet_out_allow", {}) or {})
        if allow:
            out_allow_map[name] = allow
        else:
            out_allow_map.pop(name, None)
        bad = []
        for nid in sorted(P):
            _sub = name if nid in idset else self.neurons[nid].subnet
            _allow = out_allow_map.get(_sub, frozenset())
            for tgt in self.out_edges.get(nid, {}):
                if tgt not in P and tgt not in _allow:
                    bad.append((nid, tgt))
        if bad:
            raise ValueError(
                "set_subnet: persist 子网有 %d 条指向非本子网的出边（例 %s）；"
                "请先断开这些边（或把它们的目标列入 allow_out_to 作为专用读出边）"
                "再划子网" % (len(bad), bad[:5]))
        for nid in ids:
            self.neurons[nid].subnet = name
        if rm is not None:
            self.subnet_rest[name] = rm
        if ahp_u is not None:
            u = max(0.0, float(ahp_u))
            self.subnet_ahp[name] = u
            for nid in ids:
                self.neurons[nid].ahp_u = u
        self.subnet_out_allow = out_allow_map
        _cm = dict(getattr(self, "subnet_clear_on", None) or {})
        if clear:
            _cm[name] = clear
        else:
            _cm.pop(name, None)
        self.subnet_clear_on = _cm
        self._clear_map_cache = None
        self._persist_ids_cache = None
        return {"name": name, "n": len(ids),
                "rest_mode": self.subnet_rest.get(name),
                "ahp_u": self.subnet_ahp.get(name),
                "allow_out_to": sorted(int(x) for x in self.subnet_out_allow.get(name, ())),
                "clear_on": sorted(int(x) for x in self.subnet_clear_on.get(name, ())),
                "persist_neurons": len(self._persist_ids())}

    # ── 子网影子观测模式（2026-12-31）──────────────────────────
    # 语义：shadow_mode=True 时，persist 子网（P）→ 非 P 的**所有**在途到达事件
    # 在到达阶段被丢弃（不只沉降期）——子网照常运转、读出边全程静音，主网不受
    # 任何影响。被丢弃的事件按「来源子网」记账，回答「如果放行会怎样」：
    #   events_dropped  累计被丢弃的到达事件数
    #   readout_ticks   被丢弃事件的到达 tick（保留最近 SHADOW_TICKS_KEEP 个）
    #   by_target       落点神经元 → 丢弃事件数
    #   phase_hist      相位分布：相位 = 滞后 mod clock_period（clock_period 为
    #                   None 时存原始滞后 0..12，其余归 "other"）。滞后 = 事件到达
    #                   tick − 该事件源神经元（P）最近一次放电 tick（= 该读出边的
    #                   传播步长；对逐拍轮转的时钟环而言，全局「最近一次 P 放电」
    #                   恒等于到达 tick−1，相位会退化成全 1，没有信息量）。
    #   phase_by_target / phase_by_edge  同上的按落点 / 按边细分
    #   windows         每推理窗（step_with_learning 一次 = 一窗，含窗前的沉降拍）：
    #                   {t0,t1,settle_ticks,fallback_reset,clock_fires,clock_period,
    #                    clock_cadence,rotating,readout_events,phase_hist,...}
    #   readout_fires   读出落点（allow_out_to）实际放电次数（影子下应恒 0）
    # 影子关时全部记账点短路 → 零行为变化；统计不落盘（运行期观测）。

    def set_shadow_mode(self, on: bool) -> bool:
        """开/关子网影子观测模式，返回新值。

        开启时用持久雪崩日志回溯「最近一次 P 放电 tick」作为滞后基准；
        关闭时把未结算的窗口先汇总（不丢已发生的观测），并保留已有统计。
        """
        new = bool(on)
        prev = bool(getattr(self, "shadow_mode", False))
        self.shadow_mode = new
        if new and not prev:
            # 滞后基准：从持久雪崩日志回溯「各 P 神经元最近一次放电 tick」
            P = self._persist_ids()
            if P:
                _lf = self._shadow_last_fire
                _need = set(P)
                for _tt, _nid in reversed(getattr(self, "_sustained_fire_log", ()) or ()):
                    if _nid in _need:
                        _lf[int(_nid)] = int(_tt)
                        _need.discard(_nid)
                        if not _need:
                            break
            self._shadow_prev_window_fire = {}  # 开启瞬间无「上一窗」可参照
            self._shadow_window_cur = None
        elif (not new) and prev:
            self._shadow_roll_window()          # 结算当前窗口（若有）
        return new

    def reset_shadow_stats(self) -> None:
        """清空影子统计（不改变 shadow_mode）。"""
        self._shadow_stats = {}
        self._shadow_prev_window_fire = {}
        self._shadow_window_cur = None

    def shadow_stats(self) -> dict:
        """影子观测读数（深拷贝；调用方改动不影响内部状态）。"""
        out = {"enabled": bool(getattr(self, "shadow_mode", False)),
               "events_dropped": 0, "subnets": {}}
        for name, st in (getattr(self, "_shadow_stats", None) or {}).items():
            out["events_dropped"] += int(st.get("events_dropped", 0))
            wins = []
            for w in st.get("windows", ()):
                wins.append(dict(
                    w,
                    phase_hist=dict(w.get("phase_hist", {})),
                    phase_by_target={k: dict(v) for k, v in (w.get("phase_by_target") or {}).items()},
                    phase_by_edge={k: dict(v) for k, v in (w.get("phase_by_edge") or {}).items()},
                    targets=dict(w.get("targets", {})),
                ))
            out["subnets"][name] = {
                "events_dropped": int(st.get("events_dropped", 0)),
                "readout_ticks": list(st.get("readout_ticks", ())),
                "by_target": dict(st.get("by_target", {})),
                "phase_hist": dict(st.get("phase_hist", {})),
                "readout_fires": int(st.get("readout_fires", 0)),
                "clock_period": st.get("clock_period"),
                "clock_cadence": st.get("clock_cadence"),
                "rotating": st.get("rotating"),
                "windows_total": int(st.get("windows_total", 0)),
                "readout_events_total": int(st.get("readout_events_total", 0)),
                "fallback_windows": int(st.get("fallback_windows", 0)),
                "period_ok_windows": int(st.get("period_ok_windows", 0)),
                "windows": wins,
            }
        return out

    def _shadow_subnet_name(self, src: int) -> str:
        """事件源所属的 persist 子网名（取 neurons[src].subnet，空/非 persist → 兜底）。"""
        name = getattr(self.neurons[src], "subnet", "") or ""
        rest_map = getattr(self, "subnet_rest", None) or {}
        if rest_map.get(name) != "persist":
            name = next((k for k, v in rest_map.items() if v == "persist"), "(persist)")
        return name

    def _shadow_new_subnet_stats(self) -> dict:
        return {"events_dropped": 0, "readout_ticks": [], "by_target": {},
                "windows": [], "windows_total": 0, "phase_hist": {},
                "readout_fires": 0, "clock_period": None,
                "clock_cadence": None, "rotating": None,
                # 累计计数（windows 列表只留最近 N 窗，这些不截断）
                "readout_events_total": 0, "fallback_windows": 0,
                "period_ok_windows": 0}

    def _shadow_begin_window(self) -> None:
        """step_with_learning 开头（_prepare_rest 之前）：影子开 → 建本窗累加器。

        放在 _prepare_rest 之前是为了把「窗前的沉降拍」也计入本窗；影子关或
        无 persist 子网 → 不建（零记录、零开销、零行为变化）。
        """
        self._shadow_window_cur = None
        if not getattr(self, "shadow_mode", False):
            return
        if not self._persist_ids():
            return
        self._shadow_window_cur = {
            "t0": int(self.time), "t1": None,
            "settle_ticks": 0, "fallback_reset": False,
            "clock_fires": 0, "p_ticks": [], "p_fires_by_nid": {},
            "by_subnet": {},
        }

    def _shadow_note_rest(self) -> None:
        """_prepare_rest 之后：把本窗的 settle_ticks / fallback_reset 记入累加器。"""
        cur = getattr(self, "_shadow_window_cur", None)
        if cur is None:
            return
        info = getattr(self, "_last_rest_info", None) or {}
        try:
            cur["settle_ticks"] = int(info.get("settle_ticks", 0) or 0)
        except (TypeError, ValueError):
            cur["settle_ticks"] = 0
        cur["fallback_reset"] = bool(info.get("fallback_reset", False))

    def _shadow_on_drop(self, src: int, tgt: int, t: int) -> None:
        """影子开时：一条「源在 P、靶不在 P」的到达事件被丢弃 → 记账。"""
        try:
            name = self._shadow_subnet_name(int(src))
            st = self._shadow_stats.get(name)
            if st is None:
                st = self._shadow_new_subnet_stats()
                self._shadow_stats[name] = st
            st["events_dropped"] = int(st.get("events_dropped", 0)) + 1
            ticks = st["readout_ticks"]
            ticks.append(int(t))
            if len(ticks) > self.SHADOW_TICKS_KEEP * 2:
                del ticks[:-self.SHADOW_TICKS_KEEP]
            key = str(int(tgt))
            bt = st["by_target"]
            bt[key] = int(bt.get(key, 0)) + 1
            cur = self._shadow_window_cur
            if cur is not None:
                sub = cur["by_subnet"].get(name)
                if sub is None:
                    sub = {"readout_events": 0, "targets": {}, "lags": []}
                    cur["by_subnet"][name] = sub
                sub["readout_events"] = int(sub["readout_events"]) + 1
                sub["targets"][key] = int(sub["targets"].get(key, 0)) + 1
                _lf = self._shadow_last_fire.get(int(src))
                sub["lags"].append(
                    (key, int(src), -1 if _lf is None else int(t) - int(_lf)))
        except Exception:
            pass

    def _shadow_on_fires(self, t: int, fired_this_step, P) -> None:
        """影子开时：记录本拍 P 神经元的放电（周期/相位基准）+ 读出落点放电守卫。"""
        if not fired_this_step:
            return
        _lf = self._shadow_last_fire
        p_fired = [nid for nid in fired_this_step if nid in P]
        if not p_fired:
            return
        cur = self._shadow_window_cur
        prev_w = self._shadow_prev_window_fire
        for nid in p_fired:
            _p = prev_w.get(int(nid))
            if _p is not None and cur is not None and (int(t) - int(_p)) > 0:
                # 跨窗周期样本（2026-12-31）：窗口短于时钟周期时（真实网 2 节点
                # 环周期 10、窗长 10），同窗内每个 P 神经元只放一次 → 窗内样本为空，
                # 周期恒 None。用「该神经元上一窗最后一次放电」补上样本。
                cur.setdefault("p_gaps", []).append(int(t) - int(_p))
            _lf[int(nid)] = int(t)
        if cur is not None:
            cur["clock_fires"] = int(cur["clock_fires"]) + len(p_fired)
            cur["p_ticks"].append(int(t))
            by_nid = cur["p_fires_by_nid"]
            for nid in p_fired:
                by_nid.setdefault(int(nid), []).append(int(t))
        # 读出落点（allow_out_to，非 P）实际放电次数：影子下应恒 0（静音守卫）
        allow = getattr(self, "subnet_out_allow", None) or {}
        if allow:
            for name, tgts in allow.items():
                if not tgts:
                    continue
                hit = 0
                for nid in fired_this_step:
                    if nid in tgts and nid not in P:
                        hit += 1
                if hit:
                    st = self._shadow_stats.get(name)
                    if st is not None:
                        st["readout_fires"] = int(st.get("readout_fires", 0)) + hit

    def _shadow_roll_window(self) -> None:
        """step_with_learning 末尾：把本窗累加器汇总进各 persist 子网的统计。"""
        cur = self._shadow_window_cur
        self._shadow_window_cur = None
        if not cur:
            return
        try:
            ticks = cur.get("p_ticks") or []
            by_nid = cur.get("p_fires_by_nid") or {}
            # 下一窗的跨窗周期样本基准：各 P 神经元本窗末次放电 tick
            # （本窗未放电的神经元不保留，避免下一窗拿陈旧 tick 算出超大间隔）
            self._shadow_prev_window_fire = {
                int(k): int(v[-1]) for k, v in by_nid.items() if v}
            diffs = []
            for ts in by_nid.values():
                for a, b in zip(ts, ts[1:]):
                    diffs.append(int(b) - int(a))
            diffs.extend(int(g) for g in (cur.get("p_gaps") or []))
            period = _shadow_mode_int(diffs)
            cad = [int(b) - int(a) for a, b in zip(ticks, ticks[1:])]
            cadence = _shadow_mode_int(cad)
            rotating = bool(cad) and all(d == 1 for d in cad)
            names = list((cur.get("by_subnet") or {}).keys())
            for k, v in (getattr(self, "subnet_rest", None) or {}).items():
                if v == "persist" and k not in names:
                    names.append(k)
            for name in names:
                st = self._shadow_stats.get(name)
                sub = (cur.get("by_subnet") or {}).get(name) or {}
                if st is None:
                    if not sub:
                        continue
                    st = self._shadow_new_subnet_stats()
                    self._shadow_stats[name] = st
                ph, pbt, pbe = {}, {}, {}
                for key, src, lag in sub.get("lags", ()):
                    if period and lag >= 0:
                        pk = str(int(lag) % int(period))
                    elif 0 <= lag <= 12:
                        pk = str(int(lag))
                    else:
                        pk = "other"
                    ph[pk] = ph.get(pk, 0) + 1
                    d = pbt.setdefault(key, {})
                    d[pk] = d.get(pk, 0) + 1
                    e = pbe.setdefault("%d->%s" % (src, key), {})
                    e[pk] = e.get(pk, 0) + 1
                rec = {"t0": int(cur.get("t0", 0)), "t1": int(self.time),
                       "settle_ticks": int(cur.get("settle_ticks", 0)),
                       "fallback_reset": bool(cur.get("fallback_reset", False)),
                       "clock_fires": int(cur.get("clock_fires", 0)),
                       "clock_period": period, "clock_cadence": cadence,
                       "rotating": rotating,
                       "readout_events": int(sub.get("readout_events", 0)),
                       "phase_hist": ph, "phase_by_target": pbt,
                       "phase_by_edge": pbe,
                       "targets": dict(sub.get("targets", {}))}
                wins = st["windows"]
                wins.append(rec)
                if len(wins) > self.SHADOW_WINDOWS_KEEP:
                    del wins[:-self.SHADOW_WINDOWS_KEEP]
                st["windows_total"] = int(st.get("windows_total", 0)) + 1
                st["readout_events_total"] = int(
                    st.get("readout_events_total", 0)) + int(rec["readout_events"])
                if rec["fallback_reset"]:
                    st["fallback_windows"] = int(st.get("fallback_windows", 0)) + 1
                if rec["clock_period"] is not None and (rotating or cadence is not None):
                    st["period_ok_windows"] = int(st.get("period_ok_windows", 0)) + 1
                st["clock_period"] = period
                st["clock_cadence"] = cadence
                st["rotating"] = rotating
                cph = st["phase_hist"]
                for k, v in ph.items():
                    cph[k] = int(cph.get(k, 0)) + int(v)
        except Exception:
            pass

    def _clear_fire_history(self, keep: frozenset = frozenset()) -> None:
        """清放电历史；keep 非空时保留这些键（persist 子网）。"""
        if not keep:
            self._fire_history.clear()
            self._recent_fire.clear()
            return
        for d in (self._fire_history, self._recent_fire):
            for k in list(d.keys()):
                if k not in keep:
                    del d[k]

    def _keep_pending_events_from(self, keep: frozenset) -> int:
        """事件队列只保留「源在 keep 里」的事件，返回被丢弃条数。

        对象版（heapq list）与向量化版（EventQueue）都支持。
        """
        q = self._pending_events
        if hasattr(q, "keep_sources"):
            return int(q.keep_sources(keep))
        kept = [e for e in q if e[1] in keep]
        dropped = len(q) - len(kept)
        if dropped:
            q[:] = kept
            heapq.heapify(q)
        return dropped

    def _count_pending(self, keep: frozenset) -> tuple:
        """返回 (源不在 keep 的在途事件数, 源在 keep 的在途事件数)。"""
        q = self._pending_events
        if hasattr(q, "count_sources"):
            return q.count_sources(keep)
        k = sum(1 for e in q if e[1] in keep)
        return len(q) - k, k

    def is_quiescent(self, eps: Optional[float] = None) -> tuple:
        """静默判据：膜电位都 ≤ eps、无在途脉冲、无神经元在不应期。

        注意：不要求适应量(adapt)归零——适应只抬高阈值，残余适应只会让
        下一次开窗更难放电，不会自发放电。`max_adapt` 与 `adapt_settled`
        作为读数返回（残余适应是否已衰减到可忽略），供实验/调用方判断
        结果是否与 reset 基线等价。
        """
        eps = self.rest_eps if eps is None else float(eps)
        max_mem = 0.0
        max_adapt = 0.0
        refr = 0
        t = self.time
        # persist 子网（P）：膜电位/不应期/适应量/在途脉冲全部不计入静默判据
        P = self._persist_ids()
        # 向量化实例：数组才是权威态（对象只在 dirty 时写回）
        if getattr(self, "_cache_valid", False) and hasattr(self, "_mem") and self._mem.size:
            try:
                _mem = self._mem
                _adp = getattr(self, "_adp", None)
                _ref = self._ref
                if P:
                    import numpy as _np   # 向量化实例才走这里（snn.py 本身不依赖 numpy）
                    _keep = _np.ones(_mem.size, dtype=bool)
                    for _pid in P:
                        if 0 <= _pid < _mem.size:
                            _keep[_pid] = False
                    _mem = _mem[_keep]
                    if _adp is not None and _adp.size:
                        _adp = _adp[_keep]
                    _ref = _ref[_keep]
                max_mem = (float(_mem.max()) if _mem.max() > -_mem.min()
                           else float(-_mem.min())) if _mem.size else 0.0
                max_adapt = float(_adp.max()) if (_adp is not None and _adp.size) else 0.0
                refr = int((_ref > t).sum()) if _ref.size else 0
            except Exception:
                max_mem = 0.0
                max_adapt = 0.0
                refr = 0
                for neu in self.neurons:
                    if P and neu.id in P:
                        continue
                    m = abs(neu.membrane)
                    if m > max_mem:
                        max_mem = m
                    if neu.adapt > max_adapt:
                        max_adapt = neu.adapt
                    if neu.refractory_until > t:
                        refr += 1
        else:
            for neu in self.neurons:
                if P and neu.id in P:
                    continue
                m = abs(neu.membrane)
                if m > max_mem:
                    max_mem = m
                if neu.adapt > max_adapt:
                    max_adapt = neu.adapt
                if neu.refractory_until > t:
                    refr += 1
        persist_pending = 0
        if P:
            pending, persist_pending = self._count_pending(P)
        else:
            pending = len(self._pending_events)
        ok = (max_mem <= eps and pending == 0 and refr == 0)
        _ahp_on = self.ahp_u > 0.0 or bool(getattr(self, "subnet_ahp", None))
        adapt_settled = ((not _ahp_on) or max_adapt <= 1e-6)
        info = {"max_membrane": round(max_mem, 6), "pending": pending,
                "refractory": refr, "max_adapt": round(max_adapt, 4),
                "adapt_settled": bool(adapt_settled)}
        if P:
            info["persist_pending"] = int(persist_pending)
            info["persist_neurons"] = len(P)
        return bool(ok), info

    def _scale_membranes(self, f: float) -> None:
        """沉降阶段施加额外静息漏电：把全部膜电位乘 f（<1 加速回静息）。

        persist 子网（P）不缩（quench / rest_leak 都不作用于它）。
        """
        f = float(f)
        if not (0.0 <= f < 1.0):
            return
        P = self._persist_ids()
        for neu in self.neurons:
            if P and neu.id in P:
                continue
            if neu.membrane != 0.0:
                neu.membrane *= f
        if getattr(self, "_cache_valid", False) and hasattr(self, "_mem"):
            try:
                if P:
                    import numpy as _np
                    _keep = _np.ones(self._mem.size, dtype=bool)
                    for _pid in P:
                        if 0 <= _pid < self._mem.size:
                            _keep[_pid] = False
                    self._mem[_keep] *= f
                else:
                    self._mem *= f
            except Exception:
                pass
        if hasattr(self, "_needs_sync"):
            self._needs_sync = True

    def settle_to_rest(self, max_ticks: Optional[int] = None,
                       eps: Optional[float] = None) -> dict:
        """零输入沉降：一直 step（可叠加静息漏电 rest_leak）到静默或 max_ticks。

        2026-12-31（时钟专用读出边）：沉降期间置 _suppress_clock_out=True ——
        step() 的到达阶段丢弃「源在 P 且目标不在 P」的在途事件。时钟子网照常
        放电（persist 豁免漏电/quench），但它的读出边不会把膜电位灌进主网、
        也不会让主网静默判据永远不成立。finally 复位（异常也不残留标志）。
        """
        max_ticks = self.max_rest_ticks if max_ticks is None else int(max_ticks)
        eps = self.rest_eps if eps is None else float(eps)
        leak = float(getattr(self, "rest_leak", 1.0) or 1.0)
        ok, info = self.is_quiescent(eps)
        ticks = 0
        _prev_sup = getattr(self, "_suppress_clock_out", False)
        self._suppress_clock_out = True
        try:
            while not ok and ticks < max_ticks:
                self.step()
                if leak < 1.0:
                    self._scale_membranes(leak)
                ticks += 1
                ok, info = self.is_quiescent(eps)
        finally:
            self._suppress_clock_out = _prev_sup
        out = dict(info)
        out.update({"ticks": ticks, "quiescent": bool(ok)})
        return out

    def _prepare_rest(self) -> dict:
        """推理开窗前的静息准备（按 rest_mode）。"""
        mode = str(getattr(self, "rest_mode", "reset") or "reset").lower()
        P = self._persist_ids()
        if mode == "reset":
            self.reset_learning_state()          # P 内的神经元/在途脉冲不受影响
            self._last_rest_info = {"mode": "reset", "settle_ticks": 0, "fallback_reset": False}
            if P:
                self._last_rest_info["persist_neurons"] = len(P)
            return self._last_rest_info
        if mode == "persist":
            # 持久模式：不沉降也不清——跨窗口保留膜电位/在途脉冲/适应量，
            # 供持久子网（工作记忆、振荡时钟）用；读数照常返回供观测。
            ok, info = self.is_quiescent(self.rest_eps)
            self._last_rest_info = {"mode": "persist", **info, "settle_ticks": 0,
                                    "fallback_reset": False}
            return self._last_rest_info
        ok, info = self.is_quiescent(self.rest_eps)
        res = {"mode": mode, **info}
        if P:
            res["persist_neurons"] = len(P)
        # 决策后主动熄灭（rest_quench，2026-12-31）：网络非静默时，开窗前先施加
        # 一次全局抑制脉冲——把全部膜电位一次性乘 quench（<1），再走原来的
        # 零输入沉降。quench=0（默认）时完全跳过 → 零行为变化。
        quench = self._parse_rest_quench(getattr(self, "rest_quench", 0.0))
        res["quench"] = quench
        res["quench_applied"] = False
        if not ok and quench > 0.0:
            self._scale_membranes(quench)
            res["quench_applied"] = True
            try:
                _, _qi = self.is_quiescent(self.rest_eps)
                res["max_membrane_after_quench"] = _qi.get("max_membrane")
            except Exception:
                pass
            logger.debug("snn: rest quench applied factor=%.3f max_membrane %s→%s",
                         quench, info.get("max_membrane"),
                         res.get("max_membrane_after_quench"))
        if not ok:
            s = self.settle_to_rest(self.max_rest_ticks, self.rest_eps)
            res["settle_ticks"] = s["ticks"]
            res["quiescent"] = s["quiescent"]
            res["fallback_reset"] = False
            if not s["quiescent"]:
                self.reset_learning_state()
                res["fallback_reset"] = True
                logger.warning(
                    "snn: relax settle exceeded max_rest_ticks=%d → fallback reset",
                    int(self.max_rest_ticks))
        else:
            res["settle_ticks"] = 0
            res["fallback_reset"] = False
        # 只清放电历史（膜电位/在途脉冲保留——它们已经沉降到静默）
        # persist 子网的历史保留（它是时钟，历史要跨窗可读）
        self._clear_fire_history(P)
        self._last_rest_info = res
        return res

    # ── EWC (Elastic Weight Consolidation) ────────────────────

    # ── STP 短时程可塑性参数（类级共享，所有边统一）──
    # 生物对应：dep/fac 的动力学时间常数（不同突触亚型差异很大，
    # 此处用统一值起步，后续 Phase 4 受体分化时按突触亚型分化）。
    # 生产真实模式 dt=10 + 不应期 3：每次推理每神经元至多放电一次，
    # 所以 tau 以"推理次数"为时间单位校准。
    _stp_u_dep: float = 0.25       # 单次放电的抑制增量
    _stp_u_fac: float = 0.12        # 单次放电的易化增量
    _stp_max_dep: float = 0.70     # 抑制上限（传递量最低 0.3 倍）
    _stp_max_fac: float = 0.60     # 易化上限（传递量最高 1.6 倍）
    _stp_tau_dep: int = 12         # 抑制衰减时间常数（时间步）
    _stp_tau_fac: int = 90        # 易化衰减时间常数（时间步，≈9 次推理）

    def _update_ewc_importance(self, fired_neurons: set[int]):
        """更新权重重要性(EWC 核心)。

        重要权重:被频繁激活的神经元参与的连接
        重要性高的权重在后续学习中更新率降低,防止灾难性遗忘
        """
        # 先衰减所有已有重要性,防止只增不减最终全部饱和冻结
        # (EWC_IMPORTANCE_DECAY 此前定义了但从未调用,是死代码)
        if self._ewc_importance:
            for key in list(self._ewc_importance.keys()):
                v = self._ewc_importance[key] * self.ewc_importance_decay
                if v < 0.001:   # 低于阈值清理,防止稀疏表无限膨胀
                    del self._ewc_importance[key]
                else:
                    self._ewc_importance[key] = v
        for n_id in fired_neurons:
            # 出边重要性(该神经元的输出连接)
            for tgt, conn in self.out_edges.get(n_id, {}).items():
                key = (n_id, tgt)
                # 双通道重要性（用户 2026-12-08 快慢双通道）：
                # - 慢通道：放电率计数（+0.01，原有行为，保向后兼容）
                # - 内禀涌现：theta_ref 从突触自身放电统计涌现，取代纯计数。
                #   取 max(计数, theta_ref) 而非相加——两条通道表达同一含义
                #   （这条边多重要），相加会双计；max 让"统计累计"和"内禀稳态"
                #   各自独立贡献，任一达到高位即固化。
                inherent = conn.inherent_importance()
                counted = self._ewc_importance[key] + 0.01
                self._ewc_importance[key] = min(
                    self.ewc_importance_cap,  # 上限随固化度自适应
                    max(counted, inherent),
                )

    def adapt_ewc_by_readiness(self, readiness_score: float) -> dict:
        """按自主接管 readiness 自适应 EWC 固化参数。

        readiness 高(成熟) → 弱固化: 强保护弱, 遗忘快, 保留可塑
        readiness 低(未成熟) → 强固化: 保护强, 遗忘慢, 锁住教师蒸馏成果

        调用方(snn_region)在拿到 readiness_score 后调本方法, 返回新参数。
        """
        score = max(0.0, min(1.0, float(readiness_score)))
        self.ewc_alpha = self.ewc_alpha_hi + (self.ewc_alpha_lo - self.ewc_alpha_hi) * score
        self.ewc_importance_decay = (
            self.ewc_decay_slow + (self.ewc_decay_fast - self.ewc_decay_slow) * score
        )
        self._last_ewc_adapt = score
        return {
            "ewc_alpha": round(self.ewc_alpha, 3),
            "ewc_importance_decay": round(self.ewc_importance_decay, 5),
            "readiness_score": round(score, 4),
        }

    def get_ewc_importance(self) -> dict:
        """导出 EWC 重要性(持久化用)。key 为 "src->tgt" 字符串。"""
        return {f"{s}->{t}": v for (s, t), v in self._ewc_importance.items()}

    def load_ewc_importance(self, data: dict):
        """从持久化数据恢复 EWC 重要性。"""
        self._ewc_importance.clear()
        for k, v in (data or {}).items():
            try:
                s, t = k.split("->")
                self._ewc_importance[(int(s), int(t))] = float(v)
            except Exception:
                continue

    def _get_ewc_multiplier(self, src: int, tgt: int) -> float:
        """获取 EWC 学习率乘数。

        重要性越高,乘数越小(学习越慢)
        重要性 0 → 乘数 1.0(正常学习)
        重要性 10 → 乘数 0.1(强烈保护)
        """
        importance = self._ewc_importance.get((src, tgt), 0.0)
        return 1.0 / (1.0 + self.ewc_alpha * importance)

    # ── 探索机制(混乱权利)────────────────────────────────

    def _adjust_exploration_rate(self, decision_was_correct: bool):
        """自动调节探索率。

        决策正确 → 稳定性提升 → 探索率衰减
        决策错误/翻转 → 探索率提升(边界探测增强)
        """
        if decision_was_correct:
            self._consecutive_correct += 1
            # 连续正确后探索率指数衰减
            self._exploration_rate *= self.exploration_decay
        else:
            self._consecutive_correct = 0
            # 错误时探索率回升
            self._exploration_rate = min(
                self.exploration_ceil,  # 上限随成熟度自适应
                self._exploration_rate + self.exploration_boost
            )

        # 底线保护:探索率不低于下限(随成熟度自适应)
        self._exploration_rate = max(self.exploration_floor, self._exploration_rate)

    def adapt_exploration_by_maturity(self, maturity: float) -> dict:
        """按成熟度自适应探索元参数。

        maturity: 与探索无关的成熟度信号(0~1), 由调用方提供,
        典型为 (teacher_aligned + representation_stable + self_consistent)/3。
        成熟度高 → 探索下限低、衰减快、探测强度小。
        """
        m = max(0.0, min(1.0, float(maturity)))
        self.exploration_floor = (
            self.exploration_floor_hi + (self.exploration_floor_lo - self.exploration_floor_hi) * m
        )
        self.exploration_decay = (
            self.exploration_decay_hi + (self.exploration_decay_lo - self.exploration_decay_hi) * m
        )
        self.exploration_boost = (
            self.exploration_boost_hi + (self.exploration_boost_lo - self.exploration_boost_hi) * m
        )
        return {
            "exploration_floor": round(self.exploration_floor, 5),
            "exploration_decay": round(self.exploration_decay, 5),
            "exploration_boost": round(self.exploration_boost, 5),
            "maturity": round(m, 4),
        }

    def adapt_hebbian_autonomy(self, readiness_score: float) -> dict:
        """按 readiness 退火内源自主 Hebbian 强度(清醒期生长)。

        readiness 越高 → 内源自主生长越强(学生成熟后自己巩固网络)；
        越低 → 完全靠教师训练(train_from_feedback)驱动，不自主生长。

        返回的 autonomy 由 snn_iterate 作为 enable_hebbian 的软开关强度；
        本方法不改变推理路径行为(reason 仍强制 enable_hebbian=False)。
        """
        score = max(0.0, min(1.0, float(readiness_score)))
        self._hebbian_autonomy = (
            self.hebbian_anneal_lo
            + (self.hebbian_anneal_hi - self.hebbian_anneal_lo) * score
        )
        return {
            "hebbian_autonomy": round(self._hebbian_autonomy, 4),
            "readiness_score": round(score, 4),
            "annealing_enabled": self.hebbian_annealing,
        }

    # ── 对外分享机制（双向非强制）──
    # 一来一回可解释性闭环：移植（外部算法→神经回路）的对偶。
    # SNN 自决标记值得分享的神经元，外部标签只作证据，采信度由 readiness 决定。
    def _mark_disclosure(self, readiness_score: float = 0.0,
                         bridge_nodes: Optional[set[int]] = None) -> Dict[str, Any]:
        """SNN 自决标记值得向外分享的神经元。

        判据（三个，满足任一即标记）：
        1. high_ewc: EWC 固化重要性≥ewc_threshold（已固化知识=已经懂的事）
        2. high_activity: fire_count 在活跃前 10%（反复放电=核心角色）
        3. bridge: 中介中心性（桥接多个脑区的枢纽=跨模态整合点，外部传入）

        标记是自决的：阈值不是写死，而是按 readiness 自适应——
        SNN 越成熟（readiness 高）越挑剔（阈值高），越不成熟越开放。
        成熟后不轻易对外分享杂音，保持"说该说的"。
        """
        score = max(0.0, min(1.0, float(readiness_score)))
        # readiness 自适应阈值：不成熟（0.3）→放宽，成熟（0.9）→收紧
        ewc_threshold = 0.5 + 0.5 * score       # 0.5 ~ 1.0
        activity_threshold = 0.90 - 0.15 * score  # 前 10% ~ 前 25%

        # 活跃度前 N%（按 fire_count 排序）
        active_sorted = sorted(
            (n for n in self.neurons if n.fire_count > 0),
            key=lambda n: n.fire_count, reverse=True,
        )
        activity_cut = max(1, int(len(active_sorted) * activity_threshold))
        top_active = {n.id for n in active_sorted[:activity_cut]}

        marked = []
        for n in self.neurons:
            ewc_val = max(
                (self._ewc_importance.get((s, n.id), 0.0)
                 for s in self.in_edges.get(n.id, {})),
                default=0.0,
            )
            reason = ""
            if ewc_val >= ewc_threshold:
                reason = "high_ewc"
            elif n.id in top_active and n.fire_count >= 3:
                reason = "high_activity"
            elif bridge_nodes and n.id in bridge_nodes:
                reason = "bridge"
            if reason:
                if not n.disclosed:
                    n.disclosed = True
                n.disclosure_reason = reason
                # ── 分享优先级（流输出）──
                # EWC 固化度为主（已懂的事优先分享），活跃度/桥接为辅助。
                # 归一化到 [0,1]：EWC 主导，活动/桥接小幅加权。
                prio = 0.0
                if reason == "high_ewc":
                    prio = min(1.0, ewc_val / max(1.0, ewc_threshold))
                elif reason == "high_activity":
                    prio = 0.5 + 0.5 * min(1.0, n.fire_count / 10.0)
                elif reason == "bridge":
                    prio = 0.6
                n.share_priority = max(n.share_priority, round(prio, 4))
                marked.append({"id": n.id, "reason": reason,
                               "ewc": round(ewc_val, 4),
                               "fires": n.fire_count,
                               "priority": n.share_priority})
        return {
            "marked": marked,
            "readiness": round(score, 4),
            "ewc_threshold": round(ewc_threshold, 4),
            "activity_threshold": round(activity_threshold, 4),
        }

    def get_disclosure(self) -> List[Dict[str, Any]]:
        """读取当前被标记分享的神经元（供外部理解黑箱）。"""
        out = []
        for n in self.neurons:
            if n.disclosed:
                out.append({
                    "id": n.id,
                    "type": n.neuron_type.value,
                    "reason": n.disclosure_reason,
                    "label": n.disclosure_label,
                    "evidence": n.disclosure_evidence,
                    "fire_count": n.fire_count,
                    "threshold": n.threshold,
                })
        return out

    def get_shared_neurons(self, top_k: int = 5) -> List[Dict[str, Any]]:
        """SNN 主动向外分享的神经元（按 share_priority 排序）。

        流输出：外部消费者优先消费这些神经元的放电活动（活动流），
        而非均匀看全图——分享优先级即注意力焦点。

        Args:
            top_k: 返回优先级最高的前 k 个

        Returns:
            [{id, priority, reason, fires, ewc}] 按 priority 降序
        """
        shared = [
            {
                "id": n.id,
                "priority": n.share_priority,
                "reason": n.disclosure_reason,
                "fires": n.fire_count,
                "ewc": round(max(
                    (self._ewc_importance.get((s, n.id), 0.0)
                     for s in self.in_edges.get(n.id, {})),
                    default=0.0,
                ), 4),
            }
            for n in self.neurons
            if n.share_priority > 0.0
        ]
        shared.sort(key=lambda d: d["priority"], reverse=True)
        return shared[:top_k]

    def apply_external_label(self, neuron_id: int, label: str,
                             readiness_score: float = 0.0,
                             confidence: float = 0.5) -> Dict[str, Any]:
        """外部指认/修正（非强制）。

        外部标签不直接改权重——只作证据（evidence），SNN 按 readiness 决定采信度：
        - teacher_led（readiness<0.3）：外部是高价值证据，evidence 高（SNN 还在学）
        - joint（0.3~0.6）：各半
        - student_autonomous（0.6~0.8）：证据大减（SNN 已成形）
        - fully_autonomous（>0.8）：仅参考（SNN 不听指挥）

        evidence 累积到神经元，供 SNN 后续决定是否据此强化/弱化（由调用方读取后
        经 train_from_feedback 真正生效）。本方法只登记证据，不擅自动权重——
        这就是"非强制"：SNN 自行判断要不要采信。
        """
        if neuron_id < 0 or neuron_id >= len(self.neurons):
            return {"ok": False, "error": "neuron not found"}
        score = max(0.0, min(1.0, float(readiness_score)))
        # readiness→采信权重：成熟度越高，外部证据越不被采信
        trust = 1.0 - score          # 1.0（不成熟）→ 0.0（成熟）
        conf = max(0.0, min(1.0, float(confidence)))
        n = self.neurons[neuron_id]
        n.disclosure_label = str(label)
        n.disclosure_evidence = max(n.disclosure_evidence, trust * conf)
        return {
            "ok": True,
            "neuron": neuron_id,
            "label": n.disclosure_label,
            "evidence": round(n.disclosure_evidence, 4),
            "trust": round(trust, 4),
            "accepted": n.disclosure_evidence >= 0.3,
        }

    def _explore(self, active_neurons: list[int]) -> bool:
        """执行一次探索:随机扰动一条边,看决策是否翻转。

        返回 True 表示探索成功(发现了边界模式)

        探索方式:
        1. 随机选择一个已激活的隐藏神经元
        2. 随机抑制或增强其一条出边
        3. 重新前向传播,观察输出是否变化
        4. 如果输出翻转 → 边界模式,增强该连接的权重
        """
        if random.random() >= self._exploration_rate:
            return False

        # 选择活跃的隐藏层神经元(16-31)
        hidden_active = [n for n in active_neurons if 16 <= n < 32]
        if not hidden_active:
            return False

        probe_neuron = random.choice(hidden_active)

        # 选择该神经元的一条出边
        out_conns = list(self.out_edges.get(probe_neuron, {}).items())
        if not out_conns:
            return False

        tgt, conn = random.choice(out_conns)
        original_weight = conn.weight

        # 随机扰动:抑制或增强
        if random.random() < 0.5:
            conn.weight *= 0.3  # 抑制
        else:
            conn.weight = min(self.max_weight, conn.weight * 2.0)  # 增强

        # 重新前向传播(简化版:只看输出层)
        # 注:完整重放成本高,这里用启发式:检查扰动后的有效输入
        effective_input = sum(
            c.weight for c in self.out_edges.get(probe_neuron, {}).values()
        )

        # 恢复原始权重
        conn.weight = original_weight

        # 如果有效输入接近输出阈值 → 边界模式,增强连接
        output_neuron = self.neurons[tgt]
        if abs(effective_input - output_neuron.threshold) < 0.5:
            # 边界模式:增强这条边的权重
            conn.weight = min(self.max_weight, conn.weight + 0.1)
            self._view_w_dirty = True    # B1：只改了权重 → 边视图刷新 weight/rec 即可
            return True

        return False

    # ── 持续学习核心方法 ──────────────────────────────────────

    def _top_fired_output(
        self,
        outputs: dict[int, bool],
        fired_this_window: set[int] | None = None,
    ) -> Optional[int]:
        """本步放电的输出槽中驱动分最高者（早停稳定判据的 top）。

        判据为什么必须是「本步放电的槽」而不是「全槽最高分」：
        驱动分是前驱累积（谁连过来、权重多大）的函数，信号在 step 1-2 就
        全部传播完，全槽最高分从 step 1 起就恒定等于最终赢家——用它做稳定
        计数会在 step 2 就退，实测 36 号槽命中率反而掉到 16/63（更差）。
        只有「该槽这一步真的放电」才证明决策在物理上已定型。

        无输出槽放电（传播间隙步）→ 返回 None，调用方保持上一次的 top
        与连续计数不变（见 step_with_learning 里 _prev_top 的注释）。

        Args:
            outputs: self.step() 返回的 {nid: is_firing}
            fired_this_window: 窗口内累计放电集，用于驱动分（可选）。
                缺省时退化为用本步放电集。
        """
        fired = [nid for nid, v in outputs.items() if v]
        if not fired:
            return None
        # 只在**决策槽**里选 top。旧实现拿全窗口放电集 srcs（含 body/output
        # 里几千个神经元）做驱动分，于是 top 会在 36 → 37 → 8925 → 32 → 6345
        # 之间乱跳：实测 60 条真实输入的最长连续同 top 只有 1（48 条）或 2
        # （12 条），永远攒不满 N=2 → 早停从未触发，N=2 与 N=0 结果逐位相同。
        slots = [n for n in fired if n in self.DECISION_SLOTS]
        if not slots:
            return None
        srcs = [s for s in (fired_this_window or set(fired)) if s in self.DECISION_SLOTS]

        def _score(out_nid: int) -> float:
            n = self.neurons[out_nid] if 0 <= out_nid < len(self.neurons) else None
            score = max(0.1, float(n.membrane or 0.0)) if n is not None else 0.1
            for src_nid in srcs:
                if src_nid == out_nid:
                    continue
                conn = self.out_edges.get(src_nid, {}).get(out_nid)
                if conn is not None:
                    score += conn.weight
            return score

        return max(slots, key=_score)

    def step_with_learning(
        self,
        input_neurons: list[int],
        strength: float = 1.5,
        expected_decision: Optional[int] = None,
        weights: Optional[Dict[int, float]] = None,
        sustain_weights: Optional[Dict[int, float]] = None,
        temporal_weights: Optional[List[Dict[int, float]]] = None,
        deadline_s: Optional[float] = None,
        tick_budget: Optional[int] = None,
        triggers: Optional[Dict[int, float]] = None,
    ) -> tuple[dict[int, bool], bool, dict[int, int]]:
        """融合推理+微学习的单步计算。

        与 step() 的区别：
        - 自动注入输入
        - 每步微学习（不是批量训练）
        - 探索机制（混乱权利）
        - EWC 防遗忘
        - 返回输出 + 是否检测到边界模式 + 窗口放电累积

        Args:
            input_neurons: 输入神经元 ID 列表
            strength: 注入强度
            expected_decision: 期望的输出神经元 ID（用于反馈学习，可选）
            weights: {neuron_id: 连续强度}，按神经元独立调制输入；
                未包含的输入神经元回退到统一 strength
            sustain_weights: 连续通道每步持续注入的强度（速率编码）。
                感觉输入在生物中是持续存在的（刺激持续→感受器持续放电），
                一次性注入会让强度在传播后立即衰减——速率编码要求每步重新注入。
                仅连续通道神经元（200/201 等）应被持续注入，档位槽保持一次性。
            temporal_weights: 帧级时序注入 [{step: {nid: strength}}, ...]。
                列表下标 = 时间步（step 0 注入第一帧），每步注入该帧的神经元强度。
                与 sustain_weights 的语义区别：sustain 每步重复注入同一组（速率编码，
                刺激持续）；temporal 每步注入**不同**帧（时序展开，刺激演化）。
                用于声学帧序列（MFCC 逐帧音色槽）——让 SNN 感知时间轴上的音色变化。
                默认 None = 零行为变化（纯增量，不破坏既有推理路径）。
            deadline_s: 墙钟软截止（秒，2026-12-29）。到 tick 边界发现已超时就
                提前退出，用已累计的 window_fires 读出——预算应当是限时器而
                不是丢弃开关（此前 SNN 跑完 0.7~1.4s，协调器 wait_for 才抛
                超时，结果整块被丢，白烧 CPU 还丢回复）。
            tick_budget: tick 硬上限（确定性，可复现；None/0 = 不限）。
                与 deadline_s 互补：tick 预算保证跨机器一致，墙钟兜底机器负载。
            triggers: 声明式触发 {neuron_id: 强度}（2026-12-31；region 按子网配置
                的 ``firings`` 决定）。注入语义与 input_neurons 相同（膜电位
                += 强度、gain=1.0、向量化同步），但发生在 ``_prepare_rest()``
                **之后**——若在开窗前注入，relax 沉降会把注入漏电吃掉（种子
                必须和外部输入一样在静默判定完成后才落地）。None = 零变化。

        Returns:
            (outputs, boundary_detected, window_fires)
            - outputs: {neuron_id: is_firing} 最后一帧
            - boundary_detected: 是否检测到边界模式（探索成功）
            - window_fires: {neuron_id: 放电次数} 整个窗口（≤10 步）的累积放电，
                供决策窗口用放电率做稳定决策
        """
        # 重置推理状态（保留学习历史）
        # 2026-12-31：按 rest_mode —— reset=强制清（现状）；relax/persist=零输入沉降到静默
        # 影子观测（2026-12-31）：影子开 → 开窗前建本窗累加器（把沉降拍也计入本窗）；
        # 影子关 / 无 persist 子网 → 仅清空，零记录、零行为变化。
        self._shadow_begin_window()
        self._prepare_rest()
        self._shadow_note_rest()

        # 注入输入：档位槽与连续通道分离
        # - 档位槽：统一 strength，gain 保持 1.0（不扰动 AND 门阈值算术）
        # - 连续通道：独立强度 + 传播增益（编码“具体多大/多急”）
        for nid in input_neurons:
            if nid < 0 or nid >= self.num_neurons:
                continue
            self.neurons[nid].membrane += strength
            self.neurons[nid].gain = 1.0
            # 向量化 + persist 子网：数组是权威态，_sync_all 不从对象读 P →
            # 注入必须同时进数组（基类无此方法，hasattr 守卫）
            _push = getattr(self, "_push_persist_inject", None)
            if _push is not None:
                _push(nid, strength)
        # 向量化同步：input_neurons 直写对象膜电位，需置脏标记让 step 开头
        # 同步对象→数组（否则 SNNVectorized.step() 读 _mem 数组看不到注入）。
        # 生产 reason() 主要走 weights/sustain/temporal（inject_weighted 已置），
        # 但任何用 input_neurons 的调用方都会因此丢注入——这是真 bug。
        if hasattr(self, "_needs_sync"):
            self._needs_sync = True
        if weights:
            self.inject_weighted(weights)
        # 声明式触发（2026-12-31）：在静默沉降之后、主循环之前注入；语义与
        # input_neurons 完全一致（gain=1.0，不放大该神经元的出边增益）。
        _applied_triggers: dict[int, float] = {}
        if triggers:
            for _nid, _ts in triggers.items():
                try:
                    _nid_i = int(_nid)
                    _ts_f = float(_ts)
                except (TypeError, ValueError):
                    continue
                if _ts_f <= 0.0 or _nid_i < 0 or _nid_i >= self.num_neurons:
                    continue
                self.neurons[_nid_i].membrane += _ts_f
                self.neurons[_nid_i].gain = 1.0
                _push = getattr(self, "_push_persist_inject", None)
                if _push is not None:
                    _push(_nid_i, _ts_f)
                _applied_triggers[_nid_i] = _ts_f
            if _applied_triggers and hasattr(self, "_needs_sync"):
                self._needs_sync = True
        self._last_triggers = _applied_triggers

        # STP 短时程可塑性：每次推理周期从零开始（不跨周期残留）。
        # 生产真实模式 dt=10 + 不应期，单次推理内每神经元至多放电一次，
        # STP 主要反映同一路径在单次推理内的重复使用。
        self.reset_stp()

        outputs: dict[int, bool] = {}
        boundary_detected = False
        # 决策窗口内累积的放电神经元集（供 EWC 使用，见下）
        _fired_this_window: set[int] = set()
        # 决策窗口：累积每个输出神经元在整个窗口（≤10 步）内的放电次数。
        # 单帧 outputs 只反映最后一帧，边界抖动/噪声会瞬间影响决策。
        # 用放电率（窗口内放电次数）做决策，单次放电视为噪声被平均掉，
        # 稳定激活（多次放电）才能胜出——类似生物放电率编码（rate coding）。
        window_fires: dict[int, int] = {}

        # ── 活动流：逐时间步活动轨迹（流输出底座）──
        # 每步记录放电神经元列表 + 膜电位快照（仅活跃神经元，
        # 避免全图快照的内存/延迟开销——活跃集是痕迹，输出层是出口）。
        # 这是"神经活动流"：外部消费者（含 SNN 反刍回放）可读取逐帧放电序列，
        # 而非只有最终单发决策。不改变权重/拓扑，纯观测副产品。
        activity_trace: list[dict] = []

        # ── 六槽时间轨迹采集（F1/F6 读出的数据源）──
        # 为什么需要：生产 `_decode_output` 用 `membrane[-1]`（末帧）+ argmax，
        # 而输出层放电后膜电位清零，末帧读到的恰是「刚放电完的 0」。
        # 六槽 10 步留下的 60 个膜电位值被压成 6 维再 argmax，轨迹信息全扔。
        # 离线实测（_ANALYSIS_l1_l2_loss.md）：这 60 维携带 1.758 bits，
        # 比 L1 内部放电集（1.394）还多。
        # 采集开销：每步只读 6 个 float，相对全网 18504 神经元步进可忽略。
        # 默认关（BRAIN_CAPTURE_TRAJECTORY=1 开启），保证未启用读出改造时
        # 行为与存档逐位不变。
        _capture_traj = _capture_trajectory_enabled()
        _slot_traj: list[list[float]] = []

        # ── 时间步数自适应：时序帧序列是逐帧展开，帧数即所需步数 ──
        # 视觉/声学时序注入（temporal_weights）要求每帧一个时间步。
        # 固定 10 步 + 输出早停会截断长时序（DVS 16 帧只展开 4 帧，
        # 75% 时序信息被丢弃）。改为：帧数 > 10 时按帧数扩展步数，
        # 但时序注入时不做输出早停（时序帧未跑完不退出，保证完整展开）。
        n_temporal = len(temporal_weights) if temporal_weights else 0
        n_steps = max(10, n_temporal)
        # 安全阀：避免病态输入导致无限循环（上限 64 步，超过即截断）
        n_steps = min(n_steps, 64)

        # ── 决策稳定早停：每步 top 输出槽追踪状态 ──
        # _prev_top = 上一步的 top 输出槽 id（本步无输出放电时保持上一次的值，
        # 不清零——清零会让「3、5、7、9 步各放一次 36 号槽」的稀疏轨迹
        # 永远攒不满连续计数，等于禁用早停；而不清零才能表达
        # 「决策赢家一直是 36，只是它间歇放电」这种真实稳定形态）。
        _prev_top: Optional[int] = None
        _stable_count: int = 0
        self._last_early_stop_info = {"mode": self.early_stop_stable_n, "step": n_steps,
                                      "top": None, "stable": 0}

        # 预算闸门（2026-12-29）：墙钟用 monotonic，避免系统时间跳变干扰
        _deadline = (time.monotonic() + float(deadline_s)) if deadline_s else None

        # 运行多个时间步（信号需要传播）
        for step in range(n_steps):
            # 速率编码：每步重新注入连续通道（感觉输入持续存在）
            # 但只在第一拍之后注入（首拍已有 inject_weighted），避免双倍叠加
            if sustain_weights and step > 0:
                self.inject_weighted(sustain_weights)
            # 帧级时序注入：每步注入对应时间帧的神经元强度。
            # 帧序列 = 声学 MFCC 逐帧音色槽激活，时序展开而非重复。
            # step 越界（帧数 < 步数）时该步不注入（末帧后刺激已结束，
            # 符合真实声学——音持续有限，帧跑完即停）。
            if temporal_weights and 0 <= step < len(temporal_weights):
                self.inject_weighted(temporal_weights[step])
            outputs = self.step()
            active = self.get_active_neurons()
            # ── 六槽时间轨迹采集 ──
            # 位置必须在 step() 之后：此时膜电位已走完
            # 「衰减 → 到达累加 → update_firing（放电者清零）」全流程，
            # 记录的是「本步结束时的六槽膜电位」。放电槽该步记 0、
            # 未放电槽记衰减后残值——与离线诊断脚本 _diag_* 口径一致。
            # 必须在这里而不是循环外采样：膜电位是单步瞬态，
            # 循环外读到的只有末帧，正是生产读出丢掉轨迹信息的原因。
            if _capture_traj:
                _traj_mod().record_step(_slot_traj, self.neurons)
            # 先累积窗口放电集，再记录帧——这样每帧能带上「截至本步的窗口累计」。
            # active 是瞬时布尔（is_firing，放电后膜电位清零+不应期，下一步即 False），
            # 单步只能抓到 3-5 个；窗口累计才是本次推理真实激活的神经元集合。
            # 顺序关键：累积必须在帧 append 之前，否则末帧永远拿不到本步自身。
            _fired_this_window.update(active)

            # 活动流记录（仅在有活动时记录，空步跳过省内存）
            if active:
                mem_snap = {
                    str(nid): round(self.neurons[nid].membrane, 4)
                    for nid in active if nid < len(self.neurons)
                }
                activity_trace.append({
                    "step": step,
                    "t": self.time,
                    "active": active,
                    # 窗口累计集（截至本步所有放过电的神经元）——纯新增观测键，
                    # 不改 active 的瞬时语义。消费方：反刍回放、SSE 面板。
                    "window_fired": sorted(_fired_this_window),
                    "membrane": mem_snap,
                    "outputs": {str(k): bool(v) for k, v in outputs.items() if v},
                })

            # 累积输出放电（决策窗口统计）
            for nid, v in outputs.items():
                if v:
                    window_fires[nid] = window_fires.get(nid, 0) + 1

            # ── 预算闸门（2026-12-29）──
            # 到点就带着已累计的 window_fires 提前读出，而不是把整次推理丢弃。
            # 检查点放在累积之后：本 tick 的放电必须计入窗口，否则会白丢一帧。
            if tick_budget and (step + 1) >= tick_budget:
                self._last_early_stop_info = {
                    "mode": self.early_stop_stable_n, "step": step + 1,
                    "top": None, "stable": 0, "reason": "tick_budget",
                }
                break
            if _deadline is not None and time.monotonic() >= _deadline:
                self._last_early_stop_info = {
                    "mode": self.early_stop_stable_n, "step": step + 1,
                    "top": None, "stable": 0, "reason": "time_budget",
                }
                break

            # 探索机制
            if active and self._explore(active):
                boundary_detected = True
            # EWC 累积集已在帧记录前累积（_fired_this_window.update(active)），
            # 此处不再重复。历史：原实现在循环结束后才采样，
            # is_firing 只在放电那一步为 True，信号传播完就变 False，
            # 导致循环后采样恒空 → EWC 永不累积（shadow ewc_count=0 的根因）。

            # 如果输出已稳定，提前退出（仅当无时序帧待注入时）
            # 时序注入未跑完（step < n_temporal）时不早停——
            # 视觉/声学帧序列要求完整展开，输出早停会丢弃后续帧。
            # 这个前置保护与早停模式无关，任何 N 下都必须保留。
            if not (temporal_weights and step < n_temporal):
                _mode = self.early_stop_stable_n
                if _mode == -1:
                    # 旧行为回退：只要本步有任何输出槽放电且 step>=3 就退。
                    # 已知缺陷：不判「是否正确槽」也不判「是否稳定」，
                    # 真实 len20 输入下 36 号槽命中率只有 61.9%（见 __init__ 注释）。
                    fired_outputs = [nid for nid, v in outputs.items() if v]
                    if fired_outputs and step >= 3:
                        self._last_early_stop_info = {
                            "mode": -1, "step": step + 1, "top": None,
                            "stable": 0,
                        }
                        break
                elif _mode > 0:
                    # 新行为：同一 top 输出槽连续 N 步不变才退。
                    # top 判据 = 「本步放电的输出槽中驱动分最高者」。
                    # 为什么必须限定在「本步放电」的槽里：驱动分（前驱累积）
                    # 在信号传播完就定型，step1 起 top 恒等于最终赢家——
                    # 用全槽最高分会 step 2 就退，36 号槽命中率反而掉到 16/63。
                    # 只有「该槽这一步真的放电」才证明决策在物理上已定型。
                    _top = self._top_fired_output(outputs, _fired_this_window)
                    if _top is not None:
                        if _top == _prev_top:
                            _stable_count += 1
                        else:
                            _prev_top = _top
                            _stable_count = 0
                        if _stable_count >= _mode:
                            self._last_early_stop_info = {
                                "mode": _mode, "step": step + 1,
                                "top": _top, "stable": _stable_count,
                            }
                            break
                # _mode == 0：禁用早停，跑满 n_steps（诊断/离线评测用）

        # ── 微学习 ──
        # 1. 更新 EWC 重要性
        # 用整个决策窗口的累积放电集，而非循环结束后的单点采样。
        # 单点采样是 bug：10 步内信号在 step 0-2 传播完，step 3 后
        # is_firing 全 False，循环外 get_active_neurons() 恒返空集，
        # _update_ewc_importance(set()) 只衰减不新增——EWC 从未靠推理累积。
        self._update_ewc_importance(_fired_this_window)

        # 2. 如果有反馈,进行强化学习
        if expected_decision is not None:
            actual_output = [nid for nid, v in outputs.items() if v]
            is_correct = expected_decision in actual_output

            # 调节探索率
            self._adjust_exploration_rate(is_correct)

            # 记录决策历史
            self._total_decisions += 1
            self._recent_decisions.append(is_correct)
            if len(self._recent_decisions) > 100:
                self._recent_decisions.pop(0)

            # 微学习:加强正确路径,削弱错误路径
            # B1：微学习只改写 conn.weight（不改边集合）→ 刷新视图权重列
            self._view_w_dirty = True
            self._micro_learn(expected_decision, actual_output, is_correct, active)

        # ── 活动流：附加到返回值（不改变既有返回契约，纯新增键）──
        # 调用方（snn_region._decode_output 等）可读取逐帧放电序列做流式消费。
        self._last_activity_trace = activity_trace
        # ── 六槽时间轨迹：存实例属性而非追加返回值 ──
        # 为什么不做成第 5 个返回值：全仓 32 个调用点都是 4 元组解包
        # （`_, _, _, act = ...`），追加一项会全部抛 ValueError。
        # 与 `_last_activity_trace` 同模式（实例属性 + 空值兜底），零破坏。
        # 未开启采集时置 None，消费方据此判断「没采集」而不是「轨迹全零」。
        self._last_slot_trajectory = _slot_traj if _capture_traj else None
        # ── 影子观测：结算本窗（影子关 / 无累加器 → 空操作）──
        self._shadow_roll_window()
        return outputs, boundary_detected, window_fires, activity_trace

    def _micro_learn(
        self,
        target_output: int,
        actual_outputs: list[int],
        is_correct: bool,
        active_neurons: list[int],
    ):
        """微学习:根据推理结果微调权重。

        与 _reward_modulated_strengthen 的区别:
        - 步长更小(η=0.001 vs 0.05)
        - 不创建新连接(避免破坏拓扑)
        - EWC 保护重要权重
        """
        micro_eta = 0.001  # 微学习步长

        if is_correct:
            # 正确:加强目标输出的入边
            for src_id in active_neurons:
                conn = self.out_edges.get(src_id, {}).get(target_output)
                if conn and conn.weight > 0:
                    # EWC 保护:重要权重学习更慢
                    ewc_mult = self._get_ewc_multiplier(src_id, target_output)
                    conn.weight = min(
                        self.max_weight,
                        conn.weight + micro_eta * ewc_mult
                    )
        else:
            # 错误:削弱实际输出(非目标)的入边
            for wrong_out in actual_outputs:
                if wrong_out == target_output:
                    continue
                for src_id in active_neurons:
                    conn = self.out_edges.get(src_id, {}).get(wrong_out)
                    if conn and conn.weight > 0:
                        # EWC 保护
                        ewc_mult = self._get_ewc_multiplier(src_id, wrong_out)
                        conn.weight = max(
                            0.0,
                            conn.weight - micro_eta * ewc_mult
                        )

            # 同时轻微加强目标输出(即使错误,也要尝试靠近正确方向)
            for src_id in active_neurons:
                conn = self.out_edges.get(src_id, {}).get(target_output)
                if conn:
                    ewc_mult = self._get_ewc_multiplier(src_id, target_output)
                    conn.weight = min(
                        self.max_weight,
                        conn.weight + micro_eta * 0.5 * ewc_mult
                    )

    # ── 持久化 ──────────────────────────────────────────────

    def _bit_groups_to_dict(self) -> dict:
        """位编码组序列化（概念专属位输出注册表）。

        bit_groups 由 bitcode 模块动态附加（snn.bit_groups），
        此处防御性读取：无则空 dict。
        """
        bg = getattr(self, "bit_groups", None)
        if not bg:
            return {}
        out = {}
        for cid, grp in bg.items():
            item = {
                "hidden": list(grp.get("hidden", [])),
                "output": list(grp.get("output", [])),
            }
            # 2026-12-29：目标字 + 目标位模式随组持久化。解码闸门靠它判断
            # 「放到位是否匹配已学模式」——旧数据缺失时 bitcode._canonical
            # 会从权重推导并缓存（见 bitcode.ensure_canonical）。
            if grp.get("target_char"):
                item["target_char"] = grp["target_char"]
            if isinstance(grp.get("canonical_bits"), list):
                item["canonical_bits"] = [int(b) for b in grp["canonical_bits"]]
            if "matched" in grp:
                item["matched"] = bool(grp.get("matched"))
            out[str(cid)] = item
        return out

    def _bit_groups_from_dict(self, data: dict) -> None:
        """位编码组反序列化恢复。"""
        if not data:
            return
        if not hasattr(self, "bit_groups"):
            self.bit_groups = {}
        for cid, grp in data.items():
            try:
                cid_int = int(cid)
            except (TypeError, ValueError):
                continue
            item = {
                "hidden": [int(x) for x in grp.get("hidden", [])],
                "output": [int(x) for x in grp.get("output", [])],
            }
            if grp.get("target_char"):
                item["target_char"] = str(grp["target_char"])
            if isinstance(grp.get("canonical_bits"), list):
                item["canonical_bits"] = [int(b) for b in grp["canonical_bits"]]
            if "matched" in grp:
                item["matched"] = bool(grp.get("matched"))
            self.bit_groups[cid_int] = item

    # ── 持久雪崩日志的序列化（2026-12-25）─────────────────────
    # 编码：扁平整数数组 [t0,n0,t1,n1,...]，取尾部 SUSTAINED_LOG_PERSIST_MAX 条。
    # 为什么扁平而非 [[t,n],...]：两者信息等价，但 json.dump(indent=2) 下每个
    # 内层列表都要独占一行 + 两个方括号，实测同样 50000 条差 ~40%（1.39→0.82MB）。
    # 为什么只留尾部 20000：见 SNN.SUSTAINED_LOG_CAP 处的体积实测与取舍说明。

    def _sustained_fire_log_to_dict(self) -> list:
        """持久雪崩日志 → JSON 友好的扁平整数数组（尾部截断）。"""
        log = getattr(self, "_sustained_fire_log", None)
        if not log:
            return []
        tail = log[-self.SUSTAINED_LOG_PERSIST_MAX:]
        flat = []
        for ev in tail:
            try:
                t, nid = ev
                flat.append(int(t))
                flat.append(int(nid))
            except (TypeError, ValueError):
                continue  # 脏条目跳过，不让一条坏数据毁掉整个存档
        return flat

    def _sustained_fire_log_from_dict(self, data) -> None:
        """恢复持久雪崩日志（向后兼容：缺失/损坏/旧格式一律降级为空列表，不抛）。

        兼容两种历史形态：
        - 扁平整数数组 [t0,n0,t1,n1,...]（本版写入格式）
        - 二元组列表 [[t,n],[t,n],...]（旧 to_dict 若有手工导出的形态）
        """
        out: list[tuple[int, int]] = []
        if isinstance(data, (list, tuple)) and data:
            if isinstance(data[0], (list, tuple)):
                for ev in data:
                    try:
                        out.append((int(ev[0]), int(ev[1])))
                    except (TypeError, ValueError, IndexError):
                        continue
            else:
                for i in range(0, len(data) - 1, 2):
                    try:
                        out.append((int(data[i]), int(data[i + 1])))
                    except (TypeError, ValueError):
                        continue
        if len(out) > self.SUSTAINED_LOG_CAP:
            out = out[-self.SUSTAINED_LOG_CAP:]
        self._sustained_fire_log = out

    def to_dict(self) -> dict:
        """序列化为 JSON 可存储字典。"""
        neurons = []
        for n in self.neurons:
            nd = {
                "id": n.id,
                "type": n.neuron_type.value,
                "threshold": n.threshold,
                "decay": n.decay,
                "refractory": n.refractory,
                "fire_count": n.fire_count,
                "last_fire_time": n.last_fire_time,
                "disclosed": n.disclosed,
                "disclosure_reason": n.disclosure_reason,
                "disclosure_label": n.disclosure_label,
                "disclosure_evidence": n.disclosure_evidence,
                "share_priority": n.share_priority,
                "inh_subtype": n.inh_subtype,
            }
            # 子网归属：仅非空时写（45k 神经元不给每个都写空串，控存档膨胀）
            if n.subnet:
                nd["subnet"] = n.subnet
            neurons.append(nd)
        edges = []
        for src in self.out_edges:
            for tgt, conn in self.out_edges[src].items():
                edges.append({
                    "source": src, "target": tgt,
                    "weight": conn.weight, "step": conn.step,
                    "provenance": conn.provenance,
                    "ewc": self._ewc_importance.get((src, tgt), conn.ewc),
                    # 内禀可塑性参考（BCM 元可塑性，阶段 1）：随边落盘，
                    # 使固化状态成为突触内禀属性而非外置派生表。
                    "fire_rate_ema": conn.fire_rate_ema,
                    "theta_ref": conn.theta_ref,
                    "tau_ref": conn.tau_ref,
                    "tau_cold_ref": conn.tau_cold_ref,
                    "receptor_type": conn.receptor_type,
                    "memory_stage": conn.memory_stage,
                })
        d = self._meta_dict()
        d["neurons"] = neurons
        d["edges"] = edges
        return d

    def _neuron_meta_to_dict(self) -> dict:
        """神经元级旁表：定长记录装不下的神经元字段 → {str(nid): {字段: 值}}。

        为什么要旁表（2026-12-31）：bin 的神经元定长记录（72B）只装
        id/type/threshold/decay/refractory/…，没有 subnet / AHP / adapt；
        write_bin 把 neurons 列表重编码成定长记录，per-neuron 的 "subnet"
        键会被直接丢掉（线上实测：clock 子网 2 个神经元读回 subnet 全是 ""）。
        meta 区天然保存所有顶层键，放这里「整体 write_bin」与「netstore
        增量 write_meta」两条写路径都自动覆盖，且不用改记录布局 / 版本号。

        只写「偏离派生值」的字段（控体积：45k 神经元默认全网零条目）：
        - subnet          非空才写（空串 = 主网，不写）；
        - ahp_u           只在与派生值 subnet_ahp.get(subnet, 全局 ahp_u)
                          不同时写——子网级 AHP 由 subnet_ahp + _apply_ahp 重建；
        - ahp_tau/ahp_max 只在与全局值不同时写；
        - adapt           非 0 才写（放电后阈值上抬的瞬态量）。
        旧存档无此键 → from_dict 用默认值（等价现状）。
        """
        out: dict = {}
        gu = float(self.ahp_u)
        gt = int(self.ahp_tau)
        gm = float(self.ahp_max)
        sub_ahp = getattr(self, "subnet_ahp", None) or {}
        for n in self.neurons:
            e = None
            if n.subnet:
                e = {"subnet": n.subnet}
            if n.ahp_u != (float(sub_ahp.get(n.subnet, gu)) if sub_ahp else gu):
                if e is None:
                    e = {}
                e["ahp_u"] = n.ahp_u
            if n.ahp_tau != gt:
                if e is None:
                    e = {}
                e["ahp_tau"] = int(n.ahp_tau)
            if n.ahp_max != gm:
                if e is None:
                    e = {}
                e["ahp_max"] = n.ahp_max
            if n.adapt:
                if e is None:
                    e = {}
                e["adapt"] = n.adapt
            if e is not None:
                out[str(n.id)] = e
        return out

    def _meta_dict(self) -> dict:
        """除 neurons / edges 之外的元数据（二进制存档 meta 区 + JSON 顶层键）。

        单独拆出来的原因（2026-12-28，阶段 2）：增量写只改变了的记录，
        但 meta 区（ewc_importance / sustained_fire_log / registered_at …）
        必须跟着更新，否则磁盘上的 ewc 永远是旧值。而 to_dict() 里构造
        neurons/edges 两个大列表要 500ms+，增量写只需要 meta（~20ms）。
        """
        d = {
            "topology_version": self.TOPOLOGY_VERSION,
            "num_neurons": self.num_neurons,
            "time": self.time,
            "eta_plus": self.eta_plus,
            "eta_minus": self.eta_minus,
            "weight_decay": self.weight_decay,
            "max_weight": self.max_weight,
            "history_window": self.history_window,
            # iSTDP 配置（阶段1，持久化）
            "enable_istdp": self.enable_istdp,
            "eta_istdp": self.eta_istdp,
            "istdp_window": self.istdp_window,
            "istdp_max_weight": self.istdp_max_weight,
            # 停留参数（视觉停留/闪存的时间常数）
            "persistence_decay": self.persistence_decay,
            "persistence_refractory": self.persistence_refractory,
            # 结构可塑性配置(持久化,生产网络文件保留)
            "enable_structural_plasticity": self.enable_structural_plasticity,
            "min_weight_for_keep": self.min_weight_for_keep,
            "step_evolve_rate": self.step_evolve_rate,
            "step_min": self.step_min,
            "step_max": self.step_max,
            "step_adaptive_rate": self.step_adaptive_rate,
            "step_rate_active": self.step_rate_active,
            "step_rate_stable": self.step_rate_stable,
            "step_evolve_cooldown": self.step_evolve_cooldown,
            "step_adaptive_ewc_ceil": self.step_adaptive_ewc_ceil,
            "step_evolve_events": self._step_evolve_events,
            "allow_synaptogenesis": self.allow_synaptogenesis,
            "plasticity_core_freeze": self.plasticity_core_freeze,
            "concept_freeze_start": self.concept_freeze_start,
            # 丰度调控配置(持久化)
            "enable_homeostatic_ratio": self.enable_homeostatic_ratio,
            "enable_sleep_prune": self.enable_sleep_prune,
            "homeostatic_target_ratio": self.homeostatic_target_ratio,
            "homeostatic_tolerance": self.homeostatic_tolerance,
            "homeostatic_check_interval": self.homeostatic_check_interval,
            "homeostatic_grow_batch": self.homeostatic_grow_batch,
            "homeostatic_prune_batch": self.homeostatic_prune_batch,
            "homeostatic_new_weight": self.homeostatic_new_weight,
            "homeostatic_regions": self.homeostatic_regions,
            # 抑制神经元丰度调控（阶段2）
            "homeostatic_inh_enable": self.homeostatic_inh_enable,
            "homeostatic_inh_target_ratio": self.homeostatic_inh_target_ratio,
            "homeostatic_inh_new_weight": self.homeostatic_inh_new_weight,
            "homeostatic_inh_local_window": self.homeostatic_inh_local_window,
            # 丰度调控 v3(区间+活跃度+距离聚类+零度回收)
            "homeostatic_interval_lo": self.homeostatic_interval_lo,
            "homeostatic_interval_hi": self.homeostatic_interval_hi,
            "homeostatic_width_stable": self.homeostatic_width_stable,
            "homeostatic_width_active": self.homeostatic_width_active,
            "homeostatic_active_threshold": self.homeostatic_active_threshold,
            "homeostatic_activity_window": self.homeostatic_activity_window,
            "homeostatic_cluster_hop": self.homeostatic_cluster_hop,
            "homeostatic_zero_recycle": self.homeostatic_zero_recycle,
            "homeostatic_recycle_grace": self.homeostatic_recycle_grace,
            "homeostatic_recycle_batch": self.homeostatic_recycle_batch,
            # 零度回收状态(持久化:重启后考察期/回收语义完整)
            "recycled_nodes": sorted(self._recycled),
            "registered_at": {str(k): v for k, v in self._registered_at.items()},
            "ewc_importance": self.get_ewc_importance(),
            # EWC 固化参数(随 readiness 自适应, 持久化后跨重启稳定)
            "ewc_alpha": self.ewc_alpha,
            "ewc_importance_decay": self.ewc_importance_decay,
            "stp_u_dep": self.stp_u_dep,
            "stp_u_fac": self.stp_u_fac,
            "stp_max_dep": self.stp_max_dep,
            "stp_max_fac": self.stp_max_fac,
            "stp_tau_dep": self.stp_tau_dep,
            "stp_tau_fac": self.stp_tau_fac,
            "ewc_importance_cap": self.ewc_importance_cap,
            "ewc_adaptive": self.ewc_adaptive,
            "ewc_alpha_hi": self.ewc_alpha_hi,
            "ewc_alpha_lo": self.ewc_alpha_lo,
            "ewc_decay_slow": self.ewc_decay_slow,
            "ewc_decay_fast": self.ewc_decay_fast,
            # 探索元参数(随成熟度自适应, 持久化后跨重启稳定)
            "exploration_decay": self.exploration_decay,
            "exploration_boost": self.exploration_boost,
            "exploration_floor": self.exploration_floor,
            "exploration_ceil": self.exploration_ceil,
            "exploration_adaptive": self.exploration_adaptive,
            "exploration_floor_hi": self.exploration_floor_hi,
            "exploration_floor_lo": self.exploration_floor_lo,
            "exploration_decay_hi": self.exploration_decay_hi,
            "exploration_decay_lo": self.exploration_decay_lo,
            "exploration_boost_hi": self.exploration_boost_hi,
            "exploration_boost_lo": self.exploration_boost_lo,
            # Hebbian 内源退火参数(随 readiness 自适应)
            "hebbian_annealing": self.hebbian_annealing,
            "hebbian_anneal_lo": self.hebbian_anneal_lo,
            "hebbian_anneal_hi": self.hebbian_anneal_hi,
            "hebbian_autonomy": self._hebbian_autonomy,
            # 位编码组注册表(概念专属位输出, 持久化后跨重启可解码)
            "bit_groups": self._bit_groups_to_dict(),
            # 持久雪崩日志(扁平整数数组, 尾部 20000 条)。
            # 用途: 冷启动后 emergence_probe.compute_criticality 能拿到真实雪崩样本，
            # 而不是因日志恒空把临界性写死成中性 0.5。
            # 向后兼容: 旧存档无此键 → from_dict 用默认空列表。
            "sustained_fire_log": self._sustained_fire_log_to_dict(),
        }
        # 子网配置（按子网隔离的静息契约，2026-12-31）：仅非空时写。
        # 向后兼容：旧存档无这些键 → from_dict 默认空 dict（零行为变化）。
        _sr = getattr(self, "subnet_rest", None)
        if _sr:
            d["subnet_rest"] = {str(k): str(v) for k, v in _sr.items()}
        _sa = getattr(self, "subnet_ahp", None)
        if _sa:
            d["subnet_ahp"] = {str(k): float(v) for k, v in _sa.items()}
        # 专用读出边允许目标（时钟读出边，2026-12-31）：仅非空时写。
        _so = getattr(self, "subnet_out_allow", None)
        if _so:
            d["subnet_out_allow"] = {str(k): sorted(int(i) for i in v)
                                     for k, v in _so.items() if v}
        # 采样即清零的触发者（2026-12-31）：仅非空时写；旧存档无键 → 空 dict。
        _sc = getattr(self, "subnet_clear_on", None)
        if _sc:
            d["subnet_clear_on"] = {str(k): sorted(int(i) for i in v)
                                    for k, v in _sc.items() if v}
        # 跨拍暂存（tick → 待清零 id）：只有 1 拍寿命，仍落盘保证存读等价。
        _cd = getattr(self, "_clear_due", None)
        if _cd:
            d["clear_due"] = {str(int(k)): sorted(int(i) for i in v)
                              for k, v in _cd.items() if v}
        # 神经元级旁表（subnet / AHP / adapt）：bin 定长记录装不下的字段。
        # 仅在有非派生值时写（全网默认 → 整键不出现，存档零膨胀）。
        # 向后兼容：旧存档无此键 → from_dict 用默认值（等价现状）。
        _nm = self._neuron_meta_to_dict()
        if _nm:
            d["neuron_meta"] = _nm
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "SNN":
        """从字典恢复网络。"""
        if data.get("topology_version", 1) != cls.TOPOLOGY_VERSION:
            raise ValueError("topology version mismatch")
        net = cls(num_neurons=data.get("num_neurons", 50))
        net.time = data.get("time", 0)
        net.eta_plus = data.get("eta_plus", 0.01)
        net.eta_minus = data.get("eta_minus", 0.005)
        net.weight_decay = data.get("weight_decay", 0.0)
        net.max_weight = data.get("max_weight", 5.0)
        # iSTDP 配置（向后兼容：旧文件无这些键用默认）
        net.enable_istdp = data.get("enable_istdp", net.enable_istdp)
        net.eta_istdp = data.get("eta_istdp", net.eta_istdp)
        net.istdp_window = data.get("istdp_window", net.istdp_window)
        net.istdp_max_weight = data.get("istdp_max_weight", net.istdp_max_weight)
        # 停留参数（向后兼容：旧文件无这些键用默认）
        net.persistence_decay = float(data.get("persistence_decay", net.persistence_decay))
        net.persistence_refractory = int(data.get("persistence_refractory", net.persistence_refractory))
        net.apply_persistence()
        net.history_window = data.get("history_window", 20)
        # 结构可塑性配置(向后兼容:旧文件无这些键用默认)
        net.enable_structural_plasticity = data.get(
            "enable_structural_plasticity", net.enable_structural_plasticity)
        net.min_weight_for_keep = data.get("min_weight_for_keep", net.min_weight_for_keep)
        net.step_evolve_rate = data.get("step_evolve_rate", net.step_evolve_rate)
        net.step_min = data.get("step_min", net.step_min)
        net.step_max = data.get("step_max", net.step_max)
        net.step_adaptive_rate = data.get("step_adaptive_rate", net.step_adaptive_rate)
        net.step_rate_active = data.get("step_rate_active", net.step_rate_active)
        net.step_rate_stable = data.get("step_rate_stable", net.step_rate_stable)
        net.step_evolve_cooldown = data.get("step_evolve_cooldown", net.step_evolve_cooldown)
        net.step_adaptive_ewc_ceil = data.get("step_adaptive_ewc_ceil", net.step_adaptive_ewc_ceil)
        # 演化事件计数恢复(冷却期时间戳不落盘,重载后重新开始计时)
        net._step_evolve_events = data.get("step_evolve_events", net._step_evolve_events)
        net.allow_synaptogenesis = data.get("allow_synaptogenesis", net.allow_synaptogenesis)
        net.plasticity_core_freeze = data.get("plasticity_core_freeze", net.plasticity_core_freeze)
        net.concept_freeze_start = data.get("concept_freeze_start", net.concept_freeze_start)
        # 丰度调控配置(向后兼容:旧文件无这些键用默认)
        net.enable_homeostatic_ratio = data.get(
            "enable_homeostatic_ratio", net.enable_homeostatic_ratio)
        net.enable_sleep_prune = data.get(
            "enable_sleep_prune", net.enable_sleep_prune)
        net.homeostatic_target_ratio = data.get(
            "homeostatic_target_ratio", net.homeostatic_target_ratio)
        net.homeostatic_tolerance = data.get(
            "homeostatic_tolerance", net.homeostatic_tolerance)
        net.homeostatic_check_interval = data.get(
            "homeostatic_check_interval", net.homeostatic_check_interval)
        net.homeostatic_grow_batch = data.get(
            "homeostatic_grow_batch", net.homeostatic_grow_batch)
        net.homeostatic_prune_batch = data.get(
            "homeostatic_prune_batch", net.homeostatic_prune_batch)
        net.homeostatic_new_weight = data.get(
            "homeostatic_new_weight", net.homeostatic_new_weight)
        net.homeostatic_regions = data.get(
            "homeostatic_regions", net.homeostatic_regions)
        # 抑制神经元丰度调控（阶段2，向后兼容：旧文件无这些键用默认）
        net.homeostatic_inh_enable = data.get(
            "homeostatic_inh_enable", net.homeostatic_inh_enable)
        net.homeostatic_inh_target_ratio = data.get(
            "homeostatic_inh_target_ratio", net.homeostatic_inh_target_ratio)
        net.homeostatic_inh_new_weight = data.get(
            "homeostatic_inh_new_weight", net.homeostatic_inh_new_weight)
        net.homeostatic_inh_local_window = data.get(
            "homeostatic_inh_local_window", net.homeostatic_inh_local_window)
        # 丰度调控 v3(向后兼容:旧文件无这些键用默认)
        net.homeostatic_interval_lo = data.get(
            "homeostatic_interval_lo", net.homeostatic_interval_lo)
        net.homeostatic_interval_hi = data.get(
            "homeostatic_interval_hi", net.homeostatic_interval_hi)
        net.homeostatic_width_stable = data.get(
            "homeostatic_width_stable", net.homeostatic_width_stable)
        net.homeostatic_width_active = data.get(
            "homeostatic_width_active", net.homeostatic_width_active)
        net.homeostatic_active_threshold = data.get(
            "homeostatic_active_threshold", net.homeostatic_active_threshold)
        net.homeostatic_activity_window = data.get(
            "homeostatic_activity_window", net.homeostatic_activity_window)
        net.homeostatic_cluster_hop = data.get(
            "homeostatic_cluster_hop", net.homeostatic_cluster_hop)
        net.homeostatic_zero_recycle = data.get(
            "homeostatic_zero_recycle", net.homeostatic_zero_recycle)
        net.homeostatic_recycle_grace = data.get(
            "homeostatic_recycle_grace", net.homeostatic_recycle_grace)
        net.homeostatic_recycle_batch = data.get(
            "homeostatic_recycle_batch", net.homeostatic_recycle_batch)
        # 零度回收状态(向后兼容:旧文件无这些键用默认)
        net._recycled = set(data.get("recycled_nodes", []))
        net._registered_at = {
            int(k): v for k, v in data.get("registered_at", {}).items()
        }
        # 重建注册记录：旧文件缺 registered_at（add_neuron 旧版不写）→
        # 加载后全空 → 考察期保护失效（reg_at=0 恒过考察期）。
        # 对文件缺失记录的已有节点，用合理默认（fire_count>0 视为稳定
        # 老节点设 0 即过考察期；有边会被保留，因回收判据是零度/低活性
        # 而非活跃）。防止刚补的抑制因考察期失效被误回收。
        if not net._registered_at:
            for nid in range(net.num_neurons):
                net._registered_at.setdefault(nid, 0)

        for nd in data.get("neurons", []):
            nid = nd["id"]
            if nid < len(net.neurons):
                n = net.neurons[nid]
                n.neuron_type = NeuronType(nd.get("type", "exc"))
                n.threshold = nd.get("threshold", 1.0)
                n.decay = nd.get("decay", 0.95)
                n.refractory = nd.get("refractory", 3)
                n.fire_count = nd.get("fire_count", 0)
                n.last_fire_time = nd.get("last_fire_time", -999)
                n.disclosed = nd.get("disclosed", False)
                n.disclosure_reason = nd.get("disclosure_reason", "")
                n.disclosure_label = nd.get("disclosure_label", "")
                n.disclosure_evidence = float(nd.get("disclosure_evidence", 0.0))
                n.share_priority = float(nd.get("share_priority", 0.0))
                n.inh_subtype = nd.get("inh_subtype", "pv")
                # 子网归属（向后兼容：旧文件无此键 → 空串=主网）
                n.subnet = str(nd.get("subnet", "") or "")
            else:
                n = Neuron(id=nid)
                n.neuron_type = NeuronType(nd.get("type", "exc"))
                n.threshold = nd.get("threshold", 1.0)
                n.decay = nd.get("decay", 0.95)
                n.refractory = nd.get("refractory", 3)
                n.fire_count = nd.get("fire_count", 0)
                n.last_fire_time = nd.get("last_fire_time", -999)
                n.disclosed = nd.get("disclosed", False)
                n.disclosure_reason = nd.get("disclosure_reason", "")
                n.disclosure_label = nd.get("disclosure_label", "")
                n.disclosure_evidence = float(nd.get("disclosure_evidence", 0.0))
                n.share_priority = float(nd.get("share_priority", 0.0))
                n.subnet = str(nd.get("subnet", "") or "")
                net.neurons.append(n)

        # 子网配置恢复（按子网隔离的静息契约，2026-12-31）。
        # 向后兼容：旧存档无这些键 → subnet_rest / subnet_ahp 保持空 dict。
        _sr = data.get("subnet_rest") or {}
        if isinstance(_sr, dict):
            net.subnet_rest = {str(k): str(v).strip().lower()
                               for k, v in _sr.items() if str(k)}
        _sa = data.get("subnet_ahp") or {}
        if isinstance(_sa, dict):
            _ahp_map = {}
            for k, v in _sa.items():
                try:
                    _ahp_map[str(k)] = max(0.0, float(v))
                except (TypeError, ValueError):
                    continue
            net.subnet_ahp = _ahp_map
        # 专用读出边允许目标（时钟读出边，2026-12-31）。向后兼容：旧存档无键 → 空 dict。
        _so = data.get("subnet_out_allow") or {}
        if isinstance(_so, dict):
            _allow_map = {}
            for k, v in _so.items():
                if not str(k):
                    continue
                try:
                    _ids = frozenset(int(x) for x in (v or []))
                except (TypeError, ValueError):
                    continue
                if _ids:
                    _allow_map[str(k)] = _ids
            net.subnet_out_allow = _allow_map
        # 采样即清零触发者（2026-12-31）。向后兼容：旧存档无键 → 空 dict。
        _sc = data.get("subnet_clear_on") or {}
        if isinstance(_sc, dict):
            _clear_map = {}
            for k, v in _sc.items():
                if not str(k):
                    continue
                try:
                    _ids = frozenset(int(x) for x in (v or []))
                except (TypeError, ValueError):
                    continue
                if _ids:
                    _clear_map[str(k)] = _ids
            net.subnet_clear_on = _clear_map
        # 跨拍暂存（tick → 待清零 id）：旧存档无键 → 空 dict。
        _cd = data.get("clear_due") or {}
        if isinstance(_cd, dict):
            _due = {}
            for k, v in _cd.items():
                try:
                    _t = int(k)
                    _ids = {int(x) for x in (v or [])}
                except (TypeError, ValueError):
                    continue
                if _ids:
                    _due[_t] = _ids
            net._clear_due = _due
        net._clear_map_cache = None
        net._persist_ids_cache = None

        # 神经元级旁表恢复（subnet / AHP / adapt，2026-12-31）：bin 的定长
        # 记录装不下这些字段，to_dict 把它们写进 meta 顶层 "neuron_meta"；
        # JSON 存档同样带此键（per-neuron "subnet" 键仍在，两种都认）。
        # 分两步（顺序要紧）：先恢复 subnet，再按 subnet_ahp 派生 ahp_u，
        # 最后才写旁表里的逐神经元显式 ahp_*（显式值优先于派生值）。
        # 向后兼容：旧存档无此键 → 全默认（等价现状）。
        _nm = data.get("neuron_meta") or {}
        _nm_entries = []
        if isinstance(_nm, dict) and _nm:
            _sub_changed = False
            for _k, _mv in _nm.items():
                try:
                    _nid = int(_k)
                except (TypeError, ValueError):
                    continue
                if not isinstance(_mv, dict) or _nid < 0 or _nid >= len(net.neurons):
                    continue
                _n = net.neurons[_nid]
                if _n.id != _nid:   # 空洞/错位：宁可跳过也不写错神经元
                    continue
                _s = _mv.get("subnet")
                if _s is not None and str(_s) != _n.subnet:
                    _n.subnet = str(_s)
                    _sub_changed = True
                _nm_entries.append((_n, _mv))
            if _sub_changed:
                net._persist_ids_cache = None
        if net.subnet_ahp:
            # 子网级 AHP 覆写（逐个设 neu.ahp_u）。_apply_ahp 尊重 subnet_ahp，
            # 故 SNN.load / load_snn 末尾的 set_ahp(全局值) 不会把子网值盖回全局。
            net._apply_ahp()
        for _n, _mv in _nm_entries:
            # 逐字段容错：一个坏字段不拖累同条目的其它字段
            try:
                if "ahp_u" in _mv:
                    _n.ahp_u = max(0.0, float(_mv["ahp_u"]))
            except (TypeError, ValueError):
                pass
            try:
                if "ahp_tau" in _mv:
                    _n.ahp_tau = max(1, int(_mv["ahp_tau"]))
            except (TypeError, ValueError):
                pass
            try:
                if "ahp_max" in _mv:
                    _n.ahp_max = max(0.0, float(_mv["ahp_max"]))
            except (TypeError, ValueError):
                pass
            try:
                if "adapt" in _mv:
                    _n.adapt = float(_mv["adapt"])
            except (TypeError, ValueError):
                pass

        for ed in data.get("edges", []):
            # 向后兼容：旧文件用 delay 键，新文件用 step 键
            _step = ed.get("step", ed.get("delay", 1))
            _prov = ed.get("provenance", "native")
            _ewc = float(ed.get("ewc", 0.0))
            net.connect(ed["source"], ed["target"],
                       weight=ed["weight"], step=_step,
                       provenance=_prov, ewc=_ewc)
            # 恢复内禀可塑性参考（BCM 元可塑性，阶段 1）。
            # 向后兼容：旧文件无这些键时保持默认 0（从零开始积累）。
            _fc = net.out_edges[ed["source"]][ed["target"]]
            _fc.fire_rate_ema = float(ed.get("fire_rate_ema", 0.0))
            _fc.theta_ref = float(ed.get("theta_ref", 0.0))
            _fc.tau_ref = int(ed.get("tau_ref", _fc.tau_ref))
            # tau_cold_ref 向后兼容：旧文件无此键时用默认（冷遗忘时间尺度）
            _fc.tau_cold_ref = int(ed.get("tau_cold_ref", _fc.tau_cold_ref))
            # 受体亚型（Phase 4）：向后兼容，旧文件无此键时保持默认 none
            _fc.receptor_type = ed.get("receptor_type", "none")
            # 记忆梯度（Phase 5）：向后兼容，旧文件无此键时保持默认 0（fLTP）
            _fc.memory_stage = int(ed.get("memory_stage", 0))
        # 恢复 EWC 重要性（此前未持久化，重启/恢复即清零）
        if "ewc_importance" in data:
            net.load_ewc_importance(data.get("ewc_importance", {}))
        # 恢复 EWC 固化参数(向后兼容: 旧文件无这些键用默认)
        net.ewc_alpha = float(data.get("ewc_alpha", net.ewc_alpha))
        net.ewc_importance_decay = float(
            data.get("ewc_importance_decay", net.ewc_importance_decay))
        # STP 短时程可塑性参数恢复（向后兼容：旧文件无此键用默认）后
        # 同步到所有边（from_dict 恢复的边需与 SNN 参数一致）
        net.stp_u_dep = float(data.get("stp_u_dep", net.stp_u_dep))
        net.stp_u_fac = float(data.get("stp_u_fac", net.stp_u_fac))
        net.stp_max_dep = float(data.get("stp_max_dep", net.stp_max_dep))
        net.stp_max_fac = float(data.get("stp_max_fac", net.stp_max_fac))
        net.stp_tau_dep = int(data.get("stp_tau_dep", net.stp_tau_dep))
        net.stp_tau_fac = int(data.get("stp_tau_fac", net.stp_tau_fac))
        net._sync_stp_params_to_edges()
        net.ewc_importance_cap = float(
            data.get("ewc_importance_cap", net.ewc_importance_cap))
        net.ewc_adaptive = bool(data.get("ewc_adaptive", net.ewc_adaptive))
        net.ewc_alpha_hi = float(data.get("ewc_alpha_hi", net.ewc_alpha_hi))
        net.ewc_alpha_lo = float(data.get("ewc_alpha_lo", net.ewc_alpha_lo))
        net.ewc_decay_slow = float(data.get("ewc_decay_slow", net.ewc_decay_slow))
        net.ewc_decay_fast = float(data.get("ewc_decay_fast", net.ewc_decay_fast))
        # 探索元参数(向后兼容: 旧文件无这些键用默认)
        net.exploration_decay = float(
            data.get("exploration_decay", net.exploration_decay))
        net.exploration_boost = float(
            data.get("exploration_boost", net.exploration_boost))
        net.exploration_floor = float(
            data.get("exploration_floor", net.exploration_floor))
        net.exploration_ceil = float(
            data.get("exploration_ceil", net.exploration_ceil))
        net.exploration_adaptive = bool(
            data.get("exploration_adaptive", net.exploration_adaptive))
        net.exploration_floor_hi = float(
            data.get("exploration_floor_hi", net.exploration_floor_hi))
        net.exploration_floor_lo = float(
            data.get("exploration_floor_lo", net.exploration_floor_lo))
        net.exploration_decay_hi = float(
            data.get("exploration_decay_hi", net.exploration_decay_hi))
        net.exploration_decay_lo = float(
            data.get("exploration_decay_lo", net.exploration_decay_lo))
        net.exploration_boost_hi = float(
            data.get("exploration_boost_hi", net.exploration_boost_hi))
        net.exploration_boost_lo = float(
            data.get("exploration_boost_lo", net.exploration_boost_lo))
        # Hebbian 内源退火参数(向后兼容: 旧文件无这些键用默认)
        net.hebbian_annealing = bool(
            data.get("hebbian_annealing", net.hebbian_annealing))
        net.hebbian_anneal_lo = float(
            data.get("hebbian_anneal_lo", net.hebbian_anneal_lo))
        net.hebbian_anneal_hi = float(
            data.get("hebbian_anneal_hi", net.hebbian_anneal_hi))
        net._hebbian_autonomy = float(
            data.get("hebbian_autonomy", net._hebbian_autonomy))
        net._bit_groups_from_dict(data.get("bit_groups") or {})
        # 持久雪崩日志恢复（向后兼容：旧存档无此键 → 默认空列表，不抛）
        net._sustained_fire_log_from_dict(data.get("sustained_fire_log") or [])
        return net

    def save(self, path: str, force_json: bool = False) -> bool:
        """保存到 JSON 文件（原子写，防写中断/并发写损坏）。

        2026-12-21 修复：原实现直接 `open(path, "w")` 覆盖写，两个风险——
        ① 写中断（kill/磁盘满/断电）留下截断文件；② 并发写（多个进程同时
        open 同一文件）交错覆盖，实测曾把 12.6MB 网络损坏成 2.9MB。

        现改为 写临时文件 → fsync → os.replace 原子替换。POSIX 下 os.replace
        是原子操作：任何时刻目标文件要么是完整的旧版、要么是完整的新版，
        永不出现截断或半写状态。临时文件与目标同目录（保证同文件系统）。

        2026-12-28 二进制存档（阶段 1）：环境变量 BRAIN_SNN_BIN 分档灰度——
          ""     纯 JSON（默认，零回归）
          "read" 读优先 .bin（缺失/损坏回退 JSON），仍只写 JSON
          "rw"   读优先 .bin，写 JSON + 写 .bin 镜像（过渡期，双保险）
          "write" 读优先 .bin，只写 .bin（JSON 不再更新）

        2026-12-28（阶段 2 收尾）"write" 模式改为**周期 JSON 快照**：
        每 BRAIN_SNN_JSON_INTERVAL 秒（默认 600）或 force_json=True（关机钩子）
        仍写一次 JSON。原因：宿主机运维脚本（snn_health / snn_structural_guard /
        snn_drift_guard）与人读的都是 JSON，完全不写会让它们看到过期拓扑；
        而请求路径上每次存盘写 42MB JSON 要 400~500ms。
        """
        import json
        import os
        import tempfile
        import time
        _mode = os.environ.get("BRAIN_SNN_BIN", "").strip().lower()
        _write_json = _mode != "write"
        if not _write_json:
            # 周期 JSON 快照（write 模式）
            try:
                _iv = float(os.environ.get("BRAIN_SNN_JSON_INTERVAL", "600") or 600)
            except Exception:
                _iv = 600.0
            _now = time.time()
            if force_json or (_now - float(getattr(self, "_last_json_dump", 0.0))) >= _iv:
                _write_json = True
        _write_bin = _mode in ("rw", "write")
        _data = None
        try:
            if _write_json:
                self._last_json_dump = time.time()
                directory = os.path.dirname(os.path.abspath(path)) or "."
                os.makedirs(directory, exist_ok=True)
                # 同目录临时文件 + 唯一后缀（pid+随机），避免并发互相覆盖临时文件
                fd, tmp_path = tempfile.mkstemp(
                    prefix=".snn_net_", suffix=".tmp", dir=directory
                )
                try:
                    # 2026-12-28：json.dump(..., indent=2) 流式写实测 1923ms/62.6MB，
                    # 改为 dumps(紧凑分隔符) + 单次 write 仅 375ms/41.4MB
                    # （indent 让体积膨胀 1/3 且退化成大量小 write）。格式不变，
                    # from_dict 读取路径零改动。
                    _data = self.to_dict()
                    _blob = json.dumps(_data, ensure_ascii=False,
                                       separators=(",", ":"))
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(_blob)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, path)  # 原子替换
                except Exception:
                    # 临时文件残留时清理，不中断
                    try:
                        if os.path.exists(tmp_path):
                            os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
            if _write_bin:
                # 二进制存档（阶段 2）：优先走 mmap 原地增量写——只写变了的记录
                # （340 条边 0.7ms + 全量比对 87ms），整体重写则要 199ms + to_dict 82ms。
                # 预留槽用尽 / 字符串池缺项 / 任何异常 → 回退整体重写（并扩容）。
                try:
                    from services.brain import netbin as _netbin
                    from services.brain import netstore as _netstore
                    _bp = _netbin.bin_path_for(path)
                    _ok = False
                    # JSON 刚由 _data 写出时，bin 也用同一份 _data 整体写：
                    # 增量同步读的是「活」的 SNN（后台线程还在 tick），meta 里的
                    # time / ewc_importance / sustained_fire_log 会和 JSON 差几个
                    # tick。周期快照（10 分钟一次）和关机时多花 ~200ms，换 JSON
                    # 与 bin 逐字节一致（可对账、可回滚）。
                    if _data is None:
                        try:
                            _st = self._get_netstore(_bp)
                            if _st is not None:
                                _netstore.sync_from_snn(_st, self)
                                self._netstore_sig = self._file_sig(_bp)
                                _ok = True
                                # 墓碑占比 >30% → 自动压实（丢墓碑 + 按 1.2 倍扩容）
                                try:
                                    if _netstore.should_compact(_st):
                                        _n = _st.edge_count
                                        _r = len(_st._free or []) / _n if _n else 0.0
                                        self._drop_netstore()
                                        _netstore.compact(_bp)
                                        self._netstore_sig = self._file_sig(_bp)
                                        import logging as _lg
                                        _lg.getLogger(__name__).info(
                                            "snn: 自动压实（墓碑 %d/%d = %.1f%%）",
                                            int(_r * _n), _n, _r * 100.0)
                                except Exception as _e:
                                    import logging as _lg
                                    _lg.getLogger(__name__).warning(
                                        "snn: 自动压实失败 (%s)", _e)
                        except Exception as _e:
                            import logging as _lg
                            _lg.getLogger(__name__).warning(
                                "snn: 增量写失败，改整体重写 (%s)", _e)
                            self._drop_netstore()
                    if not _ok:
                        if _data is None:
                            _data = self.to_dict()
                        self._drop_netstore()
                        try:
                            _seq = int(_netbin.inspect(_bp)["seq"]) + 1
                        except Exception:
                            _seq = int(getattr(self, "_bin_seq", 0)) + 1
                        self._bin_seq = _seq
                        # meta 区预留按当前 meta 体积的一半给（至少 256KB）：
                        # meta（ewc_importance / sustained_fire_log …）只增不减，
                        # 预留用尽就靠下一次整体重写扩容，给 50% 可让重写频率
                        # 随 meta 增长按几何级数衰减。
                        try:
                            _mr = max(262144, int(_netbin.inspect(_bp)["meta_len"] * 0.5))
                        except Exception:
                            _mr = 262144
                        _netbin.write_bin(_bp, _data, seq=_seq,
                                          edge_headroom=16384, neuron_headroom=2048,
                                          meta_reserve=_mr)
                        self._netstore_sig = self._file_sig(_bp)
                except Exception as _e:
                    # 过渡期（rw）下 JSON 已落盘，bin 失败不阻断；write 模式必须报错
                    import logging as _lg
                    _lg.getLogger(__name__).warning(
                        "snn: bin save failed (%s)", _e)
                    if _mode == "write":
                        return False
            return True
        except Exception:
            return False

    # ── 二进制存档句柄缓存（阶段 2）──

    @staticmethod
    def _file_sig(p: str):
        import os
        try:
            s = os.stat(p)
            return (s.st_ino, s.st_mtime_ns, s.st_size)
        except OSError:
            return None

    def _get_netstore(self, bin_path: str):
        """返回可复用的 NetStore（缓存 mmap）；文件缺失返回 None。"""
        sig = self._file_sig(bin_path)
        if sig is None:
            self._drop_netstore()
            return None
        st = getattr(self, "_netstore", None)
        if st is not None and getattr(self, "_netstore_sig", None) == sig:
            return st
        self._drop_netstore()
        from services.brain import netstore as _netstore
        st = _netstore.NetStore(bin_path, rw=True)
        self._netstore = st
        self._netstore_sig = sig
        return st

    def _drop_netstore(self) -> None:
        st = getattr(self, "_netstore", None)
        if st is not None:
            try:
                st.close(flush=False)
            except Exception:
                pass
        self._netstore = None
        self._netstore_sig = None

    def _ensure_inhibitory_connected(self) -> int:
        """幂等修复：确保抑制神经元有入边（能放电）。

        根因：核心区抑制神经元 28-31 只有抑制性出边（w=-0.3），
        但入边恒为 0 → 永不放电 → 提供零抑制，兴奋:抑制失衡恶化
        （生产实测 558:1，抑制 fire_count 全 0）。

        修复：从兴奋隐藏层(16-27)按需接入边到抑制神经元，使其能
        被激活并抑制输出层，恢复竞争性稳态。幂等——已接入边不重复加。

        Returns:
            新接的入边数
        """
        added = 0
        # 核心区抑制神经元 28-31
        core_inhib = [nid for nid in range(28, 32) if nid < self.num_neurons]
        # persist 子网（P）不得有指向非本子网的出边（隔离约束）→ 不从 P 接线
        P = self._persist_ids()
        for inh in core_inhib:
            if self.in_edges.get(inh):
                continue  # 已有入边，跳过
            # 从兴奋隐藏层 16-27 接入（权重 1.2 > 阈值 1.0，能激活）
            for hid in range(16, 28):
                if hid >= self.num_neurons:
                    break
                if P and hid in P:
                    continue  # 隔离约束：不给 P 内神经元加指向主网的出边
                if self.neurons[hid].neuron_type == NeuronType.EXCITATORY:
                    # 稀疏接线：每 2 个兴奋连 1 个抑制，避免过度抑制
                    if hid % 2 == inh % 2:
                        self.connect(hid, inh, weight=1.2, step=1)
                        added += 1
        if added:
            print("snn: inhibitory inputs repaired (%d edges to %s)" %
                  (added, [i for i in core_inhib if self.in_edges.get(i)]))
        return added

    @classmethod
    def load(cls, path: str) -> Optional["SNN"]:
        """从 JSON 文件加载。"""
        import json
        import os
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            net = cls.from_dict(data)
            # 迁移：抑制神经元接入边修复（旧网络 28-31 入边为 0，永不放电）
            net._ensure_inhibitory_connected()
            # 2026-12-31：把 env 级 AHP 参数推到加载出来的神经元上（默认 0=关）
            net.set_ahp(net.ahp_u, net.ahp_tau, net.ahp_max)
            return net
        except Exception as e:
            print("snn: load failed (%s), creating default" % e)
            return None

    # ── 默认拓扑 ────────────────────────────────────────────

    @classmethod
    def create_default(cls, seed: int = 7) -> "SNN":
        random.seed(seed)
        """创建 Brain AI 默认拓扑(v2)。

        三层结构:
        - 输入层 (0-15): 信号类型 0-10 + 紧急度高 11 + 金额分桶 12-14 + 有详情 15
        - 隐藏层 (16-31): 计算模式 16-27 + 抑制调节 28-31
        - 输出层 (32-37): 6 种决策类型(ID 保持不变,兼容既有映射)

        设计原则:
        - 信号类型与 payload 特征(金额/详情)共同编码输入,
          使同类型信号可按 payload 区分
          (如 approval_pending 小额 -> flag / 大额 -> escalate)
        - 隐藏层做交叉关联;抑制层抑制误触发的决策输出
        """
        net = cls(num_neurons=40)

        input_types = [
            ("expense", 0),             # 0
            ("approval_pending", 1),    # 1
            ("threshold_breach", 2),   # 2
            ("user_request", 3),        # 3
            ("cron_alert", 4),          # 4
            ("external_event", 5),      # 5 (含 plugin_event)
            ("error", 6),               # 6
            ("query", 7),               # 7
            ("chitchat", 8),            # 8
            ("system", 9),              # 9
            ("noise", 10),              # 10
            ("urgency_high", 11),       # 紧急度 >= 70
            ("amount_low", 12),         # 金额 <= 1000
            ("amount_medium", 13),      # 1000 < 金额 <= 100000
            ("amount_high", 14),        # 金额 > 100000
            ("has_detail", 15),         # payload 含描述/标题/文本等详情字段
            ("ap_low_marker", 38),      # approval_pending + 低紧急度(<40)
            ("user_action_marker", 39), # user_request + 动作关键词
        ]
        for name, nid in input_types:
            net.add_neuron(nid, NeuronType.INPUT, threshold=0.5)

        # 隐藏层:计算(16-27) + 抑制(28-31)
        # 多输入隐藏神经元用高阈值(1.5)实现 AND 逻辑,单输入用低阈值(0.8)
        multi_input_threshold = 1.5  # 需要至少2个输入(0.9+0.9=1.8)才触发
        single_input_threshold = 0.8  # 单个输入(0.9)即可触发
        multi_input_ids = {16, 17, 18, 19, 20, 21, 26, 27}  # 有2+ structured inputs
        single_input_ids = {22, 23, 24, 25}  # 只有1 structured input
        for nid in range(16, 28):
            th = multi_input_threshold if nid in multi_input_ids else single_input_threshold
            net.add_neuron(nid, NeuronType.EXCITATORY, threshold=th)
        for nid in range(28, 32):
            net.add_neuron(nid, NeuronType.INHIBITORY, threshold=1.0)

        # 输出层:决策类型
        output_types = [
            ("auto_approve", 32),
            ("reject", 33),
            ("escalate", 34),
            ("flag", 35),
            ("no_action", 36),
            ("chat", 37),
        ]
        for name, nid in output_types:
            net.add_neuron(nid, NeuronType.OUTPUT, threshold=1.0)

        # 结构化隐藏层:每个神经元专检一个 (signal_type, amount_bucket) 组合
        # 这样只有匹配的隐藏神经元才放电,提供组合特征选择性
        # H16: expense + low    → 32 (auto_approve)
        # H17: expense + medium → 34 (escalate)
        # H18: expense + high   → 34 (escalate)
        # H19: ap + low         → 35 (flag)
        # H20: ap + medium      → 34 (escalate)
        # H21: ap + high        → 34 (escalate)
        # H22: user_request     → 37 (chat)
        # H23: error            → 35 (flag)
        # H24: query            → 36 (no_action)
        # H25: chitchat         → 37 (chat)
        # H26: threshold_breach + high → 34 (escalate)
        # H27: system           → 36 (no_action)
        # 注:noise 无专用计算神经元--NOISE intent 下 SNN 已禁用(compute_budget)
        structured = [
            # (hid_id, [input_ids], [output_ids], out_weight)
            # out_weight > output threshold (1.0) to ensure single hidden neuron can activate output
            (16, [0, 12], [32], 1.5),         # expense + low → auto_approve
            (17, [0, 13], [34], 2.0),         # expense + medium → escalate
            (18, [0, 14], [34], 1.5),         # expense + high → escalate
            (19, [1, 12], [35], 1.5),         # ap + low → flag
            (20, [1, 13], [34], 1.5),         # ap + medium → escalate
            (21, [1, 14], [34], 1.5),         # ap + high → escalate
            (22, [3], [37], 1.5),             # user_request → chat
            (23, [6], [35], 1.5),             # error → flag
            (24, [7], [36], 1.5),             # query → no_action
            (25, [8], [37], 1.5),             # chitchat → chat
            (26, [2, 14], [34], 1.5),         # threshold_breach + high → escalate
            (27, [9], [36], 1.5),             # system → no_action
        ]
        for hid_id, inputs, outputs, w in structured:
            for inp_id in inputs:
                net.connect(inp_id, hid_id, weight=0.9, step=1)
            for out_id in outputs:
                net.connect(hid_id, out_id, weight=w, step=1)

        # ── 补充缺失输入神经元出边 ────────────────────────────
        # 高紧急度(11)放大 escalate 路径(与信号类型 AND 组合,阈值仍保持选择性)
        _escalate_hidden = {17, 18, 20, 21, 26}
        for inp_id in (4, 5, 11):
            for hid_id in sorted(_escalate_hidden):
                net.connect(inp_id, hid_id, weight=0.9, step=1)

        # ── v3 消歧标记路由 ───────────────────────────────────
        # 38 (ap_low_marker): ap+低紧急度 → auto_approve,抑制 flag 误触
        net.connect(38, 32, weight=1.5, step=1)
        net.connect(38, 19, weight=-0.6, step=1)
        # 39 (user_action_marker): user_request 带动作关键词 → escalate
        net.connect(39, 17, weight=0.9, step=1)
        net.connect(3, 17, weight=0.9, step=1)
        # H19 阈值提升到 1.8(需 1+12 双输入 1.8 才 flag,38 抑制时 1.8-0.6=1.2 不触发)
        net.neurons[19].threshold = 1.8
        # ap 低紧急度直连 auto_approve 辅助路径
        net.connect(1, 32, weight=0.6, step=1)
        net.connect(12, 32, weight=0.6, step=1)
        # threshold_breach + 低紧急度 → auto_approve
        net.connect(2, 32, weight=1.5, step=1)

        # 无随机补充连接--避免非选择性激活

        # 抑制层 -> 输出层(抑制性)
        for inh_id in range(28, 32):
            for out_id in range(32, 38):
                if random.random() < 0.3:
                    net.connect(inh_id, out_id, weight=-0.3, step=1)

        # 修复：抑制神经元 28-31 需有入边才能放电（否则提供零抑制）。
        # 与 load 迁移一致——新网络从一开始就接通抑制通路。
        net._ensure_inhibitory_connected()

        return net

    def print_structure(self):
        """打印网络结构"""
        print(f"SNN: {self.num_neurons} neurons, time={self.time}")
        print(f"Edges: {sum(len(v) for v in self.out_edges.values())}")
        for n in self.neurons:
            if n.is_firing:
                print(f"  [{n.id}] FIRING {n.neuron_type.value} "
                      f"mem={n.membrane:.3f} fires={n.fire_count}")
            elif n.membrane > 0.01:
                print(f"  [{n.id}] active {n.neuron_type.value} "
                      f"mem={n.membrane:.3f} fires={n.fire_count}")

    def print_connections(self):
        """打印所有连接"""
        print(f"Connections ({sum(len(v) for v in self.out_edges.values())} edges):")
        for src in sorted(self.out_edges.keys()):
            for tgt in sorted(self.out_edges[src].keys()):
                c = self.out_edges[src][tgt]
                print(f"  {src} -> {tgt}  w={c.weight:.3f}  step={c.step}")

    def stats(self) -> dict:
        """统计信息"""
        edge_count = sum(len(v) for v in self.out_edges.values())
        type_counts = {}
        for n in self.neurons:
            t = n.neuron_type.value
            type_counts[t] = type_counts.get(t, 0) + 1
        total_fires = sum(n.fire_count for n in self.neurons)
        active_edges = sum(
            1 for src in self.out_edges
            for c in self.out_edges[src].values()
            if c.weight > 0.1
        )
        return {
            "num_neurons": self.num_neurons,
            "num_edges": edge_count,
            "active_edges": active_edges,
            "total_fires": total_fires,
            "time": self.time,
            "neuron_types": type_counts,
            "eta_plus": self.eta_plus,
            "eta_minus": self.eta_minus,
            "weight_decay": self.weight_decay,
            "max_weight": self.max_weight,
            # 固化度:EWC 重要性均值(已有知识被锁定的程度, 0~10)
            "ewc_mean": (sum(self._ewc_importance.values()) / len(self._ewc_importance)) if self._ewc_importance else 0.0,
            "ewc_count": len(self._ewc_importance),
        }
