# -*- coding: utf-8 -*-
"""etymology.py — 汉字字源知识库（阶段A：词根/语块层）。

从《说文解字》结构化数据提取汉字词根知识，作为 SNN 语言学习的
"种子"（先验结构）。SNN 在线学习是"成长"（反馈收敛），两者结合
才能"根深蒂固"——这是用户 2026-12-01 的核心语言学习观。

数据来源：Ivan666jjj/yigezi（全开放授权 OFL-1.1 / Apache-2.0 / CC BY 4.0）
- sw_data.json：9815 字《说文》原文释义 + 拼音 + 部首 + 卷次 + 反切 + 中古/上古音
- xz_data.json：甲骨文纠正（《说文》因未见甲骨文而致误的对照）

三层词根知识：
1. 声符词根（语音词根）：从说文"从X聲"提取。形声字同声符→同音近义家族。
   例：工→江/功/攻/空/红/虹（同声符字族）。
2. 部首语义（语义词根）：部首→语义类别。例：水→水相关、心→情感、木→植物。
3. 字源结构：每字形音义。形（字形本义）、音（拼音/反切/上古音）、义（说文释义）。

设计原则：数据只读（种子），不改动；SNN 学习在别处收敛。本模块是
纯函数式知识查询，无状态、无副作用，可被 snn_region / cognitive_coder
安全引用。

用法：
    from etymology import EtymologyKB
    kb = EtymologyKB()
    kb.phonetic_family("工")      # → ['工','江','功','攻',...]
    kb.radical_semantic("水")     # → 'water' 语义标签 + 同部首字
    kb.char_info("江")            # → {pinyin, radical, meaning, shuowen, ...}
    kb.word_root("江")            # → 推断的词根（声符/部首）
"""

import os
import re
import json
import logging
from typing import Dict, List, Optional, Set

try:
    from opencc import OpenCC
    _OPENCC = OpenCC('s2t')
except Exception:
    _OPENCC = None

logger = logging.getLogger(__name__)

# ── 数据路径（相对本模块，兼容容器 /app 与宿主机）────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.environ.get("BRAIN_DATA_DIR", os.path.join(_HERE, "..", "..", "..", "data"))
# 容器内: /app/services/brain/etymology.py → ../../data = /app/data
# 宿主机: services/interface/services/brain/etymology.py → ../../data = services/interface/data
# 但容器内实际数据在 /app/data? 需兼容。下面做多路径探测。
_CANDIDATE_DIRS = [
    os.environ.get("BRAIN_DATA_DIR", ""),              # 显式配置优先
    "/app/config_data",                                 # 容器：宿主 interface/data 挂载点
    os.path.join(_HERE, "..", "..", "..", "data"),      # 宿主机 interface/data
    os.path.join(_HERE, "..", "..", "data"),             # 容器 /app/data
]
# 容器内生产网络/注册表落在 /app/config_data（docker-compose 挂载宿主
# interface/data → /app/config_data），字源数据随之同目录。
_DATA_DIR = None
for _d in _CANDIDATE_DIRS:
    if _d and os.path.isdir(os.path.abspath(_d)):
        _DATA_DIR = os.path.abspath(_d)
        break
if _DATA_DIR is None:
    _DATA_DIR = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "data"))

SW_PATH = os.path.join(_DATA_DIR, "sw_data.json")
XZ_PATH = os.path.join(_DATA_DIR, "xz_data.json")


