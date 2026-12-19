"""test_personality_internalization.py — 内化判据真实运行验证

核心问题：网络在高偏置下学习（固化权重），移除偏置后，行为倾向是否仍保留？
保留 = 内化成功。

内化载体：边权重。Hebbian 学习把"倾向"固化到连接权重。偏置影响的是
"能否跨过阈值参与学习"，权重是被学成的结果。移除偏置不影响权重（权重
是网络自身属性），所以"移除偏置后权重仍高" = 内化成功。

关键设计（踩坑修正）：
1. 强制注入无效：inject_pattern(1.5) 远超任何阈值（0.34~1.0），阈值偏置
   不区分激活 → 两组学习结果相同。改用自然激活 + 弱输入 mem=0.4：
   - 高神经质阈值 0.34 < 0.4 → 能激活 → 参与 Hebbian → 学成
   - 中性阈值 0.5 > 0.4 → 不能激活 → 学不到
2. 判据用边权重而非 fire_count：权重是固化的直接载体，不受偏置移除影响，
   直接证明"学习结果固化在网络里"。

实验设计（对比）：
- 实验组：高神经质（阈值 0.34）训练，弱输入 0.4 能激活 → 学成
- 对照组：中性（阈值 0.5）训练，弱输入 0.4 不能激活 → 学不到
- 都移除偏置（阈值回 0.5）
- 对比：0→16 边权重

预期：实验组权重 > 对照组权重（实验组学成固化，对照组没有）。
这直接证明：偏置影响学习结果，结果固化在权重里，移除偏置后仍在。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN
from services.brain.personality_transplant import (
    BigFiveProfile,
    apply_profile_to_snn,
    remove_profile_from_snn,
)

# 弱输入：< 中性阈值 0.5，> 高神经质阈值 0.34
WEAK = 0.4
# 学习目标边：0 → 16（输入层→隐藏兴奋层，已有 0.9 基础权重）
SRC = 0
TGT = 16


def _edge_weight(snn, src: int, tgt: int) -> float:
    conn = snn.out_edges.get(src, {}).get(tgt)
    return float(conn.weight) if conn else 0.0


def _natural_train(snn, steps: int = 30, mem: float = WEAK) -> None:
    """自然激活训练：弱输入让阈值成为瓶颈。"""
    for _ in range(steps):
        snn.neurons[SRC].membrane = mem
        snn.neurons[SRC].is_firing = True
        snn.step()


def _mk_network(neuroticism: float):
    snn = SNN.create_default()
    apply_profile_to_snn(snn, BigFiveProfile(
        openness=0.5, conscientiousness=0.5, extraversion=0.5,
        agreeableness=0.5, neuroticism=neuroticism))
    return snn


class TestInternalizationReal:
    def test_high_neuroticism_learns_weak_input(self):
        """高神经质（阈值 0.34 < 0.4）能激活弱输入 → 学成。"""
        exp = _mk_network(0.9)
        before = _edge_weight(exp, SRC, TGT)
        _natural_train(exp, steps=30)
        after = _edge_weight(exp, SRC, TGT)
        assert after > before, f"高神经质应学成：{before} -> {after}"

    def test_neutral_cannot_learn_weak_input(self):
        """中性（阈值 0.5 > 0.4）不能激活弱输入 → 学不到。"""
        ctrl = _mk_network(0.5)
        before = _edge_weight(ctrl, SRC, TGT)
        _natural_train(ctrl, steps=30)
        after = _edge_weight(ctrl, SRC, TGT)
        assert after == before, f"中性组应学不到：{before} -> {after}"

    def test_internalization_persists_after_removal(self):
        """内化核心：高神经质学成，移除偏置后权重仍高（固化在网络里）。"""
        exp = _mk_network(0.9)
        _natural_train(exp, steps=30)
        learned = _edge_weight(exp, SRC, TGT)
        remove_profile_from_snn(exp)
        after_removal = _edge_weight(exp, SRC, TGT)
        # 权重是网络自身属性，移除偏置不改权重 → 内化保留
        assert abs(after_removal - learned) < 1e-9, (
            f"移除偏置不应改权重：{learned} vs {after_removal}"
        )
        assert after_removal > 0.9, (
            f"内化失败：移除偏置后权重 {after_removal} 未保留学习增量"
        )

    def test_neuroticism_monotonic_learning(self):
        """神经质越高，弱输入下学得越深（单调梯度）。"""
        results = []
        for ne in [0.9, 0.7, 0.5]:
            snn = _mk_network(ne)
            _natural_train(snn, steps=30)
            results.append((ne, _edge_weight(snn, SRC, TGT)))
        # 0.9 学成 > 0.7/0.5 未学
        assert results[0][1] > results[1][1], f"高神经质应学更深: {results}"
        assert results[1][1] == results[2][1], f"0.7/0.5 都学不到: {results}"
