# -*- coding: utf-8 -*-
"""composition.py — 字根组合生成（阶段D）。

定位：让 SNN 输出由**字根按字源结构组合成**的表达，而非选预置整句。
这是用户方案「字根层 + 组合生成 + 语义域学习」的第 2 步。

与语块库（lexeme）的区别
------------------------
lexeme 是**预置整句**（lexeme:你好 → "你好"），SNN 只选不改。
本模块做**组合生成**：从字源结构组合字根，产出结构可解释的短语。

架构边界（用户 2026-12-09 认可）
--------------------------------
组合生成产出的是**结构上可解释的表达**（SNN 知道每句由哪些字根构成、
为什么这样构成），不是语义完全正确的自然语言。字源能教构字结构，
不能凭空推出现代词义（语言约定 + 词义演变的结果）。

核心机制（字根按字源结构组合）
------------------------------
1. **字根层**：高频字注册为字根，字源结构（部首/声符/六书）作为先验。
2. **组合规则 = 字源结构**：
   - 共享形旁（同部首）→ 同类词（水部：江河湖海 → "江河"、"湖海"）
   - 共享声符（同音）→ 同音字族（工声：江功攻 → "江功"同音）
   - 同一六书类型 → 结构类比（会意：好=女+子）
3. **组合输出**：概念激活 → 相关字根 → 按结构组合成短语 + 字源注释。

用法：
    comp = CompositionGenerator(ety)
    comp.load_roots()                    # 加载字根基底
    phrases = comp.compose("chat")       # 按意图组合候选短语
    # → [{"text": "江河湖海", "roots": [...], "rule": "shared_radical"}]
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# 字根基底：高频字（与 lexeme._HIGH_FREQ_CHARS 一致，作为种子）
# 组合生成从这些字根出发，按字源结构组合成短语。
_ROOT_CHARS = (
    "你好我他她它个的了吧吗呢呀啊是人在有说"
    "大小多少上下左右前后里外新旧好坏人事情"
    "吃喝睡走跑飞游泳打唱歌哭笑买卖金钱水火"
    "日月星辰风雨雪雷春夏秋冬东南西北中"
    "学习工作思考理解知道感觉喜欢讨厌害怕高兴"
    "帮助解决处理回答谢谢对不起抱歉欢迎祝福问候"
    "同意通过拒绝批准反对支持反对危险警告提醒注意"
)

# 意图 → 字根集（先验种子，SNN 学习可覆盖）
# 组合生成时先取意图相关字根，再按字源结构组合。
_INTENT_ROOTS: Dict[str, Set[str]] = {
    "chat": set("你好在嗯呀"),
    "approval": set("同意通过批准好"),
    "rejection": set("不行拒绝反对"),
    "danger": set("危险警告注意"),
    "escalation": set("升级转交紧急"),
    "query": set("什么如何怎么多少"),
    "greeting": set("你好欢迎问候"),
}


class CompositionGenerator:
    """字根组合生成器：从字源结构组合字根成短语。

    独立模块，不接 SNN 推理（最小增量）。SNN 的「概念→字根组合」
    通路是后续接入点。
    """

    def __init__(self, ety=None):
        self.ety = ety
        self._root_chars: List[str] = []       # 字根基底（单字）
        self._root_info: Dict[str, dict] = {}  # 字 → 字源结构
        self._radical_groups: Dict[str, List[str]] = {}   # 部首 → 字集
        self._phonetic_groups: Dict[str, List[str]] = {}  # 声符 → 字集

    # ── 字根基底加载 ─────────────────────────────────────
    def load_roots(self) -> int:
        """加载字根基底，建立部首/声符分组。返回字根数。"""
        self._root_chars = [ch for ch in _ROOT_CHARS if ch.strip()]
        for ch in self._root_chars:
            info = self._root_of(ch)
            if info:
                self._root_info[ch] = info
                rad = info.get("radical")
                if rad:
                    self._radical_groups.setdefault(rad, []).append(ch)
                ph = info.get("phonetic")
                if ph:
                    self._phonetic_groups.setdefault(ph, []).append(ch)
        logger.info(f"composition: 字根基底 {len(self._root_chars)} 字, "
                    f"{len(self._radical_groups)} 部首组, "
                    f"{len(self._phonetic_groups)} 声符组")
        return len(self._root_chars)

    def _root_of(self, ch: str) -> dict:
        """单字字源结构（纯结构，无语义标签）。

        剥离 radical_semantic（人工语义标签=二次查表，用户裁定禁用）。
        """
        if not self.ety:
            return {}
        try:
            info = self.ety.word_root(ch)
            # 剥离人工语义标签：radical_semantic 是查表结果，非结构事实
            info.pop("radical_semantic", None)
            return info
        except Exception:
            return {}

    # ── 组合规则（字源结构驱动）───────────────────────────
    def _shared_radical_pairs(self, max_per_radical: int = 4) -> List[dict]:
        """共享形旁 → 同类词组合（如 水部 江/河/湖/海 → "江河"）。

        规则：同一部首下取**异字**两两组合成"同类词"。
        排除相同字（好好/人人 无信息量）。
        这是字源结构的组合（共享形旁 = 构字本义同类）。
        """
        out: List[dict] = []
        for rad, chars in self._radical_groups.items():
            if len(chars) < 2:
                continue
            # 去重（同部首下可能有重复字根）
            uniq = []
            for c in chars:
                if c not in uniq:
                    uniq.append(c)
            if len(uniq) < 2:
                continue
            # 组合成对（同类词），最多 max_per_radical 对
            pairs = 0
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    if uniq[i] == uniq[j]:
                        continue
                    text = uniq[i] + uniq[j]
                    out.append({
                        "text": text,
                        "rule": "shared_radical",
                        "radical": rad,
                        "roots": [self._root_info.get(c, {}) for c in (uniq[i], uniq[j])],
                    })
                    pairs += 1
                    if pairs >= max_per_radical:
                        break
                if pairs >= max_per_radical:
                    break
        return out

    def _shared_phonetic_pairs(self, max_per_group: int = 4) -> List[dict]:
        """共享声符 → 同音字族组合（如 工声 江/功/攻 → "江功"）。

        规则：同一声符下取**异字**两两组合成"同音词"。
        排除相同字。这是字源结构的组合（共享声符 = 语音同类）。
        """
        out: List[dict] = []
        for ph, chars in self._phonetic_groups.items():
            if len(chars) < 2:
                continue
            uniq = []
            for c in chars:
                if c not in uniq:
                    uniq.append(c)
            if len(uniq) < 2:
                continue
            pairs = 0
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    if uniq[i] == uniq[j]:
                        continue
                    text = uniq[i] + uniq[j]
                    out.append({
                        "text": text,
                        "rule": "shared_phonetic",
                        "phonetic": ph,
                        "roots": [self._root_info.get(c, {}) for c in (uniq[i], uniq[j])],
                    })
                    pairs += 1
                    if pairs >= max_per_group:
                        break
                if pairs >= max_per_group:
                    break
        return out

    # ── 概念 → 组合生成 ───────────────────────────────────
    def compose(self, intent: str, max_phrases: int = 8) -> List[dict]:
        """按意图组合候选短语（结构可解释的表达）。

        流程：
        1. 取意图相关字根（_INTENT_ROOTS 种子）
        2. 按字源结构组合（共享形旁/共享声符）
        3. 过滤出含意图字根的短语，返回结构注释

        Args:
            intent: 意图名（chat/approval/rejection/danger/...）
            max_phrases: 最多返回短语数

        Returns:
            [{"text", "rule", "radical"/"phonetic", "roots"}, ...]
        """
        intent_roots = _INTENT_ROOTS.get(intent, set())
        all_cands = self._shared_radical_pairs() + self._shared_phonetic_pairs()
        if not intent_roots:
            # 无意图种子：返回全部结构组合（候选池）
            candidates = all_cands
        else:
            # 优先：两字**都是**意图字根（意图内共享结构，如 chat 意图
            # 里「你/好」若同部/同声则组合，语义最贴切）
            in_intent = [
                p for p in all_cands
                if all(c in intent_roots for c in p["text"])
            ]
            # 其次：含至少一个意图字根（如 approval 意图「同意」中 同/意 共享结构）
            has_intent = [
                p for p in all_cands
                if any(c in intent_roots for c in p["text"])
            ]
            candidates = in_intent + [p for p in has_intent if p not in in_intent]
        # 去重（text 唯一）
        seen: Set[str] = set()
        result: List[dict] = []
        for p in candidates:
            if p["text"] in seen:
                continue
            seen.add(p["text"])
            result.append(p)
            if len(result) >= max_phrases:
                break
        return result

    # ── 统计 ──────────────────────────────────────────────
    def status(self) -> dict:
        return {
            "roots": len(self._root_chars),
            "radical_groups": len(self._radical_groups),
            "phonetic_groups": len(self._phonetic_groups),
            "shared_radical_pairs": len(self._shared_radical_pairs()),
            "shared_phonetic_pairs": len(self._shared_phonetic_pairs()),
        }
