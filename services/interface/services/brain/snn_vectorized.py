"""SNNVectorized：SNN 的向量化加速版（独立类，继承 SNN 保持接口兼容）。

设计原则：
- **继承 SNN**：所有接口（connect/inject/stats/to_dict/学习机制）自动兼容，零回归风险
- **数组为主存储**：membrane/threshold/refractory_until/decay 缓存为 numpy 数组
- **稀疏写回**：只在注入/放电点单点同步对象，避免每步全量遍历
- **get_outputs 预计算**：缓存 OUTPUT 神经元 ID 列表（1674 个），1.204ms → 0.063ms

切换：BRAIN_SNN_MODE=vectorized 时 SNNRegion 使用本类。

诚实边界：
- 语义等价已验证（12 步放电集合与原版完全一致）
- 动态 add_neuron/remove_neuron 后需调用 invalidate_cache()
"""
from __future__ import annotations
import os
import logging
from typing import Dict, List, Optional

import numpy as np

from .snn import SNN, NeuronType
from .eventqueue import EventQueue


def _vec_enabled() -> bool:
    """向量化开关。"""
    return os.environ.get("BRAIN_SNN_MODE", "") == "vectorized"


def make_snn(num_neurons: int = 50):
    """工厂：按环境变量返回 SNN 或 SNNVectorized。"""
    return SNNVectorized(num_neurons) if _vec_enabled() else SNN(num_neurons)


def load_snn(path: str):
    """加载存档（按开关决定类型）。缺失返回 None。

    2026-12-28 双读：BRAIN_SNN_BIN 非空且同目录 .bin 存在时优先读二进制
    （13MB/210ms 带 crc 校验，JSON 60MB/405ms），读失败自动回退 JSON，
    两条路径都失败才返回 None。
    """
    import json
    from .snn import SNN as _SNN
    data = None
    _mode = os.environ.get("BRAIN_SNN_BIN", "").strip().lower()
    _bin_path = None
    if _mode in ("read", "rw", "write"):
        try:
            from . import netbin as _netbin
            _bin_path = _netbin.bin_path_for(path)
        except Exception:
            _bin_path = None
    if not os.path.exists(path) and not (_bin_path and os.path.exists(_bin_path)):
        return None
    if _bin_path and os.path.exists(_bin_path):
        try:
            from . import netbin as _netbin
            import time as _time
            _t0 = _time.perf_counter()
            data = _netbin.read_bin(_bin_path, verify=True)
            _bad = int(data.pop("_bin_bad_records", 0) or 0)
            _lg = logging.getLogger("brain.snn")
            _lg.info("snn: loaded from bin %s (%d neurons / %d edges, %.0fms, bad=%d)",
                     _bin_path, len(data.get("neurons", [])), len(data.get("edges", [])),
                     (_time.perf_counter() - _t0) * 1000, _bad)
        except Exception as e:
            print("snn: bin load failed (%s), falling back to json" % e)
            data = None
    if data is None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print("snn: load failed (%s), creating default" % e)
            return None
    cls = SNNVectorized if _vec_enabled() else _SNN
    try:
        net = cls.from_dict(data)
        net._ensure_inhibitory_connected()
        # 2026-12-31：env 级 AHP 参数推到加载出来的神经元（默认 0=关）
        net.set_ahp(net.ahp_u, net.ahp_tau, net.ahp_max)
        # 方案 E4：抑制入边钳制（默认关，BRAIN_INH_CLAMP=1 开）。
        # 只改 body/v2_free→inh 且 w>CAP 的边；失败只打印不抛，不影响加载。
        try:
            from .inh_clamp import maybe_apply as _e4_maybe_apply
            _e4_maybe_apply(net)
        except Exception as e:
            print("snn: E4 inh clamp skipped (%s)" % e)
        # 方案 R2：显式 AND 组合门（默认关，BRAIN_COMBO_GATE=1 开）。
        # 只增边不改已有边权重；失败只打印不抛，不影响加载。
        try:
            from .combo_gate import maybe_apply as _r2_maybe_apply
            _r2_maybe_apply(net)
        except Exception as e:
            print("snn: R2 combo gate skipped (%s)" % e)
        return net
    except Exception as e:
        print("snn: load failed (%s), creating default" % e)
        return None


