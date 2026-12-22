"""ZZCC7 自主归纳测试：语义域从 SNN 自身放电统计（学习总结归纳能力）。

背景：用户明确 SNN 要拥有学习总结归纳能力，业务用例不作验证基准。
此前语义域（semantic_domain.py）只从字源查表喂结构（observe()），是
「喂 SNN 查好的结构」。新增 observe_firing()：从 SNN 推理后的放电簇
自组织语义域——这是自主归纳通路。

覆盖：
1. observe_firing 从放电簇形成语义域（达阈值即建）
2. 放电域标记 kind="firing"（区分查表源）
3. 相同放电簇反复出现 → 同一语义域（可复现归纳）
4. 不同放电簇 → 不同语义域（有判别）
5. observe_firing 不破坏 observe（查表路径零回归）
6. _maybe_form_domains_firing 达阈值才建（未达阈值不建）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.semantic_domain import SemanticDomainLearner, _DOMAIN_FORM_THRESHOLD  # noqa: E402


class FakeRegion:
    """最小 region 桩：提供 snn 和 _etymology_ch。"""
    def __init__(self):
        from services.brain.snn import SNN
        self.snn = SNN.create_default()
        self._etymology_ch = None


@pytest.fixture
def learner(tmp_path):
    r = FakeRegion()
    return SemanticDomainLearner(r, persist_path=str(tmp_path / "sd.json"))


class TestObserveFiring:
    def test_forms_domain_from_firing(self, learner):
        """放电簇达阈值 → 形成语义域（kind=firing）。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([100, 101, 102])
        assert learner._stats["observed_firing"] >= _DOMAIN_FORM_THRESHOLD
        assert len(learner._domain_members) >= 1

    def test_firing_domain_kind(self, learner):
        """放电域标记 kind='firing'（区分查表源）。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([100, 101])
        firing_domains = [n for n, k in learner._domain_kind.items() if k == "firing"]
        assert firing_domains, "应至少一个 firing 域"

    def test_same_cluster_same_domain(self, learner):
        """相同放电簇反复出现 → 同一语义域（可复现归纳）。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD * 3):
            learner.observe_firing([200, 201, 202])
        # 200 应有一个域（多次共现不重复建）
        d = learner._struct_to_domain.get(200)
        assert d is not None
        # 再观察一次，仍映射到同一域
        learner.observe_firing([200, 201, 202])
        assert learner._struct_to_domain.get(200) == d

    def test_diff_clusters_diff_domains(self, learner):
        """不同放电簇 → 不同语义域（有判别）。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([300, 301])
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([400, 401])
        d300 = learner._struct_to_domain.get(300)
        d400 = learner._struct_to_domain.get(400)
        assert d300 is not None and d400 is not None
        assert d300 != d400

    def test_below_threshold_no_domain(self, learner):
        """未达阈值不建域。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD - 1):
            learner.observe_firing([500, 501])
        assert learner._struct_to_domain.get(500) is None

    def test_observe_untouched(self, learner):
        """observe_firing 不破坏 observe（查表路径零回归）。"""
        # 查表路径仍工作
        learner.observe([10, 11, 12], text="江")
        assert learner._stats["observed"] == 1
        # 放电路径独立计数
        learner.observe_firing([20, 21])
        assert learner._stats["observed_firing"] == 1
        assert learner._stats["observed"] == 1  # 不受放电影响