# ── 部首 → 语义类别（《说文》部首语义归纳，中文词根的关键）──
# 540 部首按语义聚类为有限语义类别，供 SNN 概念映射（不硬编码到字）。
_RADICAL_SEMANTIC: Dict[str, str] = {
    # 自然/物质
    "水": "water", "雨": "weather", "火": "fire", "木": "plant", "艸": "plant",
    "金": "metal", "石": "stone", "土": "earth", "山": "mountain", "田": "field",
    "川": "water", "泉": "water", "冫": "cold", "灬": "fire", "玉": "jade",
    "气": "gas", "日": "sun", "月": "moon", "星": "celestial", "風": "weather",
    "雲": "weather", "雷": "weather", "雪": "weather", "電": "weather",
    # 人体/生命
    "人": "human", "亻": "human", "心": "emotion", "忄": "emotion", "手": "hand",
    "扌": "hand", "口": "mouth", "耳": "ear", "目": "eye", "足": "foot",
    "肉": "body", "骨": "body", "血": "body", "身": "body", "皮": "body",
    "女": "female", "子": "child", "老": "elder", "言": "speech", "讠": "speech",
    "見": "see", "頁": "head", "首": "head", "髟": "hair", "齿": "tooth",
    "牙": "tooth", "毛": "hair", "羽": "feather", "角": "horn", "馬": "animal",
    "牛": "animal", "羊": "animal", "犬": "animal", "豕": "animal", "鳥": "bird",
    "魚": "fish", "虫": "insect", "龍": "mythical",
    # 工具/器物/建筑
    "刀": "tool", "刂": "tool", "斤": "tool", "戈": "weapon", "弓": "weapon",
    "矛": "weapon", "車": "vehicle", "舟": "vehicle", "門": "building",
    "宀": "building", "广": "building", "厂": "building", "瓦": "building",
    "木部": "plant", "糸": "textile", "缶": "container", "皿": "container",
    "酉": "wine", "食": "food", "米": "food", "麦": "food", "衣": "clothing",
    "衤": "clothing", "巾": "cloth", "糹": "textile",
    # 抽象/动作
    "心部": "emotion", "走": "movement", "辵": "movement", "彳": "movement",
    "言部": "speech", "口部": "speech", "手部": "hand",
    "大": "size", "小": "size", "高": "size", "長": "size",
    "一": "number", "二": "number", "八": "number", "十": "number",
    "示": "ritual", "卜": "divination", "鬼": "spirit", "神": "spirit",
}


