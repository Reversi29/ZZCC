# -*- coding: utf-8 -*-
"""dictionary.py — 本地字源字典工具（阶段①，cost=0，离线）。

数据源：`services.brain.etymology.EtymologyKB`（《说文解字》9815 字 + 甲骨文校正），
不需要网络、不需要 LLM。是「查字典」的第一层：SNN 不确定时先查它。

定位：**只返回结构事实**——部首（形旁）、声符（声旁）、六书结构类型、
同声符字族大小、甲骨文差异标记。刻意**不返回** `radical_semantic`
（部首语义标签，如 水→water）：那是二次查表，喂给 SNN 只会让它学会查表
（etymology_channel.py 头部已记录用户 2026-12-09 的裁定）。

用法：
    tool = DictionaryTool()
    obs  = tool.query("江")          # 原始观察（可审计）
    feat = tool.encode(obs)          # {"rad:水": 1.0, "sheng:工": 1.0, "shu:形声": 1.0}
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 字族大小分桶（同声符字族越长，语音线索越可靠）
_FAMILY_BUCKETS = ((1, "b1"), (4, "b2"), (10, "b3"))


def _family_bucket(n: int) -> Optional[str]:
    for hi, name in _FAMILY_BUCKETS:
        if n <= hi:
            return name
    return "b4"


class DictionaryTool:
    """字源字典工具：query 返回观察，encode 把观察变成结构特征。"""

    KIND = "dictionary"

    def __init__(self, kb: Any = None) -> None:
        self._kb = kb
        self._load_error: Optional[str] = None
        if self._kb is None:
            try:
                from services.brain.etymology import EtymologyKB
                self._kb = EtymologyKB()
            except Exception as e:      # 字源库缺失：工具退化（query 全 found=False）
                self._load_error = str(e)
                logger.warning("dictionary tool: kb unavailable: %s", e)

    # ── 查询：结构事实 ─────────────────────────────────────
    def query(self, text: str) -> Dict[str, Any]:
        """逐字返回结构事实。刻意不含 radical_semantic（语义标签）。"""
        chars: List[Dict[str, Any]] = []
        if not self._kb:
            return {"ok": False, "error": "kb unavailable", "text": text, "chars": []}
        for ch in (text or ""):
            if not ch.strip():
                continue
            try:
                r = self._kb.word_root(ch)
            except Exception as e:
                logger.debug("dictionary: word_root(%r) failed: %s", ch, e)
                r = {"found": False}
            if not r or not r.get("found"):
                chars.append({"char": ch, "found": False})
                continue
            try:
                oracle = bool(self._kb.oracle_note(ch))
            except Exception:
                oracle = False
            fam = r.get("family") or []
            chars.append({
                "char": ch,
                "found": True,
                "radical": r.get("radical") or None,
                "phonetic": r.get("phonetic") or None,
                "structure": r.get("structure") or "unknown",
                "family_size": len(fam),
                "oracle_diff": oracle,
                "pinyin": r.get("pinyin") or "",
                "shuowen": r.get("shuowen") or "",
            })
        return {"ok": True, "text": text, "chars": chars}

    # ── 观察编码：只编码结构事实 ───────────────────────────
    def encode(self, obs: Dict[str, Any]) -> Dict[str, float]:
        """观察 → 结构特征（特征名: 强度）。不输出语义标签。

        特征名带前缀，避免与概念/意图名冲突：
          rad:<部首>   形旁         sheng:<声符>  声旁
          shu:<六书>   结构类型      fam:<桶>      同声符字族规模
          oracle_diff  甲骨文差异标记
        """
        feats: Dict[str, float] = {}
        if not isinstance(obs, dict) or not obs.get("ok"):
            return feats
        for c in obs.get("chars") or []:
            if not c.get("found"):
                continue
            r = c.get("radical")
            if r:
                feats[f"rad:{r}"] = 1.0
            p = c.get("phonetic")
            if p:
                feats[f"sheng:{p}"] = 1.0
            st = c.get("structure")
            if st and st != "unknown":
                feats[f"shu:{st}"] = 1.0
            n = int(c.get("family_size") or 0)
            if n > 0:
                b = _family_bucket(n)
                if b:
                    feats[f"fam:{b}"] = 1.0
            if c.get("oracle_diff"):
                feats["oracle_diff"] = 1.0
        return feats

    # ── 注册到 ToolRegistry 用的 spec ──────────────────────
    @classmethod
    def spec(cls, kb: Any = None):
        from services.brain.tools.registry import ToolSpec
        t = cls(kb=kb)
        return ToolSpec(
            name="dictionary",
            description="本地字源字典（说文解字）：返回部首/声符/六书/字族/甲骨文标记等结构事实",
            kind=cls.KIND,
            cost=0.0,
            fn=t.query,
            encode=t.encode,
        )

    def status(self) -> Dict[str, Any]:
        try:
            st = self._kb.stats() if self._kb else {}
        except Exception:
            st = {}
        return {"kind": self.KIND, "kb": st, "load_error": self._load_error}
