"""connection_graph 紧凑格式 + TTL 缓存测试（2026-12-30 看板性能优化）。

验证：
- 默认（compact=False）仍是对象格式，向后兼容
- compact=True 是数组格式（节点 [id,type,fire] / 边 [s,t,w,step]），
  节点数/边数一致，JSON 体积更小
- TTL 缓存命中返回同一对象；TTL=0 关闭缓存
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402


@pytest.fixture
def isolated_env(tmp_path):
    os.environ["BRAIN_CONFIG_DIR"] = str(tmp_path)
    yield tmp_path
    os.environ.pop("BRAIN_CONFIG_DIR", None)


@pytest.fixture
def region(isolated_env):
    from services.brain.snn_region import SNNRegion
    return SNNRegion(save_path=os.path.join(isolated_env, "snn_network.json"))


def test_graph_full_keeps_object_format(region):
    g = region.connection_graph()
    assert isinstance(g["nodes"][0], dict)
    assert {"id", "type", "fire_count"} <= set(g["nodes"][0])
    assert {"source", "target", "weight", "step"} <= set(g["edges"][0])


def test_graph_compact_is_array_format(region):
    g = region.connection_graph(compact=True)
    assert g.get("compact") is True
    assert g["types"] == ["input", "exc", "inh", "mod", "output"]
    assert isinstance(g["nodes"][0], list) and len(g["nodes"][0]) == 3
    assert isinstance(g["edges"][0], list) and len(g["edges"][0]) == 4
    full = region.connection_graph()
    assert len(g["nodes"]) == len(full["nodes"])
    assert len(g["edges"]) == len(full["edges"])


def test_graph_compact_smaller_json(region):
    full = json.dumps(region.connection_graph())
    comp = json.dumps(region.connection_graph(compact=True))
    assert len(comp) < len(full)


def test_graph_cache_ttl(region):
    os.environ["BRAIN_GRAPH_CACHE_TTL"] = "20"
    try:
        a = region.connection_graph(compact=True)
        b = region.connection_graph(compact=True)
        assert a is b  # 命中缓存（同一对象）
        os.environ["BRAIN_GRAPH_CACHE_TTL"] = "0"
        c = region.connection_graph(compact=True)
        assert c is not a  # TTL=0 关闭缓存，重新构建
    finally:
        os.environ.pop("BRAIN_GRAPH_CACHE_TTL", None)


def test_graph_json_is_cached_string(region):
    os.environ["BRAIN_GRAPH_CACHE_TTL"] = "20"
    try:
        s1 = region.connection_graph_json(compact=True)
        s2 = region.connection_graph_json(compact=True)
        assert s1 is s2  # 命中缓存（同一字符串）
        d = json.loads(s1)
        assert d["ok"] is True and d["compact"] is True
    finally:
        os.environ.pop("BRAIN_GRAPH_CACHE_TTL", None)
