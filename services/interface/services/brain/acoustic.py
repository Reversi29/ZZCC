"""services/brain/acoustic.py — 声学感知层（F0 基频轨迹提取）

「耳朵」的第一环：把 PCM 波形变成声学参数时间序列。

为什么单独一层（而非塞进 multimodal_features.audio）：
  audio() 把整段音频压成 5 个全局标量（响度/音高/节奏/质心/零交叉），
  时序被抹平。而 F0（基频）是逐帧量——「河」的第二声是升调，
  基频从 300Hz 滑到 400Hz，滑音只有逐帧轨迹才能表达。

声学维度与神经编码的对应（维度正交，各占一群神经元）：
  F0 轨迹   → 基频时间序列  → 声调维度（对接 phoneme_channel._TONE_NIDS）
  能量包络  → 振幅时间序列  → 响度/节奏
  MFCC      → 共振峰形状    → 音色

约束：
  - 纯 stdlib + numpy（生产容器无 scipy）
  - F0 用归一化自相关（NSDF 变体）：中文基频 70~500Hz，
    自相关比频谱峰值法对浊音更稳，且天然给出周期→音高
  - 闭环自验证：合成已知 F0 的正弦信号再提取，看是否还原——
    不需要外部标注

用法：
    from services.brain.acoustic import extract_f0
    f0 = extract_f0(samples, sample_rate)
    # f0 = [(frame_index, f0_hz, voiced_prob), ...]
"""
from __future__ import annotations

import struct
import wave
from typing import List, Optional, Tuple

# ── 参数 ──────────────────────────────────────────────
_F0_MIN = 70.0        # Hz，中文基频下限（男声约 90~150）
_F0_MAX = 500.0       # Hz，中文基频上限（童声可更高，500 足够）
_FRAME_MS = 30.0      # 分析窗长（声学事件 ~50-100ms，30ms 帧长够）
_HOP_MS = 25.0        # 帧移（约 150Hz 时序分辨率，兼顾平滑与延迟）
_UNVOICED_THR = 0.2   # 自相关峰值归一化下限（低于此视为清音/无声）


def _norm_corr(x: List[float], ref: List[float], lag: int) -> float:
    """归一化互相关：corr(x, x shifted by lag)。

    归一化到 [-1,1]，避免能量大的段永远赢——
    这是原始自相关在响度变化时的病根。
    """
    n = len(ref) - lag
    if n <= 0:
        return 0.0
    sx = sum(x[i] * ref[i + lag] for i in range(n))
    ex = math_fsum(x[i] * x[i] for i in range(len(x)))
    er = math_fsum(ref[i] * ref[i] for i in range(len(ref)))
    if ex <= 0.0 or er <= 0.0:
        return 0.0
    return sx / ((ex ** 0.5) * (er ** 0.5))


def math_fsum(v) -> float:
    """math.fsum 的惰性别名（保持 import 顺序整洁）。"""
    import math
    return math.fsum(v)


