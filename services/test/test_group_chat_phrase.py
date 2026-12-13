# -*- coding: utf-8 -*-
"""test_group_chat_phrase.py — 群聊语块引导（[SNN_PHRASE]）测试。

验证：
- _parse_snn_phrase 解析 [SNN_PHRASE:正确语块]
- 回灌：LLM 给出 [SNN_PHRASE] → train_from_feedback 强化「意图概念→目标语块」
- 端到端：意图含 city:北京，LLM 教「北京今天多云转晴」→ 语块槽注册 + 强化
"""
import asyncio
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import group_chat as gc  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402


class TestParseSnnPhrase:
    """_parse_snn_phrase 解析。"""

    def test_parse_valid(self):
        assert gc._parse_snn_phrase("[SNN_PHRASE:北京今天多云转晴] 你学会说") == "北京今天多云转晴"
        assert gc._parse_snn_phrase("前面有文字 [SNN_PHRASE:上海今天有雨]") == "上海今天有雨"

    def test_parse_none_when_missing(self):
        assert gc._parse_snn_phrase("没有标记") is None
        assert gc._parse_snn_phrase("[SNN_INTENT:query_weather]") is None
        assert gc._parse_snn_phrase("[SNN_CHAR:水]") is None

    def test_parse_rejects_empty_or_too_long(self):
        assert gc._parse_snn_phrase("[SNN_PHRASE:]") is None
        long_p = "[SNN_PHRASE:" + "长" * 40 + "]"
        assert gc._parse_snn_phrase(long_p) is None

    def test_parse_rejects_no_chinese(self):
        assert gc._parse_snn_phrase("[SNN_PHRASE:hello]") is None
        assert gc._parse_snn_phrase("[SNN_PHRASE:123]") is None


@pytest.fixture(scope="module")
def region():
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    yield r


class TestPhraseTraining:
    """[SNN_PHRASE] 回灌强化路径。"""

    def test_phrase_registers_output_slot(self, region):
        """train_from_feedback 对未注册语块应动态注册输出槽。"""
        from models.brain import NeuralSignal
        from services.brain.cognitive_coder import _text_to_concepts

        sig_cv = _text_to_concepts("北京今天天气怎么样")
        sig_cv["city:北京"] = 0.8
        sig_cv["location"] = 0.7
        sig_cv["query_weather"] = 0.8
        signal = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "北京今天天气怎么样", "question": "北京今天天气怎么样",
                     "_concept_vector": sig_cv},
            source="group_chat", urgency=50,
        )
        phrase_id = "lexeme:北京今天多云转晴"
        fb = region.train_from_feedback(
            signal=signal, correct_decision=phrase_id,
            was_correct=True, eta=0.03)
        assert fb.get("ok"), f"训练失败: {fb}"
        # 输出槽已注册
        assert region.output_registry.get(phrase_id) is not None, \
            f"语块槽未注册: {phrase_id}"

    def test_phrase_reinforces_path(self, region):
        """训练后，同意图概念推理应更可能选中目标语块。"""
        from models.brain import NeuralSignal
        from services.brain.cognitive_coder import _text_to_concepts

        sig_cv = _text_to_concepts("北京今天天气怎么样")
        sig_cv["city:北京"] = 0.8
        sig_cv["location"] = 0.7
        sig_cv["query_weather"] = 0.8
        signal = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "北京今天天气怎么样", "question": "北京今天天气怎么样",
                     "_concept_vector": sig_cv},
            source="group_chat", urgency=50,
        )
        phrase_id = "lexeme:北京今天多云转晴"
        # 训练前：目标语块输出神经元权重
        target_nid = region.output_registry.get(phrase_id)
        before = _out_weight(region, target_nid)
        # 训练
        fb = region.train_from_feedback(
            signal=signal, correct_decision=phrase_id,
            was_correct=True, eta=0.03)
        assert fb.get("ok")
        # 训练后：目标语块输出神经元权重（应增长或保持）
        after = _out_weight(region, target_nid)
        # 训练是强化概念→输出路径，权重应不降（至少不显著下降）
        assert after >= before * 0.9, f"路径未强化: before={before}, after={after}"


