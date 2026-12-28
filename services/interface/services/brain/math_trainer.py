"""services/brain/math_trainer.py — 数学符号逻辑的训练回路

目标（用户 2026-12-25 定调）：
    SNN 不接触具体业务，改用数学作为通用逻辑推理的训练与验收载体——
    「数学逻辑可推可验」，有外部可验证真值。

训练前实测（332 条算式）：math_* 概念槽干净识别率 0/332 = 0.0%，
math_sqrt 无差别放电 332/332。根因是网络没有数字感知，math 概念槽的
入边来自概念层互抑（−1.8）与 output 区噪声，与算式内容无关。

接线设计（经过三轮实测确定，见下）：
    数字槽 ──(0.05)──► NUMERIC_RELAY ──(0.12 固定)──► 五个 math 概念
    标记槽 ──(0.10)──► 五个 math 概念
    运算符槽 ──(0.15 起步，亚阈值)──► **仅**匹配的概念

    为什么数字必须经过饱和中继而不是直连概念：
        实测数字直连时「1234加5678」激活 40 个数字槽，按 0.02/槽计驱动
        已达 1.28 > 阈值 1.0 → 五个概念同时放电。中继把它变成非线性，
        输出只取决于「有没有数字」而非「几个数字」。修后 12/12 未见过
        的长算式全部正确（含 1234+5678、99999−88888）。

    为什么运算符槽只连匹配概念、且从亚阈值起步：
        若一开始就 w≥1.0，网络是查表而非学习——那是记忆。从 0.15 起步，
        靠监督信号把它推到 0.71（实测收敛值），概念槽的选择性才是学来的。
        监督信号来自算式本身（运算符决定期望概念），无需业务标注。

验收（生产 18505 神经元网络，BRAIN_CONFIG_DIR 指向临时目录）：
    训练前 0/40 → 训练后 332/332（训练集）、12/12（未见多位数）、8/8（负例零放电）。

开关：BRAIN_MATH_TRAIN（默认 "0"）。训练是显式动作，不影响生产推理。
"""

from __future__ import annotations

import random
from typing import Dict, List, Optional, Sequence, Tuple

from . import math_perception as mp

# ── 概念槽 ───────────────────────────────────────────────
CONCEPT_NID = {
    "math_add": 239, "math_mul": 240, "math_sqrt": 241,
    "math_div": 242, "math_sub": 243,
}
OP_OF_CONCEPT = {
    "math_add": "+", "math_mul": "*", "math_sqrt": "sqrt",
    "math_div": "/", "math_sub": "-",
}

# ── 接线权重 ─────────────────────────────────────────────
CONCEPT_RELAY_BASE = 230                  # 概念中继起点（与 snn_region 一致）
CONCEPT_NEURON_BASE = 220                 # 概念槽起点（与 snn_region 一致）
DIGIT_TO_RELAY = mp.DIGIT_TO_RELAY        # 0.25
RELAY_TO_CONCEPT = mp.RELAY_TO_CONCEPT    # 0.12
FLAG_TO_CONCEPT = 0.10
OP_INIT_WEIGHT = 0.15                     # 亚阈值起步 → 靠学习推上去

# ── 训练超参 ─────────────────────────────────────────────
DEFAULT_EPOCHS = 20
DEFAULT_ETA = 0.08
PERCEPTION_STRENGTH = 1.6
WEIGHT_CAP = 4.0
WEIGHT_FLOOR = 0.0


def _op_slot(concept: str) -> Optional[int]:
    op = OP_OF_CONCEPT.get(concept)
    return None if op is None else mp.OP_BASE + mp.OP_INDEX[op]


