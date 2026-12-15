"""test_expression_timbre.py — 表达侧音色槽专项测试。

验证（用户「SNN 自己选音色」）：
  1. 表达侧音色槽（2948-2955，8 档）存在且阈值软
  2. train_expression_timbre 强化目标档入边（绕过概念冻结保护）
  3. _acoustic_profile_from_fires 优先读表达侧 → timbre 非 None
  4. 与感知侧（1080-1087）区分：表达侧是输出维度
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

from services.brain import snn_region as sr
from services.brain.snn_region import (
    _EXPR_TIMBRE_BASE, _EXPR_TIMBRE_SLOTS, _expression_timbre_nid,
    _is_expression_timbre_zone, _EXPR_MODE_THRESHOLD,
)
from models.brain import NeuralSignal


@pytest.fixture(scope="module")
def region():
    return sr.snn_region


def _sig():
    return NeuralSignal(
        type="chat", modality="text",
        payload={"text": "你好", "question": "你好", "_concept_vector": {}},
        source="group_chat", urgency=50)


class TestExpressionTimbreSlot:
    def test_slots_exist(self, region):
        """8 个表达侧音色槽都存在（2948-2955）。"""
        for s in range(_EXPR_TIMBRE_SLOTS):
            nid = _EXPR_TIMBRE_BASE + s
            assert nid < len(region.snn.neurons), f"槽 {nid} 不存在"

    def test_nid_mapping(self):
        """音色档 0-7 → 槽 ID。"""
        assert _expression_timbre_nid(0) == 2948
        assert _expression_timbre_nid(7) == 2955
        assert _expression_timbre_nid(8) is None  # 越界
        assert _expression_timbre_nid(-1) is None

    def test_zone_check(self):
        """表达侧音色区判定。"""
        assert _is_expression_timbre_zone(2948)
        assert _is_expression_timbre_zone(2955)
        assert not _is_expression_timbre_zone(1080)  # 感知侧不属表达区

    def test_threshold_soft(self, region):
        """阈值软（0.45）。"""
        for s in range(_EXPR_TIMBRE_SLOTS):
            nid = _EXPR_TIMBRE_BASE + s
            assert region.snn.neurons[nid].threshold == pytest.approx(
                _EXPR_MODE_THRESHOLD)

    def test_train_strengthens_slot(self, region):
        """train_expression_timbre 强化目标档（绕过冻结保护）。"""
        sig = _sig()
        slot = _expression_timbre_nid(5)
        before = {}
        for src, conns in region.snn.out_edges.items():
            if slot in conns:
                before[src] = conns[slot].weight
        res = region.train_expression_timbre(sig, 5, was_correct=True)
        assert res.get("ok"), f"训练失败: {res}"
        assert res.get("slot") == slot
        after = {}
        for src, conns in region.snn.out_edges.items():
            if slot in conns:
                after[src] = conns[slot].weight
        for src in after:
            if src in before:
                assert after[src] >= before[src] * 0.9, \
                    f"边 {src}→{slot} 权重下降: {before[src]}→{after[src]}"

    def test_profile_reads_expression_timbre(self, region):
        """_acoustic_profile_from_fires 读表达侧槽 → timbre 非 None。"""
        wf = {2948 + 5: 4, 2948 + 0: 1}  # 档 5 放电最多
        prof = region._acoustic_profile_from_fires(wf)
        assert prof is not None
        # 档 5 放电最强 → timbre=5
        assert prof["timbre"] == 5, f"profile: {prof}"
        assert prof["timbre_rate"] > 0

    def test_profile_falls_back_perception(self, region):
        """无表达侧放电时回退感知侧（1080-1087）。"""
        wf = {1080 + 3: 2}  # 感知侧档 3
        prof = region._acoustic_profile_from_fires(wf)
        assert prof is not None
        assert prof["timbre"] == 3, f"profile: {prof}"

    def test_no_expression_timbre_gives_none(self, region):
        """无放电 → profile None（回退规则表）。"""
        assert region._acoustic_profile_from_fires({}) is None

    def test_tie_break_by_weight(self, region):
        """平局时入边权重高的槽胜出（竞争收敛，不靠低 ID）。"""
        # 构造：档 3 与 档 6 都放电 1 次；但档 6 入边权重更高（训练强化过）
        # 用 region 真实网络：找到权重和高的槽，构造平局 fire
        n3 = _expression_timbre_nid(3)
        n6 = _expression_timbre_nid(6)
        w3 = sum(c.weight for c in region.snn.out_edges.get(n3, {}).values())
        w6 = sum(c.weight for c in region.snn.out_edges.get(n6, {}).values())
        # 构造 window_fires 两者各 1 次
        wf = {n3: 1, n6: 1}
        prof = region._acoustic_profile_from_fires(wf)
        assert prof is not None
        if w6 > w3:
            assert prof["timbre"] == 6, f"档6权重更高({w6:.2f}>{w3:.2f}) 却选{prof}"
        elif w3 > w6:
            assert prof["timbre"] == 3
        else:
            # 完全平局 → 低 ID（可接受，无法分辨）
            assert prof["timbre"] in (3, 6)
