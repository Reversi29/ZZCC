"""拓扑图快照测试（2026-12-30）。

看板拓扑图不直接读实时 SNN（4.4 万节点 / 20.5 万边实时遍历 + 序列化 ~2s，
且要与学习/发育线程抢图锁），改为读「每 4 小时刷新一次的 gzip 备份快照」：
  · write_graph_snapshot()  → 写 <save>_graph_snapshot.json.gz（原子替换）
  · graph_snapshot_json()   → 读快照（mtime 缓存），缺失返回 None
  · 接口 /snn/graph 默认读快照，?source=live 才走实时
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


def test_snapshot_missing_returns_none(region):
    assert region.graph_snapshot_json() is None
    assert region.graph_snapshot_meta()["exists"] is False


def test_write_snapshot_roundtrip(region):
    meta = region.write_graph_snapshot()
    assert meta["ok"] is True
    assert meta["nodes"] > 0 and meta["edges"] > 0
    assert os.path.exists(meta["path"])
    assert meta["path"].endswith("snn_network_graph_snapshot.json.gz")

    body = region.graph_snapshot_json()
    assert body is not None
    d = json.loads(body)
    assert d["ok"] is True
    assert d["compact"] is True
    assert len(d["nodes"]) == meta["nodes"]
    assert len(d["edges"]) == meta["edges"]
    assert d["snapshot_ts"] > 0
    assert d["snapshot_iso"].endswith("Z")


def test_snapshot_served_from_cache(region):
    region.write_graph_snapshot()
    a = region.graph_snapshot_json()
    b = region.graph_snapshot_json()
    # mtime+size 命中缓存：同字符串对象（不重复解压）
    assert a is b


def test_snapshot_meta(region):
    region.write_graph_snapshot()
    info = region.graph_snapshot_meta()
    assert info["exists"] is True
    assert info["nodes"] > 0 and info["edges"] > 0
    assert info["age_s"] >= 0
    assert info["snapshot_ts"] > 0


def test_snapshot_atomic_replace_leaves_no_tmp(region):
    region.write_graph_snapshot()
    p = region.graph_snapshot_path()
    assert os.path.exists(p)
    assert not os.path.exists(p + ".tmp")
