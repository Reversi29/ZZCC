"""test_inhibitory_balance.py — 抑制神经元接线修复 + 增殖补抑制。

背景：核心区抑制神经元 28-31 只有出边无入边 → 永不放电 → 提供零抑制，
兴奋:抑制 558:1 失衡（生产实测）。修复两处：
1. snn._ensure_inhibitory_connected() 幂等接线（load/create_default 调用）
2. development.proliferate 按 _INH_RATIO 比例补抑制神经元
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn import SNN, NeuronType
from services.brain.development import DevelopmentDriver, _INH_RATIO, _DEV_START


class TestInhibitoryInputRepair:
    def test_core_inhibitory_gets_inputs(self):
        """create_default 后抑制神经元应有入边。"""
        n = SNN.create_default()
        for inh in range(28, 32):
            assert n.in_edges.get(inh), f"抑制神经元 {inh} 无入边"

    def test_inhibitory_can_fire(self):
        """接入边后抑制神经元能放电。"""
        n = SNN.create_default()
        # 刺激兴奋隐藏层 → 抑制神经元应被激活
        for _ in range(6):
            for hid in range(16, 28):
                n.neurons[hid].membrane = 1.2
                n.neurons[hid].is_firing = True
            n.step()
        fired = [n.neurons[i].fire_count for i in range(28, 32)]
        assert any(f > 0 for f in fired), f"抑制神经元从未放电: {fired}"

    def test_idempotent(self):
        """幂等：重复调用不重复加边。"""
        n = SNN.create_default()
        before = sum(len(n.in_edges.get(i, {})) for i in range(28, 32))
        added = n._ensure_inhibitory_connected()
        after = sum(len(n.in_edges.get(i, {})) for i in range(28, 32))
        assert added == 0
        assert after == before

    def test_main_reasoning_path_intact(self):
        """修复不破坏主推理路径（expense+low → auto_approve）。"""
        n = SNN.create_default()
        for _ in range(6):
            for src in [0, 12]:
                n.neurons[src].membrane = 1.0
                n.neurons[src].is_firing = True
            n.step()
        assert n.neurons[32].fire_count > 0, "auto_approve 应被激活"


class TestProliferateInhibitory:
    def _dev(self):
        n = SNN.create_default()
        return DevelopmentDriver(n)

    def test_proliferate_adds_inhibitory(self):
        """增殖后应有抑制神经元（非仅兴奋）。"""
        dev = self._dev()
        # 清空已有增殖集合，强制从 40 开始
        dev._proliferated_ids.clear()
        n = dev.snn
        created = dev.proliferate(n=16)
        assert created > 0
        # 检查增殖区是否有抑制神经元
        dyn_inh = [x.id for x in n.neurons
                   if x.id >= _DEV_START
                   and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY"]
        assert dyn_inh, "增殖未产生抑制神经元"

    def test_inhibitory_ratio_respected(self):
        """抑制比例应接近 _INH_RATIO（每 8 个兴奋补 1 个抑制）。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        dev.proliferate(n=_INH_RATIO * 3)  # 24 个 → 约 3 个抑制
        n = dev.snn
        dyn_exc = sum(1 for x in n.neurons
                      if x.id >= _DEV_START
                      and str(getattr(x, "neuron_type", "")) == "NeuronType.EXCITATORY")
        dyn_inh = sum(1 for x in n.neurons
                      if x.id >= _DEV_START
                      and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY")
        assert dyn_inh >= 1
        assert dyn_inh <= dyn_exc / 2, f"抑制过多: {dyn_inh} vs 兴奋 {dyn_exc}"

    def test_inhibitory_has_outputs(self):
        """新抑制神经元应有抑制性出边。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        dev.proliferate(n=_INH_RATIO * 2)
        n = dev.snn
        inh_ids = [x.id for x in n.neurons
                   if x.id >= _DEV_START
                   and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY"]
        assert inh_ids
        for iid in inh_ids:
            assert n.out_edges.get(iid), f"抑制神经元 {iid} 无出边"

    def _dyn_inh(self, n):
        """动态区（>=40）的抑制神经元 ID 列表。"""
        return [x.id for x in n.neurons
                if x.id >= _DEV_START
                and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY"]

    def test_small_batch_adds_inhibitory(self):
        """小批量增殖（n=3，单次不足 _INH_RATIO）也应按比例补抑制。

        根因修复：旧逻辑 is_inhib=(idx>0 and idx%_INH_RATIO==0) 依赖
        调用内下标，小批量（idx<8）时恒假 → 抑制永不补（生产 4290
        扩展区神经元 0 抑制）。新逻辑按全局 exc/inh 实际比例算缺口，
        与批量大小无关。
        """
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        for _ in range(4):
            dev.proliferate(n=3)
        inh = self._dyn_inh(n)
        assert inh, "小批量增殖未补抑制（idx%RATIO 依赖调用内下标的回归）"

    def test_inhibition_ratio_converges(self):
        """多次增殖后新增神经元中 exc:inh 应接近目标，而非无限失衡。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        # 只统计真正增殖的 ID（_proliferated_ids），避免 add_neuron
        # 填充的中间默认神经元污染兴奋计数
        for _ in range(6):
            dev.proliferate(n=3)
        proled = set(dev._proliferated_ids)
        new_exc = sum(1 for x in n.neurons
                      if x.id in proled
                      and str(getattr(x, "neuron_type", "")) == "NeuronType.EXCITATORY")
        new_inh = sum(1 for x in n.neurons
                      if x.id in proled
                      and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY")
        assert new_inh >= 2, f"新增抑制不足: {new_inh} (新兴奋 {new_exc})"
        # 新增部分比例应接近目标（1:8，宽容到 1:16）
        assert new_exc / max(1, new_inh) <= _INH_RATIO * 2, \
            f"新增比例失衡: {new_exc}:{new_inh}"

    def test_over_inhibition_no_overcorrect(self):
        """已达标时不再补抑制（防矫枉过正导致过度抑制）。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        dev.proliferate(n=8)
        before = len(self._dyn_inh(n))
        # 已达标后再增殖，不应再补（比例已在目标内）
        dev.proliferate(n=8)
        after = len(self._dyn_inh(n))
        # 达标后增量应远小于未达标期（本例已达标，增量应 <=2）
        assert after - before <= 2, \
            f"已达标仍大量补抑制: {before}→{after}"
