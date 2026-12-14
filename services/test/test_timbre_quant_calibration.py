# -*- coding: utf-8 -*-
"""音色槽量化标定（2026-12-14 校准）。

背景：合成元音实测 c1 分布 a=4.5/i=3.2/e=9.7/u=16.1/o=15.0。
原 tanh(c1/10) 在低值区（c1∈[3,5]）梯度不足，a 与 i 挤同一槽
（F1/F2 差异大却不可分）。改为 tanh(c1/4) 后低值区梯度放大，
a/i 分槽，高值区保持饱和（抗噪）。

真实语音的 F1/F2 差异比合成正弦更大，区分度只会更好。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.phoneme_channel import PhonemeChannel


class _RStub:
    def _has_phoneme(self):
        return True

    def _ensure_neuron(self, nid):
        return True


def _mk():
    return PhonemeChannel(_RStub())


def test_a_i_split_after_calibration():
    """合成元音 a(c1=4.5) 与 i(c1=3.2) 分槽（原同槽）。"""
    ch = _mk()
    a = ch.timbre_nids_from_mfcc([100.0, 4.5])
    i = ch.timbre_nids_from_mfcc([100.0, 3.2])
    assert a and i, "应有槽"
    assert a[0] != i[0], f"a/i 应分槽，got a={a} i={i}"


def test_low_value_gradient_increased():
    """低值区 c1∈[3,5] 梯度放大：c1 增大 → 槽位不降。"""
    ch = _mk()
    s3 = ch.timbre_nids_from_mfcc([0.0, 3.0])[0]
    s5 = ch.timbre_nids_from_mfcc([0.0, 5.0])[0]
    assert s5 >= s3, f"c1 增大槽位不应降，got 3.0→{s3}, 5.0→{s5}"


def test_high_value_saturated():
    """高值区（c1≥15）饱和到高端槽（抗噪）。"""
    ch = _mk()
    s = ch.timbre_nids_from_mfcc([0.0, 15.0])
    assert s and s[0] >= 1080 + 6, f"高 c1 应到高端槽，got {s}"


def test_negative_high_peak_low_slot():
    """负 c1（高谱峰）→ 低端槽。"""
    ch = _mk()
    s = ch.timbre_nids_from_mfcc([0.0, -15.0])
    assert s and s[0] < 1080 + 3, f"负 c1 应到低端槽，got {s}"
