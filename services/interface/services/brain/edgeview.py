"""EdgeView：推理传播用的边 numpy 视图（B1）。

背景
----
`SNNVectorized.step()` 的传播循环是「按边逐个做 Python 属性访问 + 方法调用」：
每个时间步要对被放电神经元触达的每条边调用 `conn.stp_factor(t)` /
`conn.receptor_factor()`，再做一次 heapq 入堆。20 万边规模下，大输入
（400 输入神经元）实测每个时间步触达 5.4 万条边，step 38ms 里约 35ms 全在
这段循环（cProfile：step 自身 12.6ms、stp_factor 3.1ms、builtins.min/max
3.6ms、heappush 1.6ms、receptor_factor 0.5ms）。

本模块把「本步哪些边被触达 → 到达时间 / STP 因子 / 受体因子 / 有效权重」
整批变成一次 numpy 运算，只保留 `update_fire_reference` 的逐边 Python 成本
（事件入堆已在 eventqueue.py 里数组化，四列 numpy 直接整批入队）。

设计边界（刻意只做「传播读路径 + 瞬态 STP」）
-------------------------------------------
1. `weight` / `step` / 受体因子在推理期不变。学习路径（hebbian / iSTDP /
   结构可塑 / 丰度调控）默认全关，生产 `snn_region.reason()` 也显式置 False。
   学习开关为 True 时本视图**不被使用**（回退对象路径），但**不再丢弃**：
   拓扑未变时只需 `refresh_weights()` 刷 weight/rec 两列（~30ms），
   拓扑变了（`connect/disconnect/add_neuron`、`set_step`）才置 `_view_dirty`
   整表重建（~100ms）。2026-12-29 之前是一遇学习就丢弃，导致线上每次推理
   都在重建（实测迭代后首次推理 211ms，反比 objects 的 188ms 慢）。
2. STP（`st_dep/st_fac/st_last_fire`）是每推理周期重置的瞬态，不落盘。
   迁到本视图的 numpy 数组后不需要回写 Connection 对象。
3. `theta_ref / fire_rate_ema / memory_stage` 是**持久**字段，仍由
   Connection 对象维护（原样调用 `update_fire_reference`）。这样
   `to_dict` / `sync_from_snn` / `_update_ewc_importance` 的语义一字不改，
   视图不制造第二份持久状态——这是 B1 能低风险落地的关键。

数值等价
--------
STP 的衰减是 `(1 - 1/tau) ** dt`，Python 的 `float.__pow__` 与 numpy 的
`power` 可能在末位 ULP 上不同。这里用 Python 浮点预算一张 0..512 的幂表
（周期内 dt <= max_steps = 10，必然命中），保证与对象路径逐位一致。
"""
from __future__ import annotations

import operator
from typing import Dict, Iterable, List, Optional

import numpy as np

# STP 幂表长度：周期内 dt 最大为 step 数（<=10），512 足够覆盖任何正常情况。
_TBL_MAX = 512

_GET_W = operator.attrgetter("weight")
_CALL_REC = operator.methodcaller("receptor_factor")


