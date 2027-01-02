# -*- coding: utf-8 -*-
"""lexeme.py — 语块库与生成层（阶段A：意图→语块→字符）。

承接 etymology.py（字源种子），实现 SNN 说话生成：
  意图概念 →（SNN 学习）→ 语块 →（查表组装）→ 回复文本

核心：语块（Lexeme）是 SNN 的"输出动作"，复用动态输出槽机制。
SNN 学会「意图概念 → 语块神经元」的驱动（train_from_feedback + correct_decision=语块ID），
生成时用语块 ID 反查文本，并按字源结构拼装——这就是"显示层内化为神经回路"。

语块从字源自动派生（用户方案1：从词根学起）：
- 声符字族 → 同音组词（工声族：功/攻/工 → "功夫"类语块）
- 部首语义 → 同类组词（水部：江/河/湖/海）
- 会意字 → 语义语块（好=女+子 → "好"）

设计原则：语块库是"种子"，SNN 学习是"成长"。库提供候选，SNN 从反馈收敛
（哪个意图该选哪个语块），不硬编码意图→语块映射。

用法：
    from lexeme import LexemeKB
    lk = LexemeKB(etymology=kb)
    lk.register_lexemes_from_etymology()   # 从字源派生语块
    lk.text_of("lexeme:你好")                # → "你好"
    lk.generate(decision="chat", lexeme_id="lexeme:你好", text="你好")
"""

import re
import logging
from typing import Dict, List, Optional, Set

try:
    from .etymology import EtymologyKB  # 包内导入（services.brain.lexeme）
except ImportError:  # 直接跑本文件时回退
    from etymology import EtymologyKB

logger = logging.getLogger(__name__)

# ── 语块 ID 前缀（注册为 SNN 动态输出动作时避免与业务决策冲突）──
LEXEME_PREFIX = "lexeme:"

# ── 高频功能字（聊天语块的"字符层"基底）──
# 中文聊天高频字，用于单字语块。说文收录率高，字源可查。
_HIGH_FREQ_CHARS = (
    "你好我他她它个的了吧吗呢呀啊是人在有说"
    "大小多少上下左右前后里外新旧好坏人事情"
    "吃喝睡走跑飞游泳打唱歌哭笑买卖金钱水火"
    "日月星辰风雨雪雷春夏秋冬东南西北中"
    "学习工作思考理解知道感觉喜欢讨厌害怕高兴"
    "帮助解决处理回答谢谢对不起抱歉欢迎祝福问候"
    "同意通过拒绝批准反对支持反对危险警告提醒注意"
)


