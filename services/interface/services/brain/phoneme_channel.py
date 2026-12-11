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

# ── 固定块保护区间：动态 init/fin 不得落入 ──
# 声调槽 1060-1063、中继 1070-1077、音色槽 1080-1087
_FIXED_BLOCK_START = 1060
_FIXED_BLOCK_END = 1087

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
    def timbre_nids_from_mfcc(self, mfcc: List[float]) -> List[int]:
        """MFCC 向量 → 音色槽神经元列表（量化）。

        Args:
            mfcc: MFCC 系数列表（一般 8-13 维，取第一个系数作音色指纹）

        Returns:
            音色槽神经元 ID 列表（量化到 0.._TIMBRE_SLOTS-1）
        """
        if not mfcc:
            return []
        # 用第一个 MFCC 系数（c0，反映整体频谱能量，与元音共振峰相关）。
        # 归一化用单调函数 c/(c+800)（零依赖，避免 math.exp）：
        # c0 常见 0~2000 量级，映射到 [0, 0.7] 区间，槽位可区分。
        c0 = float(mfcc[0])
        norm = c0 / (c0 + 800.0) if c0 >= 0 else 0.0
        slot = max(0, min(_TIMBRE_SLOTS - 1, int(norm * _TIMBRE_SLOTS)))
        nid = _TIMBRE_BASE + slot
        try:
            self._ensure(nid)
        except Exception:
            return []
        return [nid]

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
