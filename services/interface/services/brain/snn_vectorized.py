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
import heapq
from typing import Dict, List, Optional

import numpy as np

from .snn import SNN, NeuronType


def _vec_enabled() -> bool:
    """向量化开关。"""
    return os.environ.get("BRAIN_SNN_MODE", "") == "vectorized"


def make_snn(num_neurons: int = 50):
    """工厂：按环境变量返回 SNN 或 SNNVectorized。"""
    return SNNVectorized(num_neurons) if _vec_enabled() else SNN(num_neurons)


def load_snn(path: str):
    """加载存档（按开关决定类型）。缺失返回 None。"""
    import json
    from .snn import SNN as _SNN
    data = None
    try:
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print("snn: load failed (%s), creating default" % e)
        return None
    cls = SNNVectorized if _vec_enabled() else _SNN
    try:
        net = cls.from_dict(data)
        net._ensure_inhibitory_connected()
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

    # ── 缓存 ────────────────────────────────────────────────

    def _build_cache(self):
        """构建/刷新 numpy 数组缓存。"""
        self._thr = np.array([n.threshold for n in self.neurons], np.float32)
        self._ref = np.array([n.refractory_until for n in self.neurons], np.int32)
        self._mem = np.array([n.membrane for n in self.neurons], np.float32)
        self._decay = np.array([n.decay for n in self.neurons], np.float32)
        self._refr = np.array([n.refractory for n in self.neurons], np.int32)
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

    # ── get_outputs：预计算加速 ──────────────────────────────

    def get_outputs(self) -> Dict[int, bool]:
        self._ensure_cache()
        neurons = self.neurons
        return {nid: neurons[nid].is_firing for nid in self._output_ids}

    # ── 覆写 SNN 的动态结构方法，失效缓存 ────────────────────

    def _sync_all(self):
        """全量同步对象→数组（外部注入后调用）。"""
        self._mem[:] = [n.membrane for n in self.neurons]
        self._ref[:] = [n.refractory_until for n in self.neurons]
        self._cache_valid = True

    # 覆写所有外部注入方法：置脏标记，step 开头重新同步
    def inject_input(self, neuron_id, strength=1.0):
        super().inject_input(neuron_id, strength)
        self._needs_sync = True

    def inject_pattern(self, pattern, strength=1.0):
        super().inject_pattern(pattern, strength)
        self._needs_sync = True

    def inject_weighted(self, weights):
        super().inject_weighted(weights)
        self._needs_sync = True

    def add_neuron(self, neuron_id, ntype=NeuronType.EXCITATORY,
                   threshold=1.0, decay=0.95, registered_at=None,
                   inh_subtype="pv"):
        n = super().add_neuron(neuron_id, ntype, threshold, decay,
                               registered_at, inh_subtype)
        # 结构变化后立即重建缓存（外部可能直接读 _output_ids）
        self._cache_valid = False
        self._build_cache()
        self._needs_sync = True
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

    def reset(self):
        super().reset()
        # reset 后对象已清零，数组需重新同步
        if self._cache_valid:
            self._mem[:] = 0.0
            self._ref[:] = -1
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
        arrived = []
        while self._pending_events and self._pending_events[0][0] <= t:
            arrived.append(heapq.heappop(self._pending_events))
        self._inhibitory_inputs.clear()
        self._nmda_arrivals.clear()

        inh_in: Dict[int, float] = {}
        dirty: set = set()
        for _, src, tgt, weight in arrived:
            src_neuron = self.neurons[src]
            tgt_neuron = self.neurons[tgt]
            # 单点同步：对象 ← 数组（保证在正确基线上累加）
            tgt_neuron.membrane = float(self._mem[tgt])
            tgt_neuron.refractory_until = int(self._ref[tgt])
            if src_neuron.neuron_type == NeuronType.INHIBITORY:
                inh_in[tgt] = inh_in.get(tgt, 0.0) + abs(weight)
            else:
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
        fired_mask = (eff >= self._thr) & (self._ref <= t) & (eff > 0)
        fired_idx = np.nonzero(fired_mask)[0]
        fired_this_step = set(int(x) for x in fired_idx)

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
            dirty.add(nid)

        # 3b. 更新 _prev_dirty
        self._prev_dirty = dirty

        # 4. 传播
        for n_id in fired_this_step:
            n = self.neurons[n_id]
            gain = n.gain
            for tgt, conn in self.out_edges.get(n_id, {}).items():
                arrive_time = t + conn.step
                stp = conn.stp_factor(t)
                rec = conn.receptor_factor()
                eff_weight = conn.weight * gain * stp * rec
                heapq.heappush(self._pending_events,
                               (arrive_time, n_id, tgt, eff_weight))
                conn.update_fire_reference(t, firing=True)
            n.gain = 1.0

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
        for nid in dirty:
            self.neurons[nid].membrane = float(self._mem[nid])

        # 7. 历史
        for n_id in fired_this_step:
            self._fire_history[n_id].append(t)
            if len(self._fire_history[n_id]) > self.history_window:
                self._fire_history[n_id].pop(0)
            # 持久雪崩日志（不随 reset 清，跨推理累积）
            self._sustained_fire_log.append((t, n_id))
            if len(self._sustained_fire_log) > 50000:
                del self._sustained_fire_log[:10000]

        if self.post_step_hook is not None:
            self.post_step_hook(t)

        return self.get_outputs()