class EtymologyKB:
    """汉字字源知识库（只读种子数据）。

    提供词根查询：声符字族、部首语义、字形音义。
    """

    def __init__(self, sw_path: Optional[str] = None,
                 xz_path: Optional[str] = None):
        self.sw_path = sw_path or SW_PATH
        self.xz_path = xz_path or XZ_PATH
        self.sw: Dict[str, dict] = {}
        self.xz: Dict[str, dict] = {}
        self._phonetic_family: Dict[str, List[str]] = {}
        self._radical_to_chars: Dict[str, List[str]] = {}
        # 异体/重文映射：说文重文(w字段) → 说文键。用于简体/繁体→古字归一化
        self._chongwen: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        """加载说文数据并预计算词根索引。"""
        try:
            if os.path.exists(self.sw_path):
                with open(self.sw_path, "r", encoding="utf-8") as f:
                    self.sw = json.load(f)
        except Exception as e:
            logger.warning(f"etymology: sw load failed ({e})")
        try:
            if os.path.exists(self.xz_path):
                with open(self.xz_path, "r", encoding="utf-8") as f:
                    self.xz = json.load(f)
        except Exception as e:
            logger.warning(f"etymology: xz load failed ({e})")
        self._build_indexes()

    def _build_indexes(self) -> None:
        """预计算：声符字族 + 部首字表 + 重文映射。"""
        self._phonetic_family = {}
        self._radical_to_chars = {}
        self._chongwen = {}
        for ch, info in self.sw.items():
            e = info.get("e", "")
            r = info.get("r", "")
            if r:
                self._radical_to_chars.setdefault(r, []).append(ch)
            m = re.search(r"从([^，。]+?)聲", e)
            if m:
                sf = m.group(1).replace("省", "").strip()
                if len(sf) > 1:
                    sf = sf[-1]
                if sf and len(sf) <= 2:
                    self._phonetic_family.setdefault(sf, []).append(ch)
            # 重文（异体字）→ 说文键
            w = info.get("w")
            if w:
                for cw in w:
                    if cw and len(cw) == 1:
                        self._chongwen.setdefault(cw, ch)

    # ── 公开查询 API ──────────────────────────────────────

    def _normalize(self, ch: str) -> Optional[str]:
        """简体/繁体/异体 → 说文键。归一化链路：原样→重文→OpenCC繁体→重文。

        说文成书于东汉，收录的是小篆楷定字形（如 朙 而非 明、斆 而非 学），
        与今字（含繁体）存在异体/古今字差异。用户聊天输入是简体，
        需归一化才能查到字源。
        """
        if not ch:
            return None
        if ch in self.sw:
            return ch
        # 重文（异体字，如 明→朙）
        if ch in self._chongwen:
            return self._chongwen[ch]
        # OpenCC 简体→繁体（如 门→門、学→學）
        if _OPENCC is not None:
            t = _OPENCC.convert(ch)
            if t in self.sw:
                return t
            if t in self._chongwen:
                return self._chongwen[t]
        return None

    def char_info(self, ch: str) -> Optional[dict]:
        """单字字源信息。支持简体/繁体/异体（归一化到说文键）。"""
        if not ch:
            return None
        key = self._normalize(ch)
        if key is None:
            return None
        info = self.sw.get(key)
        if info:
            result = dict(info)
            result["_shuowen_key"] = key
            return result
        return None

    def phonetic_family(self, shengfu: str) -> List[str]:
        """声符字族：同声符的形声字集合（语音词根家族）。

        例：phonetic_family("工") → ['工','江','功','攻',...]
        这是"同音近义"的语音词根——形声字声符表音。
        """
        return list(self._phonetic_family.get(shengfu, []))

    def radical_chars(self, radical: str) -> List[str]:
        """同部首字集（语义词根家族）。"""
        return list(self._radical_to_chars.get(radical, []))

    def radical_semantic(self, radical: str) -> Optional[str]:
        """部首 → 语义类别标签（如 水→water、心→emotion）。"""
        return _RADICAL_SEMANTIC.get(radical)

    def word_root(self, ch: str) -> dict:
        """推断单字的词根结构。

        返回：
        {
          "char": ch,
          "radical": 部首,
          "radical_semantic": 部首语义类别,
          "phonetic": 声符（若有）,
          "family": 同声符字族,
          "structure": "形声/会意/象形/指事",
        }
        """
        info = None
        key = self._normalize(ch)
        if key is not None:
            info = self.sw.get(key)
        if not info:
            return {"char": ch, "found": False}
        e = info.get("e", "")
        result = {
            "char": ch,
            "found": True,
            "radical": info.get("r", ""),
            "radical_semantic": None,
            "phonetic": None,
            "family": [],
            "structure": "unknown",
            "shuowen": e,
            "pinyin": info.get("p", ""),
            "shuowen_key": key,
        }
        result["radical_semantic"] = self.radical_semantic(info.get("r", ""))
        m = re.search(r"从([^，。]+?)聲", e)
        if m:
            sf = m.group(1).replace("省", "").strip()
            if len(sf) > 1:
                sf = sf[-1]
            result["phonetic"] = sf
            result["structure"] = "形声"
            result["family"] = self.phonetic_family(sf)
        elif "象形" in e or "象" in e and "从" not in e:
            result["structure"] = "象形"
        elif "会意" in e or ("从" in e and "从" in e):
            result["structure"] = "会意"
        elif "指事" in e:
            result["structure"] = "指事"
        return result

    def oracle_note(self, ch: str) -> Optional[str]:
        """甲骨文纠正说明（《说文》误读对照），若有。"""
        key = self._normalize(ch)
        if key is None:
            return None
        info = self.xz.get(ch) or self.xz.get(key)
        if info:
            return info.get("t", "")
        return None

    def stats(self) -> dict:
        """知识库统计。"""
        return {
            "chars": len(self.sw),
            "phonetic_families": len(self._phonetic_family),
            "radicals": len(self._radical_to_chars),
            "oracle_notes": len(self.xz),
        }

    def lookup(self, text: str) -> dict:
        """整句/词的字源解析：逐字词根 + 字族 + 甲骨文。

        供 SNN 语义理解：文本 → 每字的词根/部首语义/声符，
        组合成该文本的"字源概念向量"（词根激活）。
        """
        if not text:
            return {"chars": [], "roots": {}, "radicals": set()}
        chars = []
        roots = {}
        radicals = set()
        for ch in text:
            if ch.strip() and len(ch) == 1:
                key = self._normalize(ch)
                if key is None:
                    continue
                info = self.sw.get(key)
                if info:
                    r = info.get("r", "")
                    roots[ch] = self.word_root(ch)
                    if r:
                        radicals.add(r)
                    chars.append(ch)
        return {
            "chars": chars,
            "roots": roots,
            "radicals": list(radicals),
            "radical_semantics": {
                r: self.radical_semantic(r) for r in radicals if self.radical_semantic(r)
            },
        }
