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

    def test_connect_inhibitory_targets_extension(self):
        """新抑制应连向动态区/扩展区兴奋（局部抑制），非只核心 16-27。

        bug：str(NeuronType.EXCITATORY)='NeuronType.EXCITATORY' 不匹配
        ('EXCITATORY','exc') → targets 恒空 → 回退连核心隐藏层 16-27。
        修复用 .value 比较后，应能连到 240+ 扩展区兴奋。
        """
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        # 造一个扩展区兴奋 + 新抑制（add_neuron 后才能 connect）
        n.add_neuron(500, NeuronType.EXCITATORY, threshold=1.0)
        inh_id = 510
        n.add_neuron(inh_id, NeuronType.INHIBITORY, threshold=1.0)
        dev._connect_inhibitory_outputs(inh_id)
        out = n.out_edges.get(inh_id, {})
        targets = list(out.keys())
        assert targets, "新抑制无出边"
        # 应连动态区/扩展区兴奋（>=40），非只核心 16-27
        assert any(t >= _DEV_START for t in targets), \
            f"新抑制未连动态区/扩展区兴奋，仅连核心 {targets}"
        # 扩展区兴奋 500 应有机会被选中（461 候选随机取 3，不强制）
        # 用多次尝试统计：50 次里至少一次连到 500
        hit = 0
        for _ in range(50):
            n.out_edges.get(inh_id, {}).clear()
            dev._connect_inhibitory_outputs(inh_id)
            if 500 in n.out_edges.get(inh_id, {}):
                hit += 1
        assert hit > 0, f"50 次尝试从未连到扩展区兴奋 500"

    def _dyn_inh(self, n):
        """动态区（>=40）的抑制神经元 ID 列表。"""
        return [x.id for x in n.neurons
                if x.id >= _DEV_START
                and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY"]

    def test_refill_inhibitory_when_quota_exhausted(self):
        """增殖额度耗尽（remaining<=0）时仍应独立补抑制。

        根因二：_stats[proliferated]=360 > effective_max=200 → remaining=0，
        普通增殖直接 return 0，但网络仍严重欠抑制（生产 exc=2682/inh=4）。
        抑制补种是修复失衡而非扩容，不应被额度卡死。
        """
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        # 模拟欠抑制：强制配额满（_inh_debt=1.0 表示需补 1 个抑制）
        dev._inh_debt = 1.0
        # 人为耗尽增殖额度（模拟生产 360 > 200）
        dev._stats["proliferated"] = dev._effective_max_proliferate() + 10
        inh_before = len(self._dyn_inh(n))
        created = dev.proliferate(n=4)
        inh_after = len(self._dyn_inh(n))
        assert created >= 1, "增殖额度耗尽时未补抑制（抑制通路被额度卡死）"
        assert inh_after > inh_before, "抑制补种未增加实际抑制神经元"

    def test_refill_inhibitory_respects_rebuilt_debt(self):
        """重建 _inh_debt=1.0（欠抑制）时应立即触发补抑制。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        # 强制欠抑制配额满（生产场景 exc=2682/inh=4 → debt=1.0）
        dev._inh_debt = 1.0
        dev._stats["proliferated"] = dev._effective_max_proliferate() + 10
        created = dev.proliferate(n=2)
        assert created >= 1, "欠抑制（debt=1.0）未触发补抑制"

    def test_development_cycle_saturated_refills_inhibitory(self):
        """run_development_cycle 在增殖额度饱和时应补抑制（修复失衡）。

        根因三：run_development_cycle 中
        if proliferated>=effective_max: recycle_zero_neurons（只回收）
        if proliferated<effective_max: proliferate（永不执行）
        生产 _stats[proliferated]=360 >= effective_max=200 恒走饱和分支，
        永不进 proliferate → 我在 proliferate 内加的独立补抑制通路
        永远不触发（670:1 失衡持续）。
        """
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        dev._inh_debt = 1.0  # 欠抑制
        dev._stats["proliferated"] = dev._effective_max_proliferate() + 10
        inh_before = len(self._dyn_inh(n))
        dev.run_development_cycle(time=1)
        inh_after = len(self._dyn_inh(n))
        assert inh_after > inh_before, \
            "饱和分支未补抑制（run_development_cycle 拦截了抑制通路）"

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
