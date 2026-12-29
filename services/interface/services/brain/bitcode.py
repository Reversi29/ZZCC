# -*- coding: utf-8 -*-
"""字素位编码层（A 方案）：SNN 用 15 位协同放电表达任意汉字。

核心原理（已隔离验证）：
- 每个汉字有唯一 Unicode 码点，码点 - 0x4E00（CJK 基本区起点）= 唯一 15 位整数
- 15 位整数 = 15 个输出神经元的放电模式（bit i = 神经元 i 是否放电）
- 15 位可表达 2^15 = 32768 码点，覆盖 CJK 基本区 20992 字（全覆盖）
- 形近字（人/今/入/个/八）共享高位位模式 → 天然聚类，可泛化

训练机制（已验证）：
- 每位独立隐藏源（概念→位隐藏→位输出），避免单源驱动全亮
- 禁用 Hebbian（无监督漂移），只用判别信号
- 判别训练：目标位强化 + 非目标位误放惩罚

结构设计（关键，已诊断出共享层串扰缺陷）：
- 概念专属位编码组：每个概念有自己独立的 15 位隐藏 + 15 位输出
  （30 神经元/概念），完全隔离，无概念间串扰
  - 已验证：20 概念各学一字，18/18 区分
- 按需创建：只给实际表达字的概念建位编码组（对话中活跃概念少）
- ID 区：600+ 完全空闲（网络最大 ID 525），安全分配

接入：概念中继（_CONCEPT_RELAY_BASE=230+）→ 概念专属位隐藏 → 概念专属位输出
      → 解码器（遍历所有概念位输出组，找放电组 → 位 → 字）
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── ID 区（600+ 完全空闲，网络最大 ID 525）────────────
BIT_POOL_START = 600          # 概念专属位编码组分配起点
BIT_WIDTH = 15                # 位编码宽度（2^15=32768 > CJK 基本区 20992 字，全覆盖）
BIT_GROUP_SIZE = 30           # 每概念组大小（15 隐藏 + 15 输出）

# CJK 基本区起点（Unicode）
_CJK_BASE = 0x4E00
_CJK_END = 0x9FFF

# 训练参数
_BIT_TRAIN_ETA_POS = 0.04      # 目标位强化步长
_BIT_TRAIN_ETA_NEG = 0.15      # 非目标位误放惩罚步长（压到 <0.28 使 3.5×w<1.0 不误放）
_BIT_TRAIN_CAP = 1.2           # 位连接权重上限
_BIT_TRAIN_FLOOR = 0.05        # 位连接权重下限
_BIT_TRAIN_INIT = 0.4          # 位连接初始权重
_BIT_THRESH_HID = 0.5          # 位隐藏层阈值
_BIT_THRESH_OUT = 1.0          # 位输出层阈值（目标位 1.2 放电，非目标 0.4 不放电）
_BIT_INJECT = 3.5              # 概念注入强度（对齐推理 strength=2.0+(urgency/100)*3.0 的典型 3.5）


def char_to_bits(ch: str) -> List[int]:
    """汉字 → 14 位模式（相对 CJK 基本区偏移，bit0=LSB）。

    校验：非 CJK 基本区字符抛 ValueError（架构边界，仅支持汉字）。
    """
    cp = ord(ch)
    if not (_CJK_BASE <= cp <= _CJK_END):
        raise ValueError(f"非 CJK 基本区字符: {ch} U+{cp:04X}")
    val = cp - _CJK_BASE
    return [(val >> i) & 1 for i in range(BIT_WIDTH)]


def bits_to_char(bits: List[int]) -> str:
    """14 位模式 → 汉字。"""
    if len(bits) < BIT_WIDTH:
        bits = bits + [0] * (BIT_WIDTH - len(bits))
    val = 0
    for i, b in enumerate(bits[:BIT_WIDTH]):
        if b:
            val |= (1 << i)
    cp = _CJK_BASE + val
    if not (_CJK_BASE <= cp <= _CJK_END):
        raise ValueError(f"位模式越界: {bits} → U+{cp:04X}")
    return chr(cp)


def bits_to_text(bits: List[int]) -> str:
    """位模式列表 → 文本（每 14 位一组解码为一字）。"""
    chars = []
    for i in range(0, len(bits), BIT_WIDTH):
        group = bits[i:i + BIT_WIDTH]
        try:
            chars.append(bits_to_char(group))
        except ValueError:
            continue
    return "".join(chars)


def target_bits_for_char(ch: str) -> set:
    """汉字 → 目标位输出神经元 ID 偏移集合（相对组内位输出起点）。"""
    bits = char_to_bits(ch)
    return set(i for i, b in enumerate(bits) if b)


def _ensure_neurons(snn) -> None:
    """确保 SNN 有 _bit_groups 属性（概念专属位编码组注册表）。"""
    if not hasattr(snn, "bit_groups"):
        snn.bit_groups = {}  # concept_id -> {"hidden": [..], "output": [..]}


def _next_group_start(snn) -> int:
    """下一个概念专属位编码组起始 ID。"""
    from services.brain.snn import NeuronType  # noqa: F401
    used = set()
    for n in snn.neurons:
        if n.id >= BIT_POOL_START:
            used.add(n.id)
    start = BIT_POOL_START
    while any(start + i in used for i in range(BIT_GROUP_SIZE)):
        start += BIT_GROUP_SIZE
    return start


def register_concept_bit_group(snn, concept_id: int) -> dict:
    """为概念创建专属位编码组（14 位隐藏 + 14 位输出）。

    幂等：已存在则复用。概念专属 → 无串扰。

    Args:
        snn: SNN 实例
        concept_id: 概念神经元 ID

    Returns:
        {"hidden": [..14..], "output": [..14..]}
    """
    from services.brain.snn import NeuronType
    _ensure_neurons(snn)
    if concept_id in snn.bit_groups:
        return snn.bit_groups[concept_id]
    start = _next_group_start(snn)
    hidden = []
    output = []
    for i in range(BIT_WIDTH):
        hid = start + i
        out = start + BIT_WIDTH + i
        if hid >= snn.num_neurons or snn.neurons[hid].id != hid:
            snn.add_neuron(hid, NeuronType.EXCITATORY, threshold=_BIT_THRESH_HID, decay=0.95)
        else:
            snn.neurons[hid].neuron_type = NeuronType.EXCITATORY
            snn.neurons[hid].threshold = _BIT_THRESH_HID
        if out >= snn.num_neurons or snn.neurons[out].id != out:
            snn.add_neuron(out, NeuronType.OUTPUT, threshold=_BIT_THRESH_OUT, decay=0.95)
        else:
            snn.neurons[out].neuron_type = NeuronType.OUTPUT
            snn.neurons[out].threshold = _BIT_THRESH_OUT
        conn = snn.out_edges.get(concept_id, {}).get(hid)
        if conn is None:
            snn.connect(concept_id, hid, weight=_BIT_TRAIN_INIT, step=1)
        conn2 = snn.out_edges.get(hid, {}).get(out)
        if conn2 is None:
            snn.connect(hid, out, weight=_BIT_TRAIN_INIT, step=1)
        hidden.append(hid)
        output.append(out)
    snn.bit_groups[concept_id] = {"hidden": hidden, "output": output}
    return snn.bit_groups[concept_id]


def train_bit_pattern(snn, concept_id: int, target_char: str,
                      epochs: int = 1, t_start: int = 0,
                      eta_pos: float = None, eta_neg: float = None) -> dict:
    """判别训练：概念专属位编码组学会 target_char 的位模式。

    目标位强化 + 非目标位误放惩罚（禁用 Hebbian 前提）。
    概念专属组 → 独立边，无概念间串扰。

    Args:
        snn: SNN 实例
        concept_id: 概念神经元 ID
        target_char: 目标汉字（如 "水"）
        epochs: 训练轮数
        t_start: 起始时间步
        eta_pos: 目标位强化步长（默认 _BIT_TRAIN_ETA_POS）
        eta_neg: 非目标位惩罚步长（默认 _BIT_TRAIN_ETA_NEG）

    Returns:
        {"target": target_char, "fired": [...], "matched": bool,
         "hidden": [...], "output": [...]}
    """
    if eta_pos is None:
        eta_pos = _BIT_TRAIN_ETA_POS
    if eta_neg is None:
        eta_neg = _BIT_TRAIN_ETA_NEG

    # 关键：训练期间临时禁用 Hebbian（无监督漂移会无差别增强所有放电路径，
    # 导致非目标位权重涨到 2.60 > 目标位 1.54，惩罚失效）。训练完恢复。
    _prev_hebbian = getattr(snn, "enable_hebbian", False)
    snn.enable_hebbian = False

    grp = register_concept_bit_group(snn, concept_id)
    hidden = grp["hidden"]
    output = grp["output"]
    target_idx = target_bits_for_char(target_char)

    def _run(steps: int = 8) -> set:
        fired = set()
        for _ in range(steps):
            out = snn.step()
            for nid, f in out.items():
                if f and nid in output:
                    fired.add(nid)
        return fired

    try:
        for ep in range(epochs):
            t = t_start + ep * 20 + 1
            if concept_id < snn.num_neurons:
                snn.neurons[concept_id].add_input(_BIT_INJECT, t)
            fired = _run()
            for i in range(BIT_WIDTH):
                nid = output[i]
                if i in target_idx:
                    c1 = snn.out_edges.get(concept_id, {}).get(hidden[i])
                    if c1:
                        c1.weight = min(_BIT_TRAIN_CAP, c1.weight + eta_pos)
                    c2 = snn.out_edges.get(hidden[i], {}).get(nid)
                    if c2:
                        c2.weight = min(_BIT_TRAIN_CAP, c2.weight + eta_pos)
                else:
                    if nid in fired:
                        c1 = snn.out_edges.get(concept_id, {}).get(hidden[i])
                        if c1:
                            c1.weight = max(_BIT_TRAIN_FLOOR, c1.weight - eta_neg)
                        c2 = snn.out_edges.get(hidden[i], {}).get(nid)
                        if c2:
                            c2.weight = max(_BIT_TRAIN_FLOOR, c2.weight - eta_neg)

        # 返回最终状态
        if concept_id < snn.num_neurons:
            snn.neurons[concept_id].add_input(_BIT_INJECT, t_start + epochs * 20 + 1)
        fired = _run()
        got = [1 if output[i] in fired else 0 for i in range(BIT_WIDTH)]
        target = char_to_bits(target_char)
        # 持久化目标字 + 目标位模式：解码闸门靠它判断「放到位是否匹配已学模式」。
        # canonical 用权重推导（1 位 = 该位连接强到能越过输出阈值），而非直接
        # 抄 target——权重才是这组真正能放出来的东西（训练未收敛时两者不同）。
        grp.pop("canonical_bits", None)
        grp["target_char"] = target_char
        grp["matched"] = bool(got == target)
        grp["canonical_bits"] = _canonical(snn, concept_id, grp)
        result = {
            "target": target_char,
            "fired": sorted(fired),
            "matched": got == target,
            "hidden": hidden,
            "output": output,
        }
    finally:
        # 恢复 Hebbian 状态（不改变网络全局可塑性设置）
        snn.enable_hebbian = _prev_hebbian
    return result


def train_concept_char(region, concept_name: str, char: str,
                     epochs: int = 20, t_start: int = 0) -> dict:
    """LLM 老师教 SNN 说某个字：概念中继 → 位模式同步强化。

    高层封装：概念名 → 概念槽 → 概念中继 → 专属位编码组 → 判别训练。
    群聊反馈回路调用（LLM 输出 [SNN_CHAR:字] 时），让 SNN 在真实对话
    里学会「这个概念 → 这个字的位模式」。

    Args:
        region: SNNRegion 实例（用其 snn + concept_registry）
        concept_name: 概念名（如 "query_weather"）
        char: 目标汉字
        epochs: 训练轮数
        t_start: 起始时间步（避免多概念同时训练时放电传播冲突）

    Returns:
        {ok, matched, concept, char, relay, hidden, output, reason}
    """
    if not concept_name or not char:
        return {"ok": False, "reason": "空概念名或空汉字"}
    snn = region.snn
    # 概念解析：已有则复用，无则注册（开放集概念动态注册）
    cnid = region.concept_registry.get(concept_name)
    if cnid is None:
        cnid = region.concept_registry.register(concept_name)
    # 概念中继解析（2026-12-29 A）：中继在尾部动态分配，映射在
    # neuro_registry.concept_relays，不再用 `230 + (cnid - 220)` 公式。
    relay = region._concept_relay_nid(concept_name)
    if relay < 0:
        relay = region._concept_relay_nid(cnid)
    if relay < 0:
        return {"ok": False, "reason": f"概念中继不存在: {concept_name}"}
    try:
        result = train_bit_pattern(snn, relay, char, epochs=epochs,
                                   t_start=t_start)
    except Exception as e:
        return {"ok": False, "reason": f"位编码训练异常: {e}"}
    return {
        "ok": True,
        "matched": result["matched"],
        "concept": concept_name,
        "char": char,
        "relay": relay,
        "hidden": result["hidden"],
        "output": result["output"],
    }


def train_domain_char(region, domain_nid: int, char: str,
                     epochs: int = 20, t_start: int = 0) -> dict:
    """语义域 → 位模式同步强化：语义域神经元作 concept_id 建位编码组。

    语义域闭环：语义域（结构簇）激活 → 位编码组放电 → 说代表字。
    与 train_concept_char 的区别：concept_id 是语义域神经元（域输入），
    而非概念中继。语义域由结构共现统计形成，无需查语义表。

    Args:
        region: SNNRegion 实例
        domain_nid: 语义域神经元 ID
        char: 目标汉字（该域代表字）
        epochs: 训练轮数
        t_start: 起始时间步

    Returns:
        {ok, matched, domain, char, hidden, output, reason}
    """
    if domain_nid is None or not char:
        return {"ok": False, "reason": "空语义域或空汉字"}
    snn = region.snn
    if domain_nid >= snn.num_neurons:
        return {"ok": False, "reason": f"语义域神经元不存在: {domain_nid}"}
    try:
        result = train_bit_pattern(snn, domain_nid, char, epochs=epochs,
                                   t_start=t_start)
    except Exception as e:
        return {"ok": False, "reason": f"位编码训练异常: {e}"}
    return {
        "ok": True,
        "matched": result["matched"],
        "domain": domain_nid,
        "char": char,
        "hidden": result["hidden"],
        "output": result["output"],
    }


def _recompute_canonical(snn, cid: int, grp: dict) -> List[int]:
    """从权重推导该组的目标位模式。

    组内是 1-1 对角连接（hidden[i] → output[i]），所以某位是否属于
    「这组学到的字」，等价于该位连接是否强到能越过输出阈值
    （_BIT_THRESH_OUT=1.0；训练后目标位 1.2、非目标位被惩罚到 0.4）。
    """
    edges = getattr(snn, "out_edges", None) or {}
    hid = grp.get("hidden") or []
    out = grp.get("output") or []
    bits: List[int] = []
    for h, o in zip(hid, out):
        conns = edges.get(h)
        conn = conns.get(o) if conns else None
        w = getattr(conn, "weight", 0.0) if conn is not None else 0.0
        bits.append(1 if w >= _BIT_THRESH_OUT else 0)
    return bits


def _canonical(snn, cid: int, grp: dict) -> List[int]:
    """取该组 canonical 位模式；老数据缺失时从权重补算并缓存。"""
    canon = grp.get("canonical_bits")
    if isinstance(canon, list) and len(canon) == BIT_WIDTH:
        return canon
    canon = _recompute_canonical(snn, cid, grp)
    grp["canonical_bits"] = canon
    if not grp.get("target_char"):
        try:
            grp["target_char"] = bits_to_char(canon)
        except ValueError:
            grp["target_char"] = ""
    return canon


def ensure_canonical(snn) -> int:
    """为所有位编码组补齐 canonical 模式（老数据迁移：从权重推导）。

    幂等；返回本次补算的组数（迁移进度观测用）。
    """
    _ensure_neurons(snn)
    filled = 0
    for cid, grp in list(snn.bit_groups.items()):
        if not isinstance(grp, dict):
            continue
        if not isinstance(grp.get("canonical_bits"), list):
            _canonical(snn, cid, grp)
            filled += 1
    return filled


def decode_candidates(snn, outputs: Dict[int, bool],
                      prefer_order: Optional[List[int]] = None,
                      max_dist: Optional[int] = None) -> List[dict]:
    """从放电输出解出**候选列表**（含与已学模式的汉明距离）。

    与旧 decode_fired_bits 的区别：旧版「任意 1 位放电就出字」，噪声位
    也能凑出一个合法汉字（实测 22% 的 chat 回复是这么来的）。本函数把
    「放到位与已学模式的匹配度」显式算出来交给上层闸门决定，而不是
    在这里拍板。

    Args:
        snn: SNN 实例
        outputs: {神经元ID: 放电}（或 window_fires 计数，非 0 即算放电）
        prefer_order: 本轮激活语义域顺序（靠前优先）
        max_dist: 仅返回汉明距离 <= max_dist 的候选（None = 不过滤，观测用）

    Returns:
        [{"domain","char","dist","bits_on","prio","bits","canonical_char"}, ...]
        已按 (激活域顺序, 距离升序, 放位数降序) 排序；无候选返回 []
    """
    _ensure_neurons(snn)
    ensure_canonical(snn)
    allowed_ids = getattr(snn, "bitcode_domain_ids", None)
    if prefer_order:
        allowed_ids = set(prefer_order)
    cands: List[dict] = []
    for cid, grp in snn.bit_groups.items():
        if allowed_ids is not None and cid not in allowed_ids:
            continue
        output = grp["output"]
        bits = [1 if outputs.get(output[i], False) else 0 for i in range(BIT_WIDTH)]
        n_on = sum(bits)
        if n_on == 0:
            continue
        canon = _canonical(snn, cid, grp)
        dist = sum(1 for i in range(BIT_WIDTH) if bits[i] != canon[i])
        if max_dist is not None and dist > max_dist:
            continue
        try:
            ch = bits_to_char(bits)
        except ValueError:
            continue
        prio = -prefer_order.index(cid) if (prefer_order and cid in prefer_order) else 0
        cands.append({
            "domain": cid,
            "char": ch,
            "dist": dist,
            "bits_on": n_on,
            "prio": prio,
            "bits": bits,
            "canonical_char": grp.get("target_char") or "",
        })
    cands.sort(key=lambda c: (c["prio"], -c["dist"], c["bits_on"]), reverse=True)
    return cands


def decode_fired_bits(snn, outputs: Dict[int, bool],
                     prefer_order: Optional[List[int]] = None,
                     max_dist: Optional[int] = None) -> Optional[str]:
    """从放电输出解码出汉字（遍历所有概念位编码组）。

    找到有放电的概念位输出组 → 位 → 字。
    无有效放电返回 None（走现有语块逻辑）。

    Args:
        snn: SNN 实例（含 bit_groups）
        outputs: 输出层放电状态 {neuron_id: is_firing}
        max_dist: 汉明距离门槛（None = 不过滤，保持旧行为）

    Returns:
        解码出的汉字（单个），无放电或越界返回 None
    """
    cands = decode_candidates(snn, outputs, prefer_order=prefer_order,
                              max_dist=max_dist)
    if not cands:
        return None
    try:
        return bits_to_char(cands[0]["bits"])
    except ValueError:
        return None


def fired_bit_ids(snn, outputs: Dict[int, bool]) -> List[int]:
    """所有概念位编码组实际放电的神经元 ID 列表。"""
    _ensure_neurons(snn)
    ids = []
    for concept_id, grp in snn.bit_groups.items():
        for out in grp["output"]:
            if outputs.get(out, False):
                ids.append(out)
    return ids
