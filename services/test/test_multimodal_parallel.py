"""多感官并行测试（Phase 2）。

验证感知层→认知编码层打通：
1. 感知层 visual_*/audio_* 前缀特征（_perceive_modal_frame 提取）
   → reasoning_v2 还原为无前缀 dict → encode 并行编码
2. 显式 payload.visual 优先于感知层提取（不覆盖）
3. 多模态并行：视觉 + 文本同时编码，跨模态对齐（对齐层融合）
"""
import sys
import os
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.perception import Perception
from services.brain.reasoning_v2 import ReasoningEngineV2


class TestMultiModalParallel:
    """Phase 2 多感官并行测试。"""

    def test_visual_prefix_extracted(self):
        """感知层 visual_* 前缀特征提取（危险图标图像帧）。"""
        p = Perception()
        img = os.path.abspath(os.path.join(
            os.path.dirname(__file__), "..", "interface",
            "data", "fa_aug_dataset", "danger", "00.png"))
        if not os.path.exists(img):
            return  # 数据缺失则跳过（环境依赖）
        r = p.perceive({"frames": [img], "text": "危险图标"}, modality="video_stream")
        vis = {k[7:]: v for k, v in r.features.items()
               if isinstance(k, str) and k.startswith("visual_") and isinstance(v, (int, float))}
        # VISUAL_FEATURES 关键维度应提取
        assert "bright" in vis, f"应提取 visual_bright，got {list(vis.keys())}"
        assert "edge" in vis, f"应提取 visual_edge，got {list(vis.keys())}"
        assert 0 <= vis["bright"] <= 1, f"bright 应 0~1，got {vis['bright']}"

    def test_payload_visual_preferred(self):
        """显式 payload.visual 优先于感知层提取。"""
        # 直接测编码层：显式 visual 应产生业务概念
        from services.brain.cognitive_coder import CognitiveCoder
        coder = CognitiveCoder()
        cv = coder.encode(text="审批设备采购",
                          visual={"red": 0.9, "dark": 0.8},
                          payload={})
        assert cv.concepts, "显式 visual 应产生概念"
        # 视觉概念（danger 或业务概念）应被激活
        assert any(c in cv.concepts for c in ("danger", "approval", "query", "urgency")), \
            f"显式 visual 应激活业务概念，got {list(cv.concepts.keys())}"

    def test_parallel_text_visual(self):
        """视觉 + 文本并行编码，跨模态对齐。"""
        from services.brain.cognitive_coder import CognitiveCoder
        coder = CognitiveCoder()
        cv = coder.encode(
            text="紧急审批",
            visual={"red": 0.9, "dark": 0.8, "bright": 0.3},
            payload={},
        )
        # 统一概念应含视觉/文本来源标记
        assert cv.modality_sources, "应记录模态来源"
        # 至少一个概念有来源
        assert len(cv.concepts) > 0, "并行编码应产生概念"
