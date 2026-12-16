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

import math
import os
import struct
import wave
from typing import Any, Dict, List, Optional, Tuple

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

# ── MFCC 音色提取（2026-12-12）───────────────────────────────
# 音色（timbre）是音质的载体，由共振峰（元音的频谱峰）决定。
# MFCC 标准流水线：分帧加窗 → FFT 功率谱 → Mel 三角滤波 → DCT。
#
# 纯 stdlib 实现（生产容器有 numpy，但测试环境无）——DFT 用 math，
# 复杂度对 400 点窗 / 201 bin 可接受（约 8 万次乘法/帧）。
_MFCC_FRAME_MS = 30.0      # 分析窗（声学事件 ~50-100ms）
_MFCC_HOP_MS = 25.0
_MFCC_NFFT = 400             # FFT 点数（需 2 的幂或适中，400 足够）
_MFCC_NMELS = 8              # Mel 三角滤波器数（→ 8 个 MFCC 系数，对接音色槽）
_MFCC_HZ_MIN = 100.0         # Mel 覆盖下限
_MFCC_HZ_MAX = 4000.0        # 中文语音有效上限（>4kHz 信息少）


def _hann(n: int) -> List[float]:
    """汉宁窗（余弦钟形），抑制频谱泄漏。"""
    import math
    return [0.5 * (1.0 - math.cos(2 * math.pi * i / max(1, n - 1)))
            for i in range(n)]


def _dft_power(x: List[float], bins: int) -> List[float]:
    """实信号 DFT 的功率谱（前半）。纯 stdlib。

    返回 [(k, |X_k|^2), ...] 的前 bins 个（0..bins-1）。
    """
    import math
    n = len(x)
    out = []
    for k in range(bins):
        re = 0.0
        im = 0.0
        for i in range(n):
            ang = -2.0 * math.pi * k * i / n
            re += x[i] * math.cos(ang)
            im += x[i] * math.sin(ang)
        out.append(re * re + im * im)
    return out


def _mel(hz: float) -> float:
    """Hz → Mel 尺度（感知均匀的频率映射）。"""
    import math
    return 2595.0 * math.log1p(hz / 700.0)


def _mel_inv(m: float) -> float:
    """Mel → Hz。"""
    import math
    return 700.0 * (math.exp(m / 2595.0) - 1.0)


def _mel_filters(n_filters: int, sr: int) -> List[Tuple[float, float]]:
    """构造 Mel 三角滤波器组，返回 [(中心Hz, 宽度Hz), ...]。"""
    m_low = _mel(_MFCC_HZ_MIN)
    m_high = _mel(_MFCC_HZ_MAX)
    step = (m_high - m_low) / max(1, n_filters + 1)
    # n_filters+2 个三角顶点
    pts = [(_mel_inv(m_low), 0.0)]
    for i in range(1, n_filters + 1):
        pts.append((_mel_inv(m_low + i * step), 0.0))
    pts.append((_mel_inv(m_high), 0.0))
    filters = []
    for i in range(n_filters):
        left = pts[i][0]
        peak = pts[i + 1][0]
        right = pts[i + 2][0]
        filters.append((peak, max(1.0, right - left)))
    return filters


