# -*- coding: utf-8 -*-
"""声带 TTS 合成器（2026-12-14）——SNN 表达 → 可听语音。

source-filter 模型：浊音源（声门脉冲串）→ 共振峰滤波器（声道）
→ 时长包络。闭环自验证：合成 PCM → F0 轨迹还原声调 → MFCC 还原共振峰。

这是「听反馈闭环」的自动化替代（真实语音需人工听辨，无法自动化）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.acoustic import (
    synthesize_syllable,
    extract_f0,
    tone_contour_signature,
    extract_mfcc,
    _glottal_pulse,
    _formant_filter,
    _FINALS_FORMANTS,
)


def test_synth_returns_pcm():
    """合成返回非空 PCM（单声道 16-bit）。"""
    pcm = synthesize_syllable("a", "1")
    assert len(pcm) > 1000, f"PCM 应非空，got len={len(pcm)}"
    assert any(v != 0 for v in pcm), "PCM 应含非零采样"
    assert all(-32768 <= v <= 32767 for v in pcm), "应在 16-bit 范围"


def test_tone1_flat():
    """阴平（1）→ level 声调签名。"""
    pcm = synthesize_syllable("a", "1")
    sig = tone_contour_signature(extract_f0(pcm, 16000))
    assert sig == "level", f"阴平应 level，got {sig}"


def test_tone2_rising():
    """阳平（2）→ rising 声调签名。"""
    pcm = synthesize_syllable("a", "2")
    sig = tone_contour_signature(extract_f0(pcm, 16000))
    assert sig == "rising", f"阳平应 rising，got {sig}"


def test_tone4_falling():
    """去声（4）→ falling 声调签名。"""
    pcm = synthesize_syllable("a", "4")
    sig = tone_contour_signature(extract_f0(pcm, 16000))
    assert sig == "falling", f"去声应 falling，got {sig}"


def test_formants_distinguish_vowels():
    """不同韵母的共振峰还原（MFCC c1）可区分。"""
    c1s = {}
    for fin in ("a", "i", "u"):
        pcm = synthesize_syllable(fin, "1")
        mfccs = extract_mfcc(pcm, 16000)
        assert mfccs, f"{fin} 应产出 MFCC"
        mid = mfccs[len(mfccs) // 2]
        c1s[fin] = mid[1]
    # 至少两个不同韵母的 c1 差异显著（音色可分）
    vals = list(c1s.values())
    assert max(vals) - min(vals) > 2.0, f"韵母 c1 应可分，got {c1s}"


def test_glottal_pulse_periodic():
    """声门脉冲周期性：每周期前段有开放相、后段闭合。"""
    period = 100
    # phase 0.25 是开放相中段（sin(pi*0.25/0.4)^2 ≈ 0.94），避免 phase 0.1
    # 恰好 sin(pi/4)^2 = 0.5 的浮点边界。
    v_open = _glottal_pulse(25, period, 16000)   # phase 0.25（开放相中段）
    v_closed = _glottal_pulse(80, period, 16000)  # phase 0.8（闭合相）
    assert v_open > 0.8, f"开放相应有强能量，got {v_open}"
    assert v_closed == 0.0, f"闭合相应为 0，got {v_closed}"


def test_formant_filter_sharpens():
    """共振峰滤波放大目标频段（能量提升）。"""
    src = [1.0] * 1000
    out = _formant_filter(src, (800.0, 1200.0), 16000)
    assert len(out) == 1000
    assert max(out) > 1.0, f"滤波应放大，got max={max(out):.3f}"


def test_unknown_final_fallback():
    """未知韵母回退到通用共振峰（不崩）。"""
    pcm = synthesize_syllable("zzz", "1")
    assert len(pcm) > 0, "未知韵母应回退合成"
    assert "zzz" not in _FINALS_FORMANTS
