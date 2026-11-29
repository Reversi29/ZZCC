"""三流帧级感知器测试：video/audio 帧按模态提取特征。

核心验证：
1. video_stream 帧为图像路径 → 视觉特征（visual_* 前缀）提取
2. audio_stream 帧无音频文件 → 回退文本感知（不崩溃）
3. text_stream 帧 → 文本通道（现状，无模态特征）
4. 帧级聚合保留（frame_count/stream_aggregate）
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import pytest

from services.brain.perception import Perception


@pytest.fixture
def perception():
    return Perception()


def test_video_frame_visual_features(perception):
    """video_stream 帧为图像路径 → 提取视觉特征。"""
    base = Path(__file__).resolve().parents[1] / "interface" / "data" / "fa_dataset" / "danger"
    if not base.exists():
        pytest.skip("FA 数据集不存在")
    img = sorted(base.glob("*.png"))[0]
    r = perception.perceive(
        {"frames": [str(img), str(img)]}, modality="video_stream"
    )
    # 帧级聚合保留
    assert r.features.get("frame_count") == 2.0
    agg = r.features.get("stream_aggregate", {})
    assert agg  # 有聚合
    # 视觉特征带前缀（至少一个 visual_* 键在聚合里）
    visual_keys = [k for k in agg if k.startswith("visual_")]
    assert visual_keys, f"video 帧未提取视觉特征，聚合键: {list(agg.keys())[:10]}"


def test_audio_frame_fallback(perception):
    """audio_stream 帧无音频文件 → 回退文本，不崩溃。"""
    r = perception.perceive(
        {"frames": ["/nonexistent/audio.wav", "note"]}, modality="audio_stream"
    )
    assert r.features.get("frame_count") == 2.0
    # 无音频特征（文件不存在），但文本感知仍产出特征（顶层 text_length）
    assert r.text_length > 0


def test_text_stream_no_modal(perception):
    """text_stream 帧 → 文本通道，无 visual/audio 前缀。"""
    r = perception.perceive(
        {"text": "hello world, this is a test."}, modality="text_stream"
    )
    assert r.features.get("frame_count", 1) >= 1
    agg = r.features.get("stream_aggregate", {})
    modal_keys = [k for k in agg if k.startswith(("visual_", "audio_"))]
    assert not modal_keys, f"text 帧不应有模态特征，但找到: {modal_keys}"


def test_structured_event_no_frames(perception):
    """structured_event → 抽帧，不拆帧。"""
    r = perception.perceive(
        {"amount": 500, "category": "office"}, modality="structured_event"
    )
    assert "frame_count" not in r.features  # 抽帧分支不设 frame_count
