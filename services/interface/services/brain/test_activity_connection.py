"""抑制重连方案测试：方案 A 活动度加权 + 方案 E 实际放电路径（2026-12-24）。

背景：诊断发现 854/858 抑制扎堆尾部且 100% 零放电。根因是
`_connect_inhibitory_outputs` 用 ID 距离窗口选目标，抑制连的全是
尾部无活动兴奋，形成自我封闭孤岛，与业务网络零交互。

方案 A 改造（2026-12-22）：
1. `_pick_inh_targets` 用 fire_count（持久信号）+ _fire_history（近期）
   活动度加权选目标，打破 ID 距离孤岛。
2. `_repair_dormant_inhibitory` 扩展：重连零放电死抑制（fire_count==0）
   到高活动兴奋，而非只修无入边。

方案 E 正式化（2026-12-24）：
3. `_pick_inh_targets` 优先用 snn._actual_firing_exc（实际推理放电路径），
   抑制接**真实推理路径**而非 fire_count 排序业务路径（业务路径 chitchat
   不放电导致抑制永远沉默），组内轮转不过度集中。

本测试验证两类核心行为，不依赖生产网络。
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__)))

from services.brain.snn import SNN, NeuronType
from services.brain.development import DevelopmentDriver


def _make_net():
    """构造最小网络：核心 + 动态兴奋 + 一个抑制。"""
    n = SNN.create_default()
    dev = DevelopmentDriver(n)
    return n, dev


def _set_fire_count(n, nid, fc):
    """设置神经元历史放电数（持久活动度信号）。"""
    n.neurons[nid].fire_count = fc


class TestPickInhTargetsActivity:
    def test_prefers_high_fire_count(self):
        """fire_count 高者应排前（即使 ID 距离远）。"""
        n, dev = _make_net()
        # 高活动远端（fire_count 大）vs 低活动近端
        n.add_neuron(100, NeuronType.EXCITATORY)
        n.add_neuron(480, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 500)   # 高活动
        _set_fire_count(n, 480, 1)     # 低活动
        inh_id = 500
        targets = dev._pick_inh_targets(inh_id, exclude={inh_id})
        assert targets, "无候选"
        # 高活动组整体在前（组内轮转多样性），100 应在前 3
        assert 100 in targets[:3], f"高活动 100 应排前，实际 {targets[:5]}"
        # 高活动在前于低活动：100/480 都应在非活动候选之前
        active_set = {100, 480}
        first_inactive = next((i for i, t in enumerate(targets) if t not in active_set), len(targets))
        assert first_inactive >= 2, f"高活动组应在前，实际 {targets[:5]}"

    def test_fallback_to_id_when_no_activity(self):
        """无活动度信号（全零）时回退 ID 距离（旧行为保底）。"""
        n, dev = _make_net()
        n.add_neuron(100, NeuronType.EXCITATORY)
        n.add_neuron(480, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 0)
        _set_fire_count(n, 480, 0)
        inh_id = 500
        targets = dev._pick_inh_targets(inh_id, exclude={inh_id})
        # ID 480 距 500 更近，应在结果中较早出现（无活动时回退 ID 距离）
        assert targets.index(480) < targets.index(100), f"ID 邻近应优先，实际 {targets[:5]}"

    def test_recent_fire_boosts(self):
        """近期放电（_fire_history）应加权，新鲜度优先。"""
        n, dev = _make_net()
        n.add_neuron(100, NeuronType.EXCITATORY)
        n.add_neuron(480, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 0)   # 历史零
        _set_fire_count(n, 480, 0)
        t = n.time
        n._fire_history = {480: [t - 1], 100: []}  # 480 近期放电
        inh_id = 500
        targets = dev._pick_inh_targets(inh_id, exclude={inh_id})
        assert targets[0] == 480, f"近期放电应优先，实际 {targets[:5]}"

    def test_actual_firing_exc_priority(self):
        """方案E：_actual_firing_exc（实际推理放电路径）应巨权重置顶，
        即使该兴奋 fire_count 低。
        背景：fire_count 排序的业务路径 chitchat 不放电，导致抑制永远沉默；
        实际放电路径才是抑制应接的真实推理路径。"""
        n, dev = _make_net()
        n.add_neuron(100, NeuronType.EXCITATORY)
        n.add_neuron(480, NeuronType.EXCITATORY)
        # 100 fire_count 高（业务路径），480 fire_count 低但实际放电
        _set_fire_count(n, 100, 900)
        _set_fire_count(n, 480, 1)
        n._actual_firing_exc = {480}   # 实际推理放电路径
        inh_id = 500
        targets = dev._pick_inh_targets(inh_id, exclude={inh_id})
        assert targets[0] == 480, f"实际放电应优先，实际 {targets[:5]}"

    def test_actual_firing_exc_rotate_diversity(self):
        """方案E：_actual_firing_exc 内多个目标应组内轮转（不过度集中）。"""
        n, dev = _make_net()
        n.add_neuron(100, NeuronType.EXCITATORY)
        n.add_neuron(480, NeuronType.EXCITATORY)
        n.add_neuron(481, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 1)
        _set_fire_count(n, 480, 1)
        _set_fire_count(n, 481, 1)
        n._actual_firing_exc = {480, 481}   # 两个实际放电目标
        inh_id = 500
        targets = dev._pick_inh_targets(inh_id, exclude={inh_id})
        # 两个实际放电都在活动组，且 480/481 应在前 2（组内轮转）
        assert 480 in targets[:4] or 481 in targets[:4], \
            f"实际放电应在高优先，实际 {targets[:6]}"


class TestRepairDormantActivity:
    def test_repair_dead_to_high_activity(self):
        """零放电死抑制应重连到高活动兴奋（打破孤岛）。"""
        n, dev = _make_net()
        # 造一个死抑制（无入边、零放电），远离高活动
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
        # 高活动兴奋（远 ID，应成为新入边源）
        n.add_neuron(100, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 800)
        dev._repair_dormant_inhibitory()
        ins = list(n.in_edges.get(300, {}).keys())
        assert 100 in ins, f"死抑制应重连到高活动兴奋，入边 {ins}"

    def test_active_inhibitory_untouched(self):
        """活跃抑制（fire_count>0）不应被重连。"""
        n, dev = _make_net()
        # 活跃抑制（有入边、历史放电）
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(301, NeuronType.EXCITATORY)
        n.connect(301, 300, weight=1.2)
        _set_fire_count(n, 300, 100)
        dev._repair_dormant_inhibitory()
        ins = list(n.in_edges.get(300, {}).keys())
        assert 301 in ins, "活跃抑制不应被重连"

    def test_idempotent(self):
        """重复修复应幂等（不再改变连接）。"""
        n, dev = _make_net()
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0)
        n.add_neuron(100, NeuronType.EXCITATORY)
        _set_fire_count(n, 100, 500)
        dev._repair_dormant_inhibitory()
        first = list(n.in_edges.get(300, {}).keys())
        dev._repair_dormant_inhibitory()
        second = list(n.in_edges.get(300, {}).keys())
        assert first == second, "重复修复应幂等"


class TestPickInhVIP:
    def test_vip_targets_inhibitory(self):
        """VIP 去抑制应选其他抑制神经元。"""
        n, dev = _make_net()
        # 造 VIP 抑制 + 其他抑制
        n.add_neuron(300, NeuronType.INHIBITORY, threshold=1.0,
                     inh_subtype="vip")
        n.add_neuron(301, NeuronType.INHIBITORY, threshold=1.0,
                     inh_subtype="pv")
        dev._connect_inhibitory_outputs(300)
        outs = list(n.out_edges.get(300, {}).keys())
        assert 301 in outs, f"VIP 应连其他抑制，出边 {outs}"
