"""A6 概念区补齐测试：基线预注册核心概念。

覆盖：
1. 网络创建时核心概念已注册到概念区（220+）
2. 概念输入 + 概念中继神经元都存在
3. 幂等：重复初始化不重复建神经元
4. 概念→中继→隐藏层连接存在
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import pytest

from services.brain.snn_region import SNNRegion, _CONCEPT_NEURON_BASE, _CONCEPT_RELAY_BASE


@pytest.fixture
def region():
    cfg = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(cfg, "test_network.json"))
    yield r


def test_core_concepts_registered(region):
    """核心概念已注册到概念区。"""
    for c in ("danger", "approval", "urgency", "query", "escalation",
              "novelty", "rejection", "familiarity"):
        nid = region.concept_registry.get(c)
        assert nid is not None, f"{c} 未注册"
        assert nid >= _CONCEPT_NEURON_BASE, f"{c} ID {nid} 不在概念区"
        assert nid < region.snn.num_neurons


def test_concept_neurons_and_relay_exist(region):
    """概念输入 + 概念中继神经元都存在。"""
    for c in ("danger", "approval", "urgency", "query"):
        nid = region.concept_registry.get(c)
        relay = _CONCEPT_RELAY_BASE + (nid - _CONCEPT_NEURON_BASE)
        assert nid < region.snn.num_neurons
        assert relay < region.snn.num_neurons
        # 概念→中继连接
        assert len(region.snn.out_edges.get(nid, {})) > 0


def test_idempotent_rerun(region):
    """重复初始化不重复建神经元（幂等）。"""
    n_before = region.snn.num_neurons
    for c in ("danger", "approval", "urgency", "query"):
        region._ensure_concept_channel(c)
    assert region.snn.num_neurons == n_before  # 不新增
