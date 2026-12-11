# -*- coding: utf-8 -*-
"""etymology_channel.py — 字源结构输入通道（阶段B）。

定位：给 SNN 一条**字源结构**输入通道。字源知识（EtymologyKB）是种子，
本通道只做「结构特征 → 输入神经元」的编码，不做语义判断。

为什么不给语义标签
------------------
`radical_semantic("水") → "water"` 是**二次查表**：把「水→water」的
映射喂给 SNN，SNN 只学会查表，永远学不会自己判断。
用户 2026-12-09 裁定：真方向是让 SNN 从**字形结构**自己统计语义域。

因此本通道只编码**结构事实**：
- 部首（形旁）：字的构字部件。同一部首的字共享一个「形」输入神经元。
- 声符（声旁）：字的语音部件。同声符的字共享一个「声」输入神经元。
- 六书结构类型：形声/象形/指事/会意/转注/假借 → 各一个结构类型神经元。
- 甲骨文差异标记：《说文》与甲骨文对照不一致 → 一个特殊结构神经元。

SNN 看到「江/河/湖/海」都激活 {水形旁}，看到「清/情/请」都激活
{青声符}，它可以自己统计出：共享形旁 → 共享语义域。这条统计
由反馈训练完成，不由本模块预设。

ID 区：
- 240+ 结构输入神经元（部首/声符/六书类型/甲骨文标记）
- 250+ 结构中继神经元（隔离既有精确放电组合）

与概念通道（220+/230+）并列，互不干扰。
"""

from __future__ import annotations

import os
import re
import json
import logging
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# ── ID 区 ──────────────────────────────────────────────────
_ETYMOLOGY_INPUT_BASE = 240   # 部首/声符/六书类型输入神经元起点
_ETYMOLOGY_RELAY_BASE = 250   # 结构中继神经元起点
# 六书结构类型固定占前 6 个槽（240-245）
_SHU_TYPE_BASE = 240
_SHU_TYPES = ("形声", "象形", "指事", "会意", "转注", "假借")
# 甲骨文差异标记固定占 246
_ORACLE_MARKER_NID = 246
# 动态部首/声符从 250 起（避让六书+甲骨文固定槽）
_DYNAMIC_STRUCT_BASE = 250

# 中继层参数（与概念通道一致）
_RELAY_OUT_WEIGHT = 0.90
_RELAY_THRESHOLD = 0.95
_RELAY_COUNT = 8
# 概念→决策融合：结构特征强度上限
_STRUCT_W_CEIL = 1.5


# ── 说文原文解析 ──────────────────────────────────────
# 说文释义格式：「从X Y聲」= 形声（X=形旁, Y=声符）
_RE_SHENG = re.compile(r"从(.+?)[聲聲]")
# 六书结构类型标记（按优先级判断）
_ORACLE_DIFF_FIELDS = ("ocsrc", "oracle_correct", "oracle_note")