def extract_f0(samples: List[int],
               sample_rate: int,
               frame_ms: float = _FRAME_MS,
               hop_ms: float = _HOP_MS) -> List[Tuple[int, float, float]]:
    """从 PCM 采样提取 F0 基频轨迹。

    Args:
        samples: 16-bit 整型 PCM 采样（单声道）
        sample_rate: 采样率（Hz）
        frame_ms: 分析窗长度（毫秒）
        hop_ms: 帧移（毫秒）

    Returns:
        [(frame_index, f0_hz, voiced_prob), ...]
        f0_hz = 0.0 表示该帧判为清音/无声
        voiced_prob ∈ [0,1]，自相关峰值的归一化强度
    """
    frame = max(2, int(sample_rate * frame_ms / 1000.0))
    hop = max(1, int(sample_rate * hop_ms / 1000.0))
    n_frames = max(0, (len(samples) - frame) // hop + 1)
    if n_frames == 0:
        return []

    min_lag = max(1, int(sample_rate / _F0_MAX))
    max_lag = min(len(samples) - 2, int(sample_rate / _F0_MIN))

    out: List[Tuple[int, float, float]] = []
    for fi in range(n_frames):
        start = fi * hop
        x = [s / 32768.0 for s in samples[start:start + frame]]
        if len(x) < frame:
            break

        # 帧能量：过低判无声（静音段自相关噪声会被误判成周期性）
        energy = math_fsum(v * v for v in x) / len(x)
        if energy < 1e-4:
            out.append((fi, 0.0, 0.0))
            continue

        # 在 [min_lag, max_lag] 内找归一化自相关最大值
        best_lag = 0
        best_val = 0.0
        for lag in range(min_lag, max_lag + 1):
            v = _norm_corr(x, x, lag)
            if v > best_val:
                best_val = v
                best_lag = lag

        if best_val < _UNVOICED_THR or best_lag == 0:
            out.append((fi, 0.0, round(best_val, 4)))
        else:
            out.append((fi, round(sample_rate / best_lag, 3),
                        round(best_val, 4)))
    return out


def f0_contour(frames: List[Tuple[int, float, float]]
               ) -> List[float]:
    """F0 轨迹的时间导数（滑音方向）：正=升调，负=降调，0=平调。

    中文四声的核心维度：1 声平、2 声升、3 声降升、4 声降。
    用相邻浊音帧的 F0 差（跳过清音帧），得单调性。
    """
    voiced = [f for f in frames if f[1] > 0.0]
    if len(voiced) < 2:
        return []
    return [round(voiced[i + 1][1] - voiced[i][1], 3)
            for i in range(len(voiced) - 1)]


def tone_contour_signature(frames: List[Tuple[int, float, float]]
                           ) -> str:
    """从 F0 轨迹判四声类型（升/降/平/降升）。

    基于 F0 时间导数的整体趋势（首末对比 + 导数均值）：
      - 首末几乎不变 + 导数小 → 平声（1 声）
      - 持续上升 → 升声（2 声）
      - 持续下降 → 降声（4 声）
      - 先降后升 → 降升（3 声）
    """
    voiced = [f[1] for f in frames if f[1] > 0.0]
    if len(voiced) < 3:
        return "unknown"
    # 首末各取 20% 的平均，降低端点噪声
    k = max(1, len(voiced) // 5)
    head = sum(voiced[:k]) / k
    tail = sum(voiced[-k:]) / k
    diffs = [voiced[i + 1] - voiced[i] for i in range(len(voiced) - 1)]
    mean_diff = sum(diffs) / len(diffs)
    spread = (max(voiced) - min(voiced)) / max(1.0, head)

    if spread < 0.05:
        return "level"          # 1 声
    if mean_diff > 0 and tail > head * 1.05:
        return "rising"         # 2 声
    if mean_diff < 0 and tail < head * 0.95:
        return "falling"        # 4 声
    # 先降后升（3 声）：导数由负转正
    early = sum(diffs[:len(diffs) // 2]) / max(1, len(diffs) // 2)
    late = sum(diffs[len(diffs) // 2:]) / max(1, len(diffs) - len(diffs) // 2)
    if early < 0 and late > 0:
        return "dipping"        # 3 声
    return "unknown"


def load_pcm(path: str) -> Tuple[List[int], int]:
    """读 wav → (单声道 16-bit 采样列表, 采样率)。"""
    with wave.open(path, "rb") as wf:
        ch = wf.getnchannels()
        wbits = wf.getsampwidth()
        n = wf.getnframes()
        fr = wf.getframerate()
        raw = wf.readframes(n)
    if wbits != 2:
        raise ValueError(f"仅支持 16-bit PCM，得到 {wbits * 8}-bit")
    samples = list(struct.unpack("<%dh" % (len(raw) // 2), raw))
    if ch > 1:
        samples = samples[::ch]   # 取左声道
    return samples, fr


def synthetic_sine(freq_hz: float, duration_s: float = 0.3,
                   sample_rate: int = 8000) -> List[int]:
    """合成已知 F0 的纯音（闭环自验证用）。

    已知基频的正弦信号 → extract_f0 应还原出同一频率。
    不需要外部标注即可验证提取正确性。
    """
    import math
    n = int(sample_rate * duration_s)
    return [int(16000 * math.sin(2 * math.pi * freq_hz * i / sample_rate))
            for i in range(n)]


def synthetic_sweep(f0_start: float, f0_end: float,
                    duration_s: float = 0.3,
                    sample_rate: int = 8000) -> List[int]:
    """合成升/降滑音（验证声调轨迹提取）。

    瞬时频率从 f0_start 线性滑到 f0_end。
    """
    import math
    n = int(sample_rate * duration_s)
    out: List[int] = []
    phase = 0.0
    for i in range(n):
        frac = i / max(1, n - 1)
        f = f0_start + (f0_end - f0_start) * frac
        phase += 2 * math.pi * f / sample_rate
        out.append(int(16000 * math.sin(phase)))
    return out