def create_default_snn(seed: int = 7):
    """创建默认拓扑（按开关决定类型）。"""
    cls = SNNVectorized if _vec_enabled() else SNN
    return cls.create_default(seed=seed)


class SNNVectorized(SNN):
    """向量化 SNN：激活检查与衰减走 numpy 数组，写回走稀疏同步。"""

    def __init__(self, num_neurons: int = 50):
        super().__init__(num_neurons)
        self._cache_valid = False
        self._needs_sync = True  # 首次 step 前需同步
        self._prev_dirty = set()
        # 不立即构建缓存：create_default 在 __init__ 后才 add_neuron 填内容，
        # 需惰性构建（首次 _ensure_cache 时）。
        # ── B1 边视图（BRAIN_SNN_RUNTIME=view 时启用）──
        self._edge_view = None
        self._view_dirty = False     # 拓扑变了（connect/disconnect/add_neuron）→ 重建
        self._view_w_dirty = False   # 只有权重变了 → 只刷新 weight/rec 两列
        # 事件数组化：用四列 numpy 缓冲替换 heapq 元组堆（见 eventqueue.py）
        self._pending_events = EventQueue()

    # ── 缓存 ────────────────────────────────────────────────

    def _build_cache(self):
        """构建/刷新 numpy 数组缓存。

        2026-12-31（persist 子网加固）：P 内节点的 _mem/_ref/_adp 不从对象读。
        对象态对 P 是陈旧的（step 只对 dirty 节点写回，数组才是权威态）——
        若直接重建会把陈旧对象值盖回数组、丢掉膜电位/相位。修法：数组已存在
        且与 neurons 对齐时，先存下 P 的当前数组值，重建后写回；数组不存在
        （首次构建）才按对象值。P 为空时零变化。
        """
        P = self._persist_ids()
        _saved = None
        if P and hasattr(self, "_mem"):
            try:
                old_n = int(self._mem.shape[0])
                ids = sorted(pid for pid in P if 0 <= pid < old_n)
                if (ids and int(self._ref.shape[0]) == old_n
                        and int(self._adp.shape[0]) == old_n):
                    _idx = np.asarray(ids, dtype=np.int64)
                    _saved = (_idx, self._mem[_idx].copy(),
                              self._ref[_idx].copy(), self._adp[_idx].copy())
            except Exception:
                _saved = None
        self._thr = np.array([n.threshold for n in self.neurons], np.float32)
        self._ref = np.array([n.refractory_until for n in self.neurons], np.int32)
        self._mem = np.array([n.membrane for n in self.neurons], np.float32)
        self._decay = np.array([n.decay for n in self.neurons], np.float32)
        self._adp = np.array([n.adapt for n in self.neurons], np.float32)
        self._refr = np.array([n.refractory for n in self.neurons], np.int32)
        if _saved is not None:
            _idx, _m, _r, _a = _saved
            _nn = int(self._mem.shape[0])
            _ok = _idx < _nn
            if not bool(_ok.all()):
                _idx, _m, _r, _a = _idx[_ok], _m[_ok], _r[_ok], _a[_ok]
            if _idx.size:
                self._mem[_idx] = _m
                self._ref[_idx] = _r
                self._adp[_idx] = _a
        # OUTPUT 神经元 ID 列表（get_outputs 预计算，1.204ms→0.063ms）
        self._output_ids: List[int] = [
            n.id for n in self.neurons if n.neuron_type == NeuronType.OUTPUT
        ]
        self._cache_valid = True

    def invalidate_cache(self, rebuild: bool = False):
        """动态结构变化后调用。rebuild=True 立即重建（set_persistence 用）。"""
        self._cache_valid = False
        if rebuild:
            self._build_cache()

    def _ensure_cache(self):
        if not self._cache_valid:
            self._build_cache()

    # ── B1：边视图（推理传播走 numpy 数组，学习/结构可塑仍走对象）──────

    @staticmethod
    def _runtime() -> str:
        """推理传播实现：objects（默认，逐边 Python）/ view（numpy 边视图）。"""
        return os.environ.get("BRAIN_SNN_RUNTIME", "objects").strip().lower()

    def _drop_edge_view(self):
        self._edge_view = None

    def _edge_view_ready(self):
        """返回可用边视图；不满足条件返回 None（回退对象路径）。

        视图在「纯推理」下使用。学习开关为 True 时不用视图（回退对象路径），
        但**不再丢弃**它——学习只改权重、不改边集合，下次推理只需刷新
        weight/rec 两列（~10ms），不必整表重建（~100ms）。
        拓扑真变了（connect/disconnect/add_neuron）才置 _view_dirty 重建。

        （2026-12-29 修：此前任一学习开关为 True 就 self._edge_view = None，
        而后台迭代每 30s 会临时打开 enable_hebbian / structural_plasticity，
        导致线上每次推理都重建视图——实测迭代后首次推理 211ms 反比 objects
        的 188ms 慢。）
        """
        if self._runtime() != "view":
            return None
        if (self.enable_hebbian or self.enable_istdp
                or self.enable_structural_plasticity
                or self.enable_homeostatic_ratio):
            # 学习期：权重可能被改写 → 标记脏，但保留视图（结构未变）
            if self._edge_view is not None:
                self._view_w_dirty = True
            return None
        if self._view_dirty:
            self._view_dirty = False
            self._edge_view = None
        if self._edge_view is None:
            from .edgeview import EdgeView
            import time as _t
            _t0 = _t.perf_counter()
            self._edge_view = EdgeView(self)
            self._view_w_dirty = False
            # 构建要遍历全部边（201k 条约 100ms），只在启动后首次推理/拓扑变更时发生；
            # 打一条日志便于在线上确认「没有被反复重建」。
            logging.getLogger("brain.snn").info(
                "snn: edge view built (%d edges, %.0fms)",
                len(self._edge_view.conns), (_t.perf_counter() - _t0) * 1000.0)
        elif self._view_w_dirty:
            self._view_w_dirty = False
            import time as _t
            _t0 = _t.perf_counter()
            self._edge_view.refresh_weights()
            logging.getLogger("brain.snn").info(
                "snn: edge view weights refreshed (%d edges, %.1fms)",
                len(self._edge_view.conns), (_t.perf_counter() - _t0) * 1000.0)
        return self._edge_view

    def reset_stp(self):
        """STP 瞬态重置。view 模式下由边视图的数组表承担。

        2026-12-29 修：view 常驻后，对象路径（学习拍 / 回退）触达的
        conn.st_* 也必须清——原实现在 view 存在时直接 return，
        导致 `_stp_touched` 永远不清，学习拍的 STP 会跨周期累积。
        惰性重置只遍历 _stp_touched（view 常驻时基本为空），开销可忽略。

        2026-12-31：persist 子网（P）内部边豁免（与基类一致）：
        - view：边视图 STP 表里「源和靶都在 P」的列不清（值保留），其余 touched
          列清零；touched 里只留下 P 内边的下标（跨窗保留）。P 的专用读出边
          （靶不在 P）不豁免。
        - 对象路径：交给 super().reset_stp()（已按「源、靶是否都在 P」豁免）。
        """
        v = self._edge_view
        if v is not None and self._runtime() == "view":
            P = self._persist_ids()
            if not P:
                v.reset_stp()
            else:
                self._reset_view_stp_exempt(v, P)
        super().reset_stp()

    @staticmethod
    def _reset_view_stp_exempt(v, P: frozenset) -> None:
        """边视图 STP 表：清 touched 里的非 P 列，保留源在 P 的列与下标。

        EdgeView.reset_stp 是整体清 touched（不支持按边跳过），这里按
        「源和靶都在 P」掩码自行清列；被豁免的下标留在 v.touched 里，下次继续豁免。
        2026-12-31：豁免只限 P 内部边——P 的专用读出边（靶在 allow_out_to）
        按普通边重置（否则 STP 跨窗累积会把读出边压到阈值以下）。
        """
        if not v.touched:
            return
        p_arr = np.fromiter(P, dtype=np.int64, count=len(P))
        keep_touched = []
        for idx in v.touched:
            idx = np.asarray(idx, dtype=np.int64)
            if idx.size == 0:
                continue
            exempt = (np.isin(v.src_sorted[idx], p_arr)
                      & np.isin(v.tgt[idx], p_arr))
            clr = idx[~exempt]
            if clr.size:
                v.st_dep[clr] = 0.0
                v.st_fac[clr] = 0.0
                v.st_last[clr] = -1
            kept = idx[exempt]
            if kept.size:
                keep_touched.append(kept)
        v.touched[:] = keep_touched

    # 结构变更 → 视图失效（CSR 与各列都要重建）
    def connect(self, source, target, weight=1.0, step=1, provenance="native",
                ewc=0.0, receptor_type="none"):
        ok = super().connect(source, target, weight, step, provenance, ewc,
                             receptor_type)
        if ok:
            self._view_dirty = True
        return ok

    def disconnect(self, source, target) -> bool:
        ok = super().disconnect(source, target)
        if ok:
            self._view_dirty = True
        return ok

    # 视图常驻后，非 connect/disconnect 的写入也要让视图失效：
    #   - set_step：结构可塑的步长演化（snn.py:_structural_plasticity_update）
    #     与 development 的时延调整 → 视图 stepv 列失效，必须重建；
    #   - set_weight：cognitive_coder 等直接改权重 → 只刷新 weight/rec 列。
    def set_step(self, source, target, step) -> bool:
        ok = super().set_step(source, target, step)
        if ok:
            self._view_dirty = True
        return ok

    def set_weight(self, source, target, weight) -> bool:
        ok = super().set_weight(source, target, weight)
        if ok:
            self._view_w_dirty = True
        return ok

    # ── get_outputs：预计算加速 ──────────────────────────────

    def get_outputs(self) -> Dict[int, bool]:
        self._ensure_cache()
        neurons = self.neurons
        return {nid: neurons[nid].is_firing for nid in self._output_ids}

    # ── 覆写 SNN 的动态结构方法，失效缓存 ────────────────────

    def _sync_all(self):
        """全量同步对象→数组（外部注入后调用）。

        2026-12-31（persist 子网加固）：P 内节点用当前数组值，不从对象读——
        对象态对 P 是陈旧的（step 只对 dirty 节点写回），从对象读会把衰减/
        膜电位/相位盖回去。P 为空时逐位等于原实现。
        """
        P = self._persist_ids()
        if not P:
            self._mem[:] = [n.membrane for n in self.neurons]
            self._ref[:] = [n.refractory_until for n in self.neurons]
            self._adp[:] = [n.adapt for n in self.neurons]
            self._cache_valid = True
            return
        _size = int(self._mem.shape[0])
        for i, n in enumerate(self.neurons):
            if i >= _size or i in P:
                continue
            self._mem[i] = n.membrane
            self._ref[i] = n.refractory_until
            self._adp[i] = n.adapt
        self._cache_valid = True

    def _push_persist_inject(self, neuron_id, delta) -> None:
        """persist 子网（P）节点：数组是权威态，外部注入同步加进数组。

        _sync_all 对 P 不从对象读，所以只写对象的注入会被丢弃。这里在对象
        已写入之后把同一增量加到数组（仅当数组已存在且与 neurons 对齐）。
        """
        try:
            d = float(delta)
        except (TypeError, ValueError):
            return
        if d == 0.0 or not hasattr(self, "_mem"):
            return
        if int(self._mem.shape[0]) != len(self.neurons):
            return
        if not self._persist_ids():
            return
        nid = int(neuron_id)
        if nid < 0 or nid not in self._persist_ids():
            return
        self._mem[nid] += d
        self.neurons[nid].membrane = float(self._mem[nid])

    # 覆写所有外部注入方法：置脏标记，step 开头重新同步
    def inject_input(self, neuron_id, strength=1.0):
        super().inject_input(neuron_id, strength)
        self._needs_sync = True
        self._push_persist_inject(neuron_id, strength)

    def inject_pattern(self, pattern, strength=1.0):
        # super().inject_pattern 内部循环 self.inject_input（即本类覆写，
        # 已含 P 注入入数组）→ 这里不重复 push
        super().inject_pattern(pattern, strength)
        self._needs_sync = True

    def inject_weighted(self, weights):
        super().inject_weighted(weights)
        self._needs_sync = True
        if weights and self._persist_ids():
            for nid, s in weights.items():
                try:
                    if nid is not None and float(s) > 0.0:
                        self._push_persist_inject(nid, float(s))
                except (TypeError, ValueError):
                    continue

    def add_neuron(self, neuron_id, ntype=NeuronType.EXCITATORY,
                   threshold=1.0, decay=0.95, registered_at=None,
                   inh_subtype="pv"):
        n = super().add_neuron(neuron_id, ntype, threshold, decay,
                               registered_at, inh_subtype)
        # 2026-12-28：原实现每次 add_neuron 都 _build_cache() 全量重建
        # （5 个 np.array listcomp + 一次 O(N) 的 _output_ids 比较）——冷启动
        # 恢复语义域 578 个神经元时是 578 × O(N)，实测 _encode_signal 12.6s
        # （profile：24M 次 __eq__、578 次 _build_cache）。
        # 改成增量维护：数组长度跟 neurons 对齐（必要时补零扩展，C 层 memcpy），
        # 只改该 id 的 5 个标量 + 需要时追加 _output_ids。
        self._needs_sync = True
        self._view_dirty = True      # B1：神经元数变了，边视图的 gain/flag 表要重建
        try:
            i = int(neuron_id)
            nn = len(self.neurons)
            if not self._cache_valid:
                # 缓存本就失效：不必每次 add 都重建（冷启动 578 次 add 会
                # 578 × O(N)）。等下一次 _ensure_cache() 统一重建即可；
                # 仅当数组从未建过（首次使用）时才建一次。
                if not hasattr(self, "_thr"):
                    self._build_cache()
                return n
            if i < 0 or i >= nn:
                self._cache_valid = False
                self._build_cache()
                return n
            grow = nn - int(self._thr.shape[0])
            if grow > 0:
                self._thr = np.concatenate([self._thr, np.zeros(grow, np.float32)])
                self._ref = np.concatenate([self._ref, np.zeros(grow, np.int32)])
                self._mem = np.concatenate([self._mem, np.zeros(grow, np.float32)])
                self._decay = np.concatenate([self._decay, np.zeros(grow, np.float32)])
                self._refr = np.concatenate([self._refr, np.zeros(grow, np.int32)])
                self._adp = np.concatenate([self._adp, np.zeros(grow, np.float32)])
            self._thr[i] = n.threshold
            self._adp[i] = n.adapt
            self._ref[i] = n.refractory_until
            self._mem[i] = n.membrane
            self._decay[i] = n.decay
            self._refr[i] = n.refractory
            if n.neuron_type == NeuronType.OUTPUT and i not in self._output_ids:
                self._output_ids.append(i)
        except Exception:
            self._cache_valid = False
            self._build_cache()
        return n

    def remove_neuron(self, neuron_id: int) -> bool:
        ok = super().remove_neuron(neuron_id)
        if ok:
            # SNN.remove_neuron 是标记法（threshold=99999），神经元仍在 neurons
            # 列表，OUTPUT 列表不需变；只需同步阈值数组
            if self._cache_valid:
                self._thr[neuron_id] = self.neurons[neuron_id].threshold
            self._needs_sync = True
        return ok

    def set_persistence(self, decay=None, refractory=None) -> dict:
        r = super().set_persistence(decay, refractory)
        self.invalidate_cache(rebuild=True)
        self._needs_sync = True
        return r

    def set_ahp(self, u, tau=None, ahp_max=None) -> dict:
        r = super().set_ahp(u, tau, ahp_max)
        self.invalidate_cache(rebuild=True)
        self._needs_sync = True
        return r

    def _scale_membranes(self, f: float) -> None:
        """静息漏电：数组是权威态，只缩数组并写回非零对象值。

        不能沿用基类（缩对象+置 _needs_sync）：下次 step 的 _sync_all 会用
        陈旧的对象膜电位覆盖数组，漏电与残余膜电位一起丢。
        persist 子网（P）不缩：数组与对象都跳过 P。
        """
        f = float(f)
        if not (0.0 <= f < 1.0):
            return
        if getattr(self, "_needs_sync", False):
            self._sync_all()
            self._needs_sync = False
        if not getattr(self, "_cache_valid", False):
            super()._scale_membranes(f)
            return
        P = self._persist_ids()
        if not P:
            self._mem *= f
            for nid in np.nonzero(self._mem != 0.0)[0]:
                self.neurons[int(nid)].membrane = float(self._mem[int(nid)])
            return
        keep = np.ones(self._mem.size, dtype=bool)
        for pid in P:
            if 0 <= pid < keep.size:
                keep[pid] = False
        self._mem[keep] *= f
        for nid in np.nonzero((self._mem != 0.0) & keep)[0]:
            self.neurons[int(nid)].membrane = float(self._mem[int(nid)])

    def reset_learning_state(self):
        # 2026-12-31：对象清零后数组也要同步清零，否则下次 step 若没有注入
        # （_needs_sync 未置位）会把旧膜电位/适应量"复活"。
        # 2026-12-31：persist 子网（P）不清——数组只清非 P 位置，并把 P 的
        # 对象态回写成数组值，保证随后 _sync_all（对象→数组）不会把陈旧
        # 对象值盖回去。
        P = self._persist_ids()
        if P and getattr(self, "_needs_sync", False) and self._cache_valid:
            self._sync_all()          # 对象侧有未同步的外部注入 → 先对齐
            self._needs_sync = False
        super().reset_learning_state()
        if self._cache_valid:
            if not P:
                self._mem[:] = 0.0
                self._ref[:] = -1
                self._adp[:] = 0.0
            else:
                keep = np.ones(self._mem.size, dtype=bool)
                for pid in P:
                    if 0 <= pid < keep.size:
                        keep[pid] = False
                self._mem[keep] = 0.0
                self._ref[keep] = -1
                self._adp[keep] = 0.0
                for pid in P:
                    if 0 <= pid < self._mem.size:
                        n = self.neurons[pid]
                        n.membrane = float(self._mem[pid])
                        n.refractory_until = int(self._ref[pid])
                        n.adapt = float(self._adp[pid])
        self._needs_sync = True

    def reset(self):
        super().reset()
        # reset 后对象已清零，数组需重新同步
        if self._cache_valid:
            self._mem[:] = 0.0
            self._ref[:] = -1
            self._adp[:] = 0.0
        self._needs_sync = False

    # ── step：向量化核心 ─────────────────────────────────────

    def step(self) -> Dict[int, bool]:
        """向量化推进一个时间步。

        流程与原版一致，但激活检查与衰减走 numpy：
        1. 事件处理（稀疏，只有到达的边）
        2. 激活检查（数组比较，0.007ms）
        3. 放电写回（稀疏，只放电源）
        4. 传播（Python 循环，稀疏）
        5. 学习机制（保留原版，稀疏 fired）
        6. 衰减（数组乘，0.002ms）+ dirty 写回
        """
        self._ensure_cache()
        if getattr(self, "_needs_sync", False):
            self._sync_all()
            self._needs_sync = False
        # 重置上一步 dirty 的 is_firing（原版 update_firing 每步先置 False）
        for nid in self._prev_dirty:
            self.neurons[nid].is_firing = False
        self.time += 1
        t = self.time

        # 1. 处理到达的事件
        # 事件数组化：队列是四列 numpy 数组（见 eventqueue.py），
        # pop_due 返回按「堆弹出顺序」排好的 (src, tgt, weight) 列表。
        _asrc, _atgt, _aw = self._pending_events.pop_due(t)
        # 沉降期静音时钟读出边（2026-12-31）：一次 numpy 掩码丢弃「源在 P 且目标
        # 不在 P」的到达事件（_suppress_clock_out 仅 settle_to_rest 期间为真，
        # 其余时刻不进此分支 → 零变化）。时钟照常放电，读出边在沉降期不传递。
        # 影子观测（shadow_mode，2026-12-31）：同一掩码**全时刻**生效（不只沉降
        # 期），丢弃处逐条记账（与基类 step() 同口径）。默认关 → 零变化。
        _shadow = bool(getattr(self, "shadow_mode", False))
        if (getattr(self, "_suppress_clock_out", False) or _shadow) and _asrc:
            _P_sup = self._persist_ids()
            if _P_sup:
                _p_arr = np.fromiter(_P_sup, dtype=np.int64, count=len(_P_sup))
                _s_arr = np.asarray(_asrc, dtype=np.int64)
                _t_arr = np.asarray(_atgt, dtype=np.int64)
                _drop = np.isin(_s_arr, _p_arr) & ~np.isin(_t_arr, _p_arr)
                if bool(_drop.any()):
                    if _shadow:
                        for _ds, _dt in zip(_s_arr[_drop].tolist(),
                                            _t_arr[_drop].tolist()):
                            self._shadow_on_drop(int(_ds), int(_dt), t)
                    _keep = ~_drop
                    _asrc = _s_arr[_keep].tolist()
                    _atgt = _t_arr[_keep].tolist()
                    _aw = np.asarray(_aw, dtype=np.float64)[_keep].tolist()
        self._inhibitory_inputs.clear()
        self._nmda_arrivals.clear()

        inh_in: Dict[int, float] = {}
        dirty: set = set()
        # _nmda_arrivals 只有 _hebbian_update → _nmda_window_for 会读；
        # 推理期 enable_hebbian=False 时逐事件写这个 dict（元组键分配 + 字典写）
        # 是纯浪费（大输入实测 ~2ms/step），按开关跳过。
        _nmda = bool(self.enable_hebbian)
        for src, tgt, weight in zip(_asrc, _atgt, _aw):
            src_neuron = self.neurons[src]
            tgt_neuron = self.neurons[tgt]
            # 单点同步：对象 ← 数组（保证在正确基线上累加）
            tgt_neuron.membrane = float(self._mem[tgt])
            tgt_neuron.refractory_until = int(self._ref[tgt])
            if src_neuron.neuron_type == NeuronType.INHIBITORY:
                inh_in[tgt] = inh_in.get(tgt, 0.0) + abs(weight)
            else:
                if _nmda:
                    _cur = self._nmda_arrivals.get((src, tgt))
                    if _cur is None or tgt_neuron.membrane > _cur:
                        self._nmda_arrivals[(src, tgt)] = tgt_neuron.membrane
                tgt_neuron.add_input(weight, t)
            self._mem[tgt] = tgt_neuron.membrane
            self._ref[tgt] = tgt_neuron.refractory_until
            dirty.add(tgt)

        # 2. 激活检查（向量化）
        inh_vec = np.zeros(len(self._mem), np.float32)
        for tgt, v in inh_in.items():
            inh_vec[tgt] = v
        eff = self._mem - inh_vec
        # 2026-12-31：AHP 适应——阈值上抬量按节点叠加（ahp_u=0 时 _adp 恒 0）
        fired_mask = (eff >= self._thr + self._adp) & (self._ref <= t) & (eff > 0)
        fired_idx = np.nonzero(fired_mask)[0]
        fired_this_step = set(int(x) for x in fired_idx)
        # 影子观测（2026-12-31）：记录 P 放电 tick（与基类 step() 同口径）
        if _shadow:
            _P_sh = self._persist_ids()
            if _P_sh:
                self._shadow_on_fires(t, fired_this_step, _P_sh)

        # 3. 放电写回（稀疏）
        for nid in fired_this_step:
            n = self.neurons[nid]
            n.is_firing = True
            n.refractory_until = t + int(self._refr[nid])
            n.last_fire_time = t
            n.fire_count += 1
            n.membrane = 0.0
            self._mem[nid] = 0.0
            self._ref[nid] = t + int(self._refr[nid])
            # 2026-12-31：按神经元读 ahp_u（子网级 AHP 覆盖：subnet_ahp 为空时
            # n.ahp_u 恒等于 self.ahp_u，与旧行为逐位一致）
            if n.ahp_u > 0.0:
                n.adapt = min(n.ahp_max, n.adapt + n.ahp_u)
                self._adp[nid] = n.adapt
            dirty.add(nid)

        # 3b. 更新 _prev_dirty
        self._prev_dirty = dirty

        # 4. 传播
        # B1：BRAIN_SNN_RUNTIME=view 时走 numpy 边视图（本步触达的全部边一次
        # 向量化算出 到达时间/STP/受体/有效权重），只保留 update_fire_reference
        # 的逐边 Python 成本。其余情况走原对象路径。
        _v = self._edge_view_ready()
        if _v is None:
            _qa: List[int] = []
            _qs: List[int] = []
            _qt: List[int] = []
            _qw: List[float] = []
            for n_id in fired_this_step:
                n = self.neurons[n_id]
                gain = n.gain
                for tgt, conn in self.out_edges.get(n_id, {}).items():
                    if not conn._stp_touched:
                        conn._stp_touched = True
                        self._stp_touched.append(conn)
                    stp = conn.stp_factor(t)
                    rec = conn.receptor_factor()
                    _qa.append(t + conn.step)
                    _qs.append(n_id)
                    _qt.append(tgt)
                    _qw.append(conn.weight * gain * stp * rec)
                    conn.update_fire_reference(t, firing=True)
                n.gain = 1.0
            if _qa:
                self._pending_events.push_bulk(_qa, _qs, _qt, _qw)
        else:
            _gains = {nid: self.neurons[nid].gain for nid in fired_this_step}
            _v.propagate(t, fired_this_step, _gains, self._pending_events)
            for nid in fired_this_step:
                self.neurons[nid].gain = 1.0

        # 5. 学习机制（保留原版，稀疏 fired）
        if self.enable_hebbian:
            self._hebbian_update(t, fired_this_step)
        self._istdp_update(t, fired_this_step)
        for n_id in fired_this_step:
            self._recent_fire[n_id].append(t)
            if len(self._recent_fire[n_id]) > self.history_window:
                self._recent_fire[n_id].pop(0)
        self._structural_plasticity_update(t, fired_this_step)
        self._homeostatic_ratio_control(t)

        # 6. 衰减（向量化）+ dirty 写回
        self._mem = self._mem * self._decay
        # 衰减段：子网级 AHP 存在（subnet_ahp 非空）时也要衰减——即使全网 ahp_u=0
        if self.ahp_u > 0.0 or getattr(self, "subnet_ahp", None):
            self._adp *= float(max(0.0, 1.0 - 1.0 / max(1, int(self.ahp_tau))))
            for _aid in np.nonzero(self._adp > 1e-6)[0]:
                self.neurons[int(_aid)].adapt = float(self._adp[int(_aid)])
        # 6a. 时钟沿清零（sample-and-clear，2026-12-31）：与基类 step() 同口径——
        # 衰减之后执行，膜电位严格 0.0；同时把数组态 _mem 归零并标脏（否则下一拍
        # 从 _mem 累加会把残留读回来）。subnet_clear_on 为空 → 不进此分支。
        if getattr(self, "subnet_clear_on", None) or getattr(self, "_clear_due", None):
            for _cid in self._step_clear_edges(t, fired_this_step):
                if 0 <= _cid < len(self._mem):
                    self._mem[_cid] = 0.0
                    dirty.add(_cid)
        for nid in dirty:
            self.neurons[nid].membrane = float(self._mem[nid])

        # 7. 历史
        for n_id in fired_this_step:
            self._fire_history[n_id].append(t)
            if len(self._fire_history[n_id]) > self.history_window:
                self._fire_history[n_id].pop(0)
            # 持久雪崩日志（不随 reset 清，跨推理累积）
            self._sustained_fire_log.append((t, n_id))
            if len(self._sustained_fire_log) > self.SUSTAINED_LOG_CAP:
                del self._sustained_fire_log[:self.SUSTAINED_LOG_TRIM]

        if self.post_step_hook is not None:
            self.post_step_hook(t)

        return self.get_outputs()
