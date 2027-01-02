"""算术求值器回归测试（2026-12-27 用户实测指正「答案是错的」后补）。

三个缺陷：
  1. 「和/与/跟」连接两个数时被当噪音删除 → 数字粘连
     「4和5加起来等于几」→ expr '45' → 返回 45（正确是 9）。
  2. `^` 走 Python 位异或：「2^8」→ 10（正确是 256）。
  3. is_arithmetic 的运算符列表漏项且从未与文本求交集 → 只要含数字就判
     算术题（「我5岁」「我住在7楼」「第3个问题」全被当成算术题）。

运行：
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest interface/services/brain/test_arithmetic.py -q
"""
import pytest

from services.brain.arithmetic import is_arithmetic, normalize_expr, solve


# ── 缺陷 1：中文连接词「和/与/跟」是加法运算符 ──────────────────

@pytest.mark.parametrize("text,expected", [
    ("4和5加起来等于几", "9"),
    ("10和20加起来", "30"),
    ("7和8相加", "15"),
    ("2和3的和", "5"),
    ("4与5之和", "9"),
    ("3跟4相加", "7"),
    ("4和5加起来是多少", "9"),
    # §8.21（2027-01-02）：数-和/与-数 + 加法线索词（一共/总共/合计）→ 加法
    ("3和5一共是多少", "8"),
    ("2和3总共多少", "5"),
    ("4与4合计多少", "8"),
    ("2和3的和是多少", "5"),
])
def test_conjunction_is_addition(text, expected):
    ok, result = solve(text)
    assert ok, f"{text!r} 应可计算"
    assert result == expected, f"{text!r} 应得 {expected}，实得 {result!r}"


def test_conjunction_not_concatenated():
    """回归：曾经返回 '45'（数字被粘成一个数）。"""
    _, result = solve("4和5加起来等于几")
    assert result != "45", "数字被粘连：'4和5' 被当成了 45"
    assert normalize_expr("4和5加起来等于几") == "4+5"


# ── 缺陷 2：`^` 是乘方不是异或 ──────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("2^8", "256"),
    ("2^10", "1024"),
    ("3^3", "27"),
])
def test_caret_is_power(text, expected):
    ok, result = solve(text)
    assert ok, f"{text!r} 应可计算"
    assert result == expected, f"{text!r} 应得 {expected}，实得 {result!r}"


def test_caret_not_xor():
    _, result = solve("2^8")
    assert result != "10", "2^8 走了 Python 异或（=10）"


# ── 缺陷 3：is_arithmetic 不能只看「有数字」 ──────────────────

@pytest.mark.parametrize("text", [
    "我5岁",
    "我住在7楼",
    "第3个问题",
    "明天几点",
    "你好",
    # §8.21：线索词「一共」+ 只有一个数字 / 「和」两侧不是数字 → 不是算术题
    "我和同事一共 3 人",
    "3和5哪个大",
])
def test_non_arithmetic_not_detected(text):
    assert not is_arithmetic(text), f"{text!r} 不是算术题，却被判为算术"


@pytest.mark.parametrize("text", [
    "1+1", "3加5等于几", "10-3", "6乘7", "100减25",
    "10除以2", "2的平方根", "2^8", "15%4", "3大于2吗",
    "4和5加起来等于几",
    "3和5一共是多少", "2和3总共多少", "4与4合计多少",
])
def test_real_arithmetic_detected(text):
    assert is_arithmetic(text), f"{text!r} 是算术题，却未被识别"


# ── 原有能力不能回归 ───────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("1+1", "2"),
    ("3加5等于几", "8"),
    ("10-3", "7"),
    ("6乘7", "42"),
    ("100减25", "75"),
    ("10除以2", "5"),
    ("2的平方根", "1.41421"),
])
def test_basic_arithmetic_unchanged(text, expected):
    ok, result = solve(text)
    assert ok and result == expected, f"{text!r} → ({ok}, {result!r})"
