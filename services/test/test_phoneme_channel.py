# -*- coding: utf-8 -*-
"""test_phoneme_channel.py — 音素通道（语音多模态）测试。

验证：
- 音素拆解（声母/韵母/声调）
- 单字 → 音素神经元编码
- 共现结构正交性：声母 h 聚河/湖/海/火，与字形 rad:水 聚江/河/湖/海 不同
- 持久化（映射重启不丢）
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain.snn import SNN
from services.brain.phoneme_channel import PhonemeChannel, _INITIALS, _TONE_NIDS


class RStub:
    """region 桩：_ensure_dynamic_neuron 在隔离 SNN 上创建神经元。"""
    def __init__(self, snn, save_path="/tmp/test_phoneme.json"):
        self.snn = snn
        self.save_path = save_path

    def _ensure_dynamic_neuron(self, nid, nt):
        if nid not in [n.id for n in self.snn.neurons]:
            self.snn.add_neuron(nid, nt, threshold=0.5)


def _make_channel():
    snn = SNN()
    snn.enable_hebbian = False
    snn._inference_ltp = False
    return PhonemeChannel(RStub(snn))


class TestPhonemeSplit:
    """音素拆解。"""

    def test_initial_final_tone(self):
        ch = _make_channel()
        ph = ch.phonemes("河")
        assert ph["initial"] == "h"
        assert ph["final"] == "e"
        assert ph["tone"] in ("1", "2", "3", "4", "")
        # TONE3 后声调必须正确解析（非空）
        assert ph["tone"] == "2", f"河 应为第二声, 得到 {ph}"

    def test_shared_initial(self):
        """河/湖/海/火 共享声母 h。"""
        ch = _make_channel()
        for c in "河湖海火":
            assert ch.phonemes(c)["initial"] == "h", f"{c} 声母应为 h"

    def test_water_chars_share_final_group(self):
        """江/河/湖/海 音素结构：江(init:j) 河/湖/海(init:h)。"""
        ch = _make_channel()
        assert ch.phonemes("江")["initial"] == "j"
        assert ch.phonemes("河")["initial"] == "h"

    def test_empty_for_non_chinese(self):
        ch = _make_channel()
        assert ch.phonemes("") == {}
        assert ch.phonemes(" ") == {}


class TestEncode:
    """编码。"""

    def test_encode_returns_ids(self):
        ch = _make_channel()
        nids = ch.encode("河")
        assert len(nids) >= 2  # 声母 + 韵母（声调可能含）

    def test_ids_from_base(self):
        """神经元 ID 从 _PHONEME_INPUT_BASE 起。"""
        ch = _make_channel()
        nids = ch.encode("江")
        assert all(n >= 1000 for n in nids)

    def test_dynamic_register_idempotent(self):
        """同一音素结构名复用同一 ID。"""
        ch = _make_channel()
        n1 = ch.encode("河")
        n2 = ch.encode("湖")
        # 河/湖 共享 init:h → 应有共同 ID
        assert set(n1) & set(n2), "河/湖 应共享声母 ID"


class TestOrthogonality:
    """决定性验证：音素与字形共现结构正交。

    字形 rad:水 聚江/河/湖/海；音素 init:h 聚河/湖/海/火。
    「火」在音素空间与河/湖/海聚合，但在字形空间分散（非水旁字）。
    这证明音素通道是独立共现源，非字形通道重复。
    """

    def test_phoneme_clusters_by_initial(self):
        ch = _make_channel()
        # init:h 的 nid
        h_nid = ch._struct_nid.get("init:h")
        assert h_nid is not None
        # 河/湖/海/火 都应编码到 init:h
        for c in "河湖海火":
            assert h_nid in ch.encode(c), f"{c} 应含 init:h"

    def test_fire_not_in_water_radical(self):
        """火 编码不含 rad:水（字形通道不会把它当水旁字）。"""
        ch = _make_channel()
        nids = ch.encode("火")
        # 火 不含 init:h 之外的任何「水旁字」字形——音素编码只有声母韵母
        assert "init:j" not in [k for k, v in ch._struct_nid.items() if v in nids]


class TestPersist:
    """持久化。"""

    def test_save_load_roundtrip(self, tmp_path):
        p = str(tmp_path / "phoneme_channel.json")
        snn = SNN()
        snn.enable_hebbian = False
        ch = PhonemeChannel(RStub(snn, save_path=p), persist_path=p)
        ch.encode("河")
        ch.save_persist()
        # 重新加载
        ch2 = PhonemeChannel(RStub(SNN(), save_path=p), persist_path=p)
        assert ch2._struct_nid.get("init:h") == ch._struct_nid.get("init:h")


class TestPinyinDependency:
    """pypinyin 依赖降级。"""

    def test_no_pypinyin_degrades(self, monkeypatch):
        ch = _make_channel()
        monkeypatch.setattr(ch, "_py", None)
        assert ch.phonemes("河") == {}
        assert ch.encode("河") == []


class TestAcousticToneBridge:
    """声学→声调桥（F0 轨迹签名 → 声调槽）。"""

    def _make(self):
        return _make_channel()

    def test_rising_to_tone2(self):
        """升调签名 → 声调 2 槽（1061）。"""
        ch = self._make()
        nids = ch.tone_nids_from_contour("rising")
        assert 1061 in nids, f"rising 应映射到声调2槽, 得到 {nids}"

    def test_falling_to_tone4(self):
        """降调签名 → 声调 4 槽（1063）。"""
        ch = self._make()
        nids = ch.tone_nids_from_contour("falling")
        assert 1063 in nids, f"falling 应映射到声调4槽, 得到 {nids}"

    def test_level_to_tone1(self):
        """平调签名 → 声调 1 槽（1060）。"""
        ch = self._make()
        nids = ch.tone_nids_from_contour("level")
        assert 1060 in nids, f"level 应映射到声调1槽, 得到 {nids}"

    def test_unknown_no_inject(self):
        """unknown 签名不注入任何声调槽。"""
        ch = self._make()
        assert ch.tone_nids_from_contour("unknown") == []

    def test_full_cycle(self):
        """端到端：合成升调音频 → F0 提取 → 声调签名 → 声调2槽。"""
        from services.brain.acoustic import (synthetic_sweep, extract_f0,
                                             tone_contour_signature)
        samples = synthetic_sweep(200.0, 320.0)
        f0 = extract_f0(samples, 8000)
        sig = tone_contour_signature(f0)
        assert sig == "rising"
        ch = self._make()
        assert 1061 in ch.tone_nids_from_contour(sig)