class EdgeView:
    """按 source 分组的边数组视图 + 瞬态 STP 表。"""

    __slots__ = (
        "n", "src_sorted", "tgt", "stepv", "weight", "rec", "conns",
        "st_dep", "st_fac", "st_last", "touched",
        "u_dep", "u_fac", "max_dep", "max_fac", "base_dep", "base_fac",
        "pow_dep", "pow_fac", "_gain", "_flag", "_last_fired",
    )

    def __init__(self, snn):
        out = snn.out_edges
        n = int(snn.num_neurons)
        self.n = n
        # ── 扁平化：按 source 升序，同一 source 内保持 out_edges 字典序 ──
        # 同一 source 内的顺序不影响结果（每条边的 STP / 到达时间只依赖自己），
        # 保留字典序是为了让 (src, tgt) → 位置的映射与对象路径可对拍。
        src_l: List[int] = []
        tgt_l: List[int] = []
        w_l: List[float] = []
        s_l: List[int] = []
        r_l: List[float] = []
        c_l: List[object] = []
        for s in sorted(out.keys()):
            for tgt, c in out[s].items():
                src_l.append(s)
                tgt_l.append(tgt)
                w_l.append(float(c.weight))
                s_l.append(int(c.step))
                r_l.append(float(c.receptor_factor()))
                c_l.append(c)
        self.src_sorted = np.asarray(src_l, dtype=np.int64)
        self.tgt = np.asarray(tgt_l, dtype=np.int64)
        self.stepv = np.asarray(s_l, dtype=np.int64)
        self.weight = np.asarray(w_l, dtype=np.float64)
        self.rec = np.asarray(r_l, dtype=np.float64)
        self.conns = c_l
        m = self.src_sorted.shape[0]

        # ── 瞬态 STP 表（每推理周期重置，不落盘）──
        self.st_dep = np.zeros(m, dtype=np.float64)
        self.st_fac = np.zeros(m, dtype=np.float64)
        self.st_last = np.full(m, -1, dtype=np.int64)
        self.touched: List[np.ndarray] = []

        # ── STP 参数（与 SNN.connect 下推给 Connection 的是同一组值）──
        self.u_dep = float(snn.stp_u_dep)
        self.u_fac = float(snn.stp_u_fac)
        self.max_dep = float(snn.stp_max_dep)
        self.max_fac = float(snn.stp_max_fac)
        tau_dep = max(1, int(snn.stp_tau_dep))
        tau_fac = max(1, int(snn.stp_tau_fac))
        self.base_dep = 1.0 - 1.0 / tau_dep
        self.base_fac = 1.0 - 1.0 / tau_fac
        # 用 Python 浮点算幂表 → 与 Connection.stp_factor 的 `**` 逐位一致
        self.pow_dep = np.asarray(
            [self.base_dep ** k for k in range(_TBL_MAX + 1)], dtype=np.float64)
        self.pow_fac = np.asarray(
            [self.base_fac ** k for k in range(_TBL_MAX + 1)], dtype=np.float64)

        # ── 每步复用缓冲（避免每步 np.zeros 分配）──
        self._gain = np.ones(n + 1, dtype=np.float64)
        self._flag = np.zeros(n + 1, dtype=bool)
        self._last_fired = np.zeros(0, dtype=np.int64)

    # ── 传播 ────────────────────────────────────────────────

    def propagate(self, t: int, fired: Iterable[int],
                  gains: Dict[int, float], queue) -> int:
        """向量化传播一步，事件整批写入事件队列。

        Args:
            t: 当前时间步
            fired: 本步放电神经元集合
            gains: {nid: gain}，放电神经元的传播增益（调用方负责在之后复位 1.0）
            queue: EventQueue，事件以 (arrive, src, tgt, eff_weight) 四列写入

        Returns:
            本步新增事件数
        """
        flag = self._flag
        prev = self._last_fired
        if prev.size:
            flag[prev] = False
        if not fired:
            self._last_fired = prev[:0]
            return 0
        farr = np.fromiter(fired, dtype=np.int64, count=len(fired))
        flag[farr] = True
        self._last_fired = farr
        idx = np.flatnonzero(flag[self.src_sorted])
        if idx.size == 0:
            return 0

        sl = self.src_sorted[idx]
        tgts = self.tgt[idx]
        arrive = t + self.stepv[idx]

        # ── STP（与 Connection.stp_factor 同序同式）──
        last = self.st_last[idx]
        has = last >= 0
        dt = np.where(has, t - last, 0)
        np.maximum(dt, 0, out=dt)
        dec = has & (dt > 0)
        dep = self.st_dep[idx]
        fac = self.st_fac[idx]
        if dec.any():
            d = np.minimum(dt, _TBL_MAX)
            dd = self.pow_dep[d]
            df = self.pow_fac[d]
            big = dt > _TBL_MAX      # 正常不会命中（周期内 dt <= 10）
            if big.any():
                dtf = dt.astype(np.float64)
                dd = np.where(big, np.power(self.base_dep, dtf), dd)
                df = np.where(big, np.power(self.base_fac, dtf), df)
            dep = np.where(dec, dep * dd, dep)
            fac = np.where(dec, fac * df, fac)
        # 因子取「累积前」的 dep/fac（首次放电无 STP 效应），再累积本次放电
        factor = (1.0 - dep) * (1.0 + fac)
        self.st_last[idx] = t
        self.st_dep[idx] = np.minimum(self.max_dep, dep + self.u_dep)
        self.st_fac[idx] = np.minimum(self.max_fac,
                                      fac + self.u_fac * (1.0 - fac))

        # ── 有效权重：((weight * gain) * stp) * receptor，与对象路径同结合序 ──
        g = self._gain
        g[farr] = np.fromiter((gains[i] for i in farr.tolist()),
                              dtype=np.float64, count=farr.size)
        eff = self.weight[idx] * g[sl] * factor * self.rec[idx]

        # 事件数组化后不再需要元组：四列 numpy 直接整批入队（C 层拷贝），
        # 出队时由 EventQueue.pop_due 按 (arrive, src, tgt) 排序还原堆序。
        queue.push_bulk(arrive, sl, tgts, eff)
        self.touched.append(idx)

        # ── 持久字段：仍走对象（theta_ref / fire_rate_ema / memory_stage）──
        for pos in idx.tolist():
            self.conns[pos].update_fire_reference(t, firing=True)
        return int(idx.size)

    # ── 权重刷新 ────────────────────────────────────────────

    def refresh_weights(self) -> None:
        """拓扑未变时只刷新 weight / rec 两列（学习期结束后调用）。

        学习（hebbian / iSTDP / 微学习 / 探索强化）只改 Connection.weight，
        不改边集合；此时结构数组（src_sorted / tgt / stepv / conns）仍然有效，
        从对象读回两列即可（约 10ms），不必整表重建（约 100ms）。
        """
        conns = self.conns
        m = len(conns)
        # map(attrgetter/methodcaller) 走 C 层，比生成器快 ~15%
        self.weight = np.fromiter(map(_GET_W, conns), dtype=np.float64, count=m)
        self.rec = np.fromiter(map(_CALL_REC, conns), dtype=np.float64, count=m)

    # ── 瞬态重置 ────────────────────────────────────────────

    def reset_stp(self) -> None:
        """只清本周期被传播触达过的边（与 SNN.reset_stp 的惰性语义一致）。"""
        if not self.touched:
            return
        allidx = np.concatenate(self.touched)
        # 重复下标无害：赋同一个常量
        self.st_dep[allidx] = 0.0
        self.st_fac[allidx] = 0.0
        self.st_last[allidx] = -1
        self.touched.clear()
