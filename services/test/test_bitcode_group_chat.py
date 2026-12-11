# -*- coding: utf-8 -*-
"""test_bitcode_group_chat.py — 群聊位编码训练接入测试。

验证：
- _parse_snn_char 解析 [SNN_CHAR:字]
- train_concept_char 概念→位模式强化（LLM 教 SNN 说字）
- 群聊反馈回路：LLM 输出 [SNN_CHAR] → bitcode 训练触发
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import group_chat as gc  # noqa: E402
from services.brain import bitcode as bc  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402


class TestParseSnnChar:
    """_parse_snn_char 解析。"""

    def test_parse_valid(self):
        assert gc._parse_snn_char("[SNN_CHAR:水] 你说说看") == "水"
        assert gc._parse_snn_char("前面有文字 [SNN_CHAR:火]") == "火"

    def test_parse_none_when_missing(self):
        assert gc._parse_snn_char("没有标记") is None
        assert gc._parse_snn_char("[SNN_INTENT:query_weather]") is None

    def test_parse_rejects_multi_char(self):
        assert gc._parse_snn_char("[SNN_CHAR:你好]") is None

    def test_parse_rejects_non_cjk(self):
        assert gc._parse_snn_char("[SNN_CHAR:A]") is None
        assert gc._parse_snn_char("[SNN_CHAR:😀]") is None


@pytest.fixture(scope="module")
def region():
    os.environ["BRAIN_LEXEME_GENERATION"] = "1"
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    yield r


class TestTrainConceptChar:
    """train_concept_char 概念→位模式强化。"""

    def test_train_weather_water(self, region):
        """LLM 教 query_weather 说「水」→ 学会位模式。"""
        result = bc.train_concept_char(region, "query_weather", "水",
                                       epochs=200, t_start=0)
        assert result["ok"], f"训练失败: {result.get('reason')}"
        # 验证放电匹配
        assert result["matched"], f"位模式未学会: {result}"

    def test_train_two_concepts_distinct(self, region):
        """双概念（query_weather/query_time）各学一字，无串扰。"""
        r1 = bc.train_concept_char(region, "query_weather", "水",
                                   epochs=100, t_start=100000)
        r2 = bc.train_concept_char(region, "query_time", "火",
                                   epochs=100, t_start=150000)
        assert r1["ok"] and r2["ok"]
        # 验证概念专属组隔离
        snn = region.snn
        g1 = snn.bit_groups.get(r1["relay"])
        g2 = snn.bit_groups.get(r2["relay"])
        assert g1 and g2
        s1 = set(g1["hidden"]) | set(g1["output"])
        s2 = set(g2["hidden"]) | set(g2["output"])
        assert s1.isdisjoint(s2), "不同概念位组不应重叠"

    def test_empty_concept_rejected(self, region):
        result = bc.train_concept_char(region, "", "水", epochs=1)
        assert not result["ok"]

    def test_empty_char_rejected(self, region):
        result = bc.train_concept_char(region, "query_weather", "", epochs=1)
        assert not result["ok"]