def extract_mfcc(samples: List[int],
                 sample_rate: int,
                 n_filters: int = _MFCC_NMELS,
                 frame_ms: float = _MFCC_FRAME_MS,
                 hop_ms: float = _MFCC_HOP_MS) -> List[List[float]]:
    """从 PCM 采样提取 MFCC 系数序列（逐帧）。

    Args:
        samples: 16-bit 整型 PCM（单声道）
        sample_rate: 采样率 Hz
        n_filters: Mel 滤波器数（= MFCC 系数数）

    Returns:
        [[c0, c1, ..., c_{n-1}], ...] 每帧一个 MFCC 向量
    """
    import math
    frame = max(32, int(sample_rate * frame_ms / 1000.0))
    hop = max(1, int(sample_rate * hop_ms / 1000.0))
    n_frames = max(0, (len(samples) - frame) // hop + 1)
    if n_frames == 0:
        return []
    win = _hann(frame)
    bins = max(2, frame // 2 + 1)
    # DFT 的 k 值范围：0..bins-1 覆盖 [0, sample_rate/2]
    # 为简化，bins = frame//2+1 对应 Nyquist
    nyq = bins  # k 的上限 = Nyquist
    mels = _mel_filters(n_filters, sample_rate)
    # 预计算每个滤波器中心的 k 范围
    out: List[List[float]] = []
    for fi in range(n_frames):
        start = fi * hop
        x = [s / 32768.0 * w for s, w in zip(samples[start:start + frame], win)]
        if len(x) < frame:
            break
        # DFT 功率谱（前半）
        pw = _dft_power(x, bins)
        # Mel 三角滤波：对每个滤波器，累加其三角权重下的谱能量
        mel_energy = []
        for (peak_hz, width) in mels:
            k_peak = int(peak_hz * frame / sample_rate)
            k_left = max(0, int((peak_hz - width) * frame / sample_rate))
            k_right = min(bins - 1, int((peak_hz + width) * frame / sample_rate))
            if k_peak <= k_left or k_right <= k_left:
                mel_energy.append(0.0)
                continue
            total = 0.0
            for k in range(k_left, k_right + 1):
                # 三角权重：从 left 升到 peak 再降到 right
                if k <= k_peak:
                    w = (k - k_left) / max(1, k_peak - k_left)
                else:
                    w = (k_right - k) / max(1, k_right - k_peak)
                total += pw[k] * max(0.0, w)
            mel_energy.append(total)
        # 取对数（压缩动态范围，MFCC 的标准步骤）
        import math as _m
        log_energy = [_m.log1p(max(1e-6, e)) for e in mel_energy]
        # DCT-II → MFCC 系数
        n = len(log_energy)
        coeffs = []
        for k in range(n):
            s = 0.0
            for i in range(n):
                s += log_energy[i] * math.cos(math.pi * k * (2 * i + 1) / (2 * n))
            coeffs.append(round(s, 4))
        out.append(coeffs)
    return out


def mfcc_average(frames_mfcc: List[List[float]]) -> List[float]:
    """MFCC 帧序列 → 平均系数（音色指纹，去时序）。

    用于声调/音色标注：取整段音频的平均 MFCC 作指纹。
    """
    if not frames_mfcc:
        return []
    n = len(frames_mfcc[0])
    return [round(sum(f[i] for f in frames_mfcc) / len(frames_mfcc), 4)
            for i in range(n)]


def synthetic_vowel(freq_a: float = 400.0, freq_b: float = 1000.0,
                    duration_s: float = 0.3,
                    sample_rate: int = 8000) -> List[int]:
    """合成双频和音（近似元音共振峰，闭环自验证音色区分用）。

    两个不同频率的正弦叠加 → 频谱峰位置不同 → MFCC 不同。
    freq_a 是主峰（第一共振峰 F1），freq_b 是副峰（第二共振峰 F2）。
    """
    import math
    n = int(sample_rate * duration_s)
    out = []
    for i in range(n):
        t = i / sample_rate
        v = (math.sin(2 * math.pi * freq_a * t)
             + 0.6 * math.sin(2 * math.pi * freq_b * t))
        out.append(int(16000 * v))
    return out


# ═══════════════════════════════════════════════════════════
# 声带 TTS 合成（2026-12-14）—— SNN 表达 → 可听语音
# ═══════════════════════════════════════════════════════════
# source-filter 模型：浊音源（声带脉冲串）→ 共振峰滤波器（声道）
# → 时长包络（元音/辅音时长）。最小可行：单音节韵母合成。
#
# 设计：
#   source  : glottal pulse（Rosenberg 类脉冲近似），周期 = 1/F0
#   filter  : 级联 2-3 个二阶谐振器（共振峰 F1/F2/F3）
#   contour : 声调 1/2/3/4 → F0 轨迹（阴平/阳平/上声/去声）
#
# 闭环自验证：合成 PCM → extract_f0 还原基频 → tone_contour_signature
# 还原声调；→ extract_mfcc 还原共振峰。这是「听反馈闭环」的自动化替代。

# 普通话韵母 → 共振峰（F1/F2/F3 Hz）。近似成人语音值。
_FINALS_FORMANTS = {
    "a":   (800, 1200, 2400),
    "o":   (500, 900, 2400),
    "e":   (500, 1500, 2500),
    "i":   (300, 2200, 3000),
    "u":   (350, 800, 2400),
    "v":   (300, 2100, 2900),
    "ai":  (750, 1500, 2500),
    "ei":  (450, 2000, 2600),
    "ao":  (700, 1100, 2400),
    "ou":  (450, 950, 2400),
    "an":  (750, 1300, 2500),
    "en":  (500, 1600, 2500),
    "ang": (750, 1200, 2400),
    "eng": (500, 1400, 2500),
    "ong": (550, 900, 2400),
    "ia":  (750, 1300, 2400),
    "ie":  (350, 2100, 2800),
    "uo":  (500, 900, 2400),
    "in":  (350, 2100, 2900),
    "ing": (350, 2000, 2800),
}

# 声调 → F0 轮廓（起点/终点 Hz）。中文基频 70~500Hz。
_TONE_F0 = {
    "1": (220.0, 220.0),   # 阴平：高平
    "2": (180.0, 240.0),   # 阳平：中升
    "3": (180.0, 150.0),   # 上声：降升（简化降）
    "4": (240.0, 150.0),   # 去声：全降
    "":  (200.0, 200.0),   # 轻声：中平
}


def _glottal_pulse(n: int, period: float, sr: int) -> float:
    """Rosenberg 近似声门脉冲：周期 period（采样），返回第 n 采样幅值。

    脉冲集中在每周期前段（开放相），后段近零（闭合相）。
    """
    phase = (n % period) / period
    if phase < 0.4:
        return math.sin(math.pi * phase / 0.4) ** 2
    return 0.0


def _formant_filter(samples: List[float], formants: List[float],
                    sr: int, q: float = 8.0) -> List[float]:
    """级联二阶谐振器（共振峰滤波）。formants 为 F1/F2/F3 Hz。

    每个共振峰一个二阶带通（谐振峰），Q 控制带宽。
    """
    out = list(samples)
    for f in formants:
        if f <= 0:
            continue
        r = math.exp(-math.pi * f / (q * sr))
        theta = 2.0 * math.pi * f / sr
        a1 = -2.0 * r * math.cos(theta)
        a2 = r * r
        gain = 1.0 - a1 - a2
        y = [0.0, 0.0]
        for i, x in enumerate(out):
            y0 = gain * x - a1 * y[0] - a2 * y[1]
            y[1], y[0] = y[0], y0
            out[i] = y0
    return out


def _split_f0_span(total_s: float, init_s: float, tone: str,
                   sample_rate: int) -> Tuple[Tuple[float, float],
                                              Tuple[float, float]]:
    """声母段/韵母段各自的 F0 区间（按总时长切片，保证轨迹连续单调）。

    浊音声母段占据音节总时长的 init_s/total_s 比例，F0 从声调起点
    走到该比例的进度点；韵母段从进度点走到终点。这样拼接后整体单调，
    声调签名不被声母段破坏。

    Args:
        total_s: 音节总时长（声母+韵母）
        init_s: 声母段时长
        tone: 声调

    Returns:
        ((init_f0_start, init_f0_end), (final_f0_start, final_f0_end))
    """
    f0_start, f0_end = _TONE_F0.get(tone, (200.0, 200.0))
    if init_s <= 0 or total_s <= 0:
        return (f0_start, f0_start), (f0_start, f0_end)
    ratio = min(1.0, init_s / total_s)
    init_end = f0_start + (f0_end - f0_start) * ratio
    return (f0_start, init_end), (init_end, f0_end)


def _voiced_source(n: int, f0_start: float, f0_end: float,
                   sr: int) -> List[float]:
    """声门脉冲源（共享 F0 轨迹）。

    声母段与韵母段复用同一 F0 轮廓（线性插值），保证拼接后
    F0 连续，声调签名不被声母段破坏。
    """
    out = []
    for i in range(n):
        frac = i / max(1, n - 1)
        f0 = f0_start + (f0_end - f0_start) * frac
        period = max(2.0, sr / max(50.0, f0))
        out.append(_glottal_pulse(i, period, sr))
    return out


def synthesize_syllable(
    final: str,
    tone: str = "",
    duration_s: float = 0.3,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
    f0_range: Optional[Tuple[float, float]] = None,
    timbre_slot: Optional[str] = None,
) -> List[int]:
    """韵母+声调 → PCM（声带 TTS 最小可行）。

    Args:
        final: 韵母（如 "a"/"i"/"ao"）
        tone: 声调 "1"~"4" 或 ""（轻声）
        duration_s: 时长
        sample_rate: 采样率
        amplitude: 振幅（0-1）
        f0_range: 可选 F0 区间（起点/终点 Hz）。缺省用声调完整轮廓；
                  传了则覆盖（声母拼接时用切片保证轨迹连续）。

    Returns:
        16-bit PCM 列表（单声道）
    """
    import math as _m
    formants = _FINALS_FORMANTS.get(final, (800, 1200, 2400))
    # 神经音频流：SNN 放电音色槽（0-7）→ 共振峰形状微调
    # 音色槽 0-7 对应 MFCC 量化档；用其位置微调 F1（低频偏移）。
    # 槽 0（低 F1）→ 共振峰下移，槽 7（高 F1）→ 上移。
    if timbre_slot is not None:
        try:
            _slot = int(timbre_slot)
            _shift = (_slot - 3.5) * 30.0  # 槽中心 3.5，±3.5 → ±105Hz
            formants = (formants[0] + _shift,
                         formants[1] + _shift * 0.5,
                         formants[2])
        except Exception:
            pass
    if f0_range is not None:
        f0_start, f0_end = f0_range
    else:
        f0_start, f0_end = _TONE_F0.get(tone, (200.0, 200.0))
    n = int(sample_rate * duration_s)

    # 源：声门脉冲串（共享 F0 轨迹）
    source = _voiced_source(n, f0_start, f0_end, sample_rate)

    # 滤波：共振峰级联
    filtered = _formant_filter(source, formants, sample_rate)

    # 时长包络（起音/收尾防爆）
    attack = max(1, int(sample_rate * 0.02))
    release = max(1, int(sample_rate * 0.05))
    out = []
    for i, v in enumerate(filtered):
        env = 1.0
        if i < attack:
            env = i / attack
        elif i > n - release:
            env = max(0.0, (n - i) / release)
        out.append(int(amplitude * 20000 * env * v))

    # 归一化防削波
    peak = max(1, max(abs(v) for v in out))
    if peak > 30000:
        scale = 30000.0 / peak
        out = [int(v * scale) for v in out]
    return out


def save_wav(samples: List[int], path: str, sample_rate: int = 16000) -> str:
    """PCM → WAV 文件（人工听辨入口）。

    声带 TTS 的「听反馈闭环」需要人工听辨，本方法产出标准 WAV 供播放。
    """
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    return path


# ── 声母（辅音）合成（2026-12-14）──
# 声母分两类：
#   浊音声母（m/n/l/r）：有周期性声源，用声门脉冲 + 鼻腔/舌位共振峰
#   清音声母（b/p/d/t/g/k/j/q/x/zh/ch/sh/z/c/s/f/h）：噪声源 + 短促时长
#
# 实现：清音 = 白噪声 × 短时包络（爆破/擦音），浊音 = 声门脉冲 × 共振峰。
# 完整音节 = 声母段 + 韵母段（声调轮廓横跨声母段→韵母段，切片保证连续）。

# 浊音声母（周期声源）
_VOICED_INITIALS = {"m", "n", "l", "r"}
# 清音声母（噪声源）
_UNVOICED_INITIALS = {
    "b", "p", "d", "t", "g", "k", "j", "q", "x",
    "zh", "ch", "sh", "z", "c", "s", "f", "h",
}
# 零声母（y/w 在 pypinyin 中作声母处理，但实际是介音，直接并入韵母）
_GLIDE_INITIALS = {"y", "w"}


def _noise_source(n: int, sr: int, seed: int = 42) -> List[float]:
    """白噪声源（清音声母）。固定 seed 保证可复现。"""
    import random as _r
    rng = _r.Random(seed)
    return [rng.uniform(-1.0, 1.0) for _ in range(n)]


def _fricative_env(n: int, sr: int, attack_ms: float = 5.0,
                   release_ms: float = 20.0) -> List[float]:
    """擦音包络：快速起音 + 缓慢收尾（擦音持续段）。"""
    attack = max(1, int(sr * attack_ms / 1000.0))
    release = max(1, int(sr * release_ms / 1000.0))
    out = []
    for i in range(n):
        env = 1.0
        if i < attack:
            env = i / attack
        elif i > n - release:
            env = max(0.0, (n - i) / release)
        out.append(env)
    return out


def _initial_formant(initial: str) -> List[float]:
    """声母 → 共振峰近似（浊音用）。"""
    # 唇音（b/p/m/f）→ 低 F1；舌根音（g/k/h）→ 中 F1；舌尖音→ 高 F1
    if initial in ("m",):
        return (250.0, 1000.0, 2400.0)   # 鼻音：低 F1，鼻腔共振
    if initial in ("n",):
        return (280.0, 1600.0, 2500.0)
    if initial in ("l",):
        return (350.0, 1300.0, 2500.0)
    if initial in ("r",):
        return (350.0, 1200.0, 2100.0)
    return (300.0, 1100.0, 2400.0)


def synthesize_full_syllable(
    initial: str = "",
    final: str = "",
    tone: str = "",
    duration_s: float = 0.3,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
    f0_range_override: Optional[Tuple[float, float]] = None,
    timbre_slot: Optional[str] = None,
) -> List[int]:
    """完整音节（声母+韵母+声调）→ PCM。

    Args:
        initial: 声母（如 "b"/"zh"/""），y/w 视为介音并入韵母
        final: 韵母（如 "a"/"ao"）
        tone: 声调 "1"~"4" 或 ""（轻声）
        duration_s: 韵母段时长（声母段另加）
        sample_rate: 采样率
        amplitude: 振幅（0-1）

    Returns:
        16-bit PCM 列表（单声道）
    """
    # y/w 介音：并入韵母（pypinyin 把它们当声母，实际是零声母介音）
    if initial in _GLIDE_INITIALS:
        initial = ""

    # 神经音频流：SNN 放电声调槽 → F0 轮廓（覆盖默认声调表）
    # 让 SNN「自己的放电」决定音高，而非规则查表。
    if f0_range_override:
        _f0_ov = f0_range_override
        _split = _split_f0_span(duration_s, duration_s * 0.5, tone, sample_rate)

    # 无声母 → 直接返回纯韵母段（不生成噪声/声母段）
    if not initial:
        return synthesize_syllable(final, tone, duration_s, sample_rate,
                                   amplitude, f0_range=f0_range_override,
                                   timbre_slot=timbre_slot)

    init_s = duration_s * 0.4
    if initial in _VOICED_INITIALS:
        # 浊音：声门脉冲 + 声母共振峰
        # F0 按总时长切片（声母段走前 ratio，韵母段走后 1-ratio），
        # 拼接后轨迹单调，声调签名不被破坏。
        if f0_range_override:
            # 神经音频流：SNN 放电决定 F0——用 override 直接控制韵母段
            final_pcm = synthesize_syllable(final, tone, duration_s,
                                            sample_rate, amplitude,
                                            f0_range=_f0_ov,
                                            timbre_slot=timbre_slot)
            # 声母段用 override 起点（保持 F0 连续）
            (i_fs, i_fe) = (_f0_ov[0], _f0_ov[0])
            n_init = int(sample_rate * init_s)
            source = _voiced_source(n_init, i_fs, i_fe, sample_rate)
            init_pcm_f = _formant_filter(
                source, list(_initial_formant(initial)), sample_rate)
            init_pcm = [int(amplitude * 18000 * v) for v in init_pcm_f]
            out = init_pcm + final_pcm
            peak = max(1, max(abs(v) for v in out))
            if peak > 30000:
                scale = 30000.0 / peak
                out = [int(v * scale) for v in out]
            return out
        (i_fs, i_fe), (f_fs, f_fe) = _split_f0_span(
            duration_s + init_s, init_s, tone, sample_rate)
        n_init = int(sample_rate * init_s)
        source = _voiced_source(n_init, i_fs, i_fe, sample_rate)
        init_pcm_f = _formant_filter(source, list(_initial_formant(initial)),
                                    sample_rate)
        init_pcm = [int(amplitude * 18000 * v) for v in init_pcm_f]
        # 韵母段用切片 F0（轨迹连续）
        final_pcm = synthesize_syllable(final, tone, duration_s, sample_rate,
                                        amplitude, f0_range=(f_fs, f_fe),
                                        timbre_slot=timbre_slot)
    else:
        # 清音：噪声 × 短促包络（爆破/擦音）
        n_init = int(sample_rate * duration_s * 0.25)
        noise = _noise_source(n_init, sample_rate)
        env = _fricative_env(n_init, sample_rate)
        init_pcm = [int(amplitude * 8000 * noise[i] * env[i])
                    for i in range(n_init)]
        # 韵母段完整轮廓（清音声母无周期源，无连续性约束）
        final_pcm = synthesize_syllable(final, tone, duration_s, sample_rate,
                                        amplitude, f0_range=f0_range_override,
                                        timbre_slot=timbre_slot)

    # 拼接：声母段 + 韵母段（韵母包络攻击从声母末端自然衔接）
    out = init_pcm + final_pcm
    peak = max(1, max(abs(v) for v in out))
    if peak > 30000:
        scale = 30000.0 / peak
        out = [int(v * scale) for v in out]
    return out


# ── 完整句子 TTS（2026-12-14）──
# 汉字序列 → 拼音（TONE3，数字附尾）→ 声母/韵母/声调拆分
# → 逐音节 synthesize_full_syllable → 拼接。多音节句子。
#
# 复用 _INITIALS 声母表（与 phoneme_channel 同源），保证音节拆分一致。

# 本地声母表（避免导入 phoneme_channel 的依赖，保持 acoustic 独立）
_LOCAL_INITIALS = [
    "zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l",
    "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w",
]


def _split_pinyin_syllable(py: str) -> Tuple[str, str, str]:
    """拼音音节（TONE3）→ (声母, 韵母, 声调)。

    "ni3" → ("n", "i", "3")；"hao3" → ("h", "ao", "3")；
    "ai1" → ("", "ai", "1")（零声母）。
    """
    if not py:
        return "", "", ""
    # 声调数字在末尾
    tone = ""
    rest = py
    if rest and rest[-1] in "1234":
        tone = rest[-1]
        rest = rest[:-1]
    # 声母
    initial = ""
    for i in _LOCAL_INITIALS:
        if rest.startswith(i):
            initial = i
            rest = rest[len(i):]
            break
    return initial, rest, tone


def _prosody_plan(
    pys: List[str],
    base_f0: float = 200.0,
    is_question: bool = False,
    emphasis: Optional[List[int]] = None,
) -> List[Tuple[float, float]]:
    """语句级韵律规划：整句 F0 轨迹（三层韵律）。

    生成每音节的目标 F0 轮廓 (start, end)，让合成器不再逐字独立
    查 _TONE_F0 表（字界 F0 跳变），而是锚定到整句一条连贯轨迹。

    三层韵律（自底向上）：
      1. 底层：整句基线 F0，各音节声调锚定全局——相邻音节 F0 起点
         尽量连续（避免字界跳变），句内缓慢下降（declination）。
      2. 中层：韵律词重音——词首音节 F0 略高、词内下降（重音标记）。
         汉语韵律词 ≈ 2 音节；重音放在词首。
      3. 顶层：句调下沉——陈述句末 F0 降 10-20%，疑问句末升 10-15%。

    Args:
        pys: 拼音列表（TONE3，如 ["ni3","hao3"]）
        base_f0: 整句基线（Hz）
        is_question: 疑问句（末升）
        emphasis: 强调音节索引列表（重读）

    Returns:
        [(f0_start, f0_end), ...] 每音节一个，与 pys 对齐。
        无有效音节返回空列表。
    """
    if not pys:
        return []
    n = len(pys)
    if n == 1:
        return [(base_f0, base_f0)]

    # ── 底层：整句 declination（前高后低，字界连续）──
    # 句首略高于基线，句尾略低于基线；相邻音节起点由平滑插值决定。
    # 用正弦缓坡（首尾端点平滑），避免线性硬转折。
    import math as _m
    decl_span = base_f0 * 0.12  # 全句下降 12%（declination 典型值）
    starts: List[float] = []
    for i in range(n):
        # 平滑位置（0→1），正弦缓坡
        pos = i / max(1, n - 1)
        smooth = (1 - _m.cos(_m.pi * pos)) / 2.0
        starts.append(base_f0 + decl_span * 0.5 - decl_span * smooth)

    # ── 中层：韵律词重音（词首略高 +5%）──
    # 汉语韵律词 ≈ 2 音节，词首为重音位置。把每词首音节 F0 抬升。
    if emphasis is None:
        emphasis = list(range(0, n, 2))  # 默认每 2 音节一个词首
    for idx in emphasis:
        if 0 <= idx < n:
            starts[idx] *= 1.05

    # ── 顶层：句调下沉/上升 ──
    # 陈述句：末音节 F0 降 12%；疑问句：末音节 F0 升 10%。
    if is_question:
        starts[-1] *= 1.10
    else:
        starts[-1] *= 0.88

    # ── 生成每音节轮廓：起点=starts[i]，终点=starts[i+1]（连续）──
    # 声调方向由起止点相对关系自然表达（升/降/平），
    # 不再需要声调数字查表——韵律锚定后轨迹自然连贯。
    plan: List[Tuple[float, float]] = []
    for i in range(n):
        s = starts[i]
        # 终点：下一音节起点（连续），末音节则延续 declination 方向
        if i + 1 < n:
            e = starts[i + 1]
        else:
            e = s * (0.95 if not is_question else 1.05)
        plan.append((round(s, 1), round(e, 1)))
    return plan


def synthesize_text(
    text: str,
    duration_s: float = 0.25,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
    gap_s: float = 0.05,
    acoustic_profile: Optional[Dict[str, Any]] = None,
) -> List[int]:
    """汉字/文本 → 整句 PCM（多音节拼接）。

    Args:
        text: 中文文本（逐字合成）
        duration_s: 每音节时长
        sample_rate: 采样率
        amplitude: 振幅
        gap_s: 音节间间隙
        acoustic_profile: SNN 放电率生成的声学参数（神经音频流）。
            键：timbre（音色索引 0-7）、rate（语速倍率）、
            f0_range（(起点,终点) Hz）、timbre_rate（音色放电率）。
            None 时用默认规则表。

    Returns:
        16-bit PCM 列表（单声道）
    """
    # ── 神经音频流：SNN 放电率调制声学参数 ──
    # SNN 放电音色槽（1080-1087）→ 音色索引 → 共振峰形状；
    # 放电声调槽（1060-1063）→ F0 轮廓；放电率 → 语速。
    # profile 为 None 时完全回退规则表（零回归）。
    timbre_hint: Optional[str] = None
    f0_override: Optional[Tuple[float, float]] = None
    rate = 1.0
    gap_ms_override: Optional[float] = None
    if acoustic_profile:
        try:
            # 语速：放电率调制时长（率越高 → 音节越短）
            rate = float(acoustic_profile.get("rate") or 1.0)
            # F0：声调槽放电映射的轮廓（覆盖默认 _TONE_F0 表）
            _fr = acoustic_profile.get("f0_range")
            if _fr and len(_fr) == 2:
                f0_override = (float(_fr[0]), float(_fr[1]))
            # 音色：音色槽放电峰值 → 共振峰微调基准
            _tim = acoustic_profile.get("timbre")
            if _tim is not None and 0 <= int(_tim) <= 7:
                timbre_hint = str(int(_tim))
            # 停顿：表达侧停顿槽放电 → 音节间隙毫秒（节奏维度）。
            # SNN 自己决定「说话时停多久」——词界小停/句界长停。
            _gap = acoustic_profile.get("gap_ms")
            if _gap is not None:
                gap_ms_override = max(10.0, float(_gap))
        except Exception:
            pass

    # 语速调制音节时长
    eff_duration = duration_s / max(0.4, rate)

    try:
        from pypinyin import lazy_pinyin, Style
        pys = lazy_pinyin(text, style=Style.TONE3)
    except ImportError:
        return synthesize_syllable("a", "", duration_s, sample_rate, amplitude)

    out: List[int] = []
    # 音节间隙：SNN 放电停顿槽决定（覆盖默认 gap_s）。
    # gap_ms_override 来自表达侧停顿槽（词界 60ms/句界 400ms），
    # SNN 选长停 → 音节间大间隙 → 听感上"停顿更明显"。
    if gap_ms_override is not None:
        gap_s = gap_ms_override / 1000.0
    gap = [0] * int(sample_rate * gap_s)
    # ── 语句连贯朗读（2026-12-15）──
    # 不再逐字独立查 _TONE_F0（字界 F0 跳变），而是整句韵律规划：
    # 每音节 F0 锚定到整句轨迹（declination + 重音 + 句调下沉）。
    # profile 的 f0_range 提供整句基线（SNN 放电声调槽决定音高基准）。
    _base = 200.0
    if f0_override:
        _base = (f0_override[0] + f0_override[1]) / 2.0
    # 疑问句检测：**句末**有 ？/吗/呢/么（2026-12-15 修复）。
    # 原 any(c in text) 会把「怎么样」的「么」误判为疑问句（句中么）。
    # 改为只查句末字符——疑问标记在句尾，句中「么」不影响。
    _stripped = text.strip()
    _is_q = bool(_stripped) and any(
        _stripped.endswith(q) for q in ("？", "?", "吗", "呢", "么"))
    try:
        _plan = _prosody_plan(pys, base_f0=_base, is_question=_is_q)
    except Exception:
        _plan = None
    for _i, py in enumerate(pys):
        initial, final, tone = _split_pinyin_syllable(py)
        if not final:
            continue
        # 韵律锚定 F0：每音节轮廓（无 plan 时回退 profile 覆盖）
        _f0_per = None
        if _plan and _i < len(_plan):
            _f0_per = _plan[_i]
        elif f0_override:
            _f0_per = f0_override
        syl = synthesize_full_syllable(
            initial, final, tone, eff_duration,
            sample_rate, amplitude,
            f0_range_override=_f0_per,
            timbre_slot=timbre_hint,
        )
        out.extend(syl)
        out.extend(gap)

    peak = max(1, max(abs(v) for v in out)) if out else 1
    if peak > 30000:
        scale = 30000.0 / peak
        out = [int(v * scale) for v in out]
    return out


# ── 对比训练：真实语音(say) vs 合成语音(手搓) ──
# 2026-12-15：say 作对比训练目标（用户提出）。
# say 产真实韵律（整句连读、轻声、变调、句界停顿），手搓合成器是理想化
# 逐字拼。把 say 的 wav 喂回声学桥提取 F0/MFCC，与手搓合成对比，
# 让 SNN 感知层向真实语音分布校准，而非手搓合成器的理想分布。
#
# 关键：say 只用于「对比训练的正样本」，不替代表达侧合成。
# 感知侧（SNN 听的能力）必须自己长出来。


def say_synthesize(text: str, voice: str = "Tingting",
                   out_path: Optional[str] = None,
                   speed: float = 0.0) -> Optional[str]:
    """系统 say 合成中文语音（真实韵律）。

    用于对比训练：say 产真实韵律，作为声学桥的「老师」样本。
    仅 macOS 可用；Linux/容器返回 None（回退手搓合成）。

    Args:
        text: 中文文本（整句，保留标点和声调）
        voice: 声线（Tingting=普通话，Meijia=台湾，Sinji=港普）
        out_path: 输出 wav 路径（None 则自动生成）
        speed: 语速（0=默认，>0 加速，<0 减速）

    Returns:
        wav 文件路径；say 不可用或失败时 None。
    """
    import shutil
    import subprocess
    import tempfile
    say_bin = shutil.which("say")
    if not say_bin:
        return None
    if out_path is None:
        import uuid
        out_path = os.path.join(tempfile.gettempdir(),
                                f"snn_say_{uuid.uuid4().hex[:8]}.wav")
    try:
        aiff_path = out_path.replace(".wav", ".aiff")
        cmd = [say_bin, "-v", voice]
        if speed:
            cmd += ["-r", str(int(speed))]
        cmd += ["-o", aiff_path, text]
        r = subprocess.run(cmd, capture_output=True, timeout=30)
        if r.returncode != 0 or not os.path.exists(aiff_path):
            return None
        # AIFF → WAV（顺序关键：afconvert 需要 aiff 作为输入，不可先删）
        cmd2 = ["afconvert", "-f", "WAVE", "-d", "LEI16", aiff_path, out_path]
        r2 = subprocess.run(cmd2, capture_output=True, timeout=30)
        # 清理中间文件
        try:
            if os.path.exists(aiff_path):
                os.remove(aiff_path)
        except Exception:
            pass
        if r2.returncode != 0 or not os.path.exists(out_path):
            return None
        return out_path
    except Exception:
        return None


def _get_phoneme_stats_helper():
    """延迟导入 PhonemeChannel 的停顿统计 helper（避免循环导入）。"""
    try:
        from services.brain.phoneme_channel import PhonemeChannel
        if hasattr(PhonemeChannel, "_instance"):
            return PhonemeChannel._instance
        # 兜底：新建一个（无 region 依赖也能算停顿统计）
        return PhonemeChannel(None)
    except Exception:
        return None


def compare_say_vs_synth(text: str, voice: str = "Tingting") -> Dict[str, Any]:
    """say 真实语音 vs 手搓合成语音的声学特征对比。

    产出对比报告，供 SNN 感知层校准（真实分布 vs 理想分布）。
    say 不可用时返回 is_available=False（回退纯手搓）。

    Returns:
        {
            "is_available": say 是否可用
            "say": {f0_min/max/mean, c1_min/max, mfcc_frames, f0_frames}
            "synth": 同上（手搓合成）
            "gap": {f0_mean_diff, c1_range_diff} 差异度量
        }
    """
    import wave
    import struct
    out: Dict[str, Any] = {"is_available": False}
    try:
        # say 真实语音
        say_path = say_synthesize(text, voice=voice)
        if not say_path or not os.path.exists(say_path):
            return out
        say_s, say_rate = load_pcm(say_path)
        say_mfcc = extract_mfcc(say_s, say_rate)
        say_f0 = extract_f0(say_s, say_rate)
        os.remove(say_path)
    except Exception:
        return out

    out["is_available"] = True

    def _stats(samples, rate, mfcc, f0):
        voiced = [f[1] for f in f0 if f[1] > 0]
        c1 = [m[1] for m in mfcc if len(m) >= 2]
        # 停顿统计：say 真实语音 vs 手搓合成的节奏结构差异
        _pstats = {"short": 0, "long": 0, "total": 0, "max_pause": 0}
        try:
            from services.brain.phoneme_channel import PhonemeChannel
            _pc = PhonemeChannel._instance if hasattr(PhonemeChannel, "_instance") else None
            if _pc is None:
                _pc = _get_phoneme_stats_helper()
            if _pc is not None:
                _pstats = _pc.pause_stats_from_f0_frames(f0)
        except Exception:
            pass
        return {
            "f0_min": round(min(voiced), 1) if voiced else 0,
            "f0_max": round(max(voiced), 1) if voiced else 0,
            "f0_mean": round(sum(voiced) / len(voiced), 1) if voiced else 0,
            "c1_min": round(min(c1), 2) if c1 else 0,
            "c1_max": round(max(c1), 2) if c1 else 0,
            "mfcc_frames": len(mfcc),
            "f0_frames": len(f0),
            "pause_short": _pstats["short"],
            "pause_long": _pstats["long"],
            "pause_total": _pstats["total"],
            "pause_max": _pstats["max_pause"],
        }

    out["say"] = _stats(say_s, say_rate, say_mfcc, say_f0)

    # 手搓合成
    synth_pcm = synthesize_text(text)
    synth_mfcc = extract_mfcc(synth_pcm, 16000)
    synth_f0 = extract_f0(synth_pcm, 16000)
    out["synth"] = _stats(synth_pcm, 16000, synth_mfcc, synth_f0)

    # 差异度量：SNN 感知层校准的目标
    s, y = out["say"], out["synth"]
    out["gap"] = {
        "f0_mean_diff": round(s["f0_mean"] - y["f0_mean"], 1),
        "f0_range_diff": round(s["f0_max"] - s["f0_min"]
                              - (y["f0_max"] - y["f0_min"]), 1),
        "c1_range_diff": round((s["c1_max"] - s["c1_min"])
                               - (y["c1_max"] - y["c1_min"]), 2),
        "frame_ratio": round(s["mfcc_frames"] / max(1, y["mfcc_frames"]), 2),
    }
    return out
