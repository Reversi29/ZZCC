# -*- coding: utf-8 -*-
"""phoneme_channel.py — 音素通道（语音多模态）。

语言习得模型阶段1（0-1岁）：听觉皮层统计母语声音分布——
哪些音有区别、哪些是变体。本通道给 SNN 一个独立的「音素」共现源：
把汉字编码成声母/韵母/声调的音素结构神经元（纯结构，零语义标签，
与字源通道同构——用户裁定：查语义表=二次查表，禁用）。

设计（镜像 etymology_channel）：
- 声母 → 动态注册 `init:X`
- 韵母 → 动态注册 `fin:X`
- 声调 → 固定槽（1-4 声）
- 全音节 → 动态注册 `syll:X`（可选，用于更细区分）

ID 区：与字源通道错开。字源用 240+（六书槽 240-245、甲骨文 246、
部首/声符动态 250+ → 实际 490+）。音素从更高基址分配，
避免与字源/语义域/概念位组碰撞。

接入：_encode_signal 里对文本逐字编码音素，注入输入神经元。
SNN 从音素共现自己统计「语音语义域」——和字形域平行但不同。

关键洞察（2026-12-12 验证）：
- 字形：rad:水 聚江/河/湖/海，声符细分（工/可/胡/每）
- 音素：声母 h 聚河/湖/海（江例外），韵母细分
两个通道聚类结构完全不同 → 音素是独立共现源，非声符重复。
"""
from __future__ import annotations

import os
import json
import logging
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# ── ID 空间分配（避开字源 240-249、语义域 490+、概念 220-282、位组 600+）──
_PHONEME_INPUT_BASE = 1000   # 音素输入神经元起点（高位，远离现有区）
_PHONEME_FIXED_BASE = 1060   # 声调固定槽起点
_TONE_NIDS = {1: 1060, 2: 1061, 3: 1062, 4: 1063}
_PHONEME_MAX = 1300          # 上限（防爆炸，2026-12-12 从 1200 提高，
                             # 原 1200 距固定块 1060 只剩 32 空位，
                             # 动态 init/fin 会撞穿声调槽和中继块）
# ── 音色固定槽（MFCC 量化，2026-12-12）──
# 音色（timbre）= 共振峰形状，是音质的载体。MFCC 系数量化成 8 档
# 神经元，与声调槽（1060-1063）平行，让 SNN 感知「音色」维度。
_TIMBRE_BASE = 1080
_TIMBRE_SLOTS = 8             # 8 个 MFCC 量化槽（0-7）

# ── F0 轨迹频带槽（2026-12-15，感知侧句内韵律记忆）──
# F0 轨迹逐帧量化到 4 个频带，让 SNN 感知「基频随时间移动」：
#   高频带 → 低频带 = 句调下沉（declination）
#   低频带 → 高频带 = 句调上升（疑问句）
#   中段突起 = 重音
# 与声调槽（1060-1063 单帧方向）互补：声调槽是单帧静态方向，
# F0 轨迹槽是**跨帧动态轨迹**——SNN 时序记忆的载体。
_F0_TRAJ_BASE = 1088
_F0_TRAJ_BANDS = 4            # 4 个频带（低/中低/中高/高）
_F0_TRAJ_LO = 70.0            # 频带下限 Hz
_F0_TRAJ_HI = 500.0           # 频带上限 Hz

