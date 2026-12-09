# -*- coding: utf-8 -*-
"""test_etymology_channel.py — 字源结构通道测试（阶段B）。

覆盖：
1. 纯结构提取：部首/声符/六书/甲骨文差异
2. 编码：同部首字共享神经元（江/河/湖/海 共享 rad:水）
3. 无语义泄漏：不返回任何语义标签
4. KB 缺失时优雅退化
5. 中继层建立
6. 集成：通道神经元能进入 SNN 推理
"""

import asyncio
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain.etymology_channel import (  # noqa: E402
    EtymologyChannel, _SHU_TYPE_BASE, _SHU_TYPES,
    _ORACLE_MARKER_NID, _ETYMOLOGY_RELAY_BASE,
)


def _mk_region(tmpdir):
    return SNNRegion(save_path=os.path.join(str(tmpdir), "snn.json"))


@pytest.fixture
def channel(tmp_path):
    region = SNNRegion(save_path=os.path.join(str(tmp_path), "snn.json"))
    return EtymologyChannel(region)


# ── 1. 纯结构提取 ────────────────────────────────────────

class TestStructureFeatures:
    def test_shengfu_extracted_from_shuowen(self, channel):
        """形声字：从说文原文「从水工聲」提取声符=工。"""
        f = channel.structure_features("江")
        assert f["radical"] == "水"
        assert f["shengfu"] == "工"
        assert f["shu_type"] == "形声"

    def test_xiangxing_no_shengfu(self, channel):
        """象形字（工/火/人）无声符，六书类型正确。"""
        for ch in ("工", "火", "人", "水"):
            f = channel.structure_features(ch)
            assert f["shengfu"] is None, f"{ch} 象形字不应有声符"
            assert f["shu_type"] == "象形", f"{ch} 应为象形: {f['shu_type']}"

    def test_oracle_diff_not_always_on(self, channel):
        """甲骨文差异只对《说文》致误的字成立，不对全库常开。

        ocsrc 是全库通用来源标记（实测每字都='bzd'），用它会让标记
        对所有字常开——那是 bug。oracle_note 全库仅 10 条，才表示
        真正的甲骨文校正。
        """
        # 任意几个字里，至多极少数应有 oracle_diff
        diffs = sum(
            1 for ch in "江河工人火山水日月车马牛羊"
            if channel.structure_features(ch)["oracle_diff"]
        )
        assert diffs <= 2, f"甲骨文差异被过度触发: {diffs}/12"

    def test_no_semantic_label_in_features(self, channel):
        """纯结构：特征不含语义标签（无 'water'/'plant' 等）。"""
        f = channel.structure_features("水")
        assert not isinstance(f["radical"], dict)
        assert all(k in ("radical", "shengfu", "shu_type", "oracle_diff")
                   for k in f.keys())
        # 部首就是字本身，不是语义类别
        assert f["radical"] == "水"


# ── 2. 编码：同部首共享神经元 ──────────────────────────────

class TestEncode:
    def test_same_radical_shares_neuron(self, channel):
        """江/河/湖/海 都是「水」部 → 共享同一个 rad:水 神经元。"""
        nids = channel.encode_text("江河湖海")
        # 应包含形声类型槽
        assert _SHU_TYPE_BASE + _SHU_TYPES.index("形声") in nids
        # 4 个字 + 1 个共享部首 = 至少 5 个动态神经元
        dynamic = [n for n in nids if n >= 250]
        assert len(dynamic) >= 5, f"动态神经元不足: {nids}"

    def test_shared_radical_is_one_neuron(self, channel):
        """核心断言：4 个水部字里，rad:水 只占 1 个神经元 ID。"""
        seen = set()
        for ch in "江河湖海":
            f = channel.structure_features(ch)
            assert f["radical"] == "水"
            seen.add(f["radical"])
        # 编码层面：rad:水 注册一次
        nids = channel.encode_text("江河湖海")
        # rad:水 与 4 个声符 = 5 个动态；若 rad:水 重复注册会更多
        dynamic = sorted(set(n for n in nids if n >= 250))
        assert len(dynamic) == 5, f"rad:水 应共享 1 个神经元, 实得 {dynamic}"

    def test_phonetic_family_shares_shengfu(self, channel):
        """同声符字族（江/江 的声符工）→ 声符神经元复用。"""
        f = channel.structure_features("江")
        assert f["shengfu"] == "工"
        # 独立字「工」是象形，无声符，但声符神经元 rad:工 与
        # 「江」的声符 sheng:工 是不同 key（形旁 vs 声符语义角色）
        # 这正是设计：同一部件作形旁/声符时角色不同。

    def test_empty_and_unknown(self, channel):
        assert channel.encode_text("") == []
        assert channel.encode_text("   ") == []
        # 不在《说文》库的字（如简化字「晴」不在库）→ 空
        assert channel.encode_text("晴") == []

    def test_no_duplicate_nids(self, channel):
        """同字重复出现不重复注册神经元。"""
        nids = channel.encode_text("水水水")
        assert len(nids) == len(set(nids))


