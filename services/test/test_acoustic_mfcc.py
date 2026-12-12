# -*- coding: utf-8 -*-
"""test_acoustic_mfcc.py — MFCC 音色提取与音色槽映射测试。

验证：
- extract_mfcc 提取 MFCC 序列（逐帧）
- 不同共振峰（元音）→ 不同 MFCC 指纹（音色可区分）
- 闭环自验证：合成 a/i 元音（不同 F1/F2）→ MFCC 不同
- mfcc_average 平均指纹稳定
- timbre_nids_from_mfcc 映射到音色槽
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import acoustic as ac
from services.brain.phoneme_channel import (
    PhonemeChannel, _TIMBRE_BASE, _TIMBRE_SLOTS)


class _RStub:
    """stub region：phoneme_channel 需要的 region 接口。"""
    def __init__(self):
        self.snn = None
        self.save_path = None
        self._saved = []

    def _ensure_dynamic_neuron(self, nid, ntype=None):
        pass

    def save(self):
        self._saved.append(True)


def _make_channel():
    ch = PhonemeChannel(_RStub())
    return ch


class TestMfccExtraction:
    """MFCC 提取。"""

    def test_returns_frame_sequence(self):
        """extract_mfcc 返回逐帧 MFCC 向量。"""
        samples = ac.synthetic_vowel(freq_a=400.0, freq_b=1000.0)
        frames = ac.extract_mfcc(samples, 8000)
        assert len(frames) > 0, "应至少有一帧"
        assert len(frames[0]) > 0, "每帧应有 MFCC 系数"

    def test_energy_frame_has_mfcc(self):
        """合成元音应产生非零 MFCC（有能量）。"""
        samples = ac.synthetic_vowel()
        frames = ac.extract_mfcc(samples, 8000)
        # 平均系数的第一个系数（c0）应非零（反映频谱能量）
        avg = ac.mfcc_average(frames)
        assert avg and avg[0] != 0.0, "c0 应非零（有频谱能量）"

    def test_different_vowels_distinct(self):
        """不同共振峰（元音）→ 不同 MFCC 指纹。

        这是音色可区分的核心判据：a 元音（F1~400, F2~1000）与
        i 元音（F1~300, F2~2200）共振峰位置不同 → MFCC 应不同。
        """
        a = ac.mfcc_average(ac.extract_mfcc(
            ac.synthetic_vowel(400.0, 1000.0), 8000))
        i = ac.mfcc_average(ac.extract_mfcc(
            ac.synthetic_vowel(300.0, 2200.0), 8000))
        assert a != i, "不同元音应产生不同 MFCC 指纹"

    def test_avg_stable(self):
        """平均指纹稳定（同输入两次提取一致）。"""
        samples = ac.synthetic_vowel()
        m1 = ac.mfcc_average(ac.extract_mfcc(samples, 8000))
        m2 = ac.mfcc_average(ac.extract_mfcc(samples, 8000))
        assert m1 == m2, "同输入应产生一致指纹"

    def test_silence_no_mfcc(self):
        """静音（全零）→ 无有效 MFCC 能量。"""
        silence = [0] * 8000
        frames = ac.extract_mfcc(silence, 8000)
        avg = ac.mfcc_average(frames)
        assert avg == [] or all(abs(c) < 1e-3 for c in avg), \
            "静音应无频谱能量"


class TestTimbreSlot:
    """MFCC → 音色槽神经元映射。"""

    def test_slot_in_range(self):
        """音色槽 ID 在 [_TIMBRE_BASE, _TIMBRE_BASE+_TIMBRE_SLOTS)。"""
        ch = _make_channel()
        nids = ch.timbre_nids_from_mfcc([100.0, 0.0])
        assert len(nids) == 1, "应映射到一个音色槽"
        assert _TIMBRE_BASE <= nids[0] < _TIMBRE_BASE + _TIMBRE_SLOTS

    def test_high_energy_high_slot(self):
        """高 c1（低谱峰）→ 高档位槽。

        2026-12-12 量化器改为 c1（音色/共振峰）：
        c1 反映低频/高频能量比，低频谱峰（低 F1）→ 正大 → 高档槽。
        """
        ch = _make_channel()
        # c1 正大（低谱峰，如 a 元音）→ 高档；c1 负（高谱峰）→ 低档
        low = ch.timbre_nids_from_mfcc([0.0, -15.0])[0]   # 高谱峰 → 低槽
        high = ch.timbre_nids_from_mfcc([0.0, 20.0])[0]   # 低谱峰 → 高槽
        assert high > low, f"低谱峰应映射到更高槽（low={low}, high={high}）"

    def test_empty_returns_empty(self):
        """空 MFCC → 无槽（安全）。"""
        ch = _make_channel()
        assert ch.timbre_nids_from_mfcc([]) == []
        assert ch.timbre_nids_from_mfcc([0.0]) == []  # 单元素（无 c1）→ 安全空

    def test_quantization_distinct(self):
        """不同 c1（音色）可量化到不同槽（至少不全部同槽）。"""
        ch = _make_channel()
        slots = set()
        for c1 in (-15.0, -8.0, -3.0, 0.0, 5.0, 10.0, 20.0):
            nids = ch.timbre_nids_from_mfcc([0.0, c1])
            if nids:
                slots.add(nids[0])
        assert len(slots) >= 2, "不同音色至少映射到 2 个不同槽"
