"""统一入口测试：perceive() 按模态分派流/抽帧。

覆盖：
1. 流模态（text/audio/video）逐帧感知 → frame_count/stream_depth
2. 静态/事件模态抽帧 → 单帧（无 frame_count）
3. infer_modality 判定 + timestep 按模态
4. _split_frames 各模态帧定义
"""
import sys
import os
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

from services.brain.perception import Perception


def test_stream_text_multiframe():
    p = Perception()
    r = p.perceive({"text": "审批通过了。金额是5000元。请尽快处理！"}, modality="text_stream")
    assert r.modality == "text_stream"
    assert r.features.get("frame_count") == 3.0
    assert r.features.get("stream_depth") == 3.0
    assert "stream_aggregate" in r.features


def test_stream_video_frames():
    p = Perception()
    r = p.perceive({"frames": ["帧1", "帧2", "帧3"]}, modality="video_stream")
    assert r.modality == "video_stream"
    assert r.features.get("frame_count") == 3.0
    assert r.features.get("stream_depth") == 3.0


def test_stream_audio_segments():
    p = Perception()
    r = p.perceive({"segments": ["a", "b"]}, modality="audio_stream")
    assert r.modality == "audio_stream"
    assert r.features.get("frame_count") == 2.0


def test_static_event_single_frame():
    """静态/事件抽帧：单帧（无 frame_count）。"""
    p = Perception()
    r = p.perceive({"amount": 500, "question": "报销"}, modality="structured_event")
    assert r.modality == "structured_event"
    assert r.features.get("frame_count") is None


def test_infer_modality_and_timestep():
    p = Perception()
    r = p.perceive({"text": "hello"})
    assert r.modality == "text_stream"
    assert r.timestep == 0.5  # 文本最疏


def test_infer_modality_audio_key_priority_over_frames():
    """回归测试：audio 键必须优先于 frames 键。

    2026-12-12 帧级时序注入发现：frames 是通用帧容器（视频帧/音频窗
    都用），若 frames 排在 audio 之前，frames 键承载的音频 payload 会被
    误判 video_stream，致声学特征全丢。infer_modality 已把音频专属键
    （audio/audio_url/speech/wav）提到 frames 之前——此测试锁定该顺序。
    """
    from services.brain.perception import Perception
    p = Perception()
    # frames 键 + audio 键同时存在：audio 胜出
    r = p.perceive({"frames": ["f1", "f2"], "audio": "xxx"})
    assert r.modality == "audio_stream"
    # 纯 audio 键（无 frames）：audio_stream
    r = p.perceive({"audio": "xxx"})
    assert r.modality == "audio_stream"
    # 纯 frames 键（无音频键）：video_stream（不可判定场景，非 bug）
    r = p.perceive({"frames": ["f1", "f2"]})
    assert r.modality == "video_stream"
