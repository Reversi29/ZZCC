"""services/brain/math_perception.py — 数字与运算符感知（SNN 的第一个有真值输入通道）

为什么需要这个模块：
    SNN 现有输入编码（snn_region._encode_signal）只做「信号类型 + 紧急度 +
    金额分桶 + 标记槽」，对算式文本产出空概念集（_text_to_concepts("3加5等于几")
    == {}）。实测 math_* 概念槽对 332 条算式干净识别率 0.0%，math_sqrt
    无差别放电 332/332——因为根本没有数字信息进入网络。

设计原则（与项目既有约定一致）：
    - 感知不做语义标注：本模块只把「字符/数量」转成放电，不判断对错、
      不识别「这是加法题」。运算符识别是 SNN 该学的东西，不是这里替它做。
    - 数字用分布式编码而非 one-hot：每个数字激活多个位，共享位承载
      「相近数量」的相似性，网络才能对未见过的数泛化。
    - 位置与内容分离（active_perception_phase1 的原则）：第 i 个操作数
      激活自己的位段，不靠槽位顺序隐式编码。

槽位规划（避开已占用区，见 snn_region 的 v3 分区注释）：
    24000-24129  数字编码（10 个数字 × 13 位分布式）
    24130-24138  运算符（+ - * / √ % ^ =）9 种
    24139        算式存在标记（有数字且有运算符）
    24140-24141  操作数个数（1 个 / 2 个及以上）

诚实边界：
    - 只处理阿拉伯数字与中文运算符/数字，不解析复杂表达式（括号优先级等）
    - 不做计算。计算由 arithmetic.py 的正则引擎负责，本模块只负责「感知」
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

# ── 槽位规划 ──────────────────────────────────────────────
MATH_BASE = 24000          # 数字编码起始
DIGIT_BITS = 13            # 环形分布式编码占用的总位数（所有数字共享这一环）
DIGIT_SPAN = DIGIT_BITS    # 兼容旧名：位段跨度即环长
DIGIT_SLOTS = 10           # 0-9
OP_BASE = MATH_BASE + DIGIT_BITS                 # 24013
OP_ORDER = ("+", "-", "*", "/", "sqrt", "%", "^", "=", "cmp")
OP_INDEX = {op: i for i, op in enumerate(OP_ORDER)}
EXPR_MARKER = OP_BASE + len(OP_ORDER)          # 24139
OPERAND_ONE = EXPR_MARKER + 1                  # 24140
OPERAND_MANY = EXPR_MARKER + 2                 # 24141
NUMERIC_RELAY = OPERAND_MANY + 1               # 24142 数字饱和中继
SLOT_END = NUMERIC_RELAY + 1                   # 24143

# 数字饱和中继（NUMERIC_RELAY）为什么必须存在：
#   数字槽若直连概念槽，多个数字的弱正权会线性累加。实测「1234加5678」
#   激活 40 个数字槽，按 digit_w=0.02 计驱动已达 1.28 > 阈值 1.0，于是
#   五个 math 概念同时放电——这正是本项目记录过的「加性汇聚」缺陷。
#   中继把它变成非线性：阈值 1.0 只由「有没有数字」决定，一旦越过就
#   饱和输出固定量，与数字个数无关。概念槽只从运算符获得选择性。
#   这与 cortical divisive normalization 是同一思路（总量有界）。
NUMERIC_RELAY_THRESHOLD = 1.0
DIGIT_TO_RELAY = 0.25      # 数字槽 → 中继（阈值 1.0，需 ≥4 个数字槽驱动）
# 为什么是 0.25 而不是 0.05：13 位环是数字槽的总数上限，环内任一时刻
# 激活 5-13 个位。0.05×13 = 0.65 < 阈值 1.0 → 中继永远不放电（实测
# 生产网 relay fire_count 恒 0，五个 math 概念因此 0/332）。0.25 使
# 「激活 4 个位即饱和」，而环上最少激活 5 位（单个数字就是 5 位），
# 于是语义仍是「有没有数字」，不随数字个数变化。
RELAY_TO_CONCEPT = 0.12    # 中继 → 概念（固定，不随数字个数增长）

# ── 数字的分布式编码 ─────────────────────────────────────
# 每个数字激活 5 个位（共 13 位），采用「环形高斯」：数字 d 在位置 d*13/10
# 附近激活最强，向两侧衰减。相近的数字共享更多位 → 网络对未见数值有内插能力。
# 这不是 one-hot：7 和 8 的编码有重叠，正如它们在数量上相邻。
_DIGIT_WIDTH = 5
_DIGIT_BITS = DIGIT_BITS


def digit_pattern(d: int) -> List[int]:
    """数字 d(0-9) → 激活的槽 ID 列表（5 个，环形相邻）。

    环形高斯：数字 d 的中心落在环上 d*13/10 处，激活 center..center+4 五个位。
    因为 13 不是 10 的倍数，相邻数字的中心只差 1 位，于是它们的激活区间
    大幅重叠（d 与 d+1 共享 4 位，d 与 d+2 共享 3 位）——相近的数量编码相近，
    网络才能对没见过的数值做内插。这是分布式编码，不是 one-hot。
    """
    d = int(d) % 10
    center = (d * _DIGIT_BITS) // 10
    return [MATH_BASE + ((center + k) % _DIGIT_BITS)
            for k in range(_DIGIT_WIDTH)]


# ── 文本解析 ─────────────────────────────────────────────
_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

_OP_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"平方根|开方|根号|sqrt", "sqrt"),
    (r"乘以|乘", "*"),
    (r"除以|除", "/"),
    (r"加上|加", "+"),
    (r"减去|减", "-"),
    (r"\*|×", "*"),
    (r"/|÷", "/"),
    (r"\+", "+"),
    (r"-", "-"),
    # 注意：「等于」单独出现时是提问词（「3加5等于几」），不是比较运算，
    # 因此这里只收真正的比较语义。否则算式会被污染成 add+cmp 双模式。
    (r"大于等于|小于等于|不等于|大于|小于|超过|低于|至少|至多", "cmp"),
    (r"[%％]", "%"),
    (r"\^", "^"),
    (r"=", "="),
)


def parse_expression(text: str) -> Optional[Dict[str, object]]:
    """从文本提取算式结构。返回 None 表示不是算式。

    返回 {"operands": [int...], "ops": [str...], "raw": str}
    只做提取，不做计算。
    """
    if not text:
        return None
    t = str(text).strip().lower()

    ops: List[str] = []
    for pat, canon in _OP_PATTERNS:
        for _ in re.finditer(pat, t):
            ops.append(canon)
    # 去重保序（「加」与「+」可能同时命中）
    seen = set()
    uniq_ops = []
    for o in ops:
        if o not in seen:
            seen.add(o)
            uniq_ops.append(o)

    operands: List[int] = []
    for m in re.findall(r"\d+(?:\.\d+)?", t):
        try:
            operands.append(int(float(m)))
        except (ValueError, OverflowError):
            continue
    if not operands:
        # 中文数字（仅单位数，避免「一百」这类解析歧义）
        for ch in t:
            if ch in _CN_DIGIT:
                operands.append(_CN_DIGIT[ch])
    if not operands or not uniq_ops:
        return None
    return {"operands": operands, "ops": uniq_ops, "raw": t}


def encode(text: str, strength: float = 1.0) -> Dict[int, float]:
    """算式文本 → {神经元ID: 注入强度}。

    空 dict 表示不是算式（调用方据此跳过注入，不污染网络）。
    """
    parsed = parse_expression(text)
    if parsed is None:
        return {}
    weights: Dict[int, float] = {}

    def _bump(nid: int, v: float) -> None:
        weights[nid] = max(weights.get(nid, 0.0), v)

    # 数字：每个操作数激活自己的分布式位段
    for value in parsed["operands"][:4]:      # 上限 4 个，防超长输入
        for ch in str(value):
            if ch.isdigit():
                for nid in digit_pattern(int(ch)):
                    _bump(nid, strength)

    # 运算符
    for op in parsed["ops"]:
        idx = OP_INDEX.get(op)
        if idx is not None:
            _bump(OP_BASE + idx, strength)

    _bump(EXPR_MARKER, strength)
    if len(parsed["operands"]) == 1:
        _bump(OPERAND_ONE, strength)
    else:
        _bump(OPERAND_MANY, strength)
    return weights


def slot_ranges() -> Dict[str, Tuple[int, int]]:
    """供网络初始化用：需要确保存在的槽区间。"""
    return {
        "digits": (MATH_BASE, OP_BASE),
        "ops": (OP_BASE, EXPR_MARKER),
        "flags": (EXPR_MARKER, NUMERIC_RELAY),
    }


def expected_concept(text: str) -> Optional[str]:
    """真值：算式文本 → 应激活的运算符概念名。

    这是**验收用的外部真值**（来自算式本身），不是给网络的学习信号。
    网络学的是「输入放电模式 → 概念槽放电」，真值只用于打分。
    """
    parsed = parse_expression(text)
    if parsed is None:
        return None
    ops = parsed["ops"]
    if not ops:
        return None
    mapping = {"+": "math_add", "-": "math_sub", "*": "math_mul",
               "/": "math_div", "sqrt": "math_sqrt"}
    return mapping.get(ops[0])
