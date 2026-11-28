"""反刍扩展测试：snn_iterate 从决策日志回放关键模式。

覆盖：
1. _ruminate_modes 按置信度×紧迫度排序取关键模式
2. 无日志时回退固定感受神经元（不崩）
3. snn_iterate 触发反刍并返回 rumination 信息
"""
import sys
import os
import json
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import pytest

from services.brain.snn_region import SNNRegion


@pytest.fixture
def region():
    # 不依赖全局 BRAIN_CONFIG_DIR（其他测试可能改写/pop 它）
    cfg_dir = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(cfg_dir, "test_network.json"))
    yield r


def _write_log(region, entries):
    with open(region._decision_log_path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def _entry(i, stype, dec, conf, urg, inputs=(0, 1, 2, 3)):
    return {
        "signal_id": f"s{i}", "signal_type": stype, "urgency": urg,
        "input_neurons": list(inputs), "outputs": {}, "decision": dec,
        "confidence": conf, "elapsed_ms": 1.0, "boundary_detected": False,
    }


def test_ruminate_prioritizes_key_modes(region):
    """高置信×高紧迫优先。"""
    _write_log(region, [
        _entry(0, "expense", "auto_approve", 0.95, 30),
        _entry(1, "expense", "escalate", 0.88, 90),   # 高紧迫 → 优先
        _entry(2, "query", "chitchat", 0.30, 20),      # 低置信 → 排除
        _entry(3, "approval_pending", "auto_approve", 0.60, 50),
    ])
    r = region._ruminate_modes(n=3)
    assert r is not None
    assert r["replayed"] == 3
    # 最高分应含 escalate（0.88×(0.5+0.9)=1.23 > auto_approve 0.95×0.8=0.76）
    top_types = [m["signal_type"] for m in r["top_modes"]]
    assert "expense" in top_types
    assert len(r["inputs"]) > 0


def test_ruminate_fallback_no_log(region):
    """无日志时回退固定感受神经元（不崩）。"""
    if os.path.exists(region._decision_log_path):
        os.remove(region._decision_log_path)
    r = region._ruminate_modes(n=3)
    assert r is None  # 无日志 → None → snn_iterate 回退 _SENTIENCE_BASE


def test_snn_iterate_triggers_rumination(region):
    """snn_iterate 触发反刍并返回 rumination 信息。"""
    _write_log(region, [
        _entry(0, "expense", "auto_approve", 0.90, 40),
        _entry(1, "expense", "escalate", 0.85, 80),
    ])
    res = region.snn_iterate()
    assert res["ok"] is True
    assert "rumination" in res
    assert res["rumination"]["replayed"] >= 1
    assert res["rumination"]["top_modes"]
