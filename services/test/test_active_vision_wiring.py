"""test_active_vision_wiring.py — 主动视觉（扫视感知）接线进 v2 推理。

背景（2026-12-17 体检）：
- SaccadePerceiver.scan_image() 已实现（窗口化+逐窗口注入+探索-利用扫视+路径融合）
- 但 cognitive_coder.__init__ 创建 self.perceiver 后，生产代码无任何 scan_image 调用点
- 视觉当前是「全图被动统计 → 编码」，主动扫视代码存在但未接线

本次修复：
- v2.reason 感知层：payload 带图像路径（image_path/image/visual_path 键）时，
  先跑 scan_image 主动扫视，把 fused_concepts 合入概念向量（active vision 注入）。
- 视觉从「被动统计」升级为「SNN 自主注意力」。

设计约束：
- 图像路径必须存在才扫视；不存在降级为被动视觉（不抛异常）
- 扫视失败不阻塞主推理（视觉只是增强，非必需）
- fused_concepts 与被动 visual_feat 概念融合（取高，不覆盖被动证据）
"""
import os
import sys
import tempfile
from typing import Any, Dict

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

from services.brain.cognitive_coder import CognitiveCoder, SaccadePerceiver
from services.brain.reasoning_v2 import ReasoningEngineV2, _inject_active_vision


def _make_test_image(path: str) -> None:
    """生成一张纯色测试图（红底圆），避免依赖真实图片。"""
    try:
        from PIL import Image
        img = Image.new("RGB", (64, 64), (200, 30, 30))
        img.save(path)
    except Exception:
        # 无 PIL 则跳过（生产容器无 PIL，宿主机有）
        pass


class TestSaccadePerceiverInterface:
    """scan_image 接口可调用（回归保护）。"""

    def test_scan_image_returns_fused(self):
        perc = SaccadePerceiver(visual_encoder=None)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "test.png")
            _make_test_image(p)
            if not os.path.exists(p):
                pytest.skip("PIL 不可用")
            r = perc.scan_image(p, n_windows=2)
            assert "fused_concepts" in r
            assert "path" in r
            assert "dominant_concept" in r
            assert isinstance(r["fused_concepts"], dict)

    def test_scan_image_missing_file(self):
        perc = SaccadePerceiver(visual_encoder=None)
        r = perc.scan_image("/nonexistent/xyz.png", n_windows=2)
        assert r.get("error") == "image not found"
        assert r["fused_concepts"] == {}


class TestActiveVisionWiring:
    """v2.reason 感知层主动扫视注入。"""

    def _build_v2(self):
        return ReasoningEngineV2.__new__(ReasoningEngineV2)

    def test_payload_image_path_triggers_scan(self):
        """payload 带 image_path → 触发 scan_image 并注入 fused。"""
        calls = {"scan": 0}

        class FakePerceiver:
            def scan_image(self, path, n_windows=None):
                calls["scan"] += 1
                return {
                    "fused_concepts": {"apple": 0.8, "danger": 0.5},
                    "path": [],
                    "dominant_concept": "apple",
                }

        # 真实临时文件（路径必须存在才扫视）
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "img.png")
            _make_test_image(p)
            if not os.path.exists(p):
                pytest.skip("PIL 不可用")
            feats = {"red": 0.8, "green": 0.1, "blue": 0.1}
            result = _inject_active_vision(feats, FakePerceiver(), p)
        assert calls["scan"] == 1, "scan_image 未被触发"
        assert result.get("apple") == 0.8
        assert result.get("danger") == 0.5


def test_inject_active_vision_no_path():
    """无图像路径 → 不触发扫视，返回空。"""
    from services.brain.reasoning_v2 import _inject_active_vision

    class FakePerceiver:
        def scan_image(self, *a, **k):
            raise AssertionError("不应调用 scan_image")

    result = _inject_active_vision({"red": 1.0}, FakePerceiver(), None)
    assert result == {}


def test_inject_active_vision_missing_file():
    """图像路径不存在 → 不抛异常，返回空。"""
    from services.brain.reasoning_v2 import _inject_active_vision

    class FakePerceiver:
        def scan_image(self, path, n_windows=None):
            return {"fused_concepts": {}, "path": [], "dominant_concept": None,
                    "error": "image not found"}

    result = _inject_active_vision({"red": 1.0}, FakePerceiver(), "/no/such/file.png")
    assert result == {}
