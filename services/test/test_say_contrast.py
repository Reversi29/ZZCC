"""test_say_contrast.py — say 对比训练 + 神经音频流专项测试。

验证：
  1. 神经音频流：SNN 放电 profile（f0_range/timbre/rate）驱动合成，
     产出的 WAV 声学特征确实被 profile 调制（F0/音色/语速可听差异）。
  2. say 对比训练：say 真实语音 vs 手搓合成，gap 度量有效。
  3. _acoustic_profile_from_fires：window_fires 放电 → 声学参数映射。
"""
import os
import sys
import wave
import struct
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import acoustic


def _read_wav(path):
    w = wave.open(path, "rb")
    n = w.getnframes()
    rate = w.getframerate()
    ch = w.getnchannels()
    raw = w.readframes(n)
    w.close()
    return list(struct.unpack(f"<{n*ch}h", raw[: n * ch * 2])), rate


def _f0_mean(pcm, rate=16000):
    f0 = acoustic.extract_f0(pcm, rate)
    voiced = [f[1] for f in f0 if f[1] > 0]
    return round(sum(voiced) / len(voiced), 1) if voiced else 0.0


class TestNeuralAudioStream:
    """SNN 放电 profile → 声学参数（神经音频流雏形）。"""

    def test_profile_changes_f0(self):
        """高 F0 profile → 合成语音 F0 明显高于默认。"""
        pcm_default = acoustic.synthesize_text("你好")
        pcm_high = acoustic.synthesize_text(
            "你好", acoustic_profile={"f0_range": (280.0, 320.0)})
        f0_d = _f0_mean(pcm_default)
        f0_h = _f0_mean(pcm_high)
        assert f0_h > f0_d + 10, f"F0 应升高: default={f0_d}, high={f0_h}"

    def test_profile_rate_changes_duration(self):
        """高语速 profile → 音节更短（WAV 更短）。"""
        pcm_default = acoustic.synthesize_text("你好")
        pcm_fast = acoustic.synthesize_text(
            "你好", acoustic_profile={"rate": 2.0})
        assert len(pcm_fast) < len(pcm_default)

    def test_profile_timbre_changes_formants(self):
        """不同音色槽 → 共振峰不同（MFCC c1 区分）。"""
        pcm_t0 = acoustic.synthesize_text(
            "你好", acoustic_profile={"timbre": 0})
        pcm_t7 = acoustic.synthesize_text(
            "你好", acoustic_profile={"timbre": 7})
        m0 = acoustic.extract_mfcc(pcm_t0, 16000)
        m7 = acoustic.extract_mfcc(pcm_t7, 16000)
        c1_0 = [m[1] for m in m0 if len(m) >= 2]
        c1_7 = [m[1] for m in m7 if len(m) >= 2]
        mean0 = sum(c1_0) / len(c1_0) if c1_0 else 0
        mean7 = sum(c1_7) / len(c1_7) if c1_7 else 0
        assert abs(mean0 - mean7) > 0.1, "音色槽应改变共振峰"

    def test_no_profile_zero_regression(self):
        """无 profile → 回退规则表（零回归）。"""
        pcm_default = acoustic.synthesize_text("你好")
        pcm_none = acoustic.synthesize_text("你好", acoustic_profile=None)
        assert pcm_default == pcm_none


class TestProsodyContinuity:
    """语句连贯朗读：整句 F0 轨迹（declination + 重音 + 句调下沉）。"""

    def test_declination_sentence_falls(self):
        """陈述句：末音节 F0 低于首音节（declination）。"""
        plan = acoustic._prosody_plan(
            ["ni3", "hao3", "jin1", "tian1"], base_f0=200.0)
        assert plan[0][0] > plan[-1][0], f"首音节应高于末音节: {plan}"

    def test_question_rises(self):
        """疑问句：末音节 F0 高于陈述句对应末音节（句调上升）。"""
        plan_s = acoustic._prosody_plan(
            ["ni3", "hao3", "ma5"], base_f0=200.0, is_question=False)
        plan_q = acoustic._prosody_plan(
            ["ni3", "hao3", "ma5"], base_f0=200.0, is_question=True)
        assert plan_q[-1][1] > plan_s[-1][1], "疑问句末应升"

    def test_syllable_f0_continuous(self):
        """相邻音节 F0 起点连续（无字界硬跳变）。"""
        plan = acoustic._prosody_plan(
            ["ni3", "hao3", "jin1", "tian1"], base_f0=200.0)
        for i in range(len(plan) - 1):
            # 第 i 音节终点 ≈ 第 i+1 音节起点（连续锚定）
            assert abs(plan[i][1] - plan[i + 1][0]) < 1.0, f"字界跳变: {plan}"

    def test_sentence_f0_not_jumping(self):
        """整句合成：F0 轨迹主体连续（仅允许起音瞬态个别跳变）。"""
        pcm = acoustic.synthesize_text("今天天气怎么样")
        f0 = acoustic.extract_f0(pcm, 16000)
        voiced = [f[1] for f in f0 if f[1] > 0]
        assert len(voiced) > 10
        diffs = [abs(voiced[i + 1] - voiced[i]) for i in range(len(voiced) - 1)]
        # 主体平滑：平均帧差应小（起音瞬态允许个别大跳变）
        assert sum(diffs) / len(diffs) < 30, f"F0 帧差过大: {round(sum(diffs)/len(diffs),1)}"


class TestSayContrast:
    """say 对比训练：真实韵律 vs 合成韵律。"""

    def test_say_synthesize_returns_path(self):
        """say 可用时生成 wav；不可用时返回 None（不抛异常）。"""
        if os.name != "posix" or sys.platform == "linux":
            pytest.skip("say 仅 macOS")
        path = acoustic.say_synthesize("你好")
        if path is None:
            pytest.skip("say 不可用（无声线）")
        assert os.path.exists(path)
        assert os.path.getsize(path) > 100
        os.remove(path)

    def test_compare_say_vs_synth_gap(self):
        """对比报告含真实 vs 合成差异度量。"""
        if os.name != "posix" or sys.platform == "linux":
            pytest.skip("say 仅 macOS")
        rep = acoustic.compare_say_vs_synth("你好")
        if not rep.get("is_available"):
            pytest.skip("say 不可用")
        assert "say" in rep and "synth" in rep and "gap" in rep
        assert rep["say"]["f0_mean"] > 0
        assert "f0_mean_diff" in rep["gap"]

    def test_say_contrast_detects_real_vs_synth(self):
        """真实语音 vs 合成 F0 分布应可区分（say 韵律更高更真实）。"""
        if os.name != "posix" or sys.platform == "linux":
            pytest.skip("say 仅 macOS")
        rep = acoustic.compare_say_vs_synth("你好")
        if not rep.get("is_available"):
            pytest.skip("say 不可用")
        # 真实语音 F0 均值与合成应有差异（合成偏低或接近）
        assert rep["say"]["f0_mean"] != rep["synth"]["f0_mean"]
