"""services/brain/test_math_logic.py — 数学感知与训练回路测试

覆盖三条必须守住的性质：
    1. 感知层不做语义标注（只把字符转放电，不判对错）
    2. 数字必须经饱和中继（否则多位数会加性汇聚、五个概念同时放电）
    3. 运算符→概念的选择性必须是学来的（从亚阈值起步），不是硬编码

第 3 条是核心：如果一开始就 w≥阈值，网络只是查表，等于 R2 式的记忆。
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from services.brain import math_perception as mp          # noqa: E402
from services.brain import math_trainer as mt            # noqa: E402


# ── 感知层 ───────────────────────────────────────────────

class TestPerception:
    def test_digit_pattern_is_distributed_not_one_hot(self):
        """数字编码必须是分布式的：每个数字激活多位，且相邻数字共享位。"""
        p5 = set(mp.digit_pattern(5))
        p6 = set(mp.digit_pattern(6))
        assert len(p5) > 1, "分布式编码应激活多位"
        assert len(p5 & p6) > 0, "相邻数字必须共享位，否则无法内插泛化"
        assert p5 != p6, "不同数字不能编码相同"

    def test_digit_patterns_stay_inside_digit_ring(self):
        """所有数字槽必须落在数字环内，不能越界到运算符区。

        注意：数字不占「各自独占的位段」，而是共享一个 13 位的环——
        相邻数字必须重叠，否则相近数量无法内插。越界检查只针对
        「数字环整体」的边界。
        """
        lo, hi = mp.MATH_BASE, mp.MATH_BASE + mp.DIGIT_BITS
        assert hi == mp.OP_BASE, "数字环之后必须紧接运算符区"
        for d in range(10):
            for nid in mp.digit_pattern(d):
                assert lo <= nid < hi, f"数字 {d} 的槽 {nid} 越出数字环"

    def test_encode_returns_empty_for_non_expression(self):
        for text in ("你好", "今天天气不错", "帮我查订单", ""):
            assert mp.encode(text) == {}, f"非算式 {text!r} 不应产生注入"

    def test_encode_expression_produces_slots(self):
        enc = mp.encode("3加5等于几")
        assert enc, "算式必须产生注入槽"
        assert mp.EXPR_MARKER in enc
        assert mp.OP_BASE + mp.OP_INDEX["+"] in enc

    def test_expected_concept_covers_all_operators(self):
        cases = {
            "3加5": "math_add", "9减2": "math_sub", "4乘6": "math_mul",
            "8除以2": "math_div", "16的平方根": "math_sqrt",
        }
        for text, want in cases.items():
            assert mp.expected_concept(text) == want

    def test_equality_word_not_treated_as_comparison(self):
        """「等于几」是提问词，不是比较运算——否则算式被污染成双模式。"""
        parsed = mp.parse_expression("3加5等于几")
        assert parsed["ops"] == ["+"], f"期望只有加法，实得 {parsed['ops']}"

    def test_slot_ranges_exclude_relay(self):
        """饱和中继不是 INPUT 槽，不能落在 slot_ranges 里被初始化成 INPUT。"""
        for lo, hi in mp.slot_ranges().values():
            assert not (lo <= mp.NUMERIC_RELAY < hi), "中继槽不应被当作 INPUT 槽"


# ── 训练器接线 ───────────────────────────────────────────

class TestWiring:
    def test_op_edges_start_subthreshold(self):
        """运算符→概念 必须从亚阈值起步，选择性才能是学来的。"""
        assert mt.OP_INIT_WEIGHT < 1.0, "起步权重必须在阈值之下，否则是查表"

    def test_relay_threshold_is_at_least_one(self):
        """中继阈值过低会让单个数字就点燃，失去饱和语义。"""
        assert mp.NUMERIC_RELAY_THRESHOLD >= 1.0

    def test_digit_relay_product_below_threshold(self):
        """单个数字槽经中继不应单独点燃——需要多个数字共同驱动。"""
        assert mp.DIGIT_TO_RELAY < mp.NUMERIC_RELAY_THRESHOLD

    def test_relay_output_below_concept_threshold(self):
        """中继到概念的固定贡献必须低于概念阈值，概念由运算符决定。"""
        assert mp.RELAY_TO_CONCEPT < 1.0, "中继不能单靠自己点燃概念槽"


# ── 隔离小网上的端到端 ───────────────────────────────────

@pytest.fixture(scope="module")
def small_net():
    """隔离小网：只有感知槽 + 中继 + 5 个概念槽，无背景噪声。"""
    from services.brain.snn import SNN, NeuronType

    net = SNN(mp.SLOT_END + 1)
    for lo, hi in mp.slot_ranges().values():
        for nid in range(lo, hi):
            net.add_neuron(nid, NeuronType.INPUT, threshold=0.5)
    net.add_neuron(mp.NUMERIC_RELAY, NeuronType.EXCITATORY,
                   threshold=mp.NUMERIC_RELAY_THRESHOLD)
    for nid in mt.CONCEPT_NID.values():
        net.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.0)
    mt._ensure_paths(net, list(mt.CONCEPT_NID))
    return net


def _fired(net, text):
    enc = mp.encode(text, mt.PERCEPTION_STRENGTH)
    if not enc:
        return None
    before = mt._snapshot_fire(net, list(mt.CONCEPT_NID.values()))
    mt._run(net, enc)
    return mt._fired_concepts(net, before, list(mt.CONCEPT_NID))


class TestIsolatedEndToEnd:
    def test_untrained_is_not_selective(self, small_net):
        """训练前网络不应能区分运算符——这是回路存在的理由。"""
        fired = _fired(small_net, "3加5等于几")
        assert fired != {"math_add"}, "未训练就正确意味着硬编码，不是学习"

    def test_multi_digit_does_not_flood_all_concepts(self, small_net):
        """多位数长算式不能因数字加性汇聚而点燃全部概念。

        这是饱和中继存在的直接理由：修前「1234加5678」40 个数字槽
        线性累加后五个概念全放电。
        """
        fired = _fired(small_net, "1234加5678等于几")
        assert len(fired) <= 1, f"长算式点燃了 {sorted(fired)}，数字发生了加性汇聚"

    def test_negative_input_produces_no_injection(self, small_net):
        assert mp.encode("今天天气不错") == {}


class TestTrainingLearning:
    def test_operator_weights_increase_after_training(self):
        """训练后运算符→目标概念 的权重必须上升（选择性是学来的）。"""
        from services.brain.snn import SNN, NeuronType

        net = SNN(mp.SLOT_END + 1)
        for lo, hi in mp.slot_ranges().values():
            for nid in range(lo, hi):
                net.add_neuron(nid, NeuronType.INPUT, threshold=0.5)
        net.add_neuron(mp.NUMERIC_RELAY, NeuronType.EXCITATORY,
                       threshold=mp.NUMERIC_RELAY_THRESHOLD)
        for nid in mt.CONCEPT_NID.values():
            net.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.0)
        mt._ensure_paths(net, list(mt.CONCEPT_NID))

        before = mt.op_weights(net)
        for _ in range(3):
            for text, tgt in mt.build_dataset()[0][:8]:
                mt._train_step(net, text, tgt, mt.DEFAULT_ETA,
                               list(mt.CONCEPT_NID))
        after = mt.op_weights(net)
        assert after["+->math_add"] > before["+->math_add"], "加法权重未上升"

    def test_training_does_not_cross_wire_concepts(self):
        """训练加法不应把减法权重推上去——各运算符独立。"""
        from services.brain.snn import SNN, NeuronType

        net = SNN(mp.SLOT_END + 1)
        for lo, hi in mp.slot_ranges().values():
            for nid in range(lo, hi):
                net.add_neuron(nid, NeuronType.INPUT, threshold=0.5)
        net.add_neuron(mp.NUMERIC_RELAY, NeuronType.EXCITATORY,
                       threshold=mp.NUMERIC_RELAY_THRESHOLD)
        for nid in mt.CONCEPT_NID.values():
            net.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.0)
        mt._ensure_paths(net, list(mt.CONCEPT_NID))

        for _ in range(3):
            mt._train_step(net, "3加5等于几", "math_add", mt.DEFAULT_ETA,
                           list(mt.CONCEPT_NID))
        w = mt.op_weights(net)
        assert w["+->math_add"] > w["-->math_sub"], "加法训练污染了减法通路"


class TestDataset:
    def test_dataset_has_external_truth(self):
        """真值来自算式本身，不需要任何业务标注。"""
        pos, neg = mt.build_dataset()
        assert len(pos) == 332
        assert len(neg) == 8
        for text, concept in pos:
            assert mp.expected_concept(text) == concept, f"{text} 真值不一致"

    def test_generalization_set_absent_from_training(self):
        """泛化集必须全部不在训练集里，否则测的是记忆。"""
        train_texts = {t for t, _ in mt.build_dataset()[0]}
        for text, _ in mt.GENERALIZATION_SET:
            assert text not in train_texts, f"{text} 出现在训练集，泛化检验无效"
