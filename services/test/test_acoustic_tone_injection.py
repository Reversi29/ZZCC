# -*- coding: utf-8 -*-
"""test_acoustic_tone_injection.py — 声学声调注入 SNN 测试。

验证：payload 的 audio_tone 签名 → 声调槽神经元注入 _encode_signal。
双源对齐：pypinyin 知识通道 + F0 声学感知通道。
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.snn_region import SNNRegion
from models.brain import NeuralSignal


class TestAcousticToneInjection:
    """声学声调 → 声调槽注入。"""

    def _make_region(self, tmp_path):
        return SNNRegion(save_path=str(tmp_path / "net.json"))

    def test_audio_tone_injected(self, tmp_path):
        """audio_tone=rising → 声调2槽(1061)进入编码。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_tone": "rising"},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        assert 1061 in nids, f"rising 应注入声调2槽(1061), 得到 {nids}"

    def test_falling_injected(self, tmp_path):
        """audio_tone=falling → 声调4槽(1063)进入编码。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_tone": "falling"},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        assert 1063 in nids, f"falling 应注入声调4槽(1063), 得到 {nids}"

    def test_level_injected(self, tmp_path):
        """audio_tone=level → 声调1槽(1060)进入编码。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_tone": "level"},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        assert 1060 in nids, f"level 应注入声调1槽(1060), 得到 {nids}"

    def test_unknown_no_tone_slot(self, tmp_path):
        """audio_tone=unknown → 不注入任何声调槽。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_tone": "unknown"},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        assert not (1060 in nids or 1061 in nids or 1062 in nids or 1063 in nids), \
            f"unknown 不应注入声调槽, 得到 {nids}"

    def test_dual_source_alignment(self, tmp_path):
        """双源对齐：知识通道（查表）与声学通道（F0）都给声调槽。

        「河」= hé = 第二声（升调）。
        - 知识通道：pypinyin 查表 tone=2 → 1061
        - 声学通道：payload audio_tone=rising → 1061
        两者应一致（同一声调槽）。
        """
        from services.brain.acoustic import synthetic_sweep, extract_f0, \
            tone_contour_signature
        r = self._make_region(tmp_path)
        # 声学源：合成升调
        sig = tone_contour_signature(extract_f0(synthetic_sweep(200.0, 320.0), 8000))
        assert sig == "rising"
        # 知识源：pypinyin（先触发懒加载）
        assert r._has_phoneme()
        assert r._phoneme_ch.phonemes("河").get("tone") == "2"
        # 双源都指向声调2槽
        s1 = NeuralSignal(type="user_request", modality="text",
                          payload={"text": "河", "audio_tone": sig},
                          source="test", urgency=50)
        nids = r._encode_signal(s1)
        assert 1061 in nids, f"双源对齐应注入1061, 得到 {nids}"


class TestAcousticTimbreInjection:
    """声学 MFCC → 音色槽注入。"""

    def _make_region(self, tmp_path):
        return SNNRegion(save_path=str(tmp_path / "net.json"))

    def test_audio_mfcc_injected(self, tmp_path):
        """audio_mfcc 非空 → 音色槽(1080+)进入编码。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_mfcc": [500.0, 0.0, 0.0]},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        timbre = [n for n in nids if 1080 <= n < 1088]
        assert len(timbre) == 1, f"应注入一个音色槽, 得到 {nids}"

    def test_no_mfcc_no_timbre(self, tmp_path):
        """无 audio_mfcc → 不注入音色槽。"""
        r = self._make_region(tmp_path)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河"},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        timbre = [n for n in nids if 1080 <= n < 1088]
        assert timbre == [], f"无 MFCC 不应注入音色槽, 得到 {nids}"

    def test_dual_source_alignment(self, tmp_path):
        """声调+音色双源同时注入（河=声调2槽 + 音色槽）。"""
        r = self._make_region(tmp_path)
        # 触发懒加载
        r._has_phoneme()
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "河", "audio_tone": "rising",
                     "audio_mfcc": [800.0, 0.0, 0.0]},
            source="test", urgency=50)
        nids = r._encode_signal(sig)
        assert 1061 in nids, f"应含声调2槽(1061), 得到 {nids}"
        timbre = [n for n in nids if 1080 <= n < 1088]
        assert len(timbre) == 1, f"应含一个音色槽, 得到 {nids}"
