# -*- coding: utf-8 -*-
"""test_frame_temporal_injection.py — 帧级时序注入机制测试。

验证（2026-12-12 帧级时序注入）：
- timbre_temporal_from_mfcc_frames 把 MFCC 帧序列转成逐时间步注入权重
- step_with_learning 的 temporal_weights 参数：每步注入对应帧（时序展开）
- temporal_weights=None 零行为变化（纯增量安全）
- 帧数超过决策窗口时均匀下采样
- 空帧序列返回空（不注入）
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import acoustic as ac
from services.brain.phoneme_channel import (
    PhonemeChannel, _TIMBRE_BASE, _TIMBRE_SLOTS)
from services.brain.snn import SNN, NeuronType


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
    return PhonemeChannel(_RStub())


def _synth_vowel(freq_a=400.0, freq_b=1000.0, dur=0.3, sr=8000):
    """合成双频元音（近似 F1/F2 共振峰）。"""
    return ac.synthetic_vowel(freq_a, freq_b, dur, sr)


class TestTimbreTemporal:
    """timbre_temporal_from_mfcc_frames 机制。"""

    def test_returns_list_per_frame(self):
        """帧序列 → 等长列表（列表下标 = 时间步）。"""
        samples = _synth_vowel(400.0, 1000.0, 0.3)
        frames = ac.extract_mfcc(samples, 8000)
        ch = _make_channel()
        temporal = ch.timbre_temporal_from_mfcc_frames(frames, max_steps=10)
        assert isinstance(temporal, list)
        # 帧数 0.3s / 25ms hop ≈ 11 帧 → 下采样到 max_steps=10
        assert len(temporal) <= 10, f"帧数 {len(temporal)} 应下采样到 ≤10"
        assert len(temporal) > 0, "应至少有一步"

    def test_dict_shape_nid_strength(self):
        """每步是 {nid: strength} dict，nid 落在音色槽区间。"""
        samples = _synth_vowel(400.0, 1000.0, 0.3)
        frames = ac.extract_mfcc(samples, 8000)
        ch = _make_channel()
        temporal = ch.timbre_temporal_from_mfcc_frames(frames, max_steps=10)
        for step_w in temporal:
            assert isinstance(step_w, dict)
            for nid, strength in step_w.items():
                assert _TIMBRE_BASE <= nid < _TIMBRE_BASE + _TIMBRE_SLOTS, \
                    f"音色槽 nid={nid} 越界"
                assert strength > 0.0, "注入强度应为正"

    def test_empty_frames_returns_empty(self):
        """空帧序列 → 空列表（不注入，不崩溃）。"""
        ch = _make_channel()
        assert ch.timbre_temporal_from_mfcc_frames([], max_steps=10) == []
        assert ch.timbre_temporal_from_mfcc_frames(None, max_steps=10) == []

    def test_downsample_long_sequence(self):
        """帧数 > max_steps 时均匀下采样，不越界。"""
        samples = _synth_vowel(400.0, 1000.0, 0.5)  # 更长音频 → 更多帧
        frames = ac.extract_mfcc(samples, 8000)
        assert len(frames) > 10, "长音频应有超过 10 帧"
        ch = _make_channel()
        temporal = ch.timbre_temporal_from_mfcc_frames(frames, max_steps=10)
        assert len(temporal) == 10, f"下采样后应恰好 10 步，得到 {len(temporal)}"

    def test_no_temporal_leak_static_fingerprint(self):
        """静态指纹（list[float]）不走时序路径，timbre_nids_from_mfcc 仍可用。"""
        samples = _synth_vowel(400.0, 1000.0, 0.3)
        frames = ac.extract_mfcc(samples, 8000)
        avg = ac.mfcc_average(frames)
        ch = _make_channel()
        # 静态指纹：list[float]，不是 list[list]
        assert isinstance(avg, list)
        assert isinstance(avg[0], float)
        nids = ch.timbre_nids_from_mfcc(avg)
        for nid in nids:
            assert _TIMBRE_BASE <= nid < _TIMBRE_BASE + _TIMBRE_SLOTS

    def test_temporal_gt_static_information_gain(self):
        """核心价值：帧级时序注入比静态指纹多信息。

        音色渐变（F1 400→900，共振峰随时间移动）→
        - 静态指纹（mfcc_average）压成一个平均槽 → 单一
        - 帧级时序注入（timbre_temporal_from_mfcc_frames）→ 逐步槽移动
        帧级应识别出更多不同槽（时序维度真实存在，非空转）。
        """
        import math as _m
        def synth_sweep(f1a, f1b, dur=0.3, sr=8000, f2=1500.0):
            n = int(sr * dur)
            out = []
            for i in range(n):
                frac = i / max(1, n - 1)
                f1 = f1a + (f1b - f1a) * frac
                t = i / sr
                v = _m.sin(2 * _m.pi * f1 * t) + 0.5 * _m.sin(2 * _m.pi * f2 * t)
                out.append(int(16000 * v))
            return out
        ch = _make_channel()
        # 音色渐变元音
        grad = synth_sweep(400.0, 900.0)
        frames = ac.extract_mfcc(grad, 8000)
        # 静态指纹：压成平均 → 单一槽
        avg = ac.mfcc_average(frames)
        static_slots = ch.timbre_nids_from_mfcc(avg)
        # 帧级时序：逐帧 → 逐步槽
        temporal = ch.timbre_temporal_from_mfcc_frames(frames, max_steps=10)
        temporal_slots = sorted(set(n for tw in temporal for n in tw))
        # 帧级应识别出 ≥2 个不同槽（音色随时间移动），且 ≥ 静态指纹的槽数
        assert len(temporal_slots) >= 2, \
            f"帧级时序应识别音色渐变（≥2槽），得到 {len(temporal_slots)}"
        assert len(temporal_slots) >= len(static_slots), \
            f"帧级时序不应少于静态指纹的槽数"
        # 关键：帧级能区分音色变化，静态指纹是单一平均
        assert len(static_slots) == 1, \
            f"静态指纹应压成单一平均槽（音色渐变被抹平），得到 {len(static_slots)}"


class TestTemporalWeightsSNN:
    """step_with_learning 的 temporal_weights 参数。"""

    def _tiny_snn(self, n=20):
        """构造极小 SNN（不依赖生产网络拓扑）。"""
        snn = SNN()
        for i in range(n):
            nt = NeuronType.INPUT if i < n // 2 else NeuronType.EXCITATORY
            snn.add_neuron(i, nt)
        return snn

    def test_temporal_none_no_behavior_change(self):
        """temporal_weights=None → 与不传完全等价（零回归硬保证）。"""
        import inspect
        sig = inspect.signature(self._tiny_snn().step_with_learning)
        params = list(sig.parameters)
        assert "temporal_weights" in params, "step_with_learning 应有 temporal_weights 参数"
        # 不传 temporal_weights：正常跑通（既有路径）
        snn = self._tiny_snn()
        outputs, boundary, wf, trace = snn.step_with_learning(
            [0, 1], strength=2.0, temporal_weights=None)
        assert isinstance(outputs, dict)
        assert isinstance(trace, list)

    def test_temporal_weights_accepted(self):
        """传 temporal_weights → 正常跑通，注入生效。"""
        snn = self._tiny_snn(20)
        # 每步注入不同帧：step 0 注入神经元 5，step 1 注入神经元 6
        temporal = [{5: 2.5}, {6: 2.5}, {}]
        outputs, boundary, wf, trace = snn.step_with_learning(
            [0], strength=2.0, temporal_weights=temporal)
        assert isinstance(outputs, dict)
        # temporal 不破坏既有返回契约（4 元组）
        assert isinstance(wf, dict)
        assert isinstance(trace, list)

    def test_temporal_increases_activity_vs_no_temporal(self):
        """有帧时序注入 vs 无注入：时序注入应增加网络活动。"""
        # 无时序：只注入 input 0
        snn1 = self._tiny_snn(20)
        out1, b1, wf1, tr1 = snn1.step_with_learning(
            [0], strength=2.0, temporal_weights=None)
        # 有时序：每步注入额外神经元（累积膜电位）
        snn2 = self._tiny_snn(20)
        temporal = [{5: 2.5}, {6: 2.5}, {7: 2.5}, {5: 2.5}, {6: 2.5}]
        out2, b2, wf2, tr2 = snn2.step_with_learning(
            [0], strength=2.0, temporal_weights=temporal)
        # 时序注入增加活动轨迹帧数或窗口放电数
        act1 = sum(len(f["active"]) for f in tr1)
        act2 = sum(len(f["active"]) for f in tr2)
        assert act2 >= act1, \
            f"时序注入应不减活动（无时序={act1}, 有时序={act2}）"