# ── 停顿槽（2026-12-15，跨句停顿感知）──
# 感知侧第 3 维度：停顿时长。F0 轨迹槽感知「句内相对音高移动」，
# 停顿槽感知「句界/词间停顿时长」——清音连续帧数 → 停顿强度。
# 2 槽：短停顿（词界）/长停顿（句界）。SNN 从停顿感知节奏结构。
_PAUSE_BASE = 1092
_PAUSE_SHORT = 0              # 短停顿（词界，1-3 清音帧）
_PAUSE_LONG = 1               # 长停顿（句界，≥4 清音帧）
_PAUSE_NIDS = (_PAUSE_BASE, _PAUSE_BASE + 1)
# 停顿分档（帧移 25ms）：
#   1-4 帧（25-100ms）= 短停顿（词界/轻声）
#   ≥15 帧（≥375ms）  = 长停顿（句界/语义停顿）
# 中间 5-14 帧是合成音节间隙（0.35s），不作停顿——那是字界正常呼吸，
# 不是 SNN 需要感知的语义结构。句界停顿明显更长（人类句间 0.4-0.8s）。
_PAUSE_LONG_THRESHOLD = 10    # ≥10 帧（250ms）→ 长停顿（句界）
# 2026-12-16 校准：原 15 帧（375ms）对中文句界停顿过严——say 真实
# 句号处停顿实测 14 帧（350ms），刚好差 1 帧被误判为短停。中文句间
# 停顿 0.3-0.5s，250ms 阈值能正确分档（合成音节间隙 0.35s=14 帧
# 不作停顿，仅 5-9 帧的词界小停为短停）。

# ── 固定块保护区间：动态 init/fin 不得落入 ──
# 声调槽 1060-1063、中继 1070-1077、音色槽 1080-1087、
# F0 轨迹频带槽 1088-1091
_FIXED_BLOCK_START = 1060
_FIXED_BLOCK_END = 1091

# ── 音素中继子网（隔离精确放电组合，与字源通道同架构）──
_PHONEME_RELAY_BASE = 1070    # 音素中继神经元起点
_PHONEME_RELAY_COUNT = 8      # 中继数量
_PHONEME_IN_TO_RELAY = 0.30   # 音素输入→中继权重（亚阈值调制，不触发 AND 门）
_PHONEME_RELAY_OUT = 0.90     # 中继→隐藏层权重（与字源同）
_PHONEME_RELAY_THRESHOLD = 0.95  # 中继阈值

# 普通话声母表
_INITIALS = [
    "zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l",
    "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w",
]

# 韵母常见表（用于注册，但不硬编码映射——动态注册任意出现的韵母）
_COMMON_FINALS = [
    "a", "o", "e", "i", "u", "v",
    "ai", "ei", "ui", "ao", "ou", "iu",
    "ie", "ve", "er", "an", "en", "in", "un", "vn",
    "ang", "eng", "ing", "ong",
    "ia", "ua", "uo", "ai", "iao", "ian", "iang", "ong",
]