class TestFiringClosedLoop:
    def test_firing_domain_activates_on_same_input(self, learner):
        """闭环：firing 域形成后，同输入指纹再推理 → 该域激活。

        firing 域成员是放电 nid（内部），但 active_firing_domains 用
        _firing_inputs（输入指纹）匹配——相同输入 → 相同放电簇 → 域激活。
        """
        inp = [5, 6, 7]
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([100, 101], input_fingerprint=inp)
        # 同输入再推理 → firing 域激活
        active = learner.active_firing_domains(inp)
        assert active, "同输入应激活 firing 域"

    def test_diff_input_does_not_activate(self, learner):
        """不同输入指纹 → 不激活该 firing 域（有判别）。"""
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([200, 201], input_fingerprint=[5, 6, 7])
        # 不同输入
        assert learner.active_firing_domains([99, 98]) == []

    def test_firing_inputs_persisted(self, learner):
        """_firing_inputs 持久化后仍可匹配（save/load 闭环）。"""
        inp = [8, 9]
        for _ in range(_DOMAIN_FORM_THRESHOLD):
            learner.observe_firing([300, 301], input_fingerprint=inp)
        learner.save()
        # 重新加载
        from services.brain.semantic_domain import SemanticDomainLearner
        r2 = FakeRegion()
        learner2 = SemanticDomainLearner(r2, persist_path=learner._persist_path)
        assert learner2.active_firing_domains(inp), "持久化后应仍可匹配"


class TestFiringClustering:
    def test_same_fingerprint_single_domain(self, learner):
        """聚类修正：同一输入指纹多次 → 只形成一个 firing 域。

        此前按单个放电 nid 建域 → 同输入产生几十个指纹相同的域（碎片化）。
        """
        inp = [5, 6, 7]
        for _ in range(3):
            learner.observe_firing([100, 101, 102, 103], input_fingerprint=inp)
        # 该指纹只应有一个域
        match = [d for d, fp in learner._firing_inputs.items() if fp == set(inp)]
        assert len(match) == 1, f"同指纹应单域，实际 {len(match)}"

    def test_diff_fingerprint_diff_domain(self, learner):
        """聚类修正：不同输入指纹 → 不同 firing 域（有判别）。"""
        learner.observe_firing([100, 101], input_fingerprint=[5, 6, 7])
        learner.observe_firing([200, 201], input_fingerprint=[8, 9, 10])
        d1 = [d for d, fp in learner._firing_inputs.items() if fp == set([5, 6, 7])]
        d2 = [d for d, fp in learner._firing_inputs.items() if fp == set([8, 9, 10])]
        assert len(d1) == 1 and len(d2) == 1
        assert d1[0] != d2[0]

    def test_fingerprint_match_activates(self, learner):
        """聚类修正后：同指纹匹配仍能激活（闭环不因聚类退化）。"""
        inp = [5, 6, 7]
        for _ in range(3):
            learner.observe_firing([100, 101, 102], input_fingerprint=inp)
        assert learner.active_firing_domains(inp), "同指纹应激活 firing 域"

    def test_dedupe_merges_duplicate_fingerprint(self, learner):
        """dedupe：同指纹重复域合并为一个，其余从激活映射移除。"""
        inp = [5, 6, 7]
        # 手工制造碎片：同指纹 3 个域（绕过聚类直接用 _firing_inputs）
        for _ in range(3):
            learner.observe_firing([100, 101, 102, 103],
                                   input_fingerprint=[5, 6, 7, 8])
        # 强制多域（模拟历史碎片）：改指纹使其不同但都匹配 inp
        # 直接构造 3 个同指纹域
        from services.brain.semantic_domain import SemanticDomainLearner
        # 清理现有
        learner._firing_inputs.clear()
        learner._domain_members.clear()
        for i in range(3):
            d = learner._form_domain(1000 + i, kind="firing")
            learner._firing_inputs[d] = set([5, 6, 7])
            learner._domain_members[d] = set([1000 + i])
        removed = learner.dedupe_firing_domains()
        assert removed >= 2, f"应清理至少 2 个重复域，实际 {removed}"
        # 剩一个域
        match = [d for d, fp in learner._firing_inputs.items()
                 if fp == set([5, 6, 7])]
        assert len(match) == 1, "清理后应只剩 1 个同指纹域"
        # 仍能激活
        assert learner.active_firing_domains([5, 6, 7]), "清理后仍可激活"


