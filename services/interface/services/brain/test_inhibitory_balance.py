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
    def _dev(self, stage="differentiated"):
        """构造发育驱动（默认成熟阶段，验证 8:1 补抑制机制）。

        动态比例（2026-12-18）：embryo 用 20:1（少抑制），differentiated
        用 8:1（成熟）。测试验证的是成熟期补抑制机制，故默认 differentiated。
        """
        n = SNN.create_default()
        dev = DevelopmentDriver(n)
        dev.stage = stage
        return dev

    def test_dynamic_ratio_embryo_sparse(self):
        """动态比例：embryo 阶段配额应宽于 differentiated（抑制少）。

        胚胎期广泛增殖、竞争未形成，抑制少（~20:1）；成熟期
        竞争收敛，抑制多（8:1）。避免胚胎期过度补抑制。
        注：proliferate 会推进 stage 到 proliferating（发育不可逆），
        故在推进前验证 embryo 的 ratio。
        """
        dev = self._dev(stage="embryo")
        assert dev._inh_ratio() == 20, "embryo 应为 20:1"
        assert dev.stage == "embryo"
        dev._proliferated_ids.clear()
        dev.proliferate(n=_INH_RATIO * 3)  # 24 个位点
        # 推进后应为 proliferating（发育不可逆，只前进）
        assert dev.stage == "proliferating", f"embryo 增殖后应推进: {dev.stage}"
        assert dev._inh_ratio() == 12, "proliferating 应为 12:1"
        # 胚胎期配额宽 → 24 位点抑制应少于 differentiated（8:1 下应≥3）
        n1 = dev.snn
        inh = sum(1 for x in n1.neurons
                  if x.id >= _DEV_START
                  and str(getattr(x, "neuron_type", "")) == "NeuronType.INHIBITORY")
        assert inh <= 3, f"embryo 配额应稀疏（≤3），实际 {inh}"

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
        """新抑制出边应连动态区兴奋（>=40），非只核心 16-27。"""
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

    def test_refill_inhibitory_gets_inputs(self):
        """补的抑制应有入边（能放电）——否则是死抑制，零抑制效果。

        根因五：生产 331 个动态区抑制中 327 个无入边 → 永不放电 →
        补了抑制但比例未真正改善（零抑制）。
        抑制必须有入边才能被激活放电，放电才抑制下游。
        """
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        # 让抑制补种有局部兴奋候选（扩展区 240+ 兴奋）
        for eid in range(240, 260):
            n.add_neuron(eid, NeuronType.EXCITATORY, threshold=1.0)
        dev._inh_debt = 1.0
        dev._stats["proliferated"] = dev._effective_max_proliferate() + 10
        created = dev.proliferate(n=3)
        assert created >= 1, "未补抑制"
        inh_ids = self._dyn_inh(n)
        assert inh_ids, "无新抑制"
        for iid in inh_ids:
            ins = list(n.in_edges.get(iid, {}).keys())
            assert ins, f"抑制神经元 {iid} 无入边 → 永不放电（零抑制）"
            assert iid in [x for x in inh_ids], "应连抑制的入边"
            # 入边源应是兴奋神经元（侧抑制回路：兴奋→抑制）
            exc_ins = [s for s in ins
                       if self._type_val(n, s) in ("exc", "EXCITATORY")]
            assert exc_ins, f"抑制 {iid} 入边无兴奋源（回路不闭合）"

    def _type_val(self, n, nid):
        """取神经元类型值（兼容枚举与字符串）。"""
        t = getattr(n.neurons[nid], "neuron_type", None)
        return t.value if hasattr(t, "value") else t

    def test_lateral_inhibition_circuit(self):
        """侧抑制回路闭合：兴奋→抑制→兴奋（同簇）。"""
        dev = self._dev()
        dev._proliferated_ids.clear()
        n = dev.snn
        inh_id = 510
        n.add_neuron(inh_id, NeuronType.INHIBITORY, threshold=1.0)
        # 造几个局部兴奋（ID 接近 510）
        exc_ids = [505, 506, 507]
        for eid in exc_ids:
            n.add_neuron(eid, NeuronType.EXCITATORY, threshold=1.0)
        dev._connect_inhibitory_outputs(inh_id)
        ins = list(n.in_edges.get(inh_id, {}).keys())
        outs = list(n.out_edges.get(inh_id, {}).keys())
        assert ins and outs, f"侧抑制回路不完整: 入边 {ins} 出边 {outs}"
        # 同簇：入边源与出边目标应在同一局部窗口（ID 接近）
        all_targets = set(ins) | set(outs)
        assert all(abs(t - inh_id) <= 1200 for t in all_targets), \
            f"侧抑制不局部: {sorted(all_targets)}"
        # 回路闭合：至少一个兴奋既是入边源又是出边目标（兴奋→抑制→同兴奋）
        overlap = set(ins) & set(outs)
        assert overlap, \
            f"侧抑制回路未闭合（无共享兴奋）: 入边 {ins} 出边 {outs}"

    def test_repair_dormant_inhibitory(self):
        """死抑制修复：无入边的抑制应被接入边（能放电）。

        根因五：生产 331 个动态区抑制中 327 个无入边 → 永不放电。
        DevelopmentDriver 构造时 _repair_dormant_inhibitory 应修复。
        """
        n = SNN(num_neurons=300)
        # 造动态区抑制（无入边，模拟死抑制）
        n.add_neuron(100, NeuronType.INHIBITORY, threshold=1.0)
        # 造局部兴奋
        n.add_neuron(101, NeuronType.EXCITATORY, threshold=1.0)
        n.add_neuron(102, NeuronType.EXCITATORY, threshold=1.0)
        dev = DevelopmentDriver(n)
        assert n.in_edges.get(100), "死抑制未修复（无入边，永不放电）"
        # 入边源应是兴奋（侧抑制回路闭合）
        ins = list(n.in_edges[100].keys())
        assert any(
            getattr(n.neurons[s], "neuron_type", None).value == "exc"
            for s in ins if hasattr(getattr(n.neurons[s], "neuron_type", None), "value")
        ), f"入边源非兴奋: {ins}"

    def test_repair_dormant_idempotent(self):
        """死抑制修复幂等：已有入边的抑制不重复接。"""
        n = SNN(num_neurons=300)
        n.add_neuron(100, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(101, NeuronType.EXCITATORY, threshold=1.0)
        dev = DevelopmentDriver(n)
        before = len(n.in_edges.get(100, {}))
        # 再次构造应幂等（不重复接入边）
        dev2 = DevelopmentDriver(n)
        after = len(n.in_edges.get(100, {}))
        assert after == before, f"死抑制修复非幂等: {before} → {after}"

    def test_stage_inferred_from_network(self):
        """stage 应从网络结构推断（重启后不重置回 embryo）。

        生产网络 4290 扩展区神经元却 stage=embryo（不持久化+走
        _refill_inhibitory 不推进），导致 _inh_ratio() 误用 20:1。
        修复：_infer_stage_from_network 按物理结构推断。
        """
        n = SNN(num_neurons=300)
        # 有扩展区神经元（240+）→ differentiated
        n.add_neuron(240, NeuronType.EXCITATORY, threshold=1.0)
        dev = DevelopmentDriver(n)
        assert dev.stage == "differentiated", f"扩展区应推断为 differentiated: {dev.stage}"
        assert dev._inh_ratio() == 8, "differentiated 应 8:1"
        # 只有动态区（40-199）→ proliferating
        # num_neurons=60 只有 0-59（无扩展区），add 50 是动态区
        n2 = SNN(num_neurons=60)
        n2.add_neuron(50, NeuronType.EXCITATORY, threshold=1.0)
        dev2 = DevelopmentDriver(n2)
        assert dev2.stage == "proliferating", f"动态区应推断为 proliferating: {dev2.stage}"
        assert dev2._inh_ratio() == 12, "proliferating 应 12:1"
        # 空网络 → embryo
        n3 = SNN.create_default()
        dev3 = DevelopmentDriver(n3)
        assert dev3.stage == "embryo", f"空网络应为 embryo: {dev3.stage}"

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


class TestBidirectionalSteadyState:
    """双向稳态（设计项第 2 点）：补抑制 + 回收低活性抑制。

    原则：抑制过量时回收"有边但从不放电"的抑制（功能性冗余），
    保留"真正放电"的抑制（功能必需）。比例是功能性的，不是结构性的。
    """

    def _dev(self):
        n = SNN.create_default()
        dev = DevelopmentDriver(n)
        dev.stage = "differentiated"
        return dev

    def test_recycle_dormant_inhibitory(self):
        """考察期已过且 fire_count=0 的抑制应被回收。"""
        dev = self._dev()
        n = dev.snn
        # 补一个抑制（有边无放电，模拟补了但没用）
        n.add_neuron(2000, NeuronType.INHIBITORY, threshold=1.0)
        n.connect(16, 2000, weight=1.2, step=1)
        n.connect(2000, 17, weight=-0.3, step=1)
        n._registered_at[2000] = 0  # 已过考察期
        # 低活性回收
        recycled = dev.recycle_zero_neurons(time=1000)
        assert recycled >= 1, f"低活性抑制未被回收: {recycled}"
        # 神经元被回收（threshold 高不可激活 = 已移除）
        assert n.neurons[2000].threshold >= 99999, \
            f"低活性抑制未回收: threshold={n.neurons[2000].threshold}"

    def test_active_inhibitory_preserved(self):
        """活跃抑制（fire_count>0）应保留，不被回收。"""
        dev = self._dev()
        n = dev.snn
        # 活跃抑制
        n.add_neuron(2001, NeuronType.INHIBITORY, threshold=1.0)
        n.connect(16, 2001, weight=1.2, step=1)
        n.connect(2001, 17, weight=-0.3, step=1)
        n._registered_at[2001] = 0
        n.neurons[2001].fire_count = 10  # 活跃
        # 低活性回收不应收活跃的
        dev.recycle_zero_neurons(time=1000)
        assert n.neurons[2001].threshold < 99999, \
            "活跃抑制被误回收"

    def test_grace_protects_new_inhibitory(self):
        """考察期内新补的抑制不回收（防误伤刚增殖）。"""
        dev = self._dev()
        n = dev.snn
        n.add_neuron(2002, NeuronType.INHIBITORY, threshold=1.0)
        n.connect(16, 2002, weight=1.2, step=1)
        n._registered_at[2002] = 990  # 刚注册（time=1000, grace=100, 990+100>1000）
        dev.recycle_zero_neurons(time=1000)
        assert n.neurons[2002].threshold < 99999, \
            "考察期内抑制被误回收"

    def test_add_neuron_writes_registered_at(self):
        """add_neuron 应写 _registered_at（前置缺陷修复）。"""
        n = SNN.create_default()
        n.time = 500
        n.add_neuron(3000, NeuronType.INHIBITORY, threshold=1.0)
        assert n._registered_at.get(3000) == 500, \
            f"add_neuron 未写注册时间: {n._registered_at.get(3000)}"

class TestPerceptionDrivenRefill:
    """感知驱动（设计项第 3 点）：从"计数"升级为"网络活动稳态"。

    双通道设计：
    - 结构通道（保底）：比例失衡必补，不受活动门控（结构安全）
    - 活动通道（感知）：比例达标但网络过兴奋 → 额外补（稳态调节）
      比例达标且活动低 → 不补（无谓膨胀）

    生物脑依据：抑制是"活动稳态"机制，不是固定比例——
    皮层兴奋/抑制平衡随活动水平动态调节。
    """

    def _dev(self):
        n = SNN.create_default()
        dev = DevelopmentDriver(n)
        dev.stage = "differentiated"
        # create_default 只有 0-39（核心区，_network_activity 不计入），
        # 先增殖到动态区（40+），活动度量才有对象。
        dev.proliferate(n=30, time=0, pressure=0.0)
        return dev

    def _activate(self, n, rate=0.6, window=20):
        """模拟网络近期活动：rate 比例的神经元在窗口内放电。"""
        t = n.time
        neurons = [x.id for x in n.neurons if 40 <= x.id]
        n._fire_history.clear()
        for i, nid in enumerate(neurons):
            for k in range(int(window * rate)):
                n._fire_history[nid].append(t - k)

    def test_network_activity_reflects_state(self):
        """活动度量：空闲→低，大量放电→高。"""
        dev = self._dev()
        self._activate(dev.snn, rate=0.0)
        idle = dev._network_activity()
        self._activate(dev.snn, rate=0.8)
        active = dev._network_activity()
        assert active > idle, f"活跃应高于空闲: {active} vs {idle}"
        assert 0.0 <= active <= 1.0

    def test_high_activity_refills_even_when_balanced(self):
        """活动通道：比例达标但过兴奋 → 仍补抑制（稳态调节）。"""
        dev = self._dev()
        n = dev.snn
        # 造结构达标（欠额 0），但活动高
        n.add_neuron(3001, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(3002, NeuronType.INHIBITORY, threshold=1.0)
        dev._rehab_count = 0
        # 强制结构达标：debt=0
        dev._inh_debt = 0.0
        self._activate(n, rate=0.8)
        created = dev._refill_inhibitory(budget=2, time=n.time)
        assert created >= 1, f"过兴奋应补抑制: created={created}"

    def test_low_activity_no_refill_when_balanced(self):
        """活动低 + 结构达标 → 不补（无谓膨胀）。"""
        dev = self._dev()
        n = dev.snn
        dev._inh_debt = 0.0
        self._activate(n, rate=0.05)
        created = dev._refill_inhibitory(budget=2, time=n.time)
        assert created == 0, f"活动低且达标不应补: created={created}"

    def test_structural_channel_not_gated_by_activity(self):
        """结构通道保底：欠抑制严重时即使活动低也必补（结构安全优先）。"""
        dev = self._dev()
        n = dev.snn
        # 欠抑制（debt 满）
        dev._inh_debt = 1.0
        self._activate(n, rate=0.0)  # 活动低
        created = dev._refill_inhibitory(budget=2, time=n.time)
        assert created >= 1, "结构欠抑制必须补（不受活动门控）"

class TestInhibitoryDifferentiation:
    """抑制分化（设计项第 4 点）：PV 快 / SST 慢 / VIP 去抑制。

    生物脑皮质 GABA 能中间神经元三种主要亚型：
    - PV（小清蛋白）：快速放电（FS），局部强抑制，靶向兴奋胞体
    - SST（生长抑素）：慢速、调制性，靶向树突
    - VIP（血管活性肠肽）：靶向其他抑制神经元 = 去抑制（抑制抑制，释放兴奋）

    实现：抑制神经元加 inh_subtype 属性，按比例分配，影响出边参数：
    - PV: step=1, w=-0.3（快、强）
    - SST: step=3, w=-0.2（慢、调制）
    - VIP: step=1, w=-0.15, 目标选其他抑制（去抑制）
    """

    def _dev(self):
        n = SNN.create_default()
        dev = DevelopmentDriver(n)
        dev.stage = "differentiated"
        dev.proliferate(n=30, time=0, pressure=0.0)
        return dev

    def _make_inhib(self, dev, nid, subtype="pv"):
        """造一个指定亚型的抑制神经元（走 add_neuron + 接线）。"""
        from services.brain.snn import NeuronType
        n = dev.snn
        n.add_neuron(nid, NeuronType.INHIBITORY, threshold=1.0)
        n.neurons[nid].inh_subtype = subtype
        dev._connect_inhibitory_outputs(nid)
        return n.neurons[nid]

    def test_subtype_default_pv(self):
        """默认亚型为 PV（快速）。"""
        dev = self._dev()
        n = self._make_inhib(dev, 3100, "pv")
        assert n.inh_subtype == "pv"

    def test_subtype_assignable(self):
        """亚型可赋值（sst/vip）。"""
        dev = self._dev()
        for sub in ("pv", "sst", "vip"):
            n = self._make_inhib(dev, 3100 + hash(sub) % 10, sub)
            assert n.inh_subtype == sub

    def test_pv_fast_strong(self):
        """PV 出边 step=1、权重 -0.3（快强）。"""
        dev = self._dev()
        nid = 3200
        self._make_inhib(dev, nid, "pv")
        out = dev.snn.out_edges.get(nid, {})
        assert out, "PV 应有出边"
        for _, c in out.items():
            assert c.step == 1, f"PV step 应=1: {c.step}"
            assert abs(c.weight) >= 0.25, f"PV 权重应强: {c.weight}"

    def test_sst_slow_modulatory(self):
        """SST 出边 step>1、权重较缓（慢调制）。"""
        dev = self._dev()
        nid = 3201
        self._make_inhib(dev, nid, "sst")
        out = dev.snn.out_edges.get(nid, {})
        assert out, "SST 应有出边"
        slow = [c for _, c in out.items() if c.step > 1]
        assert slow, f"SST 应有慢边（step>1）: {[c.step for _,c in out.items()]}"
        for _, c in out.items():
            assert abs(c.weight) < 0.25, f"SST 权重应缓: {c.weight}"

    def test_vip_disinhibits_other_inhib(self):
        """VIP 目标选其他抑制神经元（去抑制）。"""
        dev = self._dev()
        # 先造一个 PV 抑制
        self._make_inhib(dev, 3300, "pv")
        # 再造 VIP
        nid = 3301
        self._make_inhib(dev, nid, "vip")
        out = dev.snn.out_edges.get(nid, {})
        assert out, "VIP 应有出边"
        # VIP 出边应至少有一条指向其他抑制神经元
        inh_targets = [
            t for t, c in out.items()
            if getattr(dev.snn.neurons[t], "neuron_type", None) is not None
            and getattr(dev.snn.neurons[t], "neuron_type", None).value == "inh"
        ]
        assert inh_targets, f"VIP 应连向其他抑制: {list(out.keys())}"
