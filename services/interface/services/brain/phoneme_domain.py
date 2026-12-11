# -*- coding: utf-8 -*-
"""phoneme_domain.py — 音素语义域统计学习（多模态共现）。

定位：让 SNN 从**音素共现**统计出语音语义簇，与字形语义域（semantic_domain）
平行。语言习得模型阶段1（0-1岁）：听觉皮层统计母语声音分布。

与 phoneme_channel 的关系
-------------------------
phoneme_channel（阶段B）只做「音素 → 输入神经元」编码，是**听音**。
本模块做**音素语义域统计**：从「共享声母/韵母的字反复共现」统计出语音簇，
是 SNN 从「听」维度组织声音的第一步。

为什么不训练位编码说字
----------------------
音素对应的是**音节/声音**，不是字形→字。说字由字形域（semantic_domain +
bitcode）负责。音素域只提供「听」维度——音素域激活时经中继注入隐藏层，
与字形域共同影响表达选择（多模态共现「音+形」）。

设计要点
--------
- 复用 SemanticDomain 的共现统计/域形成/域神经元+中继子网模式，但：
  1. 域类型判定用音素映射（init/fin），不用字源 `_struct_name`
  2. 不训练位编码说字（音素域不挂 bitcode_domain_ids 白名单）
  3. 域 ID 起点 1400（避开：字源240+/语义域490+/概念220+/位组600+/
     音素输入1000-1199/音素中继1070-1077）
- 音素域神经元与字形域神经元**并列注入** SNN，提供「听」维度。

ID 区：音素语义域从当前网络末端动态分配（与字形域同策略），
起点 _PDOMAIN_BASE=1400 仅作初始参考。
"""

from __future__ import annotations

import os
import json
import logging
from typing import Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# ── ID 区 ──────────────────────────────────────────────────
_PDOMAIN_BASE = 1400           # 音素语义域起点（远离音素输入1000+/中继1070+）
_PDOMAIN_RELAY_BASE = 1410     # 音素域中继起点
_PDOMAIN_FORM_THRESHOLD = 3    # 音素结构共现达阈值形成域（与字形域一致）
_PCOOCCUR_WINDOW = 50          # 滑动窗口
_RELAY_HIDDEN_TARGETS = (17, 18, 20, 21, 26)  # 与字源/字形域同目标（亚阈值）
_PDOMAIN_RELAY_THRESHOLD = 0.5
_PDOMAIN_RELAY_IN_WEIGHT = 0.5
_PDOMAIN_RELAY_OUT_WEIGHT = 0.90