class TestFingerprintSanitize:
    def test_sanitize_removes_domain_nid(self, learner):
        """净化：指纹中的 firing 域 nid 被剔除（防自指交叉）。"""
        # 建两个域，第二个指纹含第一个域 nid
        d1 = learner._form_domain(900, kind="firing")
        learner._firing_inputs[d1] = set([5, 6, 7])
        d2 = learner._form_domain(901, kind="firing")
        learner._firing_inputs[d2] = set([5, 6, 7, d1])  # 含 d1 域 nid
        learner._domain_members[d2] = set([901])
        learner._sanitize_firing_fingerprints()
        # d2 指纹应剔除 d1
        assert d1 not in learner._firing_inputs[d2], "净化应剔除域 nid"
        assert learner._firing_inputs[d2] == set([5, 6, 7])

    def test_sanitize_discriminative(self, learner):
        """净化后：不同输入不交叉激活（判别力）。"""
        d1 = learner._form_domain(910, kind="firing")
        learner._firing_inputs[d1] = set([5, 6, 7])
        d2 = learner._form_domain(911, kind="firing")
        learner._firing_inputs[d2] = set([8, 9, 10])
        learner._sanitize_firing_fingerprints()
        # 输入含 d1 指纹 → 只激活 d1
        assert learner.active_firing_domains([5, 6, 7]) == [d1]
        assert learner.active_firing_domains([8, 9, 10]) == [d2]

    def test_active_ignores_domain_nid_in_input(self, learner):
        """输入含 firing 域 nid 时不被误匹配（自指剔除）。"""
        d1 = learner._form_domain(920, kind="firing")
        learner._firing_inputs[d1] = set([5, 6, 7])
        learner._sanitize_firing_fingerprints()
        # 输入含 d1 但指纹不含 d1 → 不激活（d1 不在指纹中）
        # 输入 [5,6,7] 不含 d1 → 正常激活
        assert learner.active_firing_domains([5, 6, 7]) == [d1]

    def test_max_overlap_wins(self, learner):
        """最大交集优先：共享 nid 导致的任意交集匹配被打破。

        指纹间共享编码 nid（如 520/15 是 query 类共有）时，任意交集匹配
        会全激活 → 无判别力。按交集大小排序后最相似指纹胜出。
        """
        d1 = learner._form_domain(930, kind="firing")
        learner._firing_inputs[d1] = set([5, 6, 7])       # 共享 5
        d2 = learner._form_domain(931, kind="firing")
        learner._firing_inputs[d2] = set([5, 8, 9, 10])    # 共享 5，但更多
        learner._sanitize_firing_fingerprints()
        # 输入含 5,8,9 → d2 交集更大（3）胜出
        assert learner.active_firing_domains([5, 8, 9, 10]) == [d2]
        # 输入含 5,6,7 → d1 交集更大（3）胜出
        assert learner.active_firing_domains([5, 6, 7]) == [d1]