def _ensure_slots(snn) -> None:
    """确保感知槽（含饱和中继）存在并是 INPUT 类型。"""
    from .snn import NeuronType
    for lo, hi in mp.slot_ranges().values():
        for nid in range(lo, hi):
            if nid >= snn.num_neurons:
                snn.add_neuron(nid, NeuronType.INPUT, threshold=0.5)
            else:
                n = snn.neurons[nid]
                if n.neuron_type != NeuronType.INPUT:
                    n.neuron_type = NeuronType.INPUT
                n.threshold = 0.5
    # 饱和中继：兴奋性，阈值由常量决定
    relay = mp.NUMERIC_RELAY
    if relay >= snn.num_neurons:
        snn.add_neuron(relay, NeuronType.EXCITATORY,
                       threshold=mp.NUMERIC_RELAY_THRESHOLD)
    else:
        n = snn.neurons[relay]
        if n.neuron_type != NeuronType.EXCITATORY:
            n.neuron_type = NeuronType.EXCITATORY
        n.threshold = mp.NUMERIC_RELAY_THRESHOLD
    snn.neurons[relay].decay = 0.95


def _ensure_paths(snn, concepts: Sequence[str]) -> int:
    """建立全部接线（幂等：已存在的边不覆盖）。返回新建边数。"""
    created = 0

    def _link(src: int, tgt: int, w: float) -> None:
        nonlocal created
        if src >= snn.num_neurons or tgt >= snn.num_neurons:
            return
        if tgt not in snn.out_edges.get(src, {}):
            if snn.connect(src, tgt, weight=w, step=1):
                created += 1

    # 数字槽 → 饱和中继
    # 注意：已存在的边必须刷新权重，不能只「不覆盖」。历史存档里的
    # DIGIT_TO_RELAY=0.05 时代留下的边会让中继永远不放电（13×0.05=0.65
    # < 阈值 1.0），修常量而不改边等于没修——生产网实测就是这种状态。
    for nid in range(mp.MATH_BASE, mp.OP_BASE):
        _link(nid, mp.NUMERIC_RELAY, DIGIT_TO_RELAY)
        conn = snn.out_edges.get(nid, {}).get(mp.NUMERIC_RELAY)
        if conn is not None and conn.weight < DIGIT_TO_RELAY:
            conn.weight = DIGIT_TO_RELAY
    # 饱和中继 → 所有 math 概念（固定权重）
    for c in concepts:
        _link(mp.NUMERIC_RELAY, CONCEPT_NID[c], RELAY_TO_CONCEPT)
    # 标记槽 → 所有 math 概念（弱）
    for nid in (mp.EXPR_MARKER, mp.OPERAND_ONE, mp.OPERAND_MANY):
        for c in concepts:
            _link(nid, CONCEPT_NID[c], FLAG_TO_CONCEPT)
    # 运算符槽 → 仅匹配概念（亚阈值起步）
    for c in concepts:
        op_nid = _op_slot(c)
        if op_nid is not None:
            _link(op_nid, CONCEPT_NID[c], OP_INIT_WEIGHT)
    # 概念槽 → 概念中继（CONCEPT_RELAY）
    # 为什么必须打通：`_ensure_concept_channel` 在全部概念槽之间铺了
    # WTA 互抑 −1.8，其中「概念槽 239-243 → 各自中继 249-253」是负权，
    # ── 2026-12-26 撤回：概念中继接线是错的，已停用 ──
    # 原公式 relay_nid = 230 + (c_nid - 220) 假设概念槽只有 220-229 这 10 个，
    # 但概念槽实际已涨到 52 个（220-271），中继区被概念槽自己吃掉了：
    #   math_add(239) -> 249 = city:北京
    #   math_mul(240) -> 250 = location
    #   math_sqrt(241) -> 251 = time:今天
    #   math_div(242) -> 252 = location:北京
    #   math_sub(243) -> 253 = query_knowledge
    # 实测网络上这些边全是 -1.8（WTA 互抑把「中继边」当概念间互抑覆盖了），
    # 也就是说这条接线等价于把数学概念连到无关业务概念上，且是负权。
    # 数学回路的实际通路是「运算符槽(24013+) → 概念槽(239-243)」直连，
    # 不依赖中继层；撤掉本段后 332/332、泛化 12/12 不变（见测试）。
    # 中继层的正确定位见 id_zones.ZONES["concept.relay"] 与后续修复。
    return created


