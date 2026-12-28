# -*- coding: utf-8 -*-
"""semantic_domain.py — 语义域统计学习（阶段C）。

定位：让 SNN **自己**从字形结构统计出语义域，而非查 `_RADICAL_SEMANTIC`
（查表=二次查表，用户 2026-12-09 裁定禁用）。

与字源通道（etymology_channel）的关系
------------------------------------
字源通道（阶段B）只做「结构特征 → 输入神经元」编码，是**认字**。
本模块做**语义域统计**：从「共享部首/声符的字反复共现」统计出语义簇，
是 SNN 理解「自己在说什么」的第二步。

为什么不查 `_RADICAL_SEMANTIC`
-----------------------------
`radical_semantic("水")→"water"` 是人工预设的语义映射。若把「水→water」
喂给 SNN，SNN 只学会查表，永远学不会自己判断。真方向：SNN 从结构共现
统计语义域——「江/河/湖/海」共享 `rad:水`，反复共现后应聚成一簇。

核心机制（共现 Hebbian，非查表）
--------------------------------
1. **共现累积**：每次字源结构神经元集激活时，统计该集合的**共现频率**。
   「江」= {rad:水, sheng:工, 形声}，「河」= {rad:水, sheng:可, 形声}。
   `rad:水` 与「形声类型」常共现（水旁字多为形声），
   `rad:水` 与 `sheng:工/可/奇...` 各自低频共现。
2. **语义域神经元**：当某结构神经元（如 `rad:水`）出现足够多次，为其
   创建**语义域神经元**——一个代表「所有带水旁的字」的表征。
   同一部首/声符 → 一个语义域神经元（共享概念簇）。
3. **泛化**：新字「汊」=水+叉，虽然从未见过，但激活 `rad:水` → 语义域
   神经元应被激活。SNN 据此泛化：没见过的新字，也能归到已知语义域。

语义域神经元如何接入 SNN
------------------------
- 语义域输入神经元（ID 260+）：承载「语义域激活」信号，与字源结构
  神经元并列。
- 语义域 → 隐藏层：亚阈值调制（同概念通道），不破坏 AND 门。
- 语义域 → 决策：靠 STDP/反馈学习收敛，不硬编码语义映射。

ID 区：语义域输入神经元从当前 num_neurons 动态分配（字源结构无上限增长，
固定 base 会撞——rad:水 实测已到 490，语义域若固定 260 必冲突）。
实际落点：当前网络末端（num_neurons 起），永不与字源结构/概念/感受区重叠。
"""

from __future__ import annotations

import os
import json
import logging
import time
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ── ID 区 ──────────────────────────────────────────────────
# 语义域神经元不固定 base——字源结构动态注册无上限（rad:水 实测已到 490），
# 固定 base 会撞。改为从当前 num_neurons 动态分配，永不冲突。
_DOMAIN_NEURON_BASE = 260        # 语义域输入神经元起点（仅作初始参考，实际动态分配）
_DOMAIN_RELAY_BASE = 270         # 语义域中继神经元起点（同上）
# 语义域 → 隐藏层（亚阈值调制，同概念通道，不触发 AND 门）
_RELAY_HIDDEN_TARGETS = (17, 18, 20, 21, 26)
_DOMAIN_RELAY_THRESHOLD = 0.95   # 中继阈值（大强度放电）
_DOMAIN_RELAY_IN_WEIGHT = 0.4    # 语义域 → 中继
_DOMAIN_RELAY_OUT_WEIGHT = 0.25  # 中继 → 既有隐藏层（亚阈值调制）

# ── 统计参数 ──────────────────────────────────────────────
# 语义域创建阈值：结构神经元累计出现次数 ≥ 此值才建域
_DOMAIN_FORM_THRESHOLD = 3

# L2 泛化：相似指纹 Jaccard 阈值（可配）。同语义簇不同措辞的指纹
# 完全不等（L1 判不了）但 Jaccard 高 → 迁移到已有域而非新建。
# 0=关闭泛化（仅完全相等复用，退化为 L1 记忆）。
_FIRING_GENERALIZE_JACCARD = float(
    __import__("os").environ.get("BRAIN_FIRING_GENERALIZE_JACCARD", "0.5"))

# 最小交集阈值（相对输入指纹大小）：query 类共因 nid（如 520/15）让所有域
# 与任意 query 输入有交集 → 无差别全激活。只返回交集 ≥ 该比例的域。
# 0=关闭（返回所有交集>0 的域）。
_FIRING_MIN_OVERLAP_RATIO = float(
    __import__("os").environ.get("BRAIN_FIRING_MIN_OVERLAP_RATIO", "0.5"))
# 共现窗口：只统计最近 N 次共现（滑动窗口，避免永久积累）
_COOCCUR_WINDOW = 50
# 语义域激活阈值：结构神经元激活强度 × 贡献权重 ≥ 此值
_DOMAIN_ACTIVATE_THRESHOLD = 0.5
# 语义域 → 决策融合权重上限
_DOMAIN_W_CEIL = 1.5
# 语义域落盘节流：observe/observe_firing 每轮都会 save()，但内容每轮只变几项，
# 节流到最小 2s 一次（崩溃最多丢 2s 统计，不影响决策）。
_SAVE_MIN_INTERVAL = 2.0


