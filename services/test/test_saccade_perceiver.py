"""主动感知 Phase 1 扫视机制测试：SaccadePerceiver。

验证机制而非准确率（FA 本质不可分，kNN 49% 上限是数据天花板）：
1. scan_image 返回融合概念 + 扫视路径 + 主导概念
2. 逐窗口编码 encode_windowed 保留序列（不每次重置）
3. 路径融合：多窗口概念加权
4. 显著性 = SNN 响应强度（内在动机）
5. 图像不存在 → 优雅返回
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import pytest

from services.brain.cognitive_coder import CognitiveCoder, SaccadePerceiver


@pytest.fixture
def coder():
    return CognitiveCoder()


@pytest.fixture
def sample_image():
    """找一个真实 FA 图标（机制测试用）。"""
    base = Path(__file__).resolve().parents[1] / "interface" / "data" / "fa_dataset" / "danger"
    if not base.exists():
        return None
    files = sorted(base.glob("*.png"))
    return str(files[0]) if files else None


def test_perceiver_constructed(coder):
    assert isinstance(coder.perceiver, SaccadePerceiver)
    assert coder.perceiver.max_windows == 4
    assert coder.perceiver.max_steps == 5


def test_encode_windowed_sequence(coder):
    """逐窗口编码返回序列，且不抛异常。"""
    enc = coder.visual_snn
    res = enc.encode_windowed([
        {"bright": 0.9, "edge": 0.1, "dark": 0.1, "round": 0.3},
        {"bright": 0.3, "edge": 0.5, "dark": 0.6, "round": 0.8},
    ])
    assert isinstance(res, list)
    assert len(res) == 2
    assert all(isinstance(r, dict) for r in res)


def test_scan_image_mechanism(coder, sample_image):
    """scan_image 返回完整结构（机制验证，非准确率）。"""
    if sample_image is None:
        pytest.skip("FA 数据集不存在")
    r = coder.perceiver.scan_image(sample_image, n_windows=3)
    assert "fused_concepts" in r
    assert "path" in r
    assert "dominant_concept" in r
    assert 0 < len(r["path"]) <= 3
    # 每窗口有 window/features/concepts/saliency 字段
    for pr in r["path"]:
        assert "window" in pr
        assert "saliency" in pr
        assert pr["saliency"] >= 0


def test_scan_image_not_found(coder):
    """图像不存在优雅返回。"""
    r = coder.perceiver.scan_image("/nonexistent/path.png")
    assert r["fused_concepts"] == {}
    assert r["path"] == []
    assert r["dominant_concept"] is None


def test_fuse_weighting(coder):
    """路径融合：多窗口概念加权（后窗口衰减）。"""
    perc = coder.perceiver
    results = [
        {"concepts": {"danger": 1.0}, "saliency": 1.0},
        {"concepts": {"danger": 1.0}, "saliency": 0.5},
    ]
    fused = perc._fuse(results)
    # 两窗口都贡献 danger，第一窗口权重更高（decay^0 > decay^1）
    assert "danger" in fused
    assert fused["danger"] > 0
