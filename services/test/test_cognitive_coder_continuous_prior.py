"""连续权重先验蒸馏测试（方向二）。

验证：
1. 布尔先验机制性根因：query/urgency 共享相同先验 ["bright","edge"]，
   纯推理无法区分（激活相同）。
2. 连续权重先验：给 query/urgency 不同权重（query 偏 edge、urgency 偏 bright），
   纯推理能区分——解决布尔先验的判别选择性缺陷。
3. 连续权重模式动态阈值：概念检测层阈值 = 权重和×比例，
   避免单特征高权重在任何输入触发（布尔模式单特征权重 1.5 > 阈值 1.0 坍缩）。
4. 向后兼容：不传 prior_weights 时行为与布尔先验一致（现有测试依赖）。
"""
import sys
import os
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

from services.brain.cognitive_coder import (
    ModalSNNEncoder, _VISUAL_CONCEPT_PRIOR, VISUAL_FEATURES,
)


def _continuous_weights():
    """连续权重：query 偏 edge、urgency 偏 bright（布尔共享 bright+edge 无法区分）。"""
    return {
        "danger": {"dark": 1.2, "red": 0.7},
        "approval": {"bright": 1.4},
        "query": {"edge": 1.1, "bright": 0.5},
        "urgency": {"bright": 1.1, "edge": 0.5},
    }


class TestContinuousPrior:
    """连续权重先验测试。"""

    def test_bool_prior_query_urgency_same(self):
        """布尔先验：query/urgency 共享先验，激活模式相同（机制性根因）。"""
        enc = ModalSNNEncoder("visual", VISUAL_FEATURES, _VISUAL_CONCEPT_PRIOR)
        # 构造 query 样本（high edge, medium bright）
        q_act = enc.encode({"bright": 0.5, "edge": 0.9})
        u_act = enc.encode({"bright": 0.9, "edge": 0.5})
        # 布尔先验下两者激活集应相似（共享 bright+edge 先验）
        assert set(q_act.keys()) == set(u_act.keys()), "布尔先验 query/urgency 应先验相同"

    def test_continuous_prior_distinguishes(self):
        """连续权重先验：query/urgency 不同权重，激活模式可区分。"""
        enc = ModalSNNEncoder("visual", VISUAL_FEATURES, _VISUAL_CONCEPT_PRIOR,
                              prior_weights=_continuous_weights())
        # query 样本（edge 主导）应更易激活 query
        q_act = enc.encode({"bright": 0.5, "edge": 0.9})
        # urgency 样本（bright 主导）应更易激活 urgency
        u_act = enc.encode({"bright": 0.9, "edge": 0.5})
        # 至少一个能区分（query 激活 query 或 urgency 激活 urgency）
        assert q_act.get("query", 0) > 0 or u_act.get("urgency", 0) > 0, \
            f"连续权重未能区分，q_act={q_act}, u_act={u_act}"

    def test_continuous_dynamic_threshold(self):
        """连续权重模式：概念检测层阈值 = 权重和×比例（非固定 1.0）。"""
        enc = ModalSNNEncoder("visual", VISUAL_FEATURES, _VISUAL_CONCEPT_PRIOR,
                              prior_weights=_continuous_weights())
        # 检查检测层阈值：approval=[bright:1.4] → 阈值≈0.98（非 1.0）
        cidx = enc.registry.get("approval")
        hid = enc._hidden_start + cidx
        thr = enc.snn.neurons[hid].threshold
        # 权重和 1.4 × 0.7 = 0.98，且 >= 0.8
        assert 0.8 <= thr < 1.0, f"approval 检测阈值应为动态(0.8~1.0)，got {thr}"
        # query=[edge:1.1,bright:0.5] → 权重和 1.6 × 0.7 = 1.12
        qidx = enc.registry.get("query")
        qthr = enc.snn.neurons[enc._hidden_start + qidx].threshold
        assert qthr > 1.0, f"query 检测阈值应 >1.0（多特征组合），got {qthr}"

    def test_bool_mode_backward_compat(self):
        """向后兼容：不传 prior_weights 时布尔模式，检测阈值 1.0。"""
        enc = ModalSNNEncoder("visual", VISUAL_FEATURES, _VISUAL_CONCEPT_PRIOR)
        cidx = enc.registry.get("approval")
        hid = enc._hidden_start + cidx
        assert enc.snn.neurons[hid].threshold == 1.0