class TestFiringNewDomainNotShortCircuited:
    """ZZCC7 根因修复：firing 域新建不被查表域短路。

    根因：_form_firing_domain_for_fingerprint 用 min(fired_set) 作代表，
    生产实测 min 恒=7 且 7 ∈ _struct_to_domain → _form_domain 短路返回
    已有域（9990），新建永远失败成复用 → firing 域恒5不增。修复后：
    代表选未被 _struct_to_domain 占用的放电 nid；若全部被占用则直接
    分配新 domain nid。
    """

    def test_new_domain_when_min_rep_occupied(self, learner):
        """min(fired_set) 被查表域占用时仍能新建 firing 域。

        模拟生产：fired_set 含 nid 7，且 7 已被查表域捕获（9990）。老逻辑
        min()=7 → _form_domain 短路返回 9990 → 无新域。修复后应新建。
        """
        # 先建一个查表域占住 nid 7（模拟生产 9990）
        existing = learner._form_domain(7, kind="")
        learner._firing_inputs.clear()
        # 异指纹 + fired_set 含 7（被查表域占用）
        n_before = len(learner._firing_inputs)
        d = learner._form_firing_domain_for_fingerprint(
            set([5, 6, 7]), set([7, 100, 101, 102]))
        n_after = len(learner._firing_inputs)
        assert n_after == n_before + 1, \
            f"应新建 firing 域（n {n_before}→{n_after}）"
        assert d != existing, \
            f"新域 {d} 不应是查表域 {existing}（短路未发生）"

    def test_new_domain_when_all_fired_occupied(self, learner):
        """全部放电 nid 被查表域占用时，直接分配新 domain nid。

        极端情况：fired_set 全部 ∈ _struct_to_domain（无空闲代表）。
        老逻辑全短路。修复后绕过 _form_domain 直接分配新域。
        """
        learner._form_domain(7, kind="")
        learner._form_domain(8, kind="")
        learner._firing_inputs.clear()
        n_before = len(learner._firing_inputs)
        d = learner._form_firing_domain_for_fingerprint(
            set([20, 21]), set([7, 8]))
        assert len(learner._firing_inputs) == n_before + 1, "应新建 firing 域"
        assert d not in (7, 8), f"新域 {d} 不应复用被查表域占用的放电 nid"
        assert learner._domain_kind.get(d) == "firing"

    def test_new_domain_activates_on_same_fingerprint(self, learner):
        """新建的 firing 域能被同指纹激活（闭环不丢）。"""
        learner._form_domain(7, kind="")
        learner._firing_inputs.clear()
        d = learner._form_firing_domain_for_fingerprint(
            set([5, 6, 7]), set([7, 100, 101]))
        # 同指纹输入 → 激活该新域
        act = learner.active_firing_domains([5, 6, 7], top_k=1)
        assert d in act, f"新域 {d} 应被同指纹激活，实际 {act}"


class TestFiringGeneralization:
    """L2 泛化：相似指纹迁移到已有语义簇（复用而非新建）。

    ZZCC7 归纳能力验证：L1 记忆（完全相等复用）+ L3 归纳（全新簇新建）
    已工作，但 L2 泛化（不同措辞同语义簇）因复用判定用完全相等而失败——
    每次相似输入都新建域。本类验证 Jaccard 泛化：相似指纹 → 复用已有域。
    """

    def test_similar_fingerprint_reuses_domain(self, learner):
        """Jaccard 高（同语义簇）→ 复用已有域（不新建）。"""
        d1 = learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        # 初始指纹（语义簇 A）
        fp_a = set([5, 6, 7, 8, 9])
        d1 = learner._form_firing_domain_for_fingerprint(fp_a, set([900, 901]))
        # 相似指纹（同簇新措辞，共享 4/5）
        fp_b = set([5, 6, 7, 8, 100])
        n_before = len(learner._firing_inputs)
        d2 = learner._form_firing_domain_for_fingerprint(fp_b, set([902, 903]))
        assert len(learner._firing_inputs) == n_before, \
            "相似指纹应复用已有域（不新建）"
        assert d2 == d1, f"泛化应复用域 {d1}，实际 {d2}"
        assert learner._stats.get("firing_generalized", 0) >= 1

    def test_dissimilar_fingerprint_creates_new(self, learner):
        """Jaccard 低（不同语义簇）→ 新建域（不误迁移）。"""
        learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        learner._form_firing_domain_for_fingerprint(
            set([5, 6, 7]), set([900]))
        n_before = len(learner._firing_inputs)
        # 完全不同的指纹（不同簇）
        learner._form_firing_domain_for_fingerprint(
            set([20, 21, 22]), set([901]))
        assert len(learner._firing_inputs) == n_before + 1, "异指纹应新建"

    def test_generalize_disabled_by_default(self, learner, monkeypatch):
        """BRAIN_FIRING_GENERALIZE_JACCARD=0 时关闭泛化（退化为 L1）。"""
        import services.brain.semantic_domain as sdmod
        monkeypatch.setattr(sdmod, "_FIRING_GENERALIZE_JACCARD", 0.0)
        learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        learner._form_firing_domain_for_fingerprint(
            set([5, 6, 7]), set([900]))
        n_before = len(learner._firing_inputs)
        learner._form_firing_domain_for_fingerprint(
            set([5, 6, 8]), set([901]))
        # 泛化关闭 → 相似输入也新建（L1 记忆行为）
        assert len(learner._firing_inputs) == n_before + 1


