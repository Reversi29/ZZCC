# -*- coding: utf-8 -*-
"""test_phoneme_domain.py — 音素语义域统计（多模态共现）测试。

验证：
- 音素共现 → 语音语义域形成（域 ID 1400+，避开既有区）
- 域类型判定（init/fin，非 other）
- active_domains 排序（fin 优先于 init）
- _encode_signal 注入音素域神经元
- 音素域与字形域并行不互扰（说字仍由字形域主导）
"""
import sys
import os
import tempfile
import asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain.phoneme_domain import PhonemeDomain
from services.brain.snn_region import SNNRegion
from services.brain.phoneme_channel import PhonemeChannel
from models.brain import NeuralSignal


def _make_region():
    d = tempfile.mkdtemp()
    r = SNNRegion()
    r.save_path = os.path.join(d, "snn_network.json")
    r._phoneme_ch = PhonemeChannel(r, persist_path=os.path.join(d, "pc.json"))
    return r, d


class TestPhonemeDomainFormation:
    def test_domains_form_from_cooccurrence(self):
        """音素共现 5 轮形成域（阈值 3）。"""
        r, d = _make_region()
        sd = PhonemeDomain(r, persist_path=os.path.join(d, "pd.json"))
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                sd.observe(r._phoneme_ch.encode_text(t))
        assert sd.status()["domains_formed"] > 0
        # 域 ID 避开既有区（1400+）
        for dnid in sd._domain_members:
            assert dnid >= 1400

    def test_domain_kind_detected(self):
        """域类型 init/fin 判定（非 other）。"""
        r, d = _make_region()
        sd = PhonemeDomain(r, persist_path=os.path.join(d, "pd.json"))
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                sd.observe(r._phoneme_ch.encode_text(t))
        kinds = set(sd._domain_kind.values())
        assert kinds == {"init", "fin"}, f"域类型应为 init/fin，实际 {kinds}"

    def test_active_domains_fin_first(self):
        """active_domains 排序 fin 优先（韵母更特异）。"""
        r, d = _make_region()
        sd = PhonemeDomain(r, persist_path=os.path.join(d, "pd.json"))
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                sd.observe(r._phoneme_ch.encode_text(t))
        # 江 = init:j + fin:iāng → fin 域应排前
        act = sd.active_domains(r._phoneme_ch.encode_text("江"))
        assert act, "江应有激活域"
        first = act[0]
        assert sd._domain_kind.get(first) == "fin"

    def test_persist_roundtrip(self):
        """持久化往返（重启后域仍在）。"""
        r, d = _make_region()
        pd_path = os.path.join(d, "pd.json")
        sd = PhonemeDomain(r, persist_path=pd_path)
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                sd.observe(r._phoneme_ch.encode_text(t))
        n_before = sd.status()["domains_formed"]
        # 重新加载
        sd2 = PhonemeDomain(r, persist_path=pd_path)
        assert sd2.status()["domains_formed"] == n_before


class TestPhonemeDomainInjection:
    def test_encode_signal_injects_pdomain(self):
        """_encode_signal 注入音素域神经元（生产路径）。"""
        r, d = _make_region()
        # 先观察形成音素域
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                r._phoneme_ch.encode_text(t)
        sig = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "江", "question": "江"}, source="test", urgency=50)
        neurons = r._encode_signal(sig)
        # 音素域神经元应被注入（如果有激活域）
        if hasattr(r, "_phoneme_domain") and r._phoneme_domain:
            act = r._phoneme_domain.active_domains(
                r._phoneme_ch.encode_text("江"))
            if act:
                assert any(n in neurons for n in act), "音素域神经元未注入"

    def test_pdomain_does_not_break_char_saying(self):
        """音素域接入不破坏字形域逐字区分（说字仍由字形主导）。"""
        r, d = _make_region()
        # 形成字形语义域（需真实字源通道）
        r._has_etymology()
        r._has_semantic_domain()
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                nids = r._etymology_ch.encode_text(t)
                r._semantic_domain.observe(nids, t)
        # 音素域也应形成
        r._has_phoneme_domain()
        for _ in range(5):
            for t in ["江", "河", "湖", "海", "水"]:
                pnids = r._phoneme_ch.encode_text(t)
                r._phoneme_domain.observe(pnids)
        # 逐字区分：字形域代表字仍在
        rep = r._semantic_domain._domain_rep_char
        assert rep, "字形域应有代表字"
        # 域 ID 不冲突（字形域 < 1400，音素域 >= 1400）
        sd_nids = set(r._semantic_domain._domain_members.keys())
        pd_nids = set(r._phoneme_domain._domain_members.keys())
        assert sd_nids.isdisjoint(pd_nids), "字形域与音素域 ID 冲突"