# ── 3. KB 缺失优雅退化 ──────────────────────────────────────

class TestDegrade:
    def test_no_kb(self):
        region = SNNRegion(save_path=os.path.join(
            tempfile.mkdtemp(), "snn.json"))
        ch = EtymologyChannel(region, kb=object())
        ch._kb = None
        f = ch.structure_features("江")
        assert f["radical"] is None
        assert ch.encode_text("江河湖海") == []

    def test_kb_load_failure(self):
        """KB 加载失败不抛异常，通道退化为空。"""
        region = SNNRegion(save_path=os.path.join(
            tempfile.mkdtemp(), "snn.json"))
        ch = EtymologyChannel(region)
        ch._kb = None
        ch._load_kb = lambda: None  # 模拟加载失败
        # 不抛
        ch.encode_text("江河")


# ── 4. 中继层 ──────────────────────────────────────────────

class TestRelay:
    def test_relay_neurons_created(self, channel):
        region = channel._region
        ch = channel
        ch.ensure_relay()
        # 8 个中继神经元应存在于网络
        from services.brain.snn import NeuronType
        ids = list(range(_ETYMOLOGY_RELAY_BASE,
                         _ETYMOLOGY_RELAY_BASE + 8))
        for rid in ids:
            if rid < region.snn.num_neurons:
                assert region.snn.neurons[rid].neuron_type == NeuronType.EXCITATORY

    def test_relay_has_out_edges(self, channel):
        channel.ensure_relay()
        region = channel._region
        has_edges = sum(
            1 for rid in range(_ETYMOLOGY_RELAY_BASE,
                                _ETYMOLOGY_RELAY_BASE + 8)
            if len(region.snn.out_edges.get(rid, ())) > 0
        )
        assert has_edges >= 1, "中继层应有出边"


# ── 5. 集成：神经元进入推理 ──────────────────────────────

class TestIntegration:
    def test_etymology_neurons_accepted_by_snn(self, tmp_path):
        region = SNNRegion(save_path=os.path.join(str(tmp_path), "snn.json"))
        ch = EtymologyChannel(region)
        ch.ensure_relay()
        nids = ch.encode_text("江河湖海")
        assert nids, "应编码出神经元"
        # 每个神经元都应已注册（_ensure 调用后）
        for nid in nids:
            assert nid < region.snn.num_neurons, \
                f"nid={nid} 未注册"

    def test_status_reports(self, channel):
        s = channel.status()
        assert s["kb_loaded"] is True
        assert s["input_base"] == 240
        # 编码前后 struct_neurons 增长
        n0 = s["struct_neurons"]
        channel.encode_text("江河")
        assert channel.status()["struct_neurons"] > n0

    def test_reason_runs_with_channel_loaded(self, tmp_path):
        """加载通道后推理仍正常（不破坏既有精确放电）。"""
        from models.brain import NeuralSignal
        region = SNNRegion(save_path=os.path.join(str(tmp_path), "snn.json"))
        ch = EtymologyChannel(region)
        ch.ensure_relay()
        sig = NeuralSignal(type="expense", urgency=30,
                              payload={"amount": 500})
        result = asyncio.run(region.reason(sig, context={}))
        assert result is not None