class PhonemeChannel:
    """音素结构通道：汉字 → 音素输入神经元（纯结构编码）。

    与 EtymologyChannel 同构，但编码的是**语音**而非字形。
    SNN 从音素共现统计「语音语义域」，与字形域平行。
    """

    def __init__(self, region, persist_path: Optional[str] = None):
        self._region = region
        # 结构名 → 神经元 ID 的动态注册表
        self._struct_nid: Dict[str, int] = {}
        self._next_dynamic = _PHONEME_INPUT_BASE
        self._persist_path = persist_path
        self._load_persist()
        # 尝试懒加载 pypinyin（失败则降级：只提供声母/韵母空）
        try:
            from pypinyin import lazy_pinyin, Style
            self._py = lazy_pinyin
            # TONE3 返回数字声调（he2），便于解析。原用 TONE（hé 音标）
            # 导致声调数字永远匹配不上——_TONE_NIDS 是空壳（2026-12-12 修复）。
            self._style = Style.TONE3
        except Exception:
            self._py = None
            self._style = None

    # ── 持久化（结构映射重启不丢）──
    def _load_persist(self) -> None:
        if not self._persist_path:
            try:
                save_path = getattr(self._region, "save_path", None)
                if save_path:
                    self._persist_path = os.path.join(
                        os.path.dirname(save_path), "phoneme_channel.json")
            except Exception:
                pass
        if not self._persist_path or not os.path.exists(self._persist_path):
            return
        try:
            with open(self._persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._struct_nid = {str(k): int(v) for k, v in
                                data.get("struct_nid", {}).items()}
            self._next_dynamic = int(data.get("next_dynamic", _PHONEME_INPUT_BASE))
            logger.info("phoneme_channel: 恢复音素映射 %d 条", len(self._struct_nid))
        except Exception as e:
            logger.warning("phoneme_channel: 映射恢复失败(%s)", e)

    def save_persist(self) -> None:
        if not self._persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            with open(self._persist_path, "w", encoding="utf-8") as f:
                json.dump({
                    "struct_nid": self._struct_nid,
                    "next_dynamic": self._next_dynamic,
                }, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.debug("phoneme_channel: 持久化失败(%s)", e)

    # ── 音素拆解 ──
    def phonemes(self, ch: str) -> Dict[str, str]:
        """单字 → 音素结构 {initial, final, tone, syllable}。

        纯结构，不含语义。pypinyin 不可用时返回空。
        """
        if not ch or ch.strip() == "" or self._py is None:
            return {}
        try:
            py = self._py(ch, style=self._style)
            p = py[0] if py else ""
            if not p:
                return {}
            # 声母
            initial = ""
            for i in _INITIALS:
                if p.startswith(i):
                    initial = i
                    break
            rest = p[len(initial):] if initial else p
            # 声调
            tone = ""
            for t in "1234":
                if t in rest:
                    tone = t
                    rest = rest.replace(t, "")
            # 零声母补 y/w（pypinyin 把 y/w 当声母处理）
            final = rest
            return {
                "initial": initial,
                "final": final,
                "tone": tone,
                "syllable": p,
            }
        except Exception:
            return {}

    def _encode_char(self, ch: str) -> List[int]:
        """单字 → 音素输入神经元列表。"""
        ph = self.phonemes(ch)
        if not ph:
            return []
        nids: List[int] = []
        # 声母 → 动态注册
        if ph.get("initial"):
            nid = self._register_struct(f"init:{ph['initial']}")
            if nid is not None:
                nids.append(nid)
        # 韵母 → 动态注册
        if ph.get("final"):
            nid = self._register_struct(f"fin:{ph['final']}")
            if nid is not None:
                nids.append(nid)
        # 声调 → 固定槽
        tone = ph.get("tone")
        if tone and tone in _TONE_NIDS:
            nid = _TONE_NIDS[tone]
            self._ensure(nid)
            nids.append(nid)
        return nids

    # ── 声学→声调桥（2026-12-12）──
    # 声调槽现在只由 pypinyin 查表（音位知识）填充。但知识不是感知——
    # 真实语音的声调来自 F0 轨迹（基频滑音方向）。本方法把声学层的
    # 声调签名（rising/falling/level/dipping）映射到声调槽，让 SNN
    # 能感知真实语音的声调，而非只依赖查表。
    def tone_nids_from_contour(self, contour_signature: str) -> List[int]:
        """声调签名 → 声调固定槽神经元列表。

        Args:
            contour_signature: acoustic.tone_contour_signature 的输出
                （rising/falling/level/dipping/unknown）

        Returns:
            声调槽神经元 ID 列表（可能为空——unknown 不注入）
        """
        tone = {
            "level": 1,     # 平声
            "rising": 2,    # 升声
            "dipping": 3,   # 降升
            "falling": 4,   # 降声
        }.get(contour_signature)
        if tone is None or tone not in _TONE_NIDS:
            return []
        nid = _TONE_NIDS[tone]
        try:
            self._ensure(nid)
        except Exception:
            return []
        return [nid]

    # ── 声学→音色桥（2026-12-12）──
    # 声调槽只表达「基频方向」，音色（共振峰形状）是另一个正交维度。
    # MFCC 系数量化成 _TIMBRE_SLOTS 档，每档一个固定神经元。
    # 让 SNN 感知「音色」——两个不同元音（如 a/i）虽同声调，音色不同。
    #
    # 量化器修复（2026-12-12）：原用 c0（能量系数），对音色几乎不区分——
    # 静态 a/i 均落槽 0，且 c/(c+800) 对真实 MFCC 范围[29,41]全落 0（标定错误）。
    # 改用 c1（DCT 系数1，反映低频/高频能量比，对共振峰位置敏感）：
    # 实测 a(F1=400)=14.0, i(F1=300,F2=2200)=1.7，区分明显。
    # tanh(c1/10) 归一化到 [0,1]，静态 a/u→槽7（低谱峰），i/e→槽4/5（高谱峰），
    # 渐变 F1 400→900 槽1→6 移动——时序区分真实存在（帧级注入比静态指纹多信息）。
    def timbre_nids_from_mfcc(self, mfcc: List[float]) -> List[int]:
        """MFCC 向量 → 音色槽神经元列表（量化）。

        Args:
            mfcc: MFCC 系数列表（一般 8-13 维，取 c1 作音色指纹）

        Returns:
            音色槽神经元 ID 列表（量化到 0.._TIMBRE_SLOTS-1）
        """
        if not mfcc or len(mfcc) < 2:
            return []
        # c1（DCT 系数1）反映低频/高频能量比：低频谱峰（低 F1）→ 正大，
        # 高频谱峰（高 F1/F2）→ 趋零或负。对共振峰位置敏感，是音色的真正载体。
        import math as _m
        c1 = float(mfcc[1])
        # 标定（2026-12-14 量化槽校准）：scale 10→4。
        # 合成元音实测 c1 分布 a=4.5/i=3.2/e=9.7/u=16.1/o=15.0，原 tanh(c1/10)
        # 在低值区（c1∈[3,5]）梯度不足，a 与 i 挤同一槽（F1/F2 差异大却不可分）。
        # tanh(c1/4) 让低值区梯度放大约 2.5 倍：a(4.5)→0.62、i(3.2)→0.51 分槽，
        # 高值区保持饱和（抗噪）。真实语音的 F1/F2 差异比合成正弦更大，
        # 区分度只会更好。
        norm = max(0.0, min(1.0, (_m.tanh(c1 / 4.0) + 1.0) / 2.0))
        slot = max(0, min(_TIMBRE_SLOTS - 1, int(norm * _TIMBRE_SLOTS)))
        nid = _TIMBRE_BASE + slot
        try:
            self._ensure(nid)
        except Exception:
            return []
        return [nid]

    # ── 帧级时序音色注入（2026-12-12，帧级时序注入核心）──
    # 静态音色桥（timbre_nids_from_mfcc）把整段音频压成单指纹，时序被抹平。
    # 帧级版本保留时间轴：MFCC 逐帧序列 → 每帧量化到音色槽 → 逐时间步注入。
    # 让 SNN 感知「音色如何随时间变化」——如元音从 a 滑到 i（共振峰移动）。
    def timbre_temporal_from_mfcc_frames(
        self, frames_mfcc: List[List[float]], max_steps: int = 10,
        adaptive: bool = False,
    ) -> List[Dict[int, float]]:
        """MFCC 帧序列 → 逐时间步音色槽注入权重。

        帧 f 的 MFCC → c1 → 音色槽 nid → 在时间步 f 注入。
        时序展开：帧 0 在第 0 步注入，帧 1 在第 1 步注入……
        这是「刺激演化」而非「刺激持续」（sustain）——每步注入不同帧。

        Args:
            frames_mfcc: MFCC 逐帧序列 [[c0..c7], ...]（extract_mfcc 输出）
            max_steps: 决策窗口步数上限（step_with_learning 默认 10）
            adaptive: True 时用动态 min-max 归一化（每段音频 c1 的
                min-max 拉伸到全槽 0-7），充分利用帧级动态范围。
                默认 False 保持固定 tanh(c1/4) 标定（兼容既有行为）。

        Returns:
            [{nid: strength}, ...]，列表下标 = 时间步；
            空帧/无有效槽返回对应空 dict（该步不注入）
        """
        if not frames_mfcc:
            return []
        # 帧数超过决策窗口时均匀下采样（保留首末帧，中间均匀取）
        if len(frames_mfcc) > max_steps:
            step_size = len(frames_mfcc) / max_steps
            frames_mfcc = [
                frames_mfcc[int(i * step_size)] for i in range(max_steps)
            ]
        # 动态归一化：计算全部帧 c1 的 min/max，拉伸到全槽
        import math as _m
        _c1_lo = None
        _c1_hi = None
        if adaptive:
            _c1_vals = [f[1] for f in frames_mfcc if len(f) > 1]
            if _c1_vals:
                _c1_lo = min(_c1_vals)
                _c1_hi = max(_c1_vals)
        temporal: List[Dict[int, float]] = []
        for fi, mfcc in enumerate(frames_mfcc):
            if adaptive and _c1_lo is not None and _c1_hi is not None and len(mfcc) > 1:
                # 动态 min-max 归一化到 [0,1]
                _rng = (_c1_hi - _c1_lo) if _c1_hi > _c1_lo else 1.0
                _norm = max(0.0, min(1.0, (mfcc[1] - _c1_lo) / _rng))
                _slot = max(0, min(_TIMBRE_SLOTS - 1, int(_norm * _TIMBRE_SLOTS)))
                _nid = _TIMBRE_BASE + _slot
                try:
                    self._ensure(_nid)
                    temporal.append({_nid: 2.5})
                except Exception:
                    temporal.append({})
            else:
                nids = self.timbre_nids_from_mfcc(mfcc)
                # 帧强度：跨音色槽中继阈值（0.95），但保持亚阈值不触发隐藏层
                # AND 门——音色槽→中继 0.30，膜电位 2.5 → 中继收到 0.75，
                # 低于中继阈值 0.95，纯亚阈值调制。档位槽精确组合不受扰动。
                if nids:
                    temporal.append({nid: 2.5 for nid in nids})
                else:
                    temporal.append({})
        return temporal

    # ── F0 轨迹频带注入（2026-12-15，感知侧句内韵律记忆）──
    # F0 逐帧轨迹 → 4 个频带槽，逐时间步注入。让 SNN 感知整句 F0
    # 如何随时间移动（下沉/上升/重音），而非单帧静态声调方向。
    def f0_temporal_from_frames(
        self, f0_frames: List[Tuple[int, float, float]],
        max_steps: int = 10,
    ) -> List[Dict[int, float]]:
        """F0 帧序列 → 逐时间步频带槽注入权重。

        Args:
            f0_frames: [(frame_idx, f0_hz, voiced_prob), ...]
                （extract_f0 输出；f0=0 清音段）
            max_steps: 决策窗口步数上限（step_with_learning 默认 10）

        Returns:
            [{nid: strength}, ...]，列表下标 = 时间步；
            清音帧/无有效 F0 返回对应空 dict（该步不注入）。
        """
        import math as _m
        # 提取有声音帧的 F0 序列
        frames = [(f[0], f[1]) for f in f0_frames if f[1] > 0.0]
        if not frames:
            return []
        # 帧数超过决策窗口时均匀下采样（保留首末，中间均匀取）
        if len(frames) > max_steps:
            step_size = len(frames) / max_steps
            frames = [frames[int(i * step_size)] for i in range(max_steps)]

        # ── 句内相对归一化（2026-12-15 关键修复）──
        # 绝对 Hz 映射对句内相对变化不敏感：一句 F0 全在 160-220Hz（band 2 范围内）
        # 时，句调下沉（212→166Hz）被完全抹平，频带恒不变。
        # 改用句内 F0 的 min/max 归一化：句内最低→频带 0，最高→频带 3。
        # 这样 SNN 感知的是「F0 在句内的相对位置」——下沉/上升/重音
        # 作为**相对轨迹**涌现，而非绝对音高。绝对音高由声调槽承载。
        f0s = [f[1] for f in frames]
        # 稳健极值（IQR 法）：起音瞬态（清音噪声段 F0 估计器误判 500Hz）
        # 会拉高句内 max，把整条相对轨迹压到频带 0。用四分位 + 1.5 IQR
        # 界定离群，只取**句内主体**的 F0 范围作归一化基准——长短序列
        # 都稳健（分位法在短序列上剔除力不足）。
        _srt = sorted(f0s)
        _q1 = _srt[len(_srt) // 4]
        _q3 = _srt[(len(_srt) * 3) // 4]
        _iqr = _q3 - _q1
        _lo_bound = _q1 - 1.5 * _iqr
        _hi_bound = _q3 + 1.5 * _iqr
        _inlier = [f for f in _srt
                   if _lo_bound <= f <= _hi_bound] or _srt
        _lo = _inlier[0]
        _hi = _inlier[-1]
        _span = max(1e-6, _hi - _lo)

        temporal: List[Dict[int, float]] = []
        for _idx, f0 in frames:
            # 句内相对位置 0.0（句内最低）→ 1.0（句内最高）
            rel = (f0 - _lo) / _span
            rel = max(0.0, min(0.999, rel))
            band = max(0, min(_F0_TRAJ_BANDS - 1, int(rel * _F0_TRAJ_BANDS)))
            nid = _F0_TRAJ_BASE + band
            try:
                self._ensure(nid)
            except Exception:
                temporal.append({})
                continue
            temporal.append({nid: 2.5})
        return temporal

    def pause_temporal_from_f0_frames(
        self, f0_frames: List[Tuple[int, float, float]],
        max_steps: int = 10,
    ) -> List[Dict[int, float]]:
        """F0 帧序列 → 逐时间步停顿槽注入权重。

        停顿 = 连续清音帧（f0=0 或 voiced_prob 低）。相邻有声帧的
        帧号跳跃反映停顿时长。检测到停顿（≥1 清音帧）时在对应时间步
        注入停顿槽：
          - 短停顿（1-3 帧）→ _PAUSE_SHORT 槽（词界）
          - 长停顿（≥4 帧）→ _PAUSE_LONG 槽（句界）
        让 SNN 感知「节奏结构」——词间小停、句界大停，而非只知音高。

        Args:
            f0_frames: [(frame_idx, f0_hz, voiced_prob), ...]
            max_steps: 决策窗口步数上限

        Returns:
            [{nid: strength}, ...]，列表下标 = 时间步；
            无停顿帧返回空 dict。
        """
        if not f0_frames:
            return []
        # 逐帧判定有声/清音：f0>0 且 voiced_prob 不低 → 有声
        voiced_flags = []
        for f in f0_frames:
            _f0 = float(f[1]) if len(f) > 1 else 0.0
            _vp = float(f[2]) if len(f) > 2 else (1.0 if _f0 > 0 else 0.0)
            voiced_flags.append(1 if (_f0 > 0.0 and _vp > 0.3) else 0)

        # 找停顿段：只检测**两个有声段之间**的清音段（句内停顿）。
        # 音频首尾的静音是正常起止，不是句界停顿——忽略。
        # 有声段 = 连续 voiced=1 的帧；两段之间的清音 = 停顿。
        n = len(voiced_flags)
        # 找有声段
        voiced_segs = []  # [(start_idx, end_idx_exclusive)]
        i = 0
        while i < n:
            if voiced_flags[i] == 1:
                j = i
                while j < n and voiced_flags[j] == 1:
                    j += 1
                voiced_segs.append((i, j))
                i = j
            else:
                i += 1

        pauses = []  # [(start_frame_idx, duration_frames)]
        # 相邻有声段之间的清音段才是停顿（≥1 帧）
        for k in range(len(voiced_segs) - 1):
            seg_end = voiced_segs[k][1]
            next_start = voiced_segs[k + 1][0]
            dur = next_start - seg_end
            if dur >= 1:
                start = f0_frames[seg_end][0] if seg_end < len(f0_frames) else seg_end
                pauses.append((start, dur))

        if not pauses:
            return []

        # 停顿在时间轴上的位置 → 时间步映射（均匀下采样到决策窗口）
        total = len(f0_frames)
        temporal: List[Dict[int, float]] = []
        # 构建帧级停顿标记（每帧：该帧是否停顿中）
        pause_at_frame = [0] * total
        for start_f, dur in pauses:
            # 找到对应帧索引（帧号可能不等于索引）
            for fi in range(total):
                if f0_frames[fi][0] >= start_f:
                    for k in range(min(dur, total - fi)):
                        pause_at_frame[fi + k] = max(pause_at_frame[fi + k], dur)
                    break

        # 均匀下采样到 max_steps 步
        for step in range(max_steps):
            # 该步对应帧范围
            f_start = int(step * total / max_steps)
            f_end = max(f_start + 1, int((step + 1) * total / max_steps))
            # 该步内最大停顿
            max_pause = max(pause_at_frame[f_start:f_end], default=0)
            if max_pause > 0:
                # 长停顿 → 句界槽；短停顿 → 词界槽
                slot = (_PAUSE_LONG if max_pause >= _PAUSE_LONG_THRESHOLD
                        else _PAUSE_SHORT)
                nid = _PAUSE_BASE + slot
                try:
                    self._ensure(nid)
                except Exception:
                    temporal.append({})
                    continue
                # 停顿强度：时长越强，注入越强（封顶 3.0）
                strength = min(3.0, 1.0 + max_pause * 0.3)
                temporal.append({nid: strength})
            else:
                temporal.append({})
        return temporal

    def pause_stats_from_f0_frames(
        self, f0_frames: List[Tuple[int, float, float]],
    ) -> Dict[str, int]:
        """F0 帧序列 → 停顿统计（训练信号用）。

        统计整段音频的停顿分布：say 真实语音 vs 手搓合成的停顿
        结构（词界小停/句界大停数量）作对比训练目标——SNN 感知
        侧已有时序注入，这里提供**标量统计**供训练回灌。

        Args:
            f0_frames: [(frame_idx, f0_hz, voiced_prob), ...]

        Returns:
            {"short": 短停顿数(1-3帧), "long": 长停顿数(≥15帧),
             "total": 停顿总数, "max_pause": 最长停顿帧数}
        """
        if not f0_frames:
            return {"short": 0, "long": 0, "total": 0, "max_pause": 0}
        voiced_flags = []
        for f in f0_frames:
            _f0 = float(f[1]) if len(f) > 1 else 0.0
            _vp = float(f[2]) if len(f) > 2 else (1.0 if _f0 > 0 else 0.0)
            voiced_flags.append(1 if (_f0 > 0.0 and _vp > 0.3) else 0)
        n = len(voiced_flags)
        voiced_segs = []
        i = 0
        while i < n:
            if voiced_flags[i] == 1:
                j = i
                while j < n and voiced_flags[j] == 1:
                    j += 1
                voiced_segs.append((i, j))
                i = j
            else:
                i += 1
        pauses = []
        for k in range(len(voiced_segs) - 1):
            dur = voiced_segs[k + 1][0] - voiced_segs[k][1]
            if dur >= 1:
                pauses.append(dur)
        short = sum(1 for d in pauses if d < _PAUSE_LONG_THRESHOLD)
        long_n = sum(1 for d in pauses if d >= _PAUSE_LONG_THRESHOLD)
        return {
            "short": short, "long": long_n, "total": len(pauses),
            "max_pause": max(pauses) if pauses else 0,
        }

    def _f0_traj_nid(self, f0: float) -> Optional[int]:
        """F0 Hz → 频带槽神经元 ID（对数映射）。

        对数映射：人耳对频率感知近似对数，低频分辨率高。
        f0 ∈ [_F0_TRAJ_LO, _F0_TRAJ_HI] 对数映射到 [0, bands)。
        """
        import math as _m
        if f0 <= 0:
            return None
        lo, hi = _F0_TRAJ_LO, _F0_TRAJ_HI
        norm = (_m.log(f0) - _m.log(lo)) / (_m.log(hi) - _m.log(lo))
        norm = max(0.0, min(0.999, norm))
        band = int(norm * _F0_TRAJ_BANDS)
        nid = _F0_TRAJ_BASE + band
        try:
            self._ensure(nid)
        except Exception:
            return None
        return nid

    def f0_band_from_hz(self, f0: float) -> int:
        """F0 Hz → 频带索引 0.._F0_TRAJ_BANDS-1（诊断用）。"""
        import math as _m
        if f0 <= 0:
            return 0
        lo, hi = _F0_TRAJ_LO, _F0_TRAJ_HI
        norm = (_m.log(f0) - _m.log(lo)) / (_m.log(hi) - _m.log(lo))
        norm = max(0.0, min(0.999, norm))
        return int(norm * _F0_TRAJ_BANDS)

    def encode_text(self, text: str) -> List[int]:
        """文本 → 音素输入神经元列表（逐字去重）。"""
        nids: List[int] = []
        seen: Set[int] = set()
        for ch in text:
            if not ch or ch in " \n\t":
                continue
            for nid in self._encode_char(ch):
                if nid not in seen:
                    seen.add(nid)
                    nids.append(nid)
        return nids

    def encode(self, ch: str) -> List[int]:
        return self.encode_text(ch)

    def _ensure(self, nid: int, ntype: str = "input") -> None:
        try:
            from services.brain.snn import NeuronType
            nt = NeuronType.INPUT if ntype == "input" else NeuronType.EXCITATORY
            self._region._ensure_dynamic_neuron(nid, nt)
        except Exception as e:
            logger.debug("phoneme_channel: ensure nid=%s 失败(%s)", nid, e)

    def _register_struct(self, key: str) -> Optional[int]:
        """结构名 → 神经元 ID（动态注册）。"""
        nid = self._struct_nid.get(key)
        if nid is not None:
            return nid
        # 从 _next_dynamic 起递增分配，跳过固定块（声调槽 1060-1063、
        # 中继 1070-1077、音色槽 1080-1087）——动态 init/fin 不得撞入。
        nid = self._next_dynamic
        while nid < _PHONEME_MAX and _FIXED_BLOCK_START <= nid <= _FIXED_BLOCK_END:
            nid += 1
        self._next_dynamic = nid + 1
        if nid >= _PHONEME_MAX:
            return None
        self._struct_nid[key] = nid
        self._ensure(nid)
        # 建立输入→中继边（确保音素注入能传播到隐藏层，非孤立节点）
        self._connect_to_relay(nid)
        self.save_persist()
        return nid

    def ensure_relay(self) -> None:
        """建立音素中继子网（与字源通道同模式）。

        音素中继→隐藏层，让音素注入参与推理。中继隔离精确放电组合
        （用户 2026-11-26 架构原则：新输入不走无差别撒网，用选择性投射）。
        """
        try:
            from services.brain.snn import NeuronType
            region = self._region
            # 先创建全部中继（snn.neurons 是 list，索引=ID，用 len 判断存在）
            for i in range(_PHONEME_RELAY_COUNT):
                rid = _PHONEME_RELAY_BASE + i
                if rid >= len(region.snn.neurons):
                    region.snn.add_neuron(rid, NeuronType.EXCITATORY, threshold=0.5)
            # 再连接中继→隐藏层（亚阈值调制）
            for i in range(_PHONEME_RELAY_COUNT):
                rid = _PHONEME_RELAY_BASE + i
                if len(region.snn.out_edges.get(rid, ())) == 0:
                    for hid in getattr(region, "_RELAY_HIDDEN_TARGETS", ()) or (17, 18, 20, 21, 26):
                        if hid < len(region.snn.neurons):
                            region.snn.connect(rid, hid,
                                              weight=_PHONEME_RELAY_OUT, step=1)
                region.snn.neurons[rid].threshold = _PHONEME_RELAY_THRESHOLD
        except Exception as e:
            logger.warning("phoneme_channel: relay 建立失败(%s)", e)

    def _connect_to_relay(self, nid: int) -> None:
        """音素输入神经元 → 音素中继子网（亚阈值调制）。"""
        try:
            region = self._region
            snn = region.snn
            # 确保中继已存在（若 ensure_relay 未先跑）
            from services.brain.snn import NeuronType
            for i in range(_PHONEME_RELAY_COUNT):
                rid = _PHONEME_RELAY_BASE + i
                if rid >= len(snn.neurons):
                    snn.add_neuron(rid, NeuronType.EXCITATORY, threshold=0.5)
            for i in range(_PHONEME_RELAY_COUNT):
                rid = _PHONEME_RELAY_BASE + i
                if rid in snn.out_edges.get(nid, {}):
                    continue
                snn.connect(nid, rid, weight=_PHONEME_IN_TO_RELAY, step=1)
        except Exception as e:
            logger.debug("phoneme_channel: 输入→中继失败(%s)", e)

    def status(self) -> dict:
        return {
            "struct_count": len(self._struct_nid),
            "next_dynamic": self._next_dynamic,
            "mapping_sample": dict(list(self._struct_nid.items())[:10]),
        }
