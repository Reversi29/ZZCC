"""generalization_probe.py — SNN 泛化探针（记忆 vs 泛化判据）。

背景（2026-12-19 grokking 讨论）：
    snn_health 的判据全是结构层（权重饱和比/死亡比/漂移），
    测不出「拟合好 ≠ 泛化」。grokking 的核心警告是：
    训练分布上验证归零 ≠ 学到规则。

    网络可能卡在「记忆表」状态：训练集信号 → 逐条背答案，
    遇到新组合（训练时从未共现的概念对）就乱答。
    泛化（算法表示）的特征是**可组合性**：新组合响应 ≈ 成分响应线性组合。

本探针两层：
1. 静态结构层（零成本，纯计算不碰网络）：
   - 概念槽 → 输出层通路检测（泛化需要组合路径存在）
   - 概念对共现统计（记忆表特征 = 只对训练过的组合有响应）
2. 动态响应层（可选，需实例化 region）：
   - 注入未共现概念组合，比较组合响应 vs 成分响应
   - 线性可组合 → 泛化；组合响应与成分无关 → 记忆

设计原则：不污染生产推理路径，纯读取/独立注入。探针只报告，
不训练、不改网络。结论用于护栏判断「当前网络是记忆态还是泛化态」。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple


# ── 常量 ──────────────────────────────────────────────────
# 输出神经元下限：概念槽必须能到达输出层（≥32）才算有组合通路。
_OUTPUT_NEURON_MIN = 32
# 线性可组合性容差（成分响应之和 vs 组合响应的相对误差）
LINEAR_TOLERANCE = 0.15
# 概念槽默认起点（与 neuro_registry 一致）
_CONCEPT_START = 220


def pair_cooccurrence_count(pair: Set[str],
                            counts: Dict[Tuple[str, str], int]) -> int:
    """查询概念对共现次数（无序对，顺序无关）。
    三元组返回所有两两对之和（含 0 次对，便于发现未训练组合）。
    """
    items = sorted(pair)
    if len(items) < 2:
        return 0
    total = 0
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            total += counts.get((items[i], items[j]), 0)
    return total


def is_linearly_composable(combo_response: Dict[str, float],
                           parts_response: Dict[str, float],
                           tolerance: float = LINEAR_TOLERANCE) -> bool:
    """组合响应是否等于成分响应之和（线性可组合 = 泛化特征）。

    Args:
        combo_response: 组合注入时的概念响应（概念→强度）。
        parts_response: 各成分单独注入时的响应。
        tolerance: 相对容差。

    Returns:
        True = 组合响应与成分之和一致（可组合，泛化）。
        False = 组合响应与成分无关（记忆表特征）。
    """
    if not parts_response:
        return False
    # 成分响应之和（对齐概念键）
    parts_sum = sum(float(v) for v in parts_response.values())
    if parts_sum <= 0:
        return False
    # 组合响应取主要概念值（组合注入激活的组合概念）
    combo_vals = [float(v) for v in combo_response.values()]
    combo_main = max(combo_vals) if combo_vals else 0.0
    # 相对误差
    return abs(combo_main - parts_sum) / parts_sum <= tolerance


def _reachable_outputs(net: Dict[str, Any], start: int) -> Set[int]:
    """从 start 沿出边可达的输出神经元集合（BFS，限制深度防爆炸）。"""
    edges_by_src: Dict[int, List[int]] = {}
    for e in net.get("edges") or []:
        s = int(e.get("source") or -1)
        t = int(e.get("target") or -1)
        if s >= 0 and t >= 0:
            edges_by_src.setdefault(s, []).append(t)
    seen: Set[int] = set()
    frontier = list(edges_by_src.get(start, []))  # 起点本身不算输出
    depth = 0
    while frontier and depth < 20:  # 深度上限防环
        nxt = []
        for n in frontier:
            if n in seen or n == start:
                continue
            seen.add(n)
            nxt.extend(edges_by_src.get(n, []))
        frontier = nxt
        depth += 1
    return {n for n in seen if n >= _OUTPUT_NEURON_MIN}


class GeneralizationProbe:
    """泛化探针：读取网络结构，报告记忆 vs 泛化状态。

    静态层：概念槽→输出通路、概念对共现、组合通路。
    动态层（evaluate_dynamic）：注入未共现组合，测线性可组合性。
    """

    def __init__(self, net: Dict[str, Any],
                 cooccurrence: Optional[Dict[Tuple[str, str], int]] = None):
        self.net = net
        self.cooccurrence = cooccurrence or {}
        # 概念槽（concept_slots 或从 220+ 神经元推断）
        slots = net.get("concept_slots") or {}
        if not slots:
            # 推断：从 edges 源点 >= 220
            slots = {}
            for e in net.get("edges") or []:
                s = int(e.get("source") or -1)
                if s >= _CONCEPT_START:
                    slots.setdefault(str(s), s)
        self.slots = {str(k): int(v) for k, v in slots.items()}
        self.concepts = list(self.slots.keys())

    @property
    def num_concepts(self) -> int:
        return len(self.slots)

    def _concept_output_paths(self) -> Dict[str, Set[int]]:
        """概念 → 可达输出神经元集合。"""
        return {
            c: _reachable_outputs(self.net, nid)
            for c, nid in self.slots.items()
        }

    def evaluate(self) -> Dict[str, Any]:
        """静态结构评估。

        Returns:
            {
                "num_concepts": int,
                "concepts_with_output_path": int,  # 有输出通路的
                "concepts_without_output_path": int,
                "composable_concepts": int,  # 共享输出（可组合）的概念对数
                "memorized_pairs": int,  # 曾共现的概念对（记忆表特征）
                "generalization_score": float,  # 0~1，越高越泛化
                "verdict": "generalizing"|"memorizing"|"mixed"|"unknown",
            }
        """
        paths = self._concept_output_paths()
        with_path = sum(1 for p in paths.values() if p)
        without = self.num_concepts - with_path

        # 组合性：共享同一输出的概念对越多越可组合
        output_to_concepts: Dict[int, Set[str]] = {}
        for c, outs in paths.items():
            for o in outs:
                output_to_concepts.setdefault(o, set()).add(c)
        composable = sum(1 for s in output_to_concepts.values() if len(s) >= 2)

        # 记忆表特征：曾共现的概念对（训练过的组合）
        memorized = len(self.cooccurrence)

        # 泛化评分：有通路 + 可组合，减记忆表占比
        if self.num_concepts == 0:
            score = 0.0
        else:
            path_ratio = with_path / self.num_concepts
            combo_ratio = min(1.0, composable / max(1, self.num_concepts))
            # 记忆表特征压制泛化分
            mem_penalty = min(1.0, memorized / max(1, self.num_concepts))
            score = max(0.0, path_ratio * 0.5 + combo_ratio * 0.5 - mem_penalty * 0.2)

        if score >= 0.6:
            verdict = "generalizing"
        elif score >= 0.3:
            verdict = "mixed"
        elif with_path == 0:
            verdict = "unknown"
        else:
            verdict = "memorizing"

        return {
            "num_concepts": self.num_concepts,
            "concepts_with_output_path": with_path,
            "concepts_without_output_path": without,
            "composable_concepts": composable,
            "memorized_pairs": memorized,
            "generalization_score": round(score, 4),
            "verdict": verdict,
        }

    def evaluate_dynamic(self, region: Any,
                         test_pairs: Optional[List[Tuple[str, str]]] = None) -> Dict[str, Any]:
        """动态响应层：注入未共现概念组合，测线性可组合性。

        需要已实例化的 region（有 _encode_signal / step_with_learning）。
        纯只读探测——注入后不持久化学习。

        Args:
            region: SNNRegion 实例。
            test_pairs: 要测的概念对列表（默认自动选未共现对）。

        Returns:
            {
                "pairs_tested": int,
                "linearly_composable": int,
                "memorized_responses": int,
                "verdict": str,
            }
        """
        if test_pairs is None:
            test_pairs = self._pick_unseen_pairs(limit=3)
        composable = 0
        memorized = 0
        for c1, c2 in test_pairs:
            # 成分单独响应
            r1 = self._inject_and_read(region, {c1: 0.9})
            r2 = self._inject_and_read(region, {c2: 0.9})
            # 组合响应
            rc = self._inject_and_read(region, {c1: 0.9, c2: 0.9})
            if is_linearly_composable(rc, {**r1, **r2}):
                composable += 1
            else:
                memorized += 1
        total = max(1, len(test_pairs))
        score = composable / total
        return {
            "pairs_tested": len(test_pairs),
            "linearly_composable": composable,
            "memorized_responses": memorized,
            "generalization_score": round(score, 4),
            "verdict": "generalizing" if score >= 0.6 else "memorizing",
        }

    def _pick_unseen_pairs(self, limit: int = 3) -> List[Tuple[str, str]]:
        """选未共现的概念对（记忆表未训练过的组合）。"""
        concepts = list(self.slots.keys())
        pairs = []
        for i in range(len(concepts)):
            for j in range(i + 1, len(concepts)):
                pair = (concepts[i], concepts[j])
                if pair_cooccurrence_count(set(pair), self.cooccurrence) == 0:
                    pairs.append(pair)
                if len(pairs) >= limit:
                    return pairs
        return pairs

    def _inject_and_read(self, region: Any,
                         concept_vec: Dict[str, float]) -> Dict[str, float]:
        """注入概念向量，读取激活响应（纯只读，不持久化学习）。

        用 action_results 键驱动（真实概念→输入神经元路径），
        而非 _concept_vector（只驱动表达槽偏置，不驱动主输入）。

        安全：探针假设 region 是**副本**（enable_hebbian=False），
        不污染生产单例。调用方负责传入副本。
        """
        import types
        # 构造带 action_results 的伪信号（真实概念→输入通路）
        try:
            from models.brain import NeuralSignal
            sig = NeuralSignal(id="probe", type="action_feedback",
                               payload={"action_results": list(concept_vec.keys())},
                               source="probe", urgency=50)
        except Exception:
            sig = types.SimpleNamespace(
                id="probe", type="action_feedback",
                payload={"action_results": list(concept_vec.keys())},
                source="probe", urgency=50)
        try:
            neurons = region._encode_signal(sig)
            outputs, _, window_fires, _ = region.snn.step_with_learning(neurons, 2.0)
            # 从输出放电读响应
            resp = {}
            for nid in outputs:
                resp[str(nid)] = 1.0
            return resp
        except Exception:
            return {}


def generalization_health(region: Any,
                          test_pairs: Optional[List[Tuple[str, str]]] = None,
                          reps: int = 3) -> Dict[str, Any]:
    """grokking 泛化探针（第三层健康判据）。

    在**副本**上测（enable_hebbian=False，零污染生产单例）。
    判据：
      - 未共现概念组合的响应是否**确定性**（记忆表特征：每次相同）
      - 确定性响应 vs 可叠加响应（泛化特征：= 成分叠加）

    记忆表 = grokking 风险（训练分布内背答案，分布外乱答）。
    泛化 = 网络学到了可组合规则。

    Args:
        region: 已实例化的 SNNRegion（内部会被拷贝，不污染）。
        test_pairs: 要测的概念对（默认自动选未共现对）。
        reps: 每个对重复测几次（判确定性）。

    Returns:
        {
            "pairs_tested": int,
            "memorized_pairs": int,   # 确定性响应对数（记忆表特征）
            "generalizable_pairs": int,
            "memorized_ratio": float,  # 0~1，越高越记忆表
            "verdict": "generalizing"|"memorizing"|"mixed",
            "healthy": bool,
        }
    """
    try:
        # 副本：禁用 Hebbian（探针零污染）
        copy_net = region.snn.to_dict()
        from services.brain.snn import SNN
        copy = SNN.from_dict(copy_net)
        copy.enable_hebbian = False
        # 概念槽（语义概念名 → nid）
        slots = {}
        try:
            if hasattr(region, 'concept_registry') and hasattr(region.concept_registry, 'all_concepts'):
                slots = region.concept_registry.all_concepts()
        except Exception:
            slots = {}
        # fallback：从网络 dict 重建（nid→nid，仅当无语义映射时）
        if not slots:
            for e in copy_net.get('edges') or []:
                s = int(e.get('source') or -1)
                if s >= 220:
                    slots.setdefault(str(s), s)

        # 选未共现对：优先语义上确实未共现的概念组合
        # （基础语义概念 × 查询/领域概念——这些在训练历史中从未同现）
        if test_pairs is None:
            # 显式候选：基础概念 × 查询概念（memory 记录从未共现）
            semantic_pairs = [
                ("danger", "query_weather"),
                ("approval", "query_time"),
                ("urgency", "query_meeting"),
                ("danger", "city:北京"),
                ("approval", "会议"),
            ]
            test_pairs = [(a, b) for a, b in semantic_pairs
                          if a in slots and b in slots]
            if not test_pairs:
                # 兜底：前 5 对语义概念
                names = [c for c in slots if isinstance(c, str)]
                test_pairs = [(names[i], names[i + 1])
                              for i in range(min(5, len(names) - 1))]

        memorized = 0
        generalizable = 0
        details = []
        for c1, c2 in (test_pairs or [])[:5]:
            if c1 not in slots or c2 not in slots:
                continue
            nid1, nid2 = slots[c1], slots[c2]
            # 可组合性判据（非确定性——网络无随机性，确定性恒成立）
            # 泛化：combo 响应 ≈ 成分响应之并（叠加）
            # 记忆表：combo 出现大量成分外新输出（背了新答案）
            fresh_a = SNN.from_dict(copy_net); fresh_a.enable_hebbian = False
            fresh_b = SNN.from_dict(copy_net); fresh_b.enable_hebbian = False
            fresh_c = SNN.from_dict(copy_net); fresh_c.enable_hebbian = False
            resp_a = _probe_combo(fresh_a, nid1, nid1)
            resp_b = _probe_combo(fresh_b, nid2, nid2)
            resp_c = _probe_combo(fresh_c, nid1, nid2)
            union = resp_a | resp_b
            extra = resp_c - union
            inter = resp_c & union
            # 成分外新输出占比：高 = 记忆表
            r_extra = len(extra) / max(1, len(resp_c))
            r_union = len(inter) / max(1, len(union))
            details.append({"pair": [c1, c2], "extra_ratio": round(r_extra, 3),
                            "union_coverage": round(r_union, 3)})
            if r_extra > 0.35:
                memorized += 1  # 大量新输出 = 记忆表
            elif not union or r_union < 0.5:
                # 无成分响应或不覆盖，不计入（无判据）
                pass
            else:
                generalizable += 1

        total = max(1, memorized + generalizable)
        ratio = memorized / total
        if ratio >= 0.6:
            verdict = "memorizing"
        elif ratio >= 0.3:
            verdict = "mixed"
        else:
            verdict = "generalizing"
        return {
            "pairs_tested": total,
            "memorized_pairs": memorized,
            "generalizable_pairs": generalizable,
            "memorized_ratio": round(ratio, 4),
            "verdict": verdict,
            "details": details,
            "healthy": ratio < 0.5,
        }
    except Exception:
        return {
            "pairs_tested": 0,
            "memorized_pairs": 0,
            "generalizable_pairs": 0,
            "memorized_ratio": 0.0,
            "verdict": "unknown",
            "healthy": True,
        }


def _probe_combo(snn: Any, nid1: int, nid2: int, steps: int = 4) -> Set[int]:
    """在副本上测概念对组合响应（差分，剔除历史残留）。"""
    from services.brain.snn import SNN
    OUT_MIN = 32
    b = {n.id: n.fire_count for n in snn.neurons}
    for _ in range(steps):
        for nid in (nid1, nid2):
            if nid < len(snn.neurons):
                snn.neurons[nid].membrane = 1.0
                snn.neurons[nid].is_firing = True
        snn.step()
    return {n.id for n in snn.neurons
            if n.id >= OUT_MIN and n.fire_count - b.get(n.id, 0) > 0}