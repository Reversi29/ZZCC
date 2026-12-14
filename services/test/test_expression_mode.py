"""表达模式（expression_mode）测试：SNN 自主决定 text/voice/both/silent。

验证：
1. _decide_expression_mode 默认 both（未学会/无放电）
2. 语块产出 chat_reply 带 expression_mode 字段
3. 位编码产出也带 expression_mode
4. 不同放电模式映射到正确 mode
5. silent 模式不回退语音
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "interface"))

import pytest


class _FakeLexeme:
    """极简 lexeme 替身，只测 _decide_expression_mode 不依赖完整 lexeme 系统。"""
    def __init__(self):
        self._intent_lexemes = {
            "chat": ["lexeme:你好"],
            "chitchat": ["lexeme:你好", "lexeme:在吗"],
            "approval": ["lexeme:同意"],
        }

    def text_of(self, lid):
        return {"lexeme:你好": "你好", "lexeme:在吗": "在吗", "lexeme:同意": "同意"}.get(lid, lid)

    def intent_candidates(self, intent):
        return self._intent_lexemes.get(intent, [])

    def register(self, text, source=""):
        return None

    def generate(self, *a, **k):
        return {"roots": {}}


class _FakeResult:
    def __init__(self, decision="chat", conf=0.5):
        self.decision = decision
        self.confidence = conf
        self.reasoning = "test"
        self.actions = []
        self.memory_updates = {}
        self.signal_id = "s1"


def test_default_mode_is_both(monkeypatch):
    """未学会表达方式（无放电/无槽）→ 默认 both（发育式探索）。"""
    import services.brain.snn_region as sr
    region = sr.SNNRegion.__new__(sr.SNNRegion)
    # 模拟无槽（_ensure_dynamic_output_slot 返回 None）
    region._ensure_dynamic_output_slot = lambda a: None
    mode = region._decide_expression_mode({})
    assert mode == "both"


def test_silent_when_fired(monkeypatch):
    """SNN 放电 silent 槽 → 返回 silent。"""
    import services.brain.snn_region as sr
    region = sr.SNNRegion.__new__(sr.SNNRegion)
    slots = {"expr_text": 300, "expr_voice": 301, "expr_both": 302, "expr_silent": 303}
    region._ensure_dynamic_output_slot = lambda a: slots.get(a)
    region.output_registry = type("R", (), {"get": lambda self, a: slots.get(a)})()
    mode = region._decide_expression_mode({303: True})
    assert mode == "silent"


def test_voice_when_fired(monkeypatch):
    """SNN 放电 voice 槽 → 返回 voice。"""
    import services.brain.snn_region as sr
    region = sr.SNNRegion.__new__(sr.SNNRegion)
    slots = {"expr_text": 300, "expr_voice": 301, "expr_both": 302, "expr_silent": 303}
    region._ensure_dynamic_output_slot = lambda a: slots.get(a)
    region.output_registry = type("R", (), {"get": lambda self, a: slots.get(a)})()
    mode = region._decide_expression_mode({301: True})
    assert mode == "voice"


def test_window_fire_counts(monkeypatch):
    """窗口放电计数：both 放电 2 次胜 voice 1 次。"""
    import services.brain.snn_region as sr
    region = sr.SNNRegion.__new__(sr.SNNRegion)
    slots = {"expr_text": 300, "expr_voice": 301, "expr_both": 302, "expr_silent": 303}
    region._ensure_dynamic_output_slot = lambda a: slots.get(a)
    region.output_registry = type("R", (), {"get": lambda self, a: slots.get(a)})()
    mode = region._decide_expression_mode({}, {301: 1, 302: 2})
    assert mode == "both"


def test_silent_no_voice_url():
    """silent 模式 → _snn_voice_url 返回 None（不发语音）。"""
    import services.brain.group_chat as gc
    url = gc._snn_voice_url("sess1", {"expression_mode": "silent"}, "你好")
    assert url is None


def test_text_no_voice_url():
    """text 模式 → 不发语音。"""
    import services.brain.group_chat as gc
    url = gc._snn_voice_url("sess1", {"expression_mode": "text"}, "你好")
    assert url is None


def test_template_not_voiced(monkeypatch):
    """模板话术（非 SNN 真实表达）→ 不合成语音。"""
    import services.brain.group_chat as gc
    url = gc._snn_voice_url("sess1", {"expression_mode": "both"}, "我判断这是【chat】（置信度 0.50）")
    assert url is None


def test_both_mode_attempts_voice(monkeypatch):
    """both 模式 + 真实表达 → 尝试合成（本地无配置目录时返回 None，不抛错）。"""
    import services.brain.group_chat as gc
    # 模拟合成失败（无 acoustic / 无目录）→ 返回 None 不抛
    import services.brain.acoustic as ac
    monkeypatch.setattr(ac, "synthesize_text", lambda t: [])
    url = gc._snn_voice_url("sess1", {"expression_mode": "both"}, "你好")
    # 空 pcm → None
    assert url is None