class LexemeKB:
    """语块库：字源派生 + 意图映射 + 回复生成。

    语块是 SNN 的离散语言单元，每个语块注册为一个动态输出动作，
    SNN 通过反馈学习"意图概念→语块神经元"的驱动关系。
    """

    def __init__(self, etymology: Optional[EtymologyKB] = None):
        self.ety = etymology if etymology is not None else EtymologyKB()
        self._lexemes: Dict[str, dict] = {}   # ID → {text, roots, source}
        self._id_by_text: Dict[str, str] = {}  # text → ID（去重）
        self._intent_lexemes: Dict[str, List[str]] = {}  # 意图概念 → 语块 ID

    # ── 语块注册 ────────────────────────────────────────

    def _text_roots(self, text: str) -> dict:
        """逐字字源解析：复合词 → 每字的部首/声符/结构。"""
        roots = {"chars": [], "radicals": [], "phonetics": []}
        for ch in text:
            if len(ch) != 1 or not ch.strip():
                continue
            r = self.ety.word_root(ch)
            if not r.get("found"):
                continue
            roots["chars"].append({
                "char": ch,
                "radical": r.get("radical"),
                "radical_semantic": r.get("radical_semantic"),
                "phonetic": r.get("phonetic"),
                "structure": r.get("structure"),
                "pinyin": r.get("pinyin"),
            })
            if r.get("radical"):
                roots["radicals"].append(r["radical"])
            if r.get("phonetic"):
                roots["phonetics"].append(r["phonetic"])
        return roots

    def register(self, text: str, source: str = "manual",
                 roots: Optional[dict] = None) -> Optional[str]:
        """注册语块（幂等）。text 空返回 None。

        语块 ID = lexeme:<text>。roots 是字源结构（形/音/义/声符）。
        未提供 roots 时自动从字源派生（逐字字源解析）。
        """
        if not text or not text.strip():
            return None
        text = text.strip()
        lexeme_id = f"{LEXEME_PREFIX}{text}"
        if lexeme_id not in self._lexemes:
            if roots is None:
                roots = self._text_roots(text)
            self._lexemes[lexeme_id] = {
                "id": lexeme_id,
                "text": text,
                "source": source,
                "roots": roots or {},
            }
            self._id_by_text[text] = lexeme_id
        return lexeme_id

    def text_of(self, lexeme_id: str) -> Optional[str]:
        """语块 ID → 文本。"""
        item = self._lexemes.get(lexeme_id)
        return item["text"] if item else None

    def lexeme(self, lexeme_id: str) -> Optional[dict]:
        return self._lexemes.get(lexeme_id)

    def all_lexemes(self) -> List[str]:
        return list(self._lexemes.keys())

    def count(self) -> int:
        return len(self._lexemes)

    # ── 从字源派生语块（用户方案1：从词根学起）───────────

    def derive_from_etymology(self, max_chars: int = 200) -> int:
        """从字源知识库派生高频字语块（字源即语块）。

        取高频功能字，用 etymology 补字源结构。返回新增语块数。
        单字语块是"字符层"的基石；复合语块由 SNN 学习拼装。
        """
        added = 0
        for ch in _HIGH_FREQ_CHARS:
            if len(ch) != 1 or not ch.strip():
                continue
            root = self.ety.word_root(ch)
            if not root.get("found"):
                continue
            lexeme_id = self.register(
                ch,
                source="etymology",
                roots={
                    "char": ch,
                    "shuowen_key": root.get("shuowen_key"),
                    "radical": root.get("radical"),
                    "radical_semantic": root.get("radical_semantic"),
                    "phonetic": root.get("phonetic"),
                    "structure": root.get("structure"),
                    "pinyin": root.get("pinyin"),
                },
            )
            if lexeme_id:
                added += 1
            if added >= max_chars:
                break
        logger.info(f"lexeme: derived {added} chars from etymology")
        return added

    def derive_families(self, radicals: List[str] = None,
                        per_family: int = 6) -> int:
        """从部首语义族派生语块（同类组词）。

        如 水部 → 江河湖海；心部 → 情感字。
        """
        added = 0
        for rad in (radicals or self.ety.stats().get("_radicals", [])):
            chars = self.ety.radical_chars(rad)
            if not chars:
                continue
            sem = self.ety.radical_semantic(rad)
            for ch in chars[:per_family]:
                lexeme_id = self.register(
                    ch,
                    source=f"radical:{rad}",
                    roots={
                        "char": ch,
                        "radical": rad,
                        "radical_semantic": sem,
                        "phonetic": None,
                        "structure": None,
                        "pinyin": None,
                    },
                )
                if lexeme_id:
                    added += 1
        return added

    # ── 意图 → 语块候选（种子先验，SNN 学习会覆盖）───────
    # 先验是"种子"不是"硬编码"：SNN 经反馈可改选其他语块。
    # 键是 SNN 的概念名（chitchat/approval/danger 等）。
    _INTENT_SEEDS = {
        # 键必须与 SNN 决策名对齐（reason 产出 decision="chat"，非 chitchat）。
        # 同时保留概念名键（chitchat/hello）供概念向量路径使用。
        # P3 短语语块：每个意图加自然短语候选（SNN 学习选择，非硬编码模板）。
        "chat": ["你好", "好", "在", "嗯", "你好呀", "抱歉", "我回来了"],
        "chitchat": ["你好", "好", "在", "嗯", "你好呀", "很高兴见到你", "抱歉", "我回来了"],
        "greeting": ["你好", "嗨", "你好呀"],
        "hello": ["你好"],
        # 2026-12-29：chitchat 子概念（cognitive_coder 会产出 thanks/farewell），
        # 之前没有种子 → 谢谢/再见 只能落到 chitchat 第一候选「你好」。
        "thanks": ["不客气", "不用谢", "没事"],
        "farewell": ["再见", "拜拜", "回头见"],
        "approval": ["同意", "好", "通过", "已为您提交审批", "好的，马上处理"],
        "approved": ["好", "可以"],
        "ok": ["好", "行"],
        "rejection": ["不行", "拒绝", "抱歉，这个无法处理"],
        "reject": ["不行", "拒绝"],
        "danger": ["危险", "注意", "小心", "请注意风险"],
        "risk": ["风险", "注意"],
        "escalation": ["升级", "转交", "已为您升级处理"],
        "urgent": ["紧急", "快", "收到，紧急处理中"],
        "query": ["什么", "如何", "怎么", "多少", "几点", "哪里", "为什么",
                  "让我帮您查一下", "我来查查这个"],
        "query_weather": ["今天天气怎么样", "今天多云转晴", "今天有雨记得带伞",
                          "北京今天多云转晴", "上海今天有雨", "广州今天晴热"],
        "query_meeting": ["会议安排如下", "会议时间已更新", "查看会议日程"],
        "query_time": ["现在是上午", "当前时间如下", "现在是几点钟"],
        "query_status": ["当前进度完成一半", "进度报告如下", "任务状态正常"],
        "novelty": ["新", "方案", "建议", "这是个新情况"],
        # SNN 主动追问（2026-12-10 方案①）：SNN 能表达「我不确定」——
        # 这是主动学习的前提。低置信度时 SNN 选这些语块说疑问，LLM 在
        # 疑问下教学（而非在猜测下纠正）。追问句是 SNN 自己的表达，
        # 非 LLM 生成，故必须是注册语块。
        "confused": ["我不太懂这个", "你在说啥呀", "什么意思呀", "我没听懂"],
    }

    # ── 整合结构内部词（2027-01-01 Phase 1+2；2027-01-02 模板泛化 + 10-15）──
    # 只登记语块文本，不进意图候选：
    #   「结果是」/「一共」= 模板引导语（bind:<X> 的 R 路词槽）；
    #   零…九 = 数字字槽（位译码读出）；十…十五 = 两位数字字槽（Phase 3）。
    # 它们的槽由 data/snn_subnets.json 声明为静态 output 槽，放电由网内结构驱动
    # （见 snn_region._record_bind_readout / _attach_bind_reply）；不放进
    # _intent_lexemes → 不参与语块竞争、不被 _ensure_dynamic_output_slot 建成动态槽。
    _STRUCTURAL_SEEDS = ("结果是", "一共",
                         "零", "一", "二", "三", "四", "五", "六", "七", "八", "九",
                         "十", "十一", "十二", "十三", "十四", "十五")

    def seed_structural_lexemes(self) -> int:
        """登记整合结构内部词（文本查表用）。返回登记条数。"""
        n = 0
        for t in self._STRUCTURAL_SEEDS:
            if self.register(t, source="structural"):
                n += 1
        return n

    def seed_intent_lexemes(self) -> int:
        """登记意图→语块候选（确保语块已注册）。返回登记关系数。"""
        n = 0
        for intent, texts in self._INTENT_SEEDS.items():
            ids = []
            for t in texts:
                lexeme_id = self.register(t, source="intent_seed")
                if lexeme_id:
                    ids.append(lexeme_id)
            if ids:
                self._intent_lexemes[intent] = ids
                n += 1
        return n

    def intent_candidates(self, intent: str) -> List[str]:
        """意图概念 → 语块候选 ID（先验）。

        概念名与语块意图键可能不同（如概念 urgency vs 键 urgent），
        做别名归一化：urgency→urgent、risk→danger、hello/greeting→chitchat 等。
        """
        intent = (intent or "").lower()
        # 别名归一化：概念名 → 语块意图键
        _alias = {
            "urgency": "urgent",
            "risk": "danger",
            "hello": "chitchat",
            "greeting": "chitchat",
            "approved": "approval",
            "ok": "approval",
            "reject": "rejection",
            "deny": "rejection",
        }
        key = _alias.get(intent, intent)
        return list(self._intent_lexemes.get(key, []))

    # ── 生成：语块 → 回复文本（字符层组装）───────────────

    def generate(self, decision: str, lexeme_id: Optional[str] = None,
                 concepts: Optional[List[str]] = None,
                 confidence: float = 0.0) -> dict:
        """SNN 输出 → 回复文本（字源组装）。

        Args:
            decision: SNN 决策（chat/approval/...）
            lexeme_id: SNN 选中的语块（动态输出动作）
            concepts: 激活概念（用于字源注释）
            confidence: SNN 置信度

        Returns:
            {text, lexeme_id, decision, roots, confidence}
        """
        text = self.text_of(lexeme_id) if lexeme_id else None
        item = self._lexemes.get(lexeme_id or "", {})
        return {
            "text": text,
            "lexeme_id": lexeme_id,
            "decision": decision,
            "roots": item.get("roots", {}),
            "concepts": concepts or [],
            "confidence": confidence,
        }

    # ── 统计 ──────────────────────────────────────────

    def stats(self) -> dict:
        return {
            "lexemes": self.count(),
            "intent_relations": len(self._intent_lexemes),
            "chars_loaded": self.ety.stats()["chars"],
        }
