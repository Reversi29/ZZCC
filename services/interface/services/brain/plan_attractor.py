"""Plan Attractor：把"说话计划"工作记忆内化为 SNN 神经回路。

用户 2026-12-01 洞察：显示层的 plan buffer 不是 Python 对象，
而是 SNN 自己内在的神经回路。类比前额叶 PFC 的持续活动——
工作记忆本来就是回路，不是数据结构。

## 神经语义映射（显示层 → 回路）

| 显示层逻辑     | 神经实现                                    | 神经元布局       |
|---------------|--------------------------------------------|-----------------|
| 计划单元       | 双神经元持久吸引子环（A→B→A, step=2）        | 240+, 每槽 2 神经元 |
| 已提交(只读)   | 维持驱动接管 + 覆写抑制（commit 锁）          | commit 神经元    |
| 未提交(可写)   | 无维持驱动，可被下一写入覆写                   | —               |
| 提交推进       | shift 神经元驱动激活转移到下一槽               | shift 神经元     |
| 回滚           | 检查点槽的群体态快照（保留前一槽活性）          | 检查点神经元      |
| 停顿           | 不应期内的无放电间隙（速率编码的自然停顿）       | 槽内 refractory  |

## 动力学（已验证，/tmp/plan_proto.py + plan_proto2.py）

- 双神经元环（step=2 双向）稳定自持放电 ≥40 步 → 持久工作记忆
- shift 驱动能转移激活到下一槽
- commit = 维持驱动接管（slot 持续放电）+ 覆写抑制（不接受覆写），
  而非抑制 slot 本身（不杀死工作记忆）
- 无 commit 时覆写能打断（对照实验）

## 设计约束

- 神经元 ID：22234+（2026-12-26 迁移：原 240+ 与概念槽 220-271 完全重叠，
  把 math_mul/math_sqrt/math_div/math_sub 等 35 个概念槽改写成 EXCITATORY
  阈值 1.0，并让「净化」逻辑删掉 1033 条外部入边）
- 固化：所有回路连接 ewc=1.0（高保护，防修剪/漂移打穿）
- 与 development/homeostatic 分离：动态区 40-199 的增殖/修剪
  不触碰 plan 区（回路自持，不依赖外部驱动重建）
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

from services.brain.snn import SNN, NeuronType

logger = logging.getLogger(__name__)

# ── 神经元布局（22234+，独占领地，见 id_zones.py）──────────────
# 2026-12-26 迁移：原 _PLAN_BASE=240 与概念槽 220-271 完全重叠，把
# math_mul/math_sqrt/math_div/math_sub 等 35 个概念槽改写成 EXCITATORY
# 阈值 1.0，并让 _ensure_network 的「净化」循环删掉 1033 条 src<240→tgt≥240
# 的边（含概念槽自身的入边）。现改用空闲段 22234-22269，全部常量由
# _PLAN_BASE + 偏移 推导，杜绝再次漂移。
_PLAN_BASE = 22234               # plan slot 吸引子环起点（每槽 2 神经元: A,B）
_PLAN_SLOTS = 8                  # 计划槽位数（默认 8，可扩容）
_SHIFT_NEURON = _PLAN_BASE + 16  # shift 驱动（推进指针）
_COMMIT_NEURON = _PLAN_BASE + 17  # commit 驱动（锁定当前槽）
_RESET_NEURON = _PLAN_BASE + 18  # reset 驱动（清空所有槽）
_CHECKPOINT_BASE = _PLAN_BASE + 20  # 检查点槽（回滚快照载体）
_WRITE_GATE_BASE = _PLAN_BASE + 28  # 写入 gate（每槽 1 个，覆写入口）
# 领地上界（独占，不含）：_PLAN_BASE + 28 + 8 = 22270
_PLAN_END = _PLAN_BASE + 36

# ── gate 布局 ──────────────────────────────────────────────
# 每个槽配一个独立写入 gate：外部写入 → gate → 环A。
# commit 锁抑制 gate（而非抑制环成员 A/B），保持吸引子环完整。
# 这是 v2 修正：v1 把 commit 抑制边连到环成员 B，破坏了 A→B→A 环。
def _gate_for_slot(k: int) -> int:
    return _WRITE_GATE_BASE + k

# ── 回路参数 ────────────────────────────────────────────────
_RING_WEIGHT = 1.0               # 吸引子环权重
_RING_STEP = 2                   # 环传播步长（双向，总 4 > refractory 3）
_SLOT_THRESHOLD = 1.0            # 槽神经元阈值
_COMMIT_MAINTAIN_WEIGHT = 0.8    # commit→slot 维持驱动
_COMMIT_SUPPRESS_WEIGHT = -1.5   # commit→写入 gate 抑制（锁覆写）
_GATE_WEIGHT = 1.0               # 写入 gate→环A 权重
_SHIFT_ACTIVATE_WEIGHT = 1.5     # shift→下一槽激活
_SHIFT_SUPPRESS_WEIGHT = -2.0    # shift→当前槽抑制
_RESET_SUPPRESS_WEIGHT = -2.0    # reset→所有槽抑制
_CHECKPOINT_WEIGHT = 0.6         # 检查点→回滚激活
_EWC = 1.0                        # 固化保护（防修剪打穿）


class PlanAttractor:
    """把说话计划工作记忆作为 SNN 回路运行。

    不直接操纵 Python 数组，所有"计划"状态都由真实神经元放电承载。
    外部只提供：写入（activate）、推进（shift）、锁定（commit）、回滚（rollback）。
    """

    def __init__(self, snn: SNN):
        self.snn = snn
        self._ensure_network()

    # ── 网络构建 ────────────────────────────────────────────

    def _ensure_network(self) -> None:
        """确保 plan attractor 回路存在（幂等，可重复调用）。

        同时净化：移除任何意外连进 plan 区（≥240）的外部边。
        plan 区是自持工作记忆回路，只接受显式 activate/shift/commit
        操作注入，不应被动态区(40-199)的突触发生/丰度调控随机驱动
        （那会污染工作记忆内容）。
        """
        snn = self.snn
        # 净化：外部(源<PLAN_BASE) → plan 目标([PLAN_BASE, PLAN_END)) 的边全部断开
        # 但保留：shift/commit/reset 驱动 → plan 槽（这些是 plan 区内部）
        #
        # 2026-12-26 修：原条件是 `tgt >= _PLAN_BASE`，会误删所有 ≥PLAN_BASE
        # 的目标——包括 output 区 7000+（当时删掉 792 条 body→output 边，
        # 合计丢 1033 条）。必须限定在 plan 区自己的 [base, base+span) 内。
        for src in list(snn.out_edges.keys()):
            if src >= _PLAN_BASE:
                continue  # plan 区自身边不动
            for tgt in list(snn.out_edges.get(src, {}).keys()):
                if _PLAN_BASE <= tgt < _PLAN_END:
                    snn.disconnect(src, tgt)
        # 槽位环：每槽 2 神经元 (base+2k, base+2k+1)
        for k in range(_PLAN_SLOTS):
            a = _PLAN_BASE + 2 * k
            b = _PLAN_BASE + 2 * k + 1
            self._ensure_ring(a, b)
        # 写入 gate：每槽 1 个（覆写入口，commit 锁抑制之）
        for k in range(_PLAN_SLOTS):
            self._ensure_driver(_gate_for_slot(k))
            # gate → 环A
            g = _gate_for_slot(k)
            a = _PLAN_BASE + 2 * k
            if self.snn.out_edges.get(g, {}).get(a) is None:
                self.snn.connect(g, a, weight=_GATE_WEIGHT, step=1, ewc=_EWC)
        # shift 驱动
        self._ensure_driver(_SHIFT_NEURON)
        # commit 驱动
        self._ensure_driver(_COMMIT_NEURON)
        # reset 驱动
        self._ensure_driver(_RESET_NEURON)
        # 检查点槽
        for k in range(_PLAN_SLOTS):
            self._ensure_driver(_CHECKPOINT_BASE + k)
        self._connect_drivers()

    def _ensure_ring(self, a: int, b: int) -> None:
        """确保双神经元吸引子环存在（A→B→A）。"""
        snn = self.snn
        snn.add_neuron(a, NeuronType.EXCITATORY, threshold=_SLOT_THRESHOLD)
        snn.add_neuron(b, NeuronType.EXCITATORY, threshold=_SLOT_THRESHOLD)
        if snn.out_edges.get(a, {}).get(b) is None:
            snn.connect(a, b, weight=_RING_WEIGHT, step=_RING_STEP, ewc=_EWC)
        if snn.out_edges.get(b, {}).get(a) is None:
            snn.connect(b, a, weight=_RING_WEIGHT, step=_RING_STEP, ewc=_EWC)

    def _ensure_driver(self, nid: int) -> None:
        """确保驱动神经元存在（阈值 1.0）。"""
        self.snn.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.0)

    def _connect_drivers(self) -> None:
        """建立 shift/commit/reset 与槽位的驱动连接。"""
        snn = self.snn
        for k in range(_PLAN_SLOTS):
            a = _PLAN_BASE + 2 * k
            b = _PLAN_BASE + 2 * k + 1
            # shift → 当前槽抑制 + 下一槽激活（推进指针）
            if k < _PLAN_SLOTS - 1:
                next_a = _PLAN_BASE + 2 * (k + 1)
                next_b = _PLAN_BASE + 2 * (k + 1) + 1
                if snn.out_edges.get(_SHIFT_NEURON, {}).get(a) is None:
                    snn.connect(_SHIFT_NEURON, a, weight=_SHIFT_SUPPRESS_WEIGHT,
                                step=1, ewc=_EWC)
                if snn.out_edges.get(_SHIFT_NEURON, {}).get(next_a) is None:
                    snn.connect(_SHIFT_NEURON, next_a, weight=_SHIFT_ACTIVATE_WEIGHT,
                                step=1, ewc=_EWC)
            # commit → 当前槽维持驱动 + 写入 gate 抑制（锁覆写）
            # 覆写 = 外部经写入 gate 尝试覆写当前槽，commit 锁抑制 gate，
            # 而非抑制环成员 A/B——保持吸引子环完整（v2 修正）。
            if snn.out_edges.get(_COMMIT_NEURON, {}).get(a) is None:
                snn.connect(_COMMIT_NEURON, a, weight=_COMMIT_MAINTAIN_WEIGHT,
                            step=1, ewc=_EWC)
            g = _gate_for_slot(k)
            if snn.out_edges.get(_COMMIT_NEURON, {}).get(g) is None:
                snn.connect(_COMMIT_NEURON, g, weight=_COMMIT_SUPPRESS_WEIGHT,
                            step=1, ewc=_EWC)
            # reset → 所有槽抑制
            if snn.out_edges.get(_RESET_NEURON, {}).get(a) is None:
                snn.connect(_RESET_NEURON, a, weight=_RESET_SUPPRESS_WEIGHT,
                            step=1, ewc=_EWC)
            if snn.out_edges.get(_RESET_NEURON, {}).get(b) is None:
                snn.connect(_RESET_NEURON, b, weight=_RESET_SUPPRESS_WEIGHT,
                            step=1, ewc=_EWC)
            # 检查点 → 槽（回滚激活）
            cp = _CHECKPOINT_BASE + k
            if snn.out_edges.get(cp, {}).get(a) is None:
                snn.connect(cp, a, weight=_CHECKPOINT_WEIGHT, step=1, ewc=_EWC)

    # ── 操作 API ────────────────────────────────────────────

    def activate(self, slot: int, strength: float = 1.5) -> bool:
        """写入计划单元到指定槽（未提交，可被覆写）。

        经写入 gate 进入：commit 锁可抑制 gate 锁住覆写。
        """
        if not (0 <= slot < _PLAN_SLOTS):
            return False
        g = _gate_for_slot(slot)
        self.snn.inject_input(g, strength)
        return True

    def shift(self, strength: float = 2.0) -> bool:
        """推进指针：当前激活槽 → 下一槽（抑制当前，激活下一）。"""
        self.snn.inject_input(_SHIFT_NEURON, strength)
        return True

    def commit(self, strength: float = 2.0) -> bool:
        """锁定当前槽（commit 锁：维持驱动接管，不可覆写）。"""
        self.snn.inject_input(_COMMIT_NEURON, strength)
        return True

    def reset(self, strength: float = 2.0) -> bool:
        """清空所有槽（reset 驱动抑制全部）。"""
        self.snn.inject_input(_RESET_NEURON, strength)
        return True

    def checkpoint(self, slot: int, strength: float = 1.5) -> bool:
        """写入检查点快照（回滚载体）。"""
        if not (0 <= slot < _PLAN_SLOTS):
            return False
        cp = _CHECKPOINT_BASE + slot
        self.snn.inject_input(cp, strength)
        return True

    def rollback(self, slot: int, strength: float = 1.5) -> bool:
        """回滚到检查点：经写入 gate 抑制当前槽 + 激活检查点槽。"""
        if not (0 <= slot < _PLAN_SLOTS):
            return False
        g = _gate_for_slot(slot)
        cp = _CHECKPOINT_BASE + slot
        self.snn.inject_input(g, -strength)  # 经 gate 抑制当前
        self.snn.inject_input(cp, strength)  # 激活检查点
        return True

    # ── 状态读出 ────────────────────────────────────────────

    def status(self) -> dict:
        """读出当前 plan attractor 回路状态（哪个槽在放电）。"""
        active_slots = []
        for k in range(_PLAN_SLOTS):
            a = _PLAN_BASE + 2 * k
            b = _PLAN_BASE + 2 * k + 1
            na = self.snn.neurons[a]
            nb = self.snn.neurons[b]
            if na.is_firing or nb.is_firing:
                active_slots.append(k)
        return {
            "base": _PLAN_BASE,
            "slots": _PLAN_SLOTS,
            "active_slots": active_slots,
            "shift": self.snn.neurons[_SHIFT_NEURON].is_firing,
            "commit": self.snn.neurons[_COMMIT_NEURON].is_firing,
            "reset": self.snn.neurons[_RESET_NEURON].is_firing,
            "checkpoints": [
                k for k in range(_PLAN_SLOTS)
                if self.snn.neurons[_CHECKPOINT_BASE + k].is_firing
            ],
        }
