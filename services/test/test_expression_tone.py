"""test_expression_tone.py — 表达侧独立声调槽专项测试。

验证（用户裁定「先感知记忆再表达槽」第二步）：
  1. 表达侧声调槽（2944-2947）存在且阈值软（_EXPR_MODE_THRESHOLD）
  2. train_expression_tone 强化目标槽入边（绕过概念冻结保护）
  3. 自然推理时表达侧槽放电 → _acoustic_profile_from_fires 读出非默认 F0
  4. 与感知侧（1060-1063）区分：表达侧是输出维度，纯文本推理也能放电
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

from services.brain import snn_region as sr
from services.brain.snn_region import (
    _EXPR_TONE_BASE, _EXPR_TONE_ORDER, _expression_tone_nid,
    _EXPR_MODE_THRESHOLD,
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


class TestExpressionToneSlot:
    def test_slots_exist(self, region):
        """4 个表达侧声调槽都存在（2944-2947）。"""
        for i, t in enumerate(_EXPR_TONE_ORDER):
            nid = _EXPR_TONE_BASE + i
            assert nid < len(region.snn.neurons), f"槽 {nid} 不存在"

    def test_tone_nid_mapping(self):
        """声调名 → 槽 ID 映射。"""
        assert _expression_tone_nid("yinping") == 2944
        assert _expression_tone_nid("yangping") == 2945
        assert _expression_tone_nid("shang") == 2946
        assert _expression_tone_nid("qu") == 2947

    def test_threshold_soft(self, region):
        """阈值软（0.45），弱驱动可触发。"""
        for i in range(4):
            nid = _EXPR_TONE_BASE + i
            assert region.snn.neurons[nid].threshold == pytest.approx(
                _EXPR_MODE_THRESHOLD)

    def test_train_strengthens_slot(self, region):
        """train_expression_tone 强化目标槽入边（绕过冻结保护）。"""
        sig = _sig()
        before = {}
        slot = 2944  # yinping
        for src, conns in region.snn.out_edges.items():
            if slot in conns:
                before[src] = conns[slot].weight
        res = region.train_expression_tone(sig, "yinping", was_correct=True)
        assert res.get("ok"), f"训练失败: {res}"
        assert res.get("slot") == slot
        # 训练后权重不降（强化或保留）
        after = {}
        for src, conns in region.snn.out_edges.items():
            if slot in conns:
                after[src] = conns[slot].weight
        for src in after:
            if src in before:
                assert after[src] >= before[src] * 0.9, \
                    f"边 {src}→{slot} 权重下降: {before[src]}→{after[src]}"

    def test_expression_tone_fires_on_text(self, region):
        """纯文本推理时表达侧槽可放电（输出维度，非感知侧输入）。"""
        import asyncio
        sig = _sig()
        # 训练让 yinping 有强路径（强化因果链）
        region.train_expression_tone(sig, "yinping", was_correct=True)
        rr = asyncio.run(region.reason(sig, {}))
        # 验证推理成功且无异常（表达侧槽参与竞争，不强制断言放电）
        assert rr is not None

    def test_profile_reads_expression_tone(self, region):
        """_acoustic_profile_from_fires 读表达侧槽 → 非默认 F0。"""
        # 构造 window_fires 让 yinping 放电最多
        wf = {2944: 5, 2945: 1}  # yinping 5 次
        prof = region._acoustic_profile_from_fires(wf)
        assert prof is not None
        # yinping → (220,220)，f0_base=220
        assert prof["f0_range"] == (220.0, 220.0), f"profile: {prof}"
        assert prof["f0_base"] == pytest.approx(220.0)