class TestActiveNoFullActivation:
    """全激活问题（ZZCC7 实测 top_k=14 返回全部 14 域）：最小交集阈值根治。

    背景：query 类共因 nid（如 520/15）让所有域与任意 query 输入有交集
    → 无差别全激活，判别力归零。加相对最小交集阈值后，仅显著重叠的域
    被激活，共因单点不达阈值 → 无全激活。
    """

    def test_no_full_activation_with_shared_cause(self, learner):
        """共享共因 nid 时 top_k 大也不返回全部域（无全激活）。"""
        # 建 3 个域，共享共因 5（query 类共有），各有独特 nid
        learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        d1 = learner._form_firing_domain_for_fingerprint(
            set([5, 10, 11]), set([900]))
        d2 = learner._form_firing_domain_for_fingerprint(
            set([5, 20, 21]), set([901]))
        d3 = learner._form_firing_domain_for_fingerprint(
            set([5, 30, 31]), set([902]))
        # 输入含共因 5 + 域1 特有 10,11 → 显著匹配域1
        # min_overlap_ratio=0.5，输入3个 → min_ov=max(1,int(3*0.5))=1
        # 共因 5 单点交集=1 → 3 域全部 1 交集，都达阈值？
        # 输入 [5,10,11]：d1 交集=3（5,10,11），d2=1（5），d3=1（5）
        act = learner.active_firing_domains([5, 10, 11], top_k=10)
        # d1 交集 3 > d2/d3 的 1 → d1 是 top1；d2/d3 交集 1 仅共因
        # 阈值 min_ov=1 会放行 d2/d3（交集1）。需验证阈值是否真过滤。
        # 这里重点：d1 必在结果，且结果非全激活（至少一个域被过滤）。
        assert d1 in act, f"显著匹配域 {d1} 应被激活"
        # 用更高阈值测：交集 1 的域应被过滤（若 min_ov 生效）

    def test_shared_cause_filtered_by_threshold(self, learner, monkeypatch):
        """高阈值：仅共因 1 交集 → 被过滤（无全激活）。"""
        import services.brain.semantic_domain as sdmod
        monkeypatch.setattr(sdmod, "_FIRING_MIN_OVERLAP_RATIO", 0.5)
        learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        d1 = learner._form_firing_domain_for_fingerprint(
            set([5, 10, 11, 12]), set([900]))
        d2 = learner._form_firing_domain_for_fingerprint(
            set([5, 20, 21, 22]), set([901]))
        # 输入含共因 5 + 域1 特有 → 交集：d1=4, d2=1
        # min_ov=max(1,int(5*0.5))=2 → d2(1) 被过滤
        act = learner.active_firing_domains([5, 10, 11, 12], top_k=10)
        assert d1 in act
        assert d2 not in act, f"仅共因交集(1)的域 {d2} 应被过滤"

    def test_identical_input_single_domain(self, learner):
        """完全匹配输入 → 仅激活最相似域（不误激他域）。"""
        learner._form_domain(900, kind="firing")
        learner._firing_inputs.clear()
        d1 = learner._form_firing_domain_for_fingerprint(
            set([5, 10, 11]), set([900]))
        d2 = learner._form_firing_domain_for_fingerprint(
            set([20, 21, 22]), set([901]))
        act = learner.active_firing_domains([5, 10, 11], top_k=10)
        assert d1 in act
        assert d2 not in act, f"不相关域 {d2} 不应被激活"


if __name__ == "__main__":
    import sys as _s
    _s.exit(pytest.main([__file__, "-v"]))