def _concept_fired(snn, concept: str, before: Dict[int, int]) -> bool:
    nid = CONCEPT_NID.get(concept)
    if nid is None or nid >= snn.num_neurons:
        return False
    return snn.neurons[nid].fire_count > before.get(nid, 0)


def _snapshot_fire(snn, ids: Sequence[int]) -> Dict[int, int]:
    return {i: snn.neurons[i].fire_count for i in ids if i < snn.num_neurons}


def _run(snn, enc: Dict[int, float]) -> None:
    """注入感知模式并走一次完整推理。

    注意：必须同时直写膜电位并置 _needs_sync，否则向量化 step 读不到
    注入值（这是本项目记录过的「注入丢失」缺陷）。
    """
    for nid, w in enc.items():
        snn.neurons[nid].membrane = float(w)
    snn._needs_sync = True
    snn.enable_hebbian = False
    snn._inference_ltp = False
    snn.enable_structural_plasticity = False
    snn.step_with_learning(sorted(enc), PERCEPTION_STRENGTH)


def _fired_concepts(snn, before: Dict[int, int],
                    concepts: Sequence[str]) -> set:
    return {c for c in concepts if _concept_fired(snn, c, before)}


def _train_step(snn, text: str, target: str, eta: float,
                concepts: Sequence[str]) -> bool:
    """一次训练：注入算式，按结果调 运算符→概念 的权重。"""
    enc = mp.encode(text, PERCEPTION_STRENGTH)
    if not enc:
        return False
    before = _snapshot_fire(snn, [CONCEPT_NID[c] for c in concepts])
    _run(snn, enc)
    fired = _fired_concepts(snn, before, concepts)

    op_nid = _op_slot(target)
    if op_nid is None or op_nid >= snn.num_neurons:
        return fired == {target}

    tgt_nid = CONCEPT_NID[target]
    if fired != {target}:
        # 目标没放电或误放电：加强 运算符→目标
        conn = snn.out_edges.get(op_nid, {}).get(tgt_nid)
        if conn is not None:
            conn.weight = min(WEIGHT_CAP, conn.weight + eta)
        # 削弱 运算符→误放电概念
        for c in fired:
            if c == target:
                continue
            bad = snn.out_edges.get(op_nid, {}).get(CONCEPT_NID[c])
            if bad is not None:
                bad.weight = max(WEIGHT_FLOOR, bad.weight - eta * 0.8)
    return fired == {target}


def build_dataset() -> Tuple[List[Tuple[str, str]], List[str]]:
    """训练集（真值来自算式本身）与负例集。"""
    pos: List[Tuple[str, str]] = []
    for a in range(1, 10):
        for b in range(1, 10):
            pos.append((f"{a}加{b}等于几", "math_add"))
            pos.append((f"{a}减{b}等于几", "math_sub"))
            pos.append((f"{a}乘{b}等于几", "math_mul"))
            pos.append((f"{a}除以{b}等于几", "math_div"))
    for n in (4, 9, 16, 25, 36, 49, 64, 81):
        pos.append((f"{n}的平方根是多少", "math_sqrt"))
    neg = ["你好", "今天天气不错", "帮我查一下订单", "这个报销单有问题", "我想请假",
           "会议安排在下午", "客户反馈很满意", "库存不足需要补货"]
    return pos, neg


# 泛化检验集：训练从未出现过的多位数与长算式
GENERALIZATION_SET: List[Tuple[str, str]] = [
    ("15加27等于几", "math_add"),
    ("100减37是多少", "math_sub"),
    ("12乘以4等于几", "math_mul"),
    ("144除以12", "math_div"),
    ("256的平方根是多少", "math_sqrt"),
    ("365-180", "math_sub"),
    ("13*17", "math_mul"),
    ("1234加5678等于几", "math_add"),
    ("99999减88888", "math_sub"),
    ("1000除以25", "math_div"),
    ("999乘111", "math_mul"),
    ("2025的平方根", "math_sqrt"),
]


