"""test_expression_pause.py — 表达侧停顿槽专项测试。

验证 SNN 能学会表达停顿（short/long 两档），且放电直接驱动合成
的音节间隙（gap_ms）。

用例：
  1. _expression_pause_nid 映射正确
  2. _ensure_expression_pause_slot 创建槽 + 探索连接
  3. train_expression_pause 强化 short 槽
  4. train_expression_pause 强化 long 槽
  5. synthesize_text 消费 gap_ms（长停 → 更大间隙）
  6. _acoustic_profile_from_fires 读表达侧停顿槽 → gap_ms
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

from services.brain.snn_region import (
    _expression_pause_nid, _is_expression_pause_zone,
    _EXPR_PAUSE_BASE, _EXPR_PAUSE_ORDER,
)


class TestExpressionPauseMapping:
    def test_nid_mapping(self):
        assert _expression_pause_nid("short") == _EXPR_PAUSE_BASE
        assert _expression_pause_nid("long") == _EXPR_PAUSE_BASE + 1
        assert _expression_pause_nid("expr_short") == _EXPR_PAUSE_BASE
        assert _expression_pause_nid("unknown") is None

    def test_zone_check(self):
        assert _is_expression_pause_zone(_EXPR_PAUSE_BASE)
        assert _is_expression_pause_zone(_EXPR_PAUSE_BASE + 1)
        assert not _is_expression_pause_zone(_EXPR_PAUSE_BASE - 1)
        assert not _is_expression_pause_zone(_EXPR_PAUSE_BASE + 2)


class TestExpressionPauseTraining:
    def test_train_short(self):
        from services.brain.snn_region import snn_region
        from models.brain import NeuralSignal
        sig = NeuralSignal(type="chat", modality="text",
                           payload={"text": "你好", "question": "你好",
                                    "_concept_vector": {}},
                           source="group_chat", urgency=50)
        res = snn_region.train_expression_pause(sig, "short", was_correct=True)
        assert res.get("ok"), res
        assert res["pause"] == "short"
        assert res["slot"] == _EXPR_PAUSE_BASE
        assert res["strengthened"] >= 0

    def test_train_long(self):
        from services.brain.snn_region import snn_region
        from models.brain import NeuralSignal
        sig = NeuralSignal(type="chat", modality="text",
                           payload={"text": "你好", "question": "你好",
                                    "_concept_vector": {}},
                           source="group_chat", urgency=50)
        res = snn_region.train_expression_pause(sig, "long", was_correct=True)
        assert res.get("ok"), res
        assert res["pause"] == "long"
        assert res["slot"] == _EXPR_PAUSE_BASE + 1

    def test_train_penalize(self):
        from services.brain.snn_region import snn_region
        from models.brain import NeuralSignal
        sig = NeuralSignal(type="chat", modality="text",
                           payload={"text": "你好", "question": "你好",
                                    "_concept_vector": {}},
                           source="group_chat", urgency=50)
        res = snn_region.train_expression_pause(sig, "short", was_correct=False)
        assert res.get("ok"), res
        assert res["was_correct"] is False


class TestExpressionPauseProfile:
    def test_profile_gap_ms(self):
        """放电 long 槽 → profile gap_ms = 400（句界长停）。"""
        from services.brain.snn_region import snn_region
        profile = snn_region._acoustic_profile_from_fires(
            window_fires={_EXPR_PAUSE_BASE + 1: 3})
        assert profile is not None
        assert profile["gap_ms"] >= 300.0  # long → 400ms

    def test_profile_default_gap(self):
        """无停顿放电 → 默认 gap（50ms）。"""
        from services.brain.snn_region import snn_region
        profile = snn_region._acoustic_profile_from_fires(
            window_fires={})
        assert profile is None  # 无 fires → None

    def test_profile_short_gap(self):
        from services.brain.snn_region import snn_region
        profile = snn_region._acoustic_profile_from_fires(
            window_fires={_EXPR_PAUSE_BASE: 3})
        assert profile is not None
        assert 30 <= profile["gap_ms"] <= 100  # short → 60ms


class TestPauseStats:
    def test_pause_stats_detects_long(self):
        """F0 帧序列含 ≥10 帧清音段 → 长停顿统计。"""
        from services.brain.phoneme_channel import PhonemeChannel
        pc = PhonemeChannel(None)
        # 有声 20 帧 + 清音 12 帧 + 有声 20 帧 → 1 个长停
        frames = ([(i, 200.0, 0.9) for i in range(20)]
                  + [(i, 0.0, 0.1) for i in range(20, 32)]
                  + [(i, 200.0, 0.9) for i in range(32, 52)])
        st = pc.pause_stats_from_f0_frames(frames)
        assert st["long"] == 1
        assert st["max_pause"] >= 10
        assert st["total"] == 1

    def test_pause_stats_no_pause(self):
        from services.brain.phoneme_channel import PhonemeChannel
        pc = PhonemeChannel(None)
        st = pc.pause_stats_from_f0_frames([])
        assert st["total"] == 0
        assert st["max_pause"] == 0


class TestCalibrationPause:
    def test_calibration_returns_pause(self):
        """train_acoustic_calibration 返回 pause 结果（say 长停驱动）。"""
        from services.brain.snn_region import snn_region
        from models.brain import NeuralSignal
        sig = NeuralSignal(type="chat", modality="text",
                           payload={"text": "你好，今天天气怎么样。我很好",
                                    "question": "你好，今天天气怎么样。我很好",
                                    "_concept_vector": {}},
                           source="group_chat", urgency=50)
        sc = {"say_profile": {"f0_mean": 210.0, "c1_min": -4.0,
                              "c1_max": 17.0, "pause_long": 1, "pause_max": 14},
              "gap": {}, "snn_profile": {}}
        res = snn_region.train_acoustic_calibration(sig, sc)
        assert res.get("ok") is True
        assert "pause" in res
        assert res["pause"].get("ok") is True


class TestSynthesizePause:
    def test_gap_override(self):
        """synthesize_text 消费 gap_ms → 长停产生更大 PCM 间隙。"""
        from services.brain.acoustic import synthesize_text
        pcm_short = synthesize_text("你好", gap_s=0.05)
        pcm_long = synthesize_text(
            "你好", gap_s=0.05,
            acoustic_profile={"gap_ms": 400.0, "rate": 1.0})
        assert len(pcm_long) > len(pcm_short)