class SemanticDomainLearner:
    """语义域统计学习者：从结构共现统计语义簇。

    用法：
        learner = SemanticDomainLearner(region)
        learner.observe(struct_nids)      # 每次字源结构激活后统计
        domain_nids = learner.active_domains(struct_nids)  # 当前激活的语义域
    """

    def __init__(self, region, persist_path: Optional[str] = None):
        self._region = region
        # 结构神经元 ID → 语义域神经元 ID 映射
        self._struct_to_domain: Dict[int, int] = {}
        # 语义域神经元 ID → 结构神经元集（域成员）
        self._domain_members: Dict[int, Set[int]] = {}
        # 语义域神经元 ID → 代表字（域形成时最常见的触发字）
        self._domain_rep_char: Dict[int, str] = {}
        # 语义域神经元 ID → 触发字频次（决定代表字）
        self._domain_char_count: Dict[int, Dict[str, int]] = {}
        # 结构神经元 → 累计激活次数（用于创建语义域）
        self._struct_count: Dict[int, int] = {}
        # 语义域 → 已训练位编码的字（防重复训练）
        self._domain_trained: Dict[int, str] = {}
        # 语义域 → 类型（sheng/rad/other），用于特异性排序
        # 不依赖 etymology_channel 易失映射（_struct_nid 不持久化）
        self._domain_kind: Dict[int, str] = {}
        # 【ZZCC7 自主归纳闭环】firing 域成员是内部放电 nid（隐藏/概念/输出层），
        # 永不出现于输入侧 → active_domains 用输入 nid 匹配时 firing 域永远不激活。
        # 存「触发该放电簇的输入神经元指纹」，下一次同输入时按指纹匹配即可激活。
        # domain_nid → 输入指纹 nid 集（firing 域专用）。
        self._firing_inputs: Dict[int, Set[int]] = {}
        # 结构神经元 → 最近共现窗口（滑动窗口）
        self._cooccur: Dict[int, List[Set[int]]] = {}
        self._next_domain = _DOMAIN_NEURON_BASE
        self._next_relay = _DOMAIN_RELAY_BASE
        self._stats = {
            "observed": 0,
            "observed_firing": 0,
            "domains_formed": 0,
            "domains_activated": 0,
        }
        self._persist_path = persist_path
        self._load()
        self._sync_bitcode_domain_ids()
        # 2026-12-26：observe()/observe_firing() 每轮推理都会调 self.save()，
        # 一次 reason 落盘 2 次（~35ms/次，含 json.dump 整个 14MB 网络无关，
        # 但 domain_char_count 等字典也在长大）。改成节流保存：
        # 距上次落盘 < _SAVE_MIN_INTERVAL 秒时不写，只置 dirty，
        # 下轮再写（崩溃最多丢 2s 的计数，无决策影响）。
        self._last_save_ts = 0.0
        self._save_dirty = False
        self._save_min_interval = _SAVE_MIN_INTERVAL
        # 加载后清理历史碎片（同指纹重复 firing 域）——生产累积 110 个重复域
        try:
            if self._firing_inputs:
                self.dedupe_firing_domains()
                self._sanitize_firing_fingerprints()
        except Exception:
            pass

    def _sync_bitcode_domain_ids(self) -> None:
        """同步真语义域 nid 白名单到 snn.bitcode_domain_ids。

        bit_groups 的 key 空间可能混入结构 nid（早期误训的 rad:/sheng:
        结构位组，key=490/491），与真语义域 nid（492+）数值重叠——
        decode_fired_bits 无白名单会解错组（说「水」而非「江」）。
        此处把 _domain_members 的 keys（真域）设为白名单。
        """
        snn = getattr(self._region, "snn", None)
        if snn is None:
            return
        if self._domain_members:
            snn.bitcode_domain_ids = set(self._domain_members.keys())
        else:
            snn.bitcode_domain_ids = None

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
            self._domain_rep_char = {
                int(k): str(v) for k, v in data.get("domain_rep_char", {}).items()
            }
            self._domain_char_count = {
                int(k): {str(c): int(n) for c, n in v.items()}
                for k, v in data.get("domain_char_count", {}).items()
            }
            self._domain_trained = {
                int(k): str(v) for k, v in data.get("domain_trained", {}).items()
            }
            self._domain_kind = {
                int(k): str(v) for k, v in data.get("domain_kind", {}).items()
            }
            self._firing_inputs = {
                int(k): set(v) for k, v in data.get("firing_inputs", {}).items()
            }
            self._struct_count = {
                int(k): int(v) for k, v in data.get("struct_count", {}).items()
            }
            self._next_domain = int(data.get("next_domain", _DOMAIN_NEURON_BASE))
            self._next_relay = int(data.get("next_relay", _DOMAIN_RELAY_BASE))
            self._stats.update(data.get("stats", {}))
            logger.info("semantic_domain: 加载持久化状态 (%d 域)", len(self._domain_members))
        except Exception as e:
            logger.warning("semantic_domain: 加载失败(%s)", e)
        # 重启后位编码组丢失检查：域有代表字但位组缺失 → 自动重建。
        # 位编码组序列化在 SNN to_dict，但可能因旧版本/网络损坏丢失。
        try:
            self._restore_domain_bit_groups()
        except Exception:
            pass

    def _restore_domain_bit_groups(self) -> None:
        """加载后恢复语义域神经元与位编码组。

        关键：域神经元（492+）在形成时 add_neuron 创建，但**不随
        semantic_domain.json 持久化**——重启后 snn_network.json 未保存
        它们（观察阶段未 save），域 nid 在网络里丢失 → _encode_signal
        把域 nid 加入输入但注入时 nid >= num_neurons 被跳过 → 域永不
        放电 → 位编码组永不激活。故加载后必须重建域神经元。
        同时确保每个有代表字的域都有位编码组（缺失则重训）。
        """
        snn = getattr(self._region, "snn", None)
        if snn is None:
            return
        # 1) 恢复域神经元 + 中继子网（幂等：存在则跳过）
        _n_before = len(snn.neurons)
        for domain_nid in self._domain_members:
            try:
                self._ensure_domain_neurons(domain_nid, domain_nid + 1)
            except Exception as e:
                logger.warning(
                    f"semantic_domain: 域 {domain_nid} 神经元恢复失败({e})")
        _restored_neurons = len(snn.neurons) > _n_before
        # 2) 确保位编码组存在（缺失则用代表字重训）
        bit_groups = getattr(snn, "bit_groups", None)
        restored_any = _restored_neurons
        for domain_nid, char in self._domain_rep_char.items():
            if not char:
                continue
            if bit_groups is not None and domain_nid in bit_groups:
                continue
            self._train_domain_say(domain_nid, char)
            restored_any = True
        # 3) 若恢复了神经元或位组，持久化网络避免下次重启再次丢失。
        #    域神经元不随 semantic_domain.json 持久化（存在 snn_network.json），
        #    必须 save 才能真正留在网络里。
        if restored_any:
            try:
                save_fn = getattr(self._region, "save", None)
                if save_fn is not None:
                    save_fn()
            except Exception as e:
                logger.warning(f"semantic_domain: 恢复持久化失败({e})")

    def save(self, force: bool = False) -> None:
        if not self._persist_path:
            return
        # 2026-12-26 节流：observe()/observe_firing() 每轮推理都会调本函数，
        # 一次 reason 写盘 2 次。距上次落盘不足 _save_min_interval 秒时
        # 只置 dirty 不写盘（崩溃最多丢 2s 统计，决策不受影响）。
        _now = time.time()
        if not force and (_now - self._last_save_ts) < self._save_min_interval:
            self._save_dirty = True
            return
        self._last_save_ts = _now
        self._save_dirty = False
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            data = {
                "struct_to_domain": {str(k): v for k, v in self._struct_to_domain.items()},
                "domain_members": {str(k): list(v) for k, v in self._domain_members.items()},
                "struct_count": {str(k): v for k, v in self._struct_count.items()},
                "domain_rep_char": {str(k): v for k, v in
                                (getattr(self, "_domain_rep_char", {}) or {}).items()},
                "domain_trained": {str(k): v for k, v in
                             (getattr(self, "_domain_trained", {}) or {}).items()},
                "domain_kind": {str(k): v for k, v in
                             (getattr(self, "_domain_kind", {}) or {}).items()},
                "firing_inputs": {
                    str(k): list(v) for k, v in
                    (getattr(self, "_firing_inputs", {}) or {}).items()
                },
                "domain_char_count": {
                    str(k): {str(c): n for c, n in v.items()}
                    for k, v in (getattr(self, "_domain_char_count", {}) or {}).items()
                },
                "next_domain": self._next_domain,
                "next_relay": self._next_relay,
                "stats": self._stats,
            }
            with open(self._persist_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("semantic_domain: 保存失败(%s)", e)

    # ── 核心：共现观察 ─────────────────────────────────────
    def observe(self, struct_nids: List[int], text: Optional[str] = None) -> None:
        """观察一次字源结构激活集，累计共现。

        struct_nids: 本次激活的字源结构神经元（如 [rad:水, sheng:工, 形声]）。
        text: 触发本次激活的原文（用于统计语义域代表字——
              域代表字取该域最常见的触发汉字，供位编码说字）。
        """
        if not struct_nids:
            return
        struct_set = set(struct_nids)
        self._stats["observed"] += 1
        # 累计每个结构神经元的激活次数
        for nid in struct_set:
            self._struct_count[nid] = self._struct_count.get(nid, 0) + 1
        # 滑动窗口共现
        for nid in struct_set:
            window = self._cooccur.setdefault(nid, [])
            window.append(struct_set)
            if len(window) > _COOCCUR_WINDOW:
                window.pop(0)
        # 创建新语义域（达到阈值即建）
        self._maybe_form_domains(struct_set)
        # 代表字统计（域已形成时累计）
        self._update_rep_chars(struct_set, text)
        self.save()

    def observe_firing(self, fired_nids: List[int], text: Optional[str] = None,
                       input_fingerprint: Optional[List[int]] = None) -> None:
        """ZZCC7 自主归纳：从 SNN 推理后的放电模式统计语义域。

        这是「学习总结归纳」的自主通路——不再只从字源查表喂结构，
        而是观察 SNN **自身放电**的共现规律，从放电簇自组织语义域。

        与 observe() 的区别:
        - observe(): 输入侧（字源查表 → 结构 nid），是「喂 SNN 查好的结构」
        - observe_firing(): 输出侧（SNN 实际放电 nid），是「从 SNN 自己的
          放电统计」——这是真正可复现的归纳：相同输入 → 相同放电簇。

        【ZZCC7 聚类修正】firing 域按**输入指纹聚类**（一个指纹→一个域），
        而非按单个放电 nid 建域。原因：一次推理放电簇含 18-43 个神经元，
        若每个放电 nid 达阈值都建域 → 同输入产生几十个指纹相同的域 →
        碎片化噪声（生产实测 112 域）。真正的归纳单位是「同一输入指纹的
        放电簇」，一个指纹 → 一个可复现的域。

        input_fingerprint: 触发该放电簇的输入神经元指纹（输入侧编码 nid）。
            关键：firing 域成员是内部放电 nid（隐藏/概念/输出层），永不出现
            于输入侧 → active_domains 用输入 nid 匹配时永远不激活。存指纹后
            下一次同输入可匹配激活，形成真闭环（归纳 → 参与决策）。
        """
        if not fired_nids:
            return
        fired_set = set(fired_nids)
        self._stats["observed_firing"] += 1

        # ── 聚类修正：优先按输入指纹建/复用域 ──
        if input_fingerprint:
            fp = set(input_fingerprint)
            self._form_firing_domain_for_fingerprint(fp, fired_set)
            # 更新代表字 + 保存后返回（单指纹单域）
            self._update_rep_chars(fired_set, text)
            self.save()
            return

        # 无输入指纹回退：按放电 nid 共现（老逻辑，碎片化风险低场景）
        for nid in fired_set:
            self._struct_count[nid] = self._struct_count.get(nid, 0) + 1
        for nid in fired_set:
            window = self._cooccur.setdefault(nid, [])
            window.append(fired_set)
            if len(window) > _COOCCUR_WINDOW:
                window.pop(0)
        self._maybe_form_domains_firing(fired_set)
        self._update_rep_chars(fired_set, text)
        self.save()

    def _form_firing_domain_for_fingerprint(self, fp: Set[int],
                                            fired_set: Set[int]) -> int:
        """按输入指纹建/复用一个 firing 域（聚类修正）。

        一个输入指纹 → 一个语义域，代表「该输入触发的放电簇」的归纳表征。
        同一指纹多次出现 → 复用同一域（累加放电 nid 成员）。

        【指纹净化】firing 域 nid（如 9309）不应作为其他域指纹的匹配特征——
        否则指纹间自指交叉（域 9311 指纹含 9309，输入含 9309 → 全匹配）。
        净化：剔除已存在 firing 域 nid，只保留语义输入 nid。
        """
        # 净化：剔除已存在的 firing 域 nid（防域间自指交叉）
        existing_domain_nids = set(self._firing_inputs.keys())
        fp = {n for n in fp if n not in existing_domain_nids}
        if not fp:
            return -1  # 净化后为空，无法作为指纹（用回退路径）
        # 查已有指纹匹配的域：先完全相等（L1 记忆），再 Jaccard 泛化（L2）。
        # L1：同指纹 → 复用（可复现归纳）。
        for dnid, existing_fp in self._firing_inputs.items():
            if existing_fp == fp:
                # 复用：累加放电成员
                self._domain_members.setdefault(dnid, set()).update(fired_set)
                return dnid
        # L2 泛化：相似指纹（Jaccard ≥ 阈值）→ 迁移到已有语义簇（复用而非新建）。
        # 不同措辞输入指纹必然不完全相等（L1 判不了），但同语义簇共享大部分
        # 语义 nid → Jaccard 高 → 应复用而非新建（这才是真归纳：相似迁移）。
        if _FIRING_GENERALIZE_JACCARD > 0:
            best_dnid, best_jac = None, 0.0
            for dnid, existing_fp in self._firing_inputs.items():
                union = existing_fp | fp
                if not union:
                    continue
                jac = len(existing_fp & fp) / len(union)
                if jac >= _FIRING_GENERALIZE_JACCARD and jac > best_jac:
                    best_dnid, best_jac = dnid, jac
            if best_dnid is not None:
                # 泛化复用：只累加放电成员，**不融合指纹**——否则同 query
                # 输入会不断合并成一个巨域（判别力归零，ZZCC7 实测域 9990
                # 膨胀到 26 nid 捕获所有 query）。新措辞靠
                # active_firing_domains 的交集匹配激活，无需融合指纹。
                self._domain_members.setdefault(best_dnid, set()).update(fired_set)
                self._stats["firing_generalized"] = self._stats.get(
                    "firing_generalized", 0) + 1
                return best_dnid
        # 新建域：代表放电 nid 必须未被查表域占用，否则 _form_domain
        # 短路返回已有域（ZZCC7 实测：min(fired_set) 恒=7 被查表域捕获 →
        # 新建永远失败成复用 9990）。选未被 _struct_to_domain 占用的放电 nid；
        # 若全部被占用，直接分配新 domain nid（绕过 _form_domain 短路）。
        rep = next((n for n in sorted(fired_set) if n not in self._struct_to_domain), None)
        # 新建 firing 域：统一分配新 domain nid（绕开查表域短路）。
        # 根因：fired_set 的放电 nid 多已被查表域捕获（实测 min 恒=7 → 9990），
        # 直接传 rep 给 _form_domain 会短路返回已有域。故走 _allocate_firing_domain。
        dnid = self._allocate_firing_domain(rep, fired_set)
        self._firing_inputs[dnid] = set(fp)
        self._domain_members.setdefault(dnid, set()).update(fired_set)
        self._stats["firing_domains_formed"] = self._stats.get(
            "firing_domains_formed", 0) + 1
        # 同指纹已有重复域（历史碎片）→ 自动清理
        same_fp = [d for d, e in self._firing_inputs.items()
                   if e == fp and d != dnid]
        if same_fp:
            try:
                self.dedupe_firing_domains()
            except Exception:
                pass
        return dnid

    def _allocate_firing_domain(self, rep: Optional[int],
                                 fired_set: Set[int]) -> int:
        """分配一个新的 firing 域 nid（绕开 _form_domain 的查表域短路）。

        根因（ZZCC7 实测）：`_form_firing_domain_for_fingerprint` 新建域时用
        `min(fired_set)` 作代表，但放电 nid 多已被查表域捕获（生产 min 恒=7，
        7 ∈ _struct_to_domain → maps_to 9990）→ `_form_domain` 直接返回
        已有域，新建永远失败成复用。这是 firing 域恒 5 不增的根因。

        策略：
        - 代表 nid 未被查表域占用（rep is not None）→ 走 `_form_domain`
          正常新建（该 nid 会成为 _struct_to_domain 的新键，不短路）。
        - 代表 nid 全部被占用（rep is None）→ 直接分配新 domain nid，
          手动建立域元数据（不写入 _struct_to_domain——那是「输入结构→域」
          映射，语义域 nid 自身不应作键）。
        """
        if rep is not None:
            dnid = self._form_domain(rep, kind="firing")
            # 兜底：_form_domain 仍返回已有 firing 域（rep 指纹与他域相同）→
            # 那说明该域已代表相同指纹，复用是正确行为（但上游已用 == 判过）。
            # 若返回的是被查表域占用的域，且其已被其他 firing 指纹占用 →
            # 强制新分配，保证一指纹一域。
            if (dnid in self._firing_inputs
                    and self._firing_inputs[dnid] != self._firing_inputs.get(dnid)):
                pass  # 同指纹已被上游复用，不会走到这里
            # 若 dnid 是查表域（在 _struct_to_domain 值中且已被非 firing 用）
            # → 仍视为新建 firing 域（firing 域独立于查表域）。
            return dnid
        # rep is None：所有放电 nid 被查表域占用 → 直接分配新 domain nid
        region = getattr(self, "_region", None)
        start = region.snn.num_neurons if region is not None else self._next_domain
        dnid = start
        relay_nid = start + 1
        self._next_domain = start + 2
        self._next_relay = start + 3
        self._domain_members[dnid] = set(fired_set)
        self._domain_kind[dnid] = "firing"
        self._stats["domains_formed"] = self._stats.get("domains_formed", 0) + 1
        if region is not None:
            self._ensure_domain_neurons(dnid, relay_nid)
        self._sync_bitcode_domain_ids()
        return dnid

    def _maybe_form_domains_firing(self, fired_set: Set[int],
                                   input_fingerprint: Optional[List[int]] = None) -> None:
        """为达到阈值的放电神经元创建语义域（kind="firing"）。"""
        for nid in fired_set:
            if nid in self._struct_to_domain:
                continue
            if self._struct_count.get(nid, 0) < _DOMAIN_FORM_THRESHOLD:
                continue
            self._form_domain(nid, kind="firing")
            # 记录触发指纹（供下一次同输入激活）
            dnid = self._struct_to_domain[nid]
            if input_fingerprint:
                self._firing_inputs.setdefault(dnid, set()).update(input_fingerprint)

    def _update_rep_chars(self, struct_set: Set[int], text: Optional[str]) -> None:
        """累计语义域触发字频次，代表字取最常见汉字。

        域代表字不是预设——从结构共现统计出来的真实触发字。
        只统计**结构上激活该域成员**的字（逐字编码，字→激活结构 nid
        映射），避免统计到文本中与域无关的字（如「怎」被六书槽误计）。
        SNN 说字时优先说该域出现最多的字。
        """
        if not text:
            return
        cjk_chars = [ch for ch in text if "\u4e00" <= ch <= "\u9fff"]
        if not cjk_chars:
            return
        # 逐字编码：字 → 激活的结构 nid 集（用字源通道，失败则回退整文本）
        char_struct: Dict[str, Set[int]] = {}
        ech = getattr(self._region, "_etymology_ch", None)
        if ech is not None and hasattr(ech, "_encode_char"):
            for ch in set(cjk_chars):
                try:
                    char_struct[ch] = set(ech._encode_char(ch))
                except Exception:
                    char_struct[ch] = struct_set  # 回退：整激活集
        for nid in struct_set:
            domain_nid = self._struct_to_domain.get(nid)
            if domain_nid is None:
                continue
            counts = self._domain_char_count.setdefault(domain_nid, {})
            # 统计激活了本域成员结构的字
            for ch in set(cjk_chars):
                ch_nids = char_struct.get(ch, set())
                # 该字激活了本域成员结构（或回退模式下含本 nid）
                if nid in ch_nids or (not char_struct and nid in struct_set):
                    counts[ch] = counts.get(ch, 0) + 1
            if not counts:
                continue
            # 代表字 = 频次最高的（并列取先出现的）
            top = max(counts.items(), key=lambda kv: (kv[1], -len(kv[0])))
            prev = self._domain_rep_char.get(domain_nid)
            self._domain_rep_char[domain_nid] = top[0]
            # 代表字首次确定/变化 → 训练位编码说该字（闭环最后一环）
            if top[0] != prev:
                self._train_domain_say(domain_nid, top[0])

    def _maybe_form_domains(self, struct_set: Set[int]) -> None:
        """为达到阈值的结构神经元创建语义域。"""
        for nid in struct_set:
            if nid in self._struct_to_domain:
                continue  # 已有域
            if self._struct_count.get(nid, 0) < _DOMAIN_FORM_THRESHOLD:
                continue  # 未达阈值
            self._form_domain(nid)

    def _form_domain(self, struct_nid: int, kind: str = "") -> int:
        """为一个结构神经元创建语义域神经元。

        语义域神经元代表「所有共享该结构的字」。同部首/声符 → 一个域。
        """
        if struct_nid in self._struct_to_domain:
            return self._struct_to_domain[struct_nid]
        # 动态分配：从当前 num_neurons 起（字源结构无上限增长，固定 base 会撞）
        region = getattr(self, "_region", None)
        if region is not None:
            start = region.snn.num_neurons
        else:
            start = max(_DOMAIN_NEURON_BASE, self._next_domain)
        domain_nid = start
        relay_nid = start + 1
        self._next_domain = start + 2
        self._next_relay = start + 3
        self._struct_to_domain[struct_nid] = domain_nid
        self._domain_members[domain_nid] = {struct_nid}
        # 记录域类型（sheng/rad/other）供特异性排序。持久化后不依赖
        # etymology_channel 易失映射（_struct_nid 不持久化，重启即空）。
        # 记录域类型（sheng/rad/other）供特异性排序。持久化后不依赖
        # etymology_channel 易失映射（_struct_nid 不持久化，重启即空）。
        if not hasattr(self, "_domain_kind"):
            self._domain_kind = {}
        if kind:
            # 自主归纳源（放电簇）: 标记 firing,区分查表源。
            # 跳过下方 _kind 推导（六书独体域判断仅适用于字源结构 nid）。
            self._domain_kind[domain_nid] = kind
        else:
            _kind = (getattr(self, "_struct_name", lambda n: "")(struct_nid) or "")
            if not _kind:
                # 六书类型槽（形声/象形/指事/会意/转注/假借，240-245）：
                # 字本身就是这个结构，无共享性 → 独体域，比 rad 域更特异。
                # 例：水 = 象形(241)，应优先于 rad:水(490) 域 → 说「水」而非「江」。
                if 240 <= struct_nid <= 245:
                    _kind = "independent"
            self._domain_kind[domain_nid] = _kind or "other"
        # 确保神经元存在并建立中继子网（仅当有 region 时）
        if region is not None:
            self._ensure_domain_neurons(domain_nid, relay_nid)
        self._stats["domains_formed"] += 1
        # 新域加入解码白名单（防结构位组抢解码）
        self._sync_bitcode_domain_ids()
        logger.info(f"semantic_domain: 形成语义域 {domain_nid} ← 结构 {struct_nid} "
                    f"(累计 {self._struct_count.get(struct_nid, 0)} 次)")
        return domain_nid

    def _ensure_domain_neurons(self, domain_nid: int, relay_nid: int) -> None:
        """确保语义域输入 + 中继神经元存在并接入隐藏层。"""
        try:
            from services.brain.snn import NeuronType
            region = self._region
            # 语义域输入神经元
            # 存在性判断必须用列表下标（neurons 是稠密列表，下标=id）：
            # num_neurons 是最大 ID+1（位编码组 600+ 会撑大到 840），用
            # `nid >= num_neurons` 会误判已存在（492 < 840）而跳过创建 →
            # 域神经元丢失。
            # 2026-12-28：原用 `domain_nid not in region.snn.neurons` 是
            # O(N) 线性扫描（Neuron 逐元素 __eq__），282 个域 × 2 → 2400 万次
            # 比较 ≈ 3.8s，全落在冷启动首问的 _encode_signal 里。
            _nl = len(region.snn.neurons)
            if domain_nid < 0 or domain_nid >= _nl:
                region.snn.add_neuron(domain_nid, NeuronType.INPUT, threshold=0.5)
            # 语义域中继神经元
            _nl = len(region.snn.neurons)
            if relay_nid < 0 or relay_nid >= _nl:
                region.snn.add_neuron(relay_nid, NeuronType.EXCITATORY, threshold=0.5)
            region.snn.neurons[relay_nid].threshold = _DOMAIN_RELAY_THRESHOLD
            # 语义域 → 中继
            if len(region.snn.out_edges.get(domain_nid, ())) == 0:
                region.snn.connect(domain_nid, relay_nid,
                                   weight=_DOMAIN_RELAY_IN_WEIGHT, step=1)
            # 中继 → 既有隐藏层（亚阈值调制，不触发 AND 门）
            if len(region.snn.out_edges.get(relay_nid, ())) == 0:
                for hid in _RELAY_HIDDEN_TARGETS:
                    if hid < region.snn.num_neurons:
                        region.snn.connect(relay_nid, hid,
                                           weight=_DOMAIN_RELAY_OUT_WEIGHT, step=1)
        except Exception as e:
            logger.warning(f"semantic_domain: 神经元建立失败({e})")

    # ── 语义域激活 ─────────────────────────────────────────
    # ── 语义域 → 位编码说字 ──────────────────────────────
    def _train_domain_say(self, domain_nid: int, char: str) -> None:
        """语义域 → 位编码训练：域激活时能说出代表字。

        闭环最后一环：语义域（结构簇）形成并确定代表字后，
        用位编码组学会「域激活 → 说这个字」。这是 SNN 从结构
        统计出语义域、并**用**语义域来说话的落点。

        幂等：同一域已训练过同字则不重复（防 observe 每次触发）。
        """
        if not char:
            return
        snn = getattr(self._region, "snn", None)
        bit_groups = getattr(snn, "bit_groups", None) if snn is not None else None
        # 已训练且位组仍在则跳过（防重复）。重启后位组丢失 → 自动重建。
        if self._domain_trained.get(domain_nid) == char:
            if bit_groups is not None and domain_nid in bit_groups:
                return
            logger.info(f"semantic_domain: 域 {domain_nid} 位组丢失，重建")
        try:
            from services.brain import bitcode as bc
            # t_start 动态推进（避免多域训练放电传播冲突）
            t_start = max(100000, int(getattr(self._region.snn, "time", 0)) + 1000)
            result = bc.train_domain_char(self._region, domain_nid, char,
                                          epochs=120, t_start=t_start)
            if result.get("ok"):
                self._domain_trained[domain_nid] = char
                self._stats["domains_activated"] = self._stats.get(
                    "domains_activated", 0)
                # 位编码组随训练新建，必须持久化（SNN 序列化含 bit_groups），
                # 否则重启后位组丢失，位编码说字功能失效。
                try:
                    save_fn = getattr(self._region, "save", None)
                    if save_fn is not None:
                        save_fn()
                    elif snn is not None and hasattr(snn, "save"):
                        snn.save(getattr(self._region, "save_path", None))
                except Exception as se:
                    logger.warning(f"semantic_domain: 位编码保存失败({se})")
                logger.info(f"semantic_domain: 域 {domain_nid} 学会说「{char}」"
                            f"(matched={result.get('matched')})")
        except Exception as e:
            logger.warning(f"semantic_domain: 域 {domain_nid} 位编码训练失败({e})")

    def active_firing_domains(self, input_nids: List[int], top_k: int = 1) -> List[int]:
        """ZZCC7 自主归纳闭环：按输入指纹激活 firing 域。

        firing 域成员是内部放电 nid（隐藏/概念/输出层），永不出现于输入侧，
        active_domains() 用输入 nid 匹配永远无法激活它们。本方法用 firing 域
        记录的「触发放电簇的输入指纹」匹配：本次输入与某 firing 域指纹有
        重叠 → 激活该域。相同输入 → 相同放电簇 → firing 域再次激活，形成
        真闭环（归纳 → 参与决策）。

        【指纹净化】输入中的 firing 域 nid（如 9309）剔除——防域间自指交叉。

        【最大交集优先】指纹间共享编码 nid（如 520/15 是 query 类共有），
        任意交集匹配会全激活 → 无判别力。改为按交集大小排序取 top_k：
        最相似的指纹胜出，保留判别力。

        返回激活的 firing 域 nid 列表（按交集大小降序）。
        """
        if not input_nids:
            return []
        # 净化输入：剔除 firing 域 nid（防自指交叉）
        domain_nids = set(self._firing_inputs.keys())
        inp_set = {n for n in input_nids if n not in domain_nids}
        if not inp_set:
            return []
        # 按交集大小排序（最大交集优先）
        scored: List[Tuple[int, List[int]]] = []
        for dnid, fp in self._firing_inputs.items():
            overlap = fp & inp_set
            if overlap:
                scored.append((len(overlap), dnid))
        scored.sort(key=lambda x: -x[0])
        # 【最小交集阈值】query 类共因 nid（如 520/15）让所有域与任意 query
        # 输入有交集 → 无差别全激活（ZZCC7 实测 top_k=14 返回全部 14 域）。
        # 决策路径用 top_k=1 不受影响，但显式 top_k>1 会全激活。加相对阈值：
        # 只返回交集 ≥ 输入指纹大小 × min_overlap_ratio 的域（显著重叠）。
        # min_overlap_ratio 可配，默认 0.2——输入含 5 个语义 nid，至少 1 个
        # 显著共享才算激活（共因 nid 单点不达阈值）。
        if scored and _FIRING_MIN_OVERLAP_RATIO > 0:
            n_inp = len(inp_set)
            min_ov = max(1, int(n_inp * _FIRING_MIN_OVERLAP_RATIO))
            scored = [(ov, dnid) for ov, dnid in scored if ov >= min_ov]
        return [dnid for _, dnid in scored[:top_k]]

    def _sanitize_firing_fingerprints(self) -> None:
        """净化 firing 指纹：剔除指纹中的 firing 域 nid（防自指交叉）。

        生产实测：域 9311 指纹含 9309（另一 firing 域 nid），输入含 9309
        → active_firing_domains 全匹配 → 无判别力。净化后指纹只含语义输入 nid。
        """
        if not self._firing_inputs:
            return
        domain_nids = set(self._firing_inputs.keys())
        changed = False
        for dnid in list(self._firing_inputs.keys()):
            fp = self._firing_inputs[dnid]
            cleaned = {n for n in fp if n not in domain_nids}
            if cleaned != fp:
                if cleaned:
                    self._firing_inputs[dnid] = cleaned
                else:
                    self._firing_inputs.pop(dnid, None)
                changed = True
        if changed:
            self.save()

    def dedupe_firing_domains(self) -> int:
        """ZZCC7 聚类清理：合并同指纹的重复 firing 域。

        生产实测碎片化：111 个 firing 域中 110 个同一指纹重复（聚类修正
        前按单放电 nid 建域累积）。合并同指纹到保留者，其余从激活映射
        移除（神经元保留，避免破坏网络边）。

        返回清理的域数量。
        """
        from collections import defaultdict
        by_fp: Dict[Tuple[int, ...], List[int]] = defaultdict(list)
        for dnid, fp in self._firing_inputs.items():
            by_fp[tuple(sorted(fp))].append(dnid)
        removed = 0
        for fp, dnids in by_fp.items():
            if len(dnids) <= 1:
                continue
            keep = min(dnids)  # 保留最小 nid
            merged_members: Set[int] = set()
            for d in dnids:
                merged_members.update(self._domain_members.get(d, set()))
            self._domain_members[keep] = merged_members
            for d in dnids:
                if d != keep:
                    self._firing_inputs.pop(d, None)
                    self._domain_members.pop(d, None)
                    self._domain_kind.pop(d, None)
                    removed += 1
        if removed:
            self.save()
        return removed

    def active_domains(self, struct_nids: List[int]) -> List[int]:
        """返回当前激活的语义域神经元列表（按特异性排序）。

        语义域激活条件：其成员结构神经元有激活。
        特异性排序（高→低）：
          1. 声符域（成员含 sheng: 结构）— 最特异，能区分同部首不同字
          2. 部首域（成员含 rad: 结构）— 同部首聚簇
          3. 六书/甲骨文域 — 最泛化
        排序保证「江」优先激活 496(工/声符) 而非 494(rad:水)，
        避免 rad 域抢走声符域导致说「水」而非「江」。
        纯「水」（无 491-494 声符）仍走 rad 域 494。
        """
        if not struct_nids:
            return []
        struct_set = set(struct_nids)
        active: List[int] = []
        for domain_nid, members in self._domain_members.items():
            if members & struct_set:
                active.append(domain_nid)
        if active:
            self._stats["domains_activated"] += 1
        # 按特异性排序：声符域 > 部首域 > 泛化域。
        # 用持久化的 _domain_kind（不依赖 etymology_channel 易失映射）。
        # 缺失时动态回填：此时 _encode_signal 刚调 _encode_char 填充了
        # _struct_nid，可用 _struct_name 反查（重启后首次推理才补）。
        def _spec(dnid: int) -> int:
            kind = self._domain_kind.get(dnid, "")
            if not kind:
                # 回填：域成员结构 nid → 类型
                for m in self._domain_members.get(dnid, set()):
                    kind = self._struct_name(m)
                    if kind:
                        self._domain_kind[dnid] = kind
                        break
            # 独体字域（象形/指事/会意/转注/假借，六书槽 241-245）：字本身
            # 即结构，无共享性 → 特异于 rad 域。例：水=象形(241)，应优先于
            # rad:水(490) 域 → 说「水」而非「江」。形声(240) 是所有形声字共享，
            # 属泛化，不作 independent。
            if kind in ("", "other"):
                if any(241 <= m <= 245
                       for m in self._domain_members.get(dnid, set())):
                    kind = "independent"
            if kind == "sheng":
                return 0
            if kind == "independent":
                return 1
            if kind == "rad":
                return 2
            return 3
        active.sort(key=_spec)
        return active

    def _struct_name(self, nid: int) -> str:
        """结构神经元 ID → 结构类型名（sheng/rad/其他）。

        反向查字源通道的 _struct_nid 映射：nid → "rad:水" → 前缀。
        失败返回空（视为泛化域）。
        """
        try:
            ec = getattr(self._region, "_etymology_ch", None)
            if ec is None:
                return ""
            struct_map = getattr(ec, "_struct_nid", None) or {}
            inv = {v: k for k, v in struct_map.items()}
            name = inv.get(nid, "")
            if ":" in name:
                return name.split(":", 1)[0]
            return ""
        except Exception:
            return ""

    # ── 状态 ──────────────────────────────────────────────
    def status(self) -> Dict[str, object]:
        return {
            "domains_formed": self._stats["domains_formed"],
            "domains_activated": self._stats["domains_activated"],
            "observed": self._stats["observed"],
            "struct_to_domain": len(self._struct_to_domain),
            "next_domain": self._next_domain,
            "next_relay": self._next_relay,
            "domain_rep_chars": {
                str(k): v for k, v in self._domain_rep_char.items()
            },
        }