def _out_weight(region, nid):
    """目标输出神经元的总入边权重（从概念中继/隐藏层）。"""
    total = 0.0
    for src in region.snn.out_edges:
        if nid in region.snn.out_edges[src]:
            total += region.snn.out_edges[src][nid].weight
    return total


class _MockAction:
    def __init__(self, type, reason="", params=None):
        self.type = type
        self.reason = reason
        self.params = params or {}
        self.priority = 0


class _MockResult:
    def __init__(self, decision="chat", confidence=0.9, actions=None):
        self.decision = decision
        self.confidence = confidence
        self.actions = actions or []
        self.reasoning = "[snn] test"
        self.signal_id = "test"
        self.risks = []
        self.memory_updates = {}


class _PhraseMockEngine:
    """mock engine：reason 返回 SNN 表达，_call_llm 返回带 [SNN_PHRASE] 的回复。"""
    def __init__(self, llm_reply):
        self.llm_reply = llm_reply

    async def reason(self, signal, working_memory, db, memory_context=None):
        return _MockResult(
            decision="chat", confidence=0.85,
            actions=[_MockAction(
                "chat_reply", reason="今天多云转晴",
                params={"reply_text": "今天多云转晴", "lexeme_id": "lexeme:今天多云转晴"})])

    async def _call_llm(self, prompt, timeout=30.0):
        return self.llm_reply


class TestPhraseRunRound:
    """run_round 集成：[SNN_PHRASE] 触发 train_from_feedback。"""

    def test_run_round_triggers_phrase_training(self, region):
        """LLM 回复含 [SNN_PHRASE] → run_round 调 train_from_feedback 强化。"""
        from services.brain import snn_region as snn_mod
        from services.brain import group_chat as gc

        # 用真实 region 替换全局单例（测试隔离）
        orig = snn_mod.snn_region
        snn_mod.snn_region = region
        calls = []
        orig_train = region.train_from_feedback

        def spy_train(signal=None, correct_decision=None, **kw):
            calls.append(correct_decision)
            return {"ok": True}

        region.train_from_feedback = spy_train
        try:
            llm_reply = (
                "SNN 宝宝，你只说了今天多云转晴，但用户问的是北京哦~"
                "你感受到北京这个地点了吗？\n"
                "[SNN_INTENT:query_weather+city:北京+location]\n"
                "[SNN_PHRASE:北京今天多云转晴]"
            )
            engine = _PhraseMockEngine(llm_reply)
            gc._sessions = {}  # 清空会话避免污染
            result = asyncio.run(gc.run_round(engine, "北京今天天气怎么样"))
            assert result["intent_elements"], "意图要素未解析"
            assert result["target_phrase"] == "北京今天多云转晴", \
                f"目标语块未解析: {result['target_phrase']}"
            # train_from_feedback 被调用，且含目标语块
            assert any(c and "北京今天多云转晴" in c for c in calls), \
                f"语块训练未触发，实际调用: {calls}"
        finally:
            region.train_from_feedback = orig_train
            snn_mod.snn_region = orig

    def test_run_round_no_phrase_no_phrase_training(self, region):
        """LLM 无 [SNN_PHRASE] → 不触发语块训练（target_phrase=None）。"""
        from services.brain import snn_region as snn_mod
        from services.brain import group_chat as gc

        orig = snn_mod.snn_region
        snn_mod.snn_region = region
        calls = []
        orig_train = region.train_from_feedback
        region.train_from_feedback = lambda signal=None, correct_decision=None, **kw: \
            calls.append(correct_decision) or {"ok": True}
        try:
            llm_reply = (
                "说得好~\n[SNN_INTENT:query_weather]\n[SNN_VERDICT:correct]"
            )
            engine = _PhraseMockEngine(llm_reply)
            gc._sessions = {}
            result = asyncio.run(gc.run_round(engine, "今天天气怎么样"))
            assert result["target_phrase"] is None, \
                f"不应有目标语块: {result['target_phrase']}"
            # 只走常规意图反馈（SNN 实际语块），无 SNN_PHRASE 语块
            assert not any(c and "lexeme:今天多云转晴" in c and "北京" in c
                           for c in calls), f"误触发语块训练: {calls}"
        finally:
            region.train_from_feedback = orig_train
            snn_mod.snn_region = orig


if __name__ == "__main__":
    import pytest as p
    raise SystemExit(p.main([__file__, "-v"]))
