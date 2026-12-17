"""test_chitchat_subconcepts.py — chitchat 细粒度子概念（缺口 3）。

验证：
1. greeting/thanks/farewell 子概念正确提取
2. chitchat 保留（业务拦截放行依赖）
3. 子概念在 _TEXT_SNN_HANDLED_CONCEPTS（不误拦截）
4. 业务语义不受影响（报销/天气仍业务，无子概念）
"""
import os
import sys
import unittest

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "interface")))

from services.brain.cognitive_coder import _text_to_concepts  # noqa: E402


class TestChitchatSubconcepts(unittest.TestCase):
    def test_greeting(self):
        c = _text_to_concepts("你好呀")
        self.assertEqual(c.get("greeting"), 0.8)
        self.assertEqual(c.get("chitchat"), 0.7)  # 保留

    def test_thanks(self):
        c = _text_to_concepts("谢谢你")
        self.assertEqual(c.get("thanks"), 0.8)
        self.assertEqual(c.get("chitchat"), 0.7)

    def test_farewell(self):
        c = _text_to_concepts("再见")
        self.assertEqual(c.get("farewell"), 0.8)
        self.assertEqual(c.get("chitchat"), 0.7)

    def test_plain_chat_no_subconcept(self):
        """嗯嗯/好的 → chitchat 但无子概念（中性闲聊）。"""
        c = _text_to_concepts("嗯嗯")
        self.assertEqual(c.get("chitchat"), 0.7)
        self.assertNotIn("greeting", c)
        self.assertNotIn("thanks", c)
        self.assertNotIn("farewell", c)

    def test_business_unchanged(self):
        """业务语义不受子概念影响。"""
        c = _text_to_concepts("报销单")
        self.assertEqual(c.get("approval"), 0.75)
        self.assertNotIn("greeting", c)
        self.assertNotIn("chitchat", c)

    def test_handled_concepts_include_subconcepts(self):
        """子概念在 SNN 处理白名单（不误拦截）。"""
        from services.brain.snn_region import _TEXT_SNN_HANDLED_CONCEPTS
        for sub in ("greeting", "thanks", "farewell"):
            self.assertIn(sub, _TEXT_SNN_HANDLED_CONCEPTS)
        # 子概念文本应 SNN 可处理
        from services.brain.snn_region import _text_is_snn_business_scope
        self.assertFalse(_text_is_snn_business_scope("你好呀"))
        self.assertFalse(_text_is_snn_business_scope("谢谢"))
        self.assertFalse(_text_is_snn_business_scope("再见"))


if __name__ == "__main__":
    unittest.main()
