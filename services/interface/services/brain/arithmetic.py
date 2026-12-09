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
_ALLOWED_OPS = set("+-*/%^().0123456789 ")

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


def normalize_expr(text: str) -> str:
    """中文算式 → 标准表达式（仅替换运算符，不 eval）。"""
    expr = (text or "").lower()
    # 先剥离算式外的中文尾缀/前缀（等于几/多少/是多少 等），只留数字+运算符
    # 「3加5等于几」→「3+5」；「帮我算一下 15+27」→「15+27」
    for pat, repl in _CN_OP_PATTERNS:
        expr = re.sub(rf"(?<=\d)\s*{pat}\s*(?=\d)", repl, expr)
    # 移除算式后的中文尾缀（等于几/多少/是多少/等于多少 等）
    expr = re.sub(r"(等于多少|等于几|是多少|是多少呀|多少|几|吗|呢|呀|吧|的)\s*$", "", expr)
    # 移除算式前的引导词（帮我算一下/算一下/计算/请问 等）
    expr = re.sub(r"^(帮我|请|麻烦|帮|算一下|计算一下|算|计算|请问|我想知道|那|那么)\s*", "", expr)
    # 平方根/开方：sqrt(n)
    if re.search(r"平方根|开方|sqrt|根号", expr):
        m = re.search(r"(\d+(?:\.\d+)?)", expr)
        if m:
            return f"sqrt({m.group(1)})"
    # 清理残留非数字/运算符字符
    expr = re.sub(r"[^0-9+\-*/%^().\\s]", "", expr)
    return expr.strip()


def safe_eval(expr: str) -> Optional[float]:
    """安全求值：仅数字 + 白名单运算符，返回 float 或 None。"""
    # 校验字符白名单
    if not expr or not all(c in _ALLOWED_OPS for c in expr):
        return None
    # 只允许数字和运算符（用正则确保无字母/标识符注入）
    if re.search(r"[a-zA-Z_]", expr):
        return None
    try:
        # 用 eval 但受限：白名单字符已校验，无下划线/字母注入
        result = eval(expr, {"__builtins__": {}}, {})
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            return float(result)
        return None
    except Exception:
        return None


def is_arithmetic(text: str) -> bool:
    """是否为算术题（有数字 + 运算符/算式句式）。与 SNN 概念层判据一致。"""
    if not text:
        return False
    t = text.lower()
    nums = re.findall(r"\d+(?:\.\d+)?", t)
    ops = [op for op in ("+", "-", "*", "/", "×", "÷", "加", "减", "乘", "除",
                         "乘以", "除以", "平方根", "开方", "sqrt", "根号")
           if op in t]
    return bool(nums) and bool(ops)


def solve(text: str) -> Tuple[bool, str]:
    """解析并计算算术题。

    Returns:
        (ok, result_text)：ok=True 且 result_text 为计算结果；
        ok=False 且 result_text 为错误说明。
    """
    if not is_arithmetic(text):
        return False, "这不是算术题"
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