class EtymologyChannel:
    """字源结构通道：结构特征 → 输入神经元编码。

    纯结构，无语义标签。用法：
        ch = EtymologyChannel(region)
        nids = ch.encode("江")
        # → [部首神经元(水), 声符神经元(工), 形声类型神经元]
        region.inject_etymology(nids)
    """

    def __init__(self, region, kb=None, persist_path: Optional[str] = None):
        self._region = region
        self._kb = kb
        # 结构名 → 神经元 ID 的动态注册表
        self._struct_nid: Dict[str, int] = {}
        self._next_dynamic = _DYNAMIC_STRUCT_BASE
        # 持久化：结构映射重启不丢（否则 _struct_name 反查失效，
        # 语义域特异性排序退化，逐字区分失败）
        self._persist_path = persist_path
        self._load_persist()
        self._load_kb()

    def _load_persist(self) -> None:
        """从持久化恢复结构映射。"""
        if not self._persist_path:
            try:
                save_path = getattr(self._region, "save_path", None)
                if save_path:
                    self._persist_path = os.path.join(
                        os.path.dirname(save_path), "etymology_channel.json")
            except Exception:
                pass
        if not self._persist_path or not os.path.exists(self._persist_path):
            return
        try:
            with open(self._persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._struct_nid = {str(k): int(v) for k, v in
                                data.get("struct_nid", {}).items()}
            self._next_dynamic = int(data.get("next_dynamic", _DYNAMIC_STRUCT_BASE))
            logger.info("etymology_channel: 恢复结构映射 %d 条", len(self._struct_nid))
        except Exception as e:
            logger.warning("etymology_channel: 映射恢复失败(%s)", e)

    def save_persist(self) -> None:
        """持久化结构映射。"""
        if not self._persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            with open(self._persist_path, "w", encoding="utf-8") as f:
                json.dump({
                    "struct_nid": {k: v for k, v in self._struct_nid.items()},
                    "next_dynamic": self._next_dynamic,
                }, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("etymology_channel: 映射保存失败(%s)", e)

    def _load_kb(self) -> None:
        """延迟加载字源知识库，失败时通道退化为空（不报错）。"""
        try:
            from services.brain.etymology import EtymologyKB
            self._kb = self._kb or EtymologyKB()
        except Exception as e:
            logger.warning("etymology_channel: KB 加载失败(%s), 通道退化", e)
            self._kb = None

    # ── 结构特征提取（纯结构，无语义）─────────────────────
    def structure_features(self, ch: str) -> Dict[str, object]:
        """提取单字的结构事实。返回结构名与结构类型，不含语义标签。

        字库字段（EtymologyKB.char_info 返回值）：
          r     部首（形旁）
          e     说文释义原文（含「从X Y聲」声符线索）
          p     拼音
          oc    上古音
          ocsrc 《说文》与甲骨文对照来源（非空=有甲骨文校正）
          f     字形/甲骨图片

        声符从说文原文「从X Y聲」正则提取——不查语义表。
        六书类型同样从原文标记提取（象形/指事/会意/形声）。
        """
        feats: Dict[str, object] = {"radical": None, "shengfu": None,
                                    "shu_type": None, "oracle_diff": False}
        if not self._kb:
            return feats
        try:
            info = self._kb.char_info(ch)
        except Exception:
            return feats
        if not info:
            return feats

        # 部首（形旁）：字段 r
        r = info.get("r")
        if r:
            feats["radical"] = r

        # 说文原文
        shuowen = str(info.get("e") or "")
        if shuowen:
            # 声符：「从X Y聲」→ X=形旁（已有），Y=声符
            m = _RE_SHENG.search(shuowen)
            if m:
                body = m.group(1)
                # body 形如 "水工" 或 "水从工"；声符是紧邻「聲」前的字
                # 从 body 尾部回溯：找到紧邻聲的字（即声符）
                sheng = body[-1]
                if sheng and sheng != r:
                    feats["shengfu"] = sheng
                # 含「從X聲」即为形声
                feats["shu_type"] = "形声"
            elif "象形" in shuowen or "象" in shuowen:
                feats["shu_type"] = "象形"
            elif "指事" in shuowen:
                feats["shu_type"] = "指事"
            elif "会意" in shuowen or "會意" in shuowen:
                feats["shu_type"] = "会意"
            elif "转注" in shuowen or "轉注" in shuowen:
                feats["shu_type"] = "转注"
            elif "假借" in shuowen:
                feats["shu_type"] = "假借"

        # 甲骨文差异：只有《说文》因未见甲骨文而致误的字才有校正记录。
        # 全库仅 10 条，故用 oracle_note 而非 ocsrc（ocsrc 是全库通用的
        # 来源标记，非空不表示有差异，用它会把标记变成对所有字常开）。
        try:
            feats["oracle_diff"] = bool(self._kb.oracle_note(ch))
        except Exception:
            feats["oracle_diff"] = False
        return feats

    # ── 编码 ────────────────────────────────────────────────
    def encode(self, ch: str) -> List[int]:
        """单字 → 结构输入神经元列表。"""
        return self.encode_text(ch)

    def encode_text(self, text: str) -> List[int]:
        """文本 → 结构输入神经元列表（逐字提取结构，去重）。"""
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

    def _encode_char(self, ch: str) -> List[int]:
        feats = self.structure_features(ch)
        nids: List[int] = []
        # 六书结构类型 → 固定槽
        st = feats.get("shu_type")
        if st and st in _SHU_TYPES:
            idx = _SHU_TYPES.index(st)
            nid = _SHU_TYPE_BASE + idx
            self._ensure(nid, "input")
            nids.append(nid)
        # 甲骨文差异标记 → 固定槽
        if feats.get("oracle_diff"):
            self._ensure(_ORACLE_MARKER_NID, "input")
            nids.append(_ORACLE_MARKER_NID)
        # 部首 → 动态注册
        r = feats.get("radical")
        if r:
            nid = self._register_struct(f"rad:{r}")
            if nid is not None:
                nids.append(nid)
        # 声符 → 动态注册
        sf = feats.get("shengfu")
        if sf:
            nid = self._register_struct(f"sheng:{sf}")
            if nid is not None:
                nids.append(nid)
        return nids

    def _ensure(self, nid: int, ntype: str = "input") -> None:
        """确保神经元存在。"""
        try:
            from services.brain.snn import NeuronType
            nt = NeuronType.INPUT if ntype == "input" else NeuronType.EXCITATORY
            self._region._ensure_dynamic_neuron(nid, nt)
        except Exception as e:
            logger.debug("etymology_channel: ensure nid=%s 失败(%s)", nid, e)

    def _register_struct(self, key: str) -> Optional[int]:
        """结构名 → 神经元 ID（动态注册）。"""
        nid = self._struct_nid.get(key)
        if nid is not None:
            return nid
        nid = _ETYMOLOGY_INPUT_BASE + self._next_dynamic
        self._next_dynamic += 1
        self._ensure(nid, "input")
        self._struct_nid[key] = nid
        self.save_persist()
        return nid

    # ── 中继层：隔离既有精确放电组合 ─────────────────────────
    def ensure_relay(self) -> None:
        """建立结构中继子网（与概念通道同模式）。"""
        try:
            from services.brain.snn import NeuronType
            region = self._region
            for i in range(_RELAY_COUNT):
                rid = _ETYMOLOGY_RELAY_BASE + i
                region._ensure_dynamic_neuron(rid, NeuronType.EXCITATORY)
                if len(region.snn.out_edges.get(rid, ())) == 0:
                    for hid in getattr(region, "_RELAY_HIDDEN_TARGETS", ()) or (17, 18, 20, 21):
                        if hid < region.snn.num_neurons:
                            region.snn.connect(rid, hid,
                                              weight=_RELAY_OUT_WEIGHT, step=1)
                region.snn.neurons[rid].threshold = _RELAY_THRESHOLD
        except Exception as e:
            logger.warning("etymology_channel: relay 建立失败(%s)", e)

    def status(self) -> Dict[str, object]:
        return {
            "kb_loaded": self._kb is not None,
            "struct_neurons": len(self._struct_nid),
            "input_base": _ETYMOLOGY_INPUT_BASE,
            "relay_base": _ETYMOLOGY_RELAY_BASE,
            "next_dynamic": self._next_dynamic,
        }