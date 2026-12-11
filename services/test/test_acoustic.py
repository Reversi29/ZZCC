"""test_acoustic.py — 声学感知层（F0 基频轨迹）测试。

核心验证：闭环自验证（合成已知 F0 信号 → extract_f0 还原）。
不需要外部标注——用合成信号自证提取正确性。
"""
import sys
import os
import math

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import acoustic as ac


class TestF0Extraction:
    """F0 基频提取（闭环自验证）。"""

    def test_sine_200hz(self):
        """合成 200Hz 纯音 → 还原出 ~200Hz。"""
        samples = ac.synthetic_sine(200.0)
        frames = ac.extract_f0(samples, 8000)
        voiced = [f for f in frames if f[1] > 0]
        assert voiced, "200Hz 应检出浊音帧"
        est = sum(f[1] for f in voiced) / len(voiced)
        assert abs(est - 200.0) < 8.0, f"200Hz 还原偏差过大: {est}"

    def test_sine_100hz(self):
        """合成 100Hz 纯音 → 还原出 ~100Hz。"""
        samples = ac.synthetic_sine(100.0)
        frames = ac.extract_f0(samples, 8000)
        voiced = [f for f in frames if f[1] > 0]
        assert voiced
        est = sum(f[1] for f in voiced) / len(voiced)
        assert abs(est - 100.0) < 8.0, f"100Hz 还原偏差过大: {est}"

    def test_sine_300hz(self):
        """合成 300Hz 纯音 → 还原出 ~300Hz。"""
        samples = ac.synthetic_sine(300.0)
        frames = ac.extract_f0(samples, 8000)
        voiced = [f for f in frames if f[1] > 0]
        assert voiced
        est = sum(f[1] for f in voiced) / len(voiced)
        assert abs(est - 300.0) < 10.0, f"300Hz 还原偏差过大: {est}"

    def test_frequency_discrimination(self):
        """100Hz vs 200Hz 应区分开（分辨率验证）。"""
        f100 = [f[1] for f in ac.extract_f0(ac.synthetic_sine(100.0), 8000) if f[1] > 0]
        f200 = [f[1] for f in ac.extract_f0(ac.synthetic_sine(200.0), 8000) if f[1] > 0]
        assert f100 and f200
        est100 = sum(f100) / len(f100)
        est200 = sum(f200) / len(f200)
        assert est200 - est100 > 60.0, f"频率区分度不足: 100→{est100}, 200→{est200}"

    def test_silence_no_voiced(self):
        """静音 → 无浊音帧（F0=0）。"""
        samples = [0] * (8000 // 2)
        frames = ac.extract_f0(samples, 8000)
        assert all(f[1] == 0.0 for f in frames), "静音不应检出浊音"


class TestToneContour:
    """声调轨迹（四声的核心维度）。"""

    def test_rising_sweep(self):
        """合成升滑音（2 声）→ 判为 rising。"""
        samples = ac.synthetic_sweep(220.0, 330.0)
        frames = ac.extract_f0(samples, 8000)
        sig = ac.tone_contour_signature(frames)
        assert sig == "rising", f"升调应判 rising, 得到 {sig}"

    def test_falling_sweep(self):
        """合成降滑音（4 声）→ 判为 falling。"""
        samples = ac.synthetic_sweep(330.0, 220.0)
        frames = ac.extract_f0(samples, 8000)
        sig = ac.tone_contour_signature(frames)
        assert sig == "falling", f"降调应判 falling, 得到 {sig}"

    def test_level_sine(self):
        """平调纯音（1 声）→ 判为 level。"""
        samples = ac.synthetic_sine(200.0, duration_s=0.4)
        frames = ac.extract_f0(samples, 8000)
        sig = ac.tone_contour_signature(frames)
        assert sig in ("level", "unknown"), f"平调应判 level, 得到 {sig}"

    def test_contour_monotonic_rising(self):
        """升调 F0 导数应单调（滑音方向）。"""
        samples = ac.synthetic_sweep(200.0, 320.0)
        frames = ac.extract_f0(samples, 8000)
        diffs = ac.f0_contour(frames)
        assert diffs, "升调应有 F0 导数"
        assert sum(diffs) > 0, "升调导数总和应>0"


class TestLoad:
    """wav 读取。"""

    def test_synthetic_write_read(self, tmp_path):
        """合成正弦写 wav → load_pcm 还原采样数。"""
        import struct as st
        import wave as wv
        samples = ac.synthetic_sine(200.0, duration_s=0.2)
        p = tmp_path / "tone.wav"
        with wv.open(str(p), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(st.pack("<%dh" % len(samples), *samples))
        loaded, fr = ac.load_pcm(str(p))
        assert fr == 8000
        assert len(loaded) == len(samples)
