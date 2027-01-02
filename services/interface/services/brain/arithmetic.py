"""services/brain/arithmetic.py — 通用算术求值器（结构化逻辑执行器）

SNN 识别「这是算术题」意图（概念层 arithmetic/math_*），本模块执行**精确计算**。
数学是通用结构化逻辑，与报销/审批等单个业务实例无关（用户 2026-12-09）。

分层原则：
- SNN：识别意图（「3加5等于几」→ arithmetic 概念），不做数值运算（脉冲网络精度不够）
- 本模块：执行精确计算（通用逻辑执行器），返回计算结果文本

安全：白名单运算符（+ - * / // % **）、正则提取数字、拒绝字母/危险字符。
支持中文运算符（加/减/乘/除/乘以/除以/平方根/开方）与标准符号（+ - * / % ^）。
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

# 白名单运算符（拒绝 eval 注入）
_ALLOWED_OPS = set("+-*/%^().0123456789 <>=")  # 含比较符 < > =（== != >= <= 由组合）

# 中文运算符 → 标准符号映射（需在数字间替换）
_CN_OP_PATTERNS = [
    (r"加上", "+"),
    (r"减去", "-"),
    (r"乘以", "*"),
    (r"除以", "/"),
    (r"乘", "*"),
    (r"除", "/"),
    (r"加", "+"),
    (r"减", "-"),
]

# 比较运算符：中文词 → 标准符号（顺序关键：长词优先，如「大于等于」先于「大于」）
_CN_CMP_PATTERNS = [
    (r"大于等于|不小于|至少", ">="),
    (r"小于等于|不大于|至多", "<="),
    (r"不等于|不是", "!="),
    (r"大于|超过|高于", ">"),
    (r"小于|低于|少于", "<"),
    (r"等于|相同于|是", "=="),
]

# 标准符号比较（含符号写法 3>2 / 3>=2 等）
_STD_CMP_OPS = ("<=", ">=", "!=", "==", ">", "<")


def normalize_expr(text: str) -> str:
    """中文算式 → 标准表达式（仅替换运算符，不 eval）。"""
    expr = (text or "").lower()
    # 先剥离算式外的中文尾缀/前缀（等于几/多少/是多少 等），只留数字+运算符
    # 「3加5等于几」→「3+5」；「帮我算一下 15+27」→「15+27」
    for pat, repl in _CN_OP_PATTERNS:
        expr = re.sub(rf"(?<=\d)\s*{pat}\s*(?=\d)", repl, expr)
    # 「4和5加起来」「2和3的和」「10与20相加」：和/与/跟 连接两个数 → 加法。
    # 必须先于通用清理做：否则「和」会被当噪音删掉，4 和 5 被粘成 45
    # （2026-12-27 实测：「4和5加起来等于几」→ 45，用户指正「答案是错的」）。
    # 仅在存在加法线索词时才把 和/与 当运算符，避免误伤「3和5哪个大」。
    if re.search(r"相加|加起来|的和|之和|一共|总共|合计|求和|加总", expr):
        expr = re.sub(r"(?<=\d)\s*(?:和|与|跟|同)\s*(?=\d)", "+", expr)
        expr = re.sub(r"加起来|相加|的和|之和|一共|总共|合计|求和|加总", "", expr)
    # 移除算式后的中文尾缀（等于几/多少/是多少/等于多少 等）
    expr = re.sub(r"(等于多少|等于几|是多少|是多少呀|多少|几|吗|呢|呀|吧|的)\s*$", "", expr)
    # 移除算式前的引导词（帮我算一下/算一下/计算/请问 等）
    expr = re.sub(r"^(帮我|请|麻烦|帮|算一下|计算一下|算|计算|请问|我想知道|那|那么)\s*", "", expr)
    # 平方根/开方：sqrt(n)
    if re.search(r"平方根|开方|sqrt|根号", expr):
        m = re.search(r"(\d+(?:\.\d+)?)", expr)
        if m:
            return f"sqrt({m.group(1)})"
    # 清理残留非数字/运算符/比较字符
    expr = re.sub(r"[^0-9+\-*/%^().<>=\\s]", "", expr)
    return expr.strip()


def safe_eval(expr: str) -> Optional[float]:
    """安全求值：仅数字 + 白名单运算符，返回 float 或 None。"""
    # 校验字符白名单
    if not expr or not all(c in _ALLOWED_OPS for c in expr):
        return None
    # 只允许数字和运算符（用正则确保无字母/标识符注入）
    if re.search(r"[a-zA-Z_]", expr):
        return None
    # `^` 在 Python 里是异或（2^8=10），数学语义是乘方 → 先转 `**`。
    # 2026-12-27 实测「2^8」返回 10，属静默错值。
    expr = expr.replace("^", "**")
    try:
        # 用 eval 但受限：白名单字符已校验，无下划线/字母注入
        result = eval(expr, {"__builtins__": {}}, {})
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            return float(result)
        return None
    except Exception:
        return None


def is_arithmetic(text: str) -> bool:
    """是否为算术/比较题（有数字 + 运算符/算式句式）。与 SNN 概念层判据一致。"""
    if not text:
        return False
    t = text.lower()
    nums = re.findall(r"\d+(?:\.\d+)?", t)
    ops = [op for op in ("+", "-", "*", "/", "×", "÷", "^", "%", "加", "减", "乘", "除",
                         "乘以", "除以", "平方根", "开方", "sqrt", "根号",
                         ">", "<", "=", "大于", "小于", "等于", "超过", "低于",
                         "相加", "加起来", "之和", "的和", "求和")
           if op in t]
    # 「3和5一共是多少」「4与4合计多少」（2027-01-02 §8.21）：数-和/与/跟/同-数
    # + 加法线索词 → 加法（与 normalize_expr 的线索词规则同一口径）。要求「和」
    # 两侧都是数字，避免把「我和同事一共 3 人」这类业务句判成算术题。
    if (not ops and re.search(r"\d\s*(?:和|与|跟|同)\s*\d", t)
            and re.search(r"相加|加起来|的和|之和|一共|总共|合计|求和|加总", t)):
        ops.append("和")
    return bool(nums) and bool(ops)


def solve_compare(text: str) -> Optional[Tuple[str, bool]]:
    """解析比较题（如「3大于2吗」「5小于8」），返回 (cmp_op, 是否成立) 或 None。

    不走 eval（比较是布尔判断，手动解析更安全）：提取左右两侧数值 + 比较运算符。
    若含算术运算符（加/减/乘/除/平方根），是算术题非比较题，返回 None（走 solve 算术路径）。
    """
    t = (text or "").lower()
    # 含算术运算符 → 不是纯比较题（如「3加5等于几」的「加」是算术）
    if re.search(r"加|减|乘|除|平方根|开方|sqrt|根号|[+*/%^]", t):
        return None
    # 「3和5一共是多少」（2027-01-02 §8.21）：数-和/与/跟/同-数 + 加法线索词
    # → 是加法题不是比较题（否则「是多少」的「是」会被当比较词 → 等于不成立）。
    if (re.search(r"\d\s*(?:和|与|跟|同)\s*\d", t)
            and re.search(r"相加|加起来|的和|之和|一共|总共|合计|求和|加总", t)):
        return None
    # 中文比较词 → 标准符号
    cmp_op = None
    for pat, repl in _CN_CMP_PATTERNS:
        m = re.search(pat, t)
        if m:
            cmp_op = repl
            t = t[:m.start()] + " " + t[m.end():]  # 移除比较词，留左右两侧
            break
    # 标准符号比较（3>2 / 3>=2 等）
    if cmp_op is None:
        for op in _STD_CMP_OPS:
            if op in t:
                cmp_op = op
                t = t.replace(op, " ")
                break
    if cmp_op is None:
        return None
    # 提取左右两侧数值
    nums = re.findall(r"\d+(?:\.\d+)?", t)
    if len(nums) < 2:
        return None
    left, right = float(nums[0]), float(nums[1])
    if cmp_op == ">":
        ok = left > right
    elif cmp_op == "<":
        ok = left < right
    elif cmp_op == ">=":
        ok = left >= right
    elif cmp_op == "<=":
        ok = left <= right
    elif cmp_op == "==":
        ok = left == right
    elif cmp_op == "!=":
        ok = left != right
    else:
        return None
    return (cmp_op, ok)


def solve(text: str) -> Tuple[bool, str]:
    """解析并计算算术题/比较题。

    Returns:
        (ok, result_text)：ok=True 且 result_text 为计算结果；
        ok=False 且 result_text 为错误说明。
    """
    if not is_arithmetic(text):
        return False, "这不是算术题"
    # 比较题优先（布尔判断，非算术运算）
    cmp_result = solve_compare(text)
    if cmp_result is not None:
        cmp_op, ok = cmp_result
        # 中文友好结果
        cmp_desc = {">": "大于", "<": "小于", ">=": "大于等于",
                    "<=": "小于等于", "==": "等于", "!=": "不等于"}.get(cmp_op, cmp_op)
        return True, f"{cmp_desc}成立" if ok else f"{cmp_desc}不成立"
    expr = normalize_expr(text)
    # 平方根特殊处理
    if expr.startswith("sqrt("):
        m = re.search(r"sqrt\((\d+(?:\.\d+)?)\)", expr)
        if m:
            v = float(m.group(1))
            if v < 0:
                return False, "负数不能开平方根"
            return True, f"{v ** 0.5:.6g}"
    val = safe_eval(expr)
    if val is None:
        return False, "算式无法计算"
    # 整数显示不带小数，浮点保留合理精度
    if val == int(val):
        return True, str(int(val))
    return True, f"{val:.6g}"
