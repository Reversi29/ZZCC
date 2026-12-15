"""test_pause_sensing.py — 跨句停顿感知专项测试。

验证感知侧第 3 维度：SNN 能感知停顿时长（词界短停顿/句界长停顿）。
关键：pause_temporal_from_f0_frames 从 F0 帧序列的**相邻有声段间清音**
检测停顿——音频首尾静音不算，只算句内停顿。

用例：
  1. 无句内停顿（连续有声帧）→ 空（不注入）
  2. 短停顿（1-3 清音帧，词界）→ 短停顿槽
  3. 长停顿（≥阈值清音帧，句界）→ 长停顿槽
  4. 音频首尾静音忽略（不算停顿）
  5. 多段停顿 → 对应时间步注入
"""
import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

from services.brain.phoneme_channel import (
    PhonemeChannel, _PAUSE_BASE, _PAUSE_SHORT, _PAUSE_LONG,
    _PAUSE_LONG_THRESHOLD,
)


@pytest.fixture(scope="module")
def pc():
    class _R:
        pass
    return PhonemeChannel(_R())


def _frames_with_pause(n_before, n_pause, n_after):
    """构造帧序列：有声n_before + 清音n_pause + 有声n_after（帧号连续）。"""
    frames = []
    idx = 0
    for _ in range(n_before):
        frames.append((idx, 200.0, 0.8))
        idx += 1
    for _ in range(n_pause):
        frames.append((idx, 0.0, 0.0))
        idx += 1
    for _ in range(n_after):
        frames.append((idx, 180.0, 0.8))
        idx += 1
    return frames


class TestPauseSensing:
    def test_no_pause_gives_empty(self, pc):
        """连续有声帧（无停顿）→ 空。"""
        frames = _frames_with_pause(10, 0, 10)
        temporal = pc.pause_temporal_from_f0_frames(frames)
        assert temporal == []

    def test_short_pause(self, pc):
        """短停顿（1-3 帧）→ 短停顿槽。"""
        frames = _frames_with_pause(10, 2, 10)
        temporal = pc.pause_temporal_from_f0_frames(frames)
        assert temporal, "短停顿应检出"
        for step in temporal:
            for nid in step:
                if nid == _PAUSE_BASE + _PAUSE_SHORT:
                    break
            else:
                continue
            break
        else:
            pytest.fail("未检出短停顿槽")

    def test_long_pause(self, pc):
        """长停顿（≥阈值）→ 长停顿槽。"""
        frames = _frames_with_pause(10, _PAUSE_LONG_THRESHOLD + 2, 10)
        temporal = pc.pause_temporal_from_f0_frames(frames)
        assert temporal, "长停顿应检出"
        for step in temporal:
            for nid in step:
                if nid == _PAUSE_BASE + _PAUSE_LONG:
                    break
            else:
                continue
            break
        else:
            pytest.fail("未检出长停顿槽")

    def test_leading_trailing_silence_ignored(self, pc):
        """音频首尾静音不算停顿（只算有声段之间）。"""
        # 前 5 帧静音 + 有声 + 后 5 帧静音（无句内停顿）
        frames = ([(i, 0.0, 0.0) for i in range(5)]
                  + _frames_with_pause(10, 0, 10)
                  + [(i, 0.0, 0.0) for i in range(15, 20)])
        temporal = pc.pause_temporal_from_f0_frames(frames)
        assert temporal == []

    def test_multi_pause(self, pc):
        """多段停顿 → 多时间步注入。"""
        frames = (_frames_with_pause(8, 2, 8)
                  + [(i, 0.0, 0.0) for i in range(16, 20)]
                  + [(i, 180.0, 0.8) for i in range(20, 28)])
        temporal = pc.pause_temporal_from_f0_frames(frames)
        assert temporal
        n_fired = sum(1 for s in temporal if s)
        assert n_fired >= 1
