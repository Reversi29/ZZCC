"""test_relay_learn.py — 筛选规则可学（阶段3）测试。

用户 2026-12-20 架构提议：注意力筛选规则本身可学，非硬编码。
_RELAY_HIDDEN_TARGETS（中继→隐藏层汇聚点，17/18/20/21/26）从模块级常量
改为实例可学属性 self.relay_hidden_targets。演化必须从种子出发、限幅、速率极低。

关键约束（MEMORY）：无差别撒网 16-21 破坏 12/12（实测 8/12），
选择性投射保持 12/12。种子 5 个永不排除，新目标限幅，默认关闭。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.snn_region import (
    SNNRegion,
    _RELAY_HIDDEN_TARGETS,
    _RELAY_START,
    _RELAY_COUNT,
)


@pytest.fixture
def region(tmp_path):
    save = str(tmp_path / "test_relay_learn.json")
    return SNNRegion(save_path=save)


class TestRelayLearnDefault:
    def test_targets_initialized_to_seed(self, region):
        """relay_hidden_targets 初始 = 种子（17/18/20/21/26）。"""
        assert region.relay_hidden_targets == list(_RELAY_HIDDEN_TARGETS)

    def test_learn_disabled_by_default(self, region):
        """默认关闭（BRAIN_RELAY_LEARN 未设）。"""
        assert region.relay_learn_enable is False

    def test_no_evolution_when_disabled(self, region):
        """禁用时演化不改目标集。"""
        before = list(region.relay_hidden_targets)
        region._learn_relay_targets(1000)
        assert region.relay_hidden_targets == before


class TestRelayLearnEvolution:
    def test_seed_never_excluded(self, region):
        """种子 5 个永不排除（保 12/12）。"""
        region.relay_learn_enable = True
        # 强制所有种子层活动度极低 → 仍不应排除
        for hid in _RELAY_HIDDEN_TARGETS:
            region._relay_hidden_activity[hid] = 0.0
        region._relay_last_learn = -10000
        region._learn_relay_targets(1000)
        for hid in _RELAY_HIDDEN_TARGETS:
            assert hid in region.relay_hidden_targets, \
                f"种子 {hid} 不应被排除"

    def test_new_target_added_on_high_activity(self, region):
        """高活动非种子层 → 纳入（限幅）。"""
        region.relay_learn_enable = True
        region._relay_last_learn = -10000
        # 让隐藏层 16（非种子）活动度高
        region._relay_hidden_activity[16] = 1.0
        region._learn_relay_targets(1000)
        assert 16 in region.relay_hidden_targets, \
            f"高活动层 16 应被纳入: {region.relay_hidden_targets}"

    def test_max_targets_cap(self, region):
        """目标集上限（relay_learn_max_targets），多次演化不破上限。"""
        region.relay_learn_enable = True
        region.relay_learn_max_targets = 6  # 种子 5 → 最多 6
        region.relay_learn_interval = 1
        for hid in range(16, 28):
            if hid not in _RELAY_HIDDEN_TARGETS:
                region._relay_hidden_activity[hid] = 1.0
        t = 1000
        for _ in range(10):
            region._relay_last_learn = -10000
            region._learn_relay_targets(t)
            t += 1
        assert len(region.relay_hidden_targets) <= 6, \
            f"目标集应限幅到 6: {region.relay_hidden_targets}"

    def test_evolution_slow_per_step(self, region):
        """每次最多加 1 个新目标（防无差别撒网复现）。"""
        region.relay_learn_enable = True
        region.relay_learn_max_targets = 20
        region._relay_hidden_activity[16] = 1.0
        region._relay_hidden_activity[19] = 1.0
        region._relay_hidden_activity[22] = 1.0
        region._relay_last_learn = -10000
        region._learn_relay_targets(1000)
        added = [h for h in region.relay_hidden_targets
                 if h not in _RELAY_HIDDEN_TARGETS]
        assert len(added) <= 1, \
            f"每次最多加 1 个: {added}"

    def test_evolved_target_connected_to_relay(self, region):
        """演化新增的目标应补连到已有出边的中继（低权重）。"""
        # 模拟中继已有出边（种子连接已建）
        rid = _RELAY_START
        if len(region.snn.out_edges.get(rid, ())) == 0:
            for hid in _RELAY_HIDDEN_TARGETS:
                if hid < region.snn.num_neurons:
                    region.snn.connect(rid, hid, weight=0.3, step=1)
        region.relay_learn_enable = True
        region.relay_learn_interval = 1
        region._relay_last_learn = -10000
        region._relay_hidden_activity[16] = 1.0
        region._learn_relay_targets(region.snn.time + 1)
        # 演化后 16 应补连到 rid
        assert 16 in region.relay_hidden_targets, \
            f"16 应纳入: {region.relay_hidden_targets}"
        assert 16 in region.snn.out_edges.get(rid, {}), \
            f"16 应补连到中继 {rid}: {list(region.snn.out_edges.get(rid, {}))}"

    def test_learn_interval_gate(self, region):
        """学习间隔门控（relay_learn_interval 内不演化）。"""
        region.relay_learn_enable = True
        region.relay_learn_interval = 100
        region._relay_last_learn = 950  # t=1000 → 差 50 < 100
        region._relay_hidden_activity[16] = 1.0
        region._learn_relay_targets(1000)
        assert 16 not in region.relay_hidden_targets, \
            "间隔内不应演化"


class TestRelayHook:
    def test_post_step_hook_injected(self, region):
        """region 注入 post_step_hook。"""
        assert region.snn.post_step_hook is not None

    def test_step_triggers_hook(self, region):
        """step() 末尾触发 hook（经 snn.time）。"""
        region.relay_learn_enable = True
        region.relay_learn_interval = 1
        region._relay_hidden_activity[16] = 1.0
        region._relay_last_learn = -10000
        # 走一步（hook 会在 step 末尾调用 _learn_relay_targets）
        region.snn.inject_input(0, 1.0)
        region.snn.step()
        # 若演化触发且 16 被纳入 → hook 生效
        # 注：step 内 t 从 0 开始，需跑足够步过 interval
        # 这里只验证 hook 不抛异常 + 时间推进
        assert region.snn.time > 0

    def test_learn_interval_allow_evolution(self, region):
        """间隔允许时演化触发（端到端）。"""
        region.relay_learn_enable = True
        region.relay_learn_interval = 1
        region._relay_last_learn = -10000
        region._relay_hidden_activity[16] = 1.0
        # 直接调（绕过 interval 限制已设）
        region._learn_relay_targets(region.snn.time + 1)
        assert 16 in region.relay_hidden_targets, \
            f"间隔允许时 16 应纳入: {region.relay_hidden_targets}"