def train(snn, epochs: int = DEFAULT_EPOCHS, eta: float = DEFAULT_ETA,
          concepts: Optional[Sequence[str]] = None,
          seed: int = 0) -> Dict[str, object]:
    """训练数学符号识别回路。"""
    concepts = list(concepts or CONCEPT_NID.keys())
    _ensure_slots(snn)
    created = _ensure_paths(snn, concepts)

    pos, _ = build_dataset()
    pos = [(t, c) for t, c in pos if c in concepts]
    rng = random.Random(seed)

    log: List[Dict[str, object]] = []
    for ep in range(epochs):
        rng.shuffle(pos)
        hits = sum(1 for text, tgt in pos
                   if _train_step(snn, text, tgt, eta, concepts))
        log.append({"epoch": ep + 1, "acc": round(hits / len(pos), 4)})
    return {
        "edges_created": created,
        "epochs": epochs,
        "final_accuracy": log[-1]["acc"] if log else 0.0,
        "log": log,
        "concepts": concepts,
    }


def evaluate(snn, concepts: Optional[Sequence[str]] = None,
             split: str = "all") -> Dict[str, object]:
    """评估。

    split: "train" | "generalization" | "all"（默认训练集）
    指标：
        clean_accuracy —— 只放电期望槽（严格口径，训练前是 0.0%）
        recall         —— 期望槽放电（允许其他槽一起放电）
        neg_clean_rate —— 负例零放电率
    """
    concepts = list(concepts or CONCEPT_NID.keys())
    if split == "generalization":
        pos = [(t, c) for t, c in GENERALIZATION_SET if c in concepts]
    else:
        pos, _ = build_dataset()
        pos = [(t, c) for t, c in pos if c in concepts]
    _, neg = build_dataset()

    per = {c: {"total": 0, "hit": 0, "clean": 0} for c in concepts}
    mixed = zero = 0
    for text, target in pos:
        enc = mp.encode(text, PERCEPTION_STRENGTH)
        if not enc:
            continue
        before = _snapshot_fire(snn, [CONCEPT_NID[c] for c in concepts])
        _run(snn, enc)
        fired = _fired_concepts(snn, before, concepts)
        per[target]["total"] += 1
        if target in fired:
            per[target]["hit"] += 1
            if len(fired) == 1:
                per[target]["clean"] += 1
        if len(fired) > 1:
            mixed += 1
        elif not fired:
            zero += 1

    total = sum(v["total"] for v in per.values()) or 1
    hits = sum(v["hit"] for v in per.values())
    clean = sum(v["clean"] for v in per.values())

    neg_fired = 0
    for text in neg:
        enc = mp.encode(text, PERCEPTION_STRENGTH)
        if not enc:
            continue          # 非算式不注入，自然不会放电
        before = _snapshot_fire(snn, [CONCEPT_NID[c] for c in concepts])
        _run(snn, enc)
        if _fired_concepts(snn, before, concepts):
            neg_fired += 1

    return {
        "split": split,
        "total": total,
        "recall": round(hits / total, 4),
        "clean_accuracy": round(clean / total, 4),
        "mixed": mixed,
        "no_fire": zero,
        "per_concept": per,
        "neg_total": len(neg),
        "neg_fired": neg_fired,
        "neg_clean_rate": round(1 - neg_fired / len(neg), 4) if neg else 1.0,
    }


def op_weights(snn) -> Dict[str, float]:
    """导出 运算符→概念 的当前权重（用于观察学到的映射）。"""
    out: Dict[str, float] = {}
    for c, op in OP_OF_CONCEPT.items():
        nid = mp.OP_BASE + mp.OP_INDEX[op]
        conn = snn.out_edges.get(nid, {}).get(CONCEPT_NID[c])
        out[f"{op}->{c}"] = round(conn.weight, 4) if conn else 0.0
    return out