class PhonemeDomain:
    """音素语义域统计：从音素共现形成语音簇。

    与 SemanticDomain 的关键差异：
    - 域类型判定用音素映射（init/fin），非字源
    - 不训练位编码说字（说字由字形域负责）
    """

    def __init__(self, region, persist_path: Optional[str] = None):
        self._region = region
        # 音素结构 nid → 音素语义域 nid
        self._struct_to_domain: Dict[int, int] = {}
        # 音素语义域 nid → 音素结构 nid 集
        self._domain_members: Dict[int, Set[int]] = {}
        # 音素结构 nid → 累计激活次数（域形成判据）
        self._struct_count: Dict[int, int] = {}
        # 音素结构 nid → 最近共现窗口
        self._cooccur: Dict[int, List[Set[int]]] = {}
        # 音素语义域 nid → 类型（init/fin/other）
        self._domain_kind: Dict[int, str] = {}
        self._next_domain = _PDOMAIN_BASE
        self._next_relay = _PDOMAIN_RELAY_BASE
        self._stats = {"observed": 0, "domains_formed": 0, "domains_activated": 0}
        self._persist_path = persist_path
        self._load()
        # 重启后音素域神经元可能丢失（域成员在 JSON 但网络未建神经元）——
        # 幂等重建域输入+中继+隐藏层连接（与 semantic_domain._restore 同模式）。
        try:
            self._restore_domain_neurons()
        except Exception as e:
            logger.warning(f"phoneme_domain: 神经元恢复失败({e})")

    # ── 持久化 ────────────────────────────────────────────
    def _load(self) -> None:
        if not self._persist_path or not os.path.exists(self._persist_path):
            return
        try:
            with open(self._persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._struct_to_domain = {
                int(k): int(v) for k, v in data.get("struct_to_domain", {}).items()
            }
            self._domain_members = {
                int(k): set(int(x) for x in v)
                for k, v in data.get("domain_members", {}).items()
            }
            self._struct_count = {
                int(k): int(v) for k, v in data.get("struct_count", {}).items()
            }
            self._domain_kind = {
                int(k): str(v) for k, v in data.get("domain_kind", {}).items()
            }
            self._next_domain = int(data.get("next_domain", _PDOMAIN_BASE))
            self._next_relay = int(data.get("next_relay", _PDOMAIN_RELAY_BASE))
            self._stats.update(data.get("stats", {}))
            logger.info("phoneme_domain: 加载持久化状态 (%d 域)",
                        len(self._domain_members))
        except Exception as e:
            logger.warning("phoneme_domain: 加载失败(%s)", e)

    def save(self) -> None:
        """持久化音素域状态。"""
        if not self._persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            tmp = self._persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({
                    "struct_to_domain": self._struct_to_domain,
                    "domain_members": {str(k): list(v) for k, v in
                                       self._domain_members.items()},
                    "struct_count": self._struct_count,
                    "domain_kind": self._domain_kind,
                    "next_domain": self._next_domain,
                    "next_relay": self._next_relay,
                    "stats": self._stats,
                }, f, ensure_ascii=False)
            os.replace(tmp, self._persist_path)
        except Exception as e:
            logger.warning("phoneme_domain: 保存失败(%s)", e)

    # ── 观察 ──────────────────────────────────────────────
    def observe(self, phoneme_nids: List[int]) -> None:
        """观察一次音素激活集，累计共现。

        phoneme_nids: 本次激活的音素神经元（如 [init:j, fin:iāng]）。
        """
        if not phoneme_nids:
            return
        struct_set = set(phoneme_nids)
        self._stats["observed"] += 1
        for nid in struct_set:
            self._struct_count[nid] = self._struct_count.get(nid, 0) + 1
        for nid in struct_set:
            window = self._cooccur.setdefault(nid, [])
            window.append(struct_set)
            if len(window) > _PCOOCCUR_WINDOW:
                window.pop(0)
        self._maybe_form_domains(struct_set)
        self.save()

    def _maybe_form_domains(self, struct_set: Set[int]) -> None:
        """为达到阈值的音素结构创建音素语义域。"""
        for nid in struct_set:
            if nid in self._struct_to_domain:
                continue
            if self._struct_count.get(nid, 0) < _PDOMAIN_FORM_THRESHOLD:
                continue
            self._form_domain(nid)

    def _restore_domain_neurons(self) -> None:
        """重启后重建音素域输入+中继+隐藏层连接（幂等）。

        域成员在 phoneme_domain.json 持久化，但神经元不随
        snn_network.json 保存（音素域建立时未保存网络）——重启后
        域 nid 在网络丢失，注入时 nid >= num_neurons 被跳过，域永不
        放电。故加载后必须重建（与 semantic_domain._restore 同模式）。
        """
        region = getattr(self, "_region", None)
        if region is None:
            return
        for domain_nid in self._domain_members:
            try:
                self._ensure_domain_neurons(domain_nid, domain_nid + 1)
            except Exception as e:
                logger.warning(f"phoneme_domain: 域 {domain_nid} 神经元恢复失败({e})")

    def _form_domain(self, struct_nid: int) -> int:
        """为一个音素结构创建音素语义域神经元。"""
        if struct_nid in self._struct_to_domain:
            return self._struct_to_domain[struct_nid]
        region = getattr(self, "_region", None)
        if region is not None:
            start = region.snn.num_neurons
        else:
            start = max(_PDOMAIN_BASE, self._next_domain)
        # 确保起点避开音素区（1000-1077）与既有域区
        if start < _PDOMAIN_BASE:
            start = _PDOMAIN_BASE
        domain_nid = start
        relay_nid = start + 1
        self._next_domain = start + 2
        self._next_relay = start + 3
        self._struct_to_domain[struct_nid] = domain_nid
        self._domain_members[domain_nid] = {struct_nid}
        # 域类型：从音素映射判定（init/fin/other）
        _kind = self._phoneme_kind(struct_nid)
        self._domain_kind[domain_nid] = _kind or "other"
        if region is not None:
            self._ensure_domain_neurons(domain_nid, relay_nid)
        self._stats["domains_formed"] += 1
        logger.info(f"phoneme_domain: 形成音素域 {domain_nid} ← 音素 {struct_nid} "
                    f"(累计 {self._struct_count.get(struct_nid, 0)} 次)")
        return domain_nid

    def _phoneme_kind(self, nid: int) -> str:
        """音素结构 nid → 类型（init/fin/other）。

        反向查 region 上 phoneme_channel 的 _struct_nid 映射。
        生产路径由 _has_phoneme() 设置 _phoneme_ch；若不存在则返回
        other（不新建实例——新建实例不共享 _struct_nid，查不到反而掩盖）。
        """
        try:
            pc = getattr(self._region, "_phoneme_ch", None)
            if pc is not None and hasattr(pc, "_struct_nid"):
                for key, v in pc._struct_nid.items():
                    if v == nid:
                        return key.split(":")[0]  # init / fin
        except Exception:
            pass
        return "other"

    def _ensure_domain_neurons(self, domain_nid: int, relay_nid: int) -> None:
        """确保音素域输入 + 中继神经元存在并接入隐藏层。"""
        try:
            from services.brain.snn import NeuronType
            region = self._region
            # 存在性判断用 len()（snn.neurons 是 list，索引=ID）
            if domain_nid >= len(region.snn.neurons):
                region.snn.add_neuron(domain_nid, NeuronType.INPUT, threshold=0.5)
            if relay_nid >= len(region.snn.neurons):
                region.snn.add_neuron(relay_nid, NeuronType.EXCITATORY, threshold=0.5)
            region.snn.neurons[relay_nid].threshold = _PDOMAIN_RELAY_THRESHOLD
            if len(region.snn.out_edges.get(domain_nid, ())) == 0:
                region.snn.connect(domain_nid, relay_nid,
                                   weight=_PDOMAIN_RELAY_IN_WEIGHT, step=1)
            if len(region.snn.out_edges.get(relay_nid, ())) == 0:
                for hid in _RELAY_HIDDEN_TARGETS:
                    if hid < region.snn.num_neurons:
                        region.snn.connect(relay_nid, hid,
                                           weight=_PDOMAIN_RELAY_OUT_WEIGHT, step=1)
        except Exception as e:
            logger.warning(f"phoneme_domain: 神经元建立失败({e})")

    # ── 激活 ──────────────────────────────────────────────
    def active_domains(self, phoneme_nids: List[int]) -> List[int]:
        """返回当前激活的音素语义域神经元列表。

        激活条件：域成员结构有激活。按类型排序：fin > init > other
        （韵母更特异，能区分同声母字）。
        """
        if not phoneme_nids:
            return []
        struct_set = set(phoneme_nids)
        active: List[int] = []
        for domain_nid, members in self._domain_members.items():
            if members & struct_set:
                active.append(domain_nid)
        if active:
            self._stats["domains_activated"] += 1

        def _spec(dnid: int) -> int:
            kind = self._domain_kind.get(dnid, "other")
            if kind == "fin":
                return 0
            if kind == "init":
                return 1
            return 2
        active.sort(key=_spec)
        return active

    # ── 状态 ──────────────────────────────────────────────
    def status(self) -> dict:
        return {
            "domains_formed": self._stats["domains_formed"],
            "domains_activated": self._stats["domains_activated"],
            "observed": self._stats["observed"],
            "next_domain": self._next_domain,
        }
