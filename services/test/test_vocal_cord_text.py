# -*- coding: utf-8 -*-
"""完整句子 TTS（2026-12-14）——汉字序列 → 拼音 → 音节 → PCM 拼接。

复用 pypinyin TONE3（数字附尾）拆分声母/韵母/声调，逐音节合成后拼接。
依赖 pypinyin（已安装，生产 phoneme 测试失败的根因也是它缺失）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.acoustic import (
    synthesize_text,
    _split_pinyin_syllable,
    extract_f0,
    tone_contour_signature,
    synthesize_full_syllable,
)


def test_split_pinyin():
    """TONE3 拼音 → (声母,韵母,声调)。"""
    assert _split_pinyin_syllable("ni3") == ("n", "i", "3")
    assert _split_pinyin_syllable("hao3") == ("h", "ao", "3")
    assert _split_pinyin_syllable("ai1") == ("", "ai", "1")  # 零声母
    assert _split_pinyin_syllable("zhong1") == ("zh", "ong", "1")
    assert _split_pinyin_syllable("er4") == ("", "er", "4")
    assert _split_pinyin_syllable("") == ("", "", "")


def test_text_returns_pcm():
    """汉字文本 → 非空 PCM。"""
    pcm = synthesize_text("你好")
    assert len(pcm) > 2000
    assert any(v != 0 for v in pcm)


def test_multi_syllable_length():
    """多音节句子更长（逐音节拼接）。"""
    single = synthesize_text("你")
    multi = synthesize_text("你好世界")
    assert len(multi) > len(single)


def test_syllable_tone_preserved():
    """逐音节声调还原正确（句子各字）。"""
    cases = [("ni3", "falling"), ("hao3", "falling"),
             ("zhong1", "level"), ("guo2", "rising"),
             ("shi4", "falling"), ("jie4", "falling")]
    for py, expect in cases:
        init, fin, tone = _split_pinyin_syllable(py)
        sig = tone_contour_signature(extract_f0(
            synthesize_full_syllable(init, fin, tone), 16000))
        assert sig == expect, f"{py} 应 {expect}，got {sig}"


def test_text_no_crash_on_empty():
    """空文本 → 空 PCM（不崩）。"""
    assert synthesize_text("") == []
