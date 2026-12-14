# -*- coding: utf-8 -*-
"""声母（辅音）合成（2026-12-14）——完整音节 = 声母+韵母+声调。

声母分两类：
  浊音（m/n/l/r）：声门脉冲 + 声母共振峰（周期声源）
  清音（b/p/d/t/g/k/j/q/x/zh/ch/sh/z/c/s/f/h）：噪声 × 短促包络

关键：F0 按总时长切片（_split_f0_span），声母段走前 ratio、韵母段走后
1-ratio，拼接后轨迹单调，声调签名不被声母段破坏（此前 bug：浊音声母段
独立跑完整 F0 轮廓，去声被误判为 rising）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.acoustic import (
    synthesize_full_syllable,
    extract_f0,
    tone_contour_signature,
    _split_f0_span,
    _VOICED_INITIALS,
    _UNVOICED_INITIALS,
)


def _sig(init, fin, tone):
    return tone_contour_signature(extract_f0(
        synthesize_full_syllable(init, fin, tone), 16000))


def test_voiced_initial_tone_preserved():
    """浊音声母（m/n/l/r）不破坏声调签名。"""
    cases = [("m", "a", "1", "level"), ("m", "i", "2", "rising"),
             ("n", "i", "3", "falling"), ("n", "i", "4", "falling"),
             ("l", "a", "1", "level"), ("r", "u", "2", "rising")]
    for init, fin, tone, expect in cases:
        assert _sig(init, fin, tone) == expect, \
            f"{init}{fin} tone{tone} 应 {expect}"


def test_unvoiced_initial_tone_preserved():
    """清音声母（b/h/sh）声调还原（噪声段不破坏韵母轮廓）。"""
    for init, fin, tone, expect in [("b", "a", "1", "level"),
                                    ("h", "a", "4", "falling"),
                                    ("sh", "i", "3", "falling")]:
        assert _sig(init, fin, tone) == expect, \
            f"{init}{fin} tone{tone} 应 {expect}"


def test_no_initial_passthrough():
    """无声母 → 等价于 synthesize_syllable（纯韵母）。"""
    from services.brain.acoustic import synthesize_syllable
    full = synthesize_full_syllable("", "a", "1")
    plain = synthesize_syllable("a", "1")
    assert len(full) == len(plain)


def test_glide_initial_absorbed():
    """y/w 介音并入韵母（零声母）。"""
    y = synthesize_full_syllable("y", "a", "1")
    plain = synthesize_full_syllable("", "a", "1")
    assert y == plain, "y 声母应并入韵母"


def test_split_f0_span_continuous():
    """_split_f0_span：声母段终点 = 韵母段起点（F0 连续）。"""
    (i_fs, i_fe), (f_fs, f_fe) = _split_f0_span(0.42, 0.12, "4", 16000)
    assert i_fs == 240.0 and f_fe == 150.0, "端点命中声调边界"
    assert abs(i_fe - f_fs) < 1e-6, "声母段终点应等于韵母段起点"


def test_split_f0_span_empty_init():
    """无声母 → 韵母段完整轮廓。"""
    (i_fs, i_fe), (f_fs, f_fe) = _split_f0_span(0.3, 0.0, "2", 16000)
    assert (i_fs, i_fe) == (180.0, 180.0)
    assert (f_fs, f_fe) == (180.0, 240.0)


def test_initial_sets_defined():
    """声母集合定义完整（浊音/清音不重叠）。"""
    assert not (_VOICED_INITIALS & _UNVOICED_INITIALS)
    assert "m" in _VOICED_INITIALS and "b" in _UNVOICED_INITIALS


def test_full_syllable_returns_pcm():
    """完整音节返回非空 PCM。"""
    pcm = synthesize_full_syllable("zh", "ong", "1")
    assert len(pcm) > 1000
    assert any(v != 0 for v in pcm)
