"""SNN 文本业务语义拦截测试（用户 2026-12-08 指令）。

背景：SNN 尚无文字概念表征（lexeme 通路是语块/字符生成，非语义理解），
报销/风险/查询等具体业务语义不应由 SNN 硬答。SNN 只保留纯聊天（chitchat），
其余文本（含无概念命中的任意自然语言）显式声明 out_of_scope（declared_dead_zone），
交由 rule/LLM/semantic 脑区承接。

验证：
1. _text_is_snn_business_scope 纯函数判定
2. reason() 对业务文本返回 scope=declared_dead_zone 且 result=None
3. reason() 对纯聊天文本不拦截（返回正常结果）
"""
import sys
import asyncio
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn_region import SNNRegion, _text_is_snn_business_scope  # noqa: E402
from models.brain import NeuralSignal  # noqa: E402


@pytest.fixture
def region(tmp_path):
    """隔离的 SNNRegion（临时网络文件，不污染生产）。"""
    save = str(tmp_path / "test_scope_network.json")
    return SNNRegion(save_path=save)


def _text_signal(text: str) -> NeuralSignal:
    return NeuralSignal(type="text", modality="text", payload={"text": text}, urgency=50)


# ── 纯函数判定 ──────────────────────────────────────────────

def test_business_scope_pure_chat():
    """纯聊天留 SNN"""
    for t in ["你好", "谢谢", "在吗", "好的", "哈哈"]:
        assert not _text_is_snn_business_scope(t), f"{t!r} 不应为业务范畴"


def test_business_scope_specific_business():
    """具体业务语义拦下"""
    for t in ["帮我审批500元报销", "这个项目有风险吗", "汇报一下今天的进度",
              "这钱能报吗", "苹果好吃吗", "今天天气怎么样"]:
        assert _text_is_snn_business_scope(t), f"{t!r} 应为业务范畴"


def test_business_scope_unknown_text():
    """无概念命中的任意自然语言也拦下（防 SNN 硬答'什么'）"""
    assert _text_is_snn_business_scope("随便说点什么没有关键词的句子")
    # 空文本：无业务语义，不拦（合法边界）
    assert not _text_is_snn_business_scope("")


# ── reason() 路径 ───────────────────────────────────────────

def test_reason_business_text_declared_dead_zone(region):
    """业务文本 → scope=declared_dead_zone, result=None"""
    sig = _text_signal("帮我审批500元报销")
    r = asyncio.run(region.reason(sig, {}))
    assert r.ok
    assert r.result is None
    assert r.context["scope"] == "declared_dead_zone"
    assert r.context.get("text_business") is True


def test_reason_risk_text_declared_dead_zone(region):
    """风险文本 → scope=declared_dead_zone"""
    sig = _text_signal("这个项目有风险吗")
    r = asyncio.run(region.reason(sig, {}))
    assert r.ok
    assert r.result is None
    assert r.context["scope"] == "declared_dead_zone"


def test_reason_chat_text_not_intercepted(region):
    """纯聊天文本不被拦截（SNN 正常处理）"""
    sig = _text_signal("你好")
    r = asyncio.run(region.reason(sig, {}))
    assert r.ok
    # 纯聊天可能产生结果（chat），也可能因网络未训练而 out_of_scope
    # 但绝不能是 declared_dead_zone（业务拦截）
    if r.context:
        assert r.context.get("scope") != "declared_dead_zone"


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    for t in tests:
        try:
            if hasattr(t, "__wrapped__"):
                continue
            # pytest fixture 函数跳过
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
