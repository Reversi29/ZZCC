"""generalization_probe 注入路径回归测试。

背景（2026-12-25）：
    `_probe_combo` 原先直写 `snn.neurons[nid].membrane = 1.0` 注入刺激。
    SNNVectorized（生产 BRAIN_SNN_MODE=vectorized）把膜电位缓存在 numpy 数组
    `_mem`，`step()` 只读数组；直写不置 `_needs_sync` → 注入丢失 →
    响应集恒空 → extra_ratio/union_coverage 恒为 0/1 → 恒判 generalizing。
    与 docs/methodology_inject_bug.md 同一个 bug（step_with_learning 的
    input_neurons 路径已由 fed18d1 修复）。

测试网设计要点（踩过的坑，别改回去）：
    * **级联需要 ≥2 步**。注入步第 1 步只有源神经元放电；阈值门（500）要等
      膜电位在第 2 步才过阈，再下游（33）要到第 3 步。`steps=1` 只能看到源
      神经元自己放电，测不到"注入是否传到网络"。
    * **AND 门阈值必须让"单成分不够、双成分够"**。门阈 1.5/2.0 时单成分
      传播 1.0 不够、双成分 2.0 够，这是判据成立的前提；门阈 2.5 时双成分
      （2.0）也打不开，AND 门恒关，测不出增益中性。
    * **记忆表网必须"成分各自到不了专属输出"**。若 220、221 各自都能到 77，
      组合响应就是成分之并，extra 恒空，测不出 memorized。
"""
import os
import types

import pytest

from services.brain.snn import SNN, NeuronType
from services.brain import generalization_probe as gp


def _classes():
    """(SNN, SNNVectorized) —— 两个注入语义都必须覆盖。"""
    from services.brain.snn_vectorized import SNNVectorized
    return [SNN, SNNVectorized]


def _composable_net(cls, gate_threshold: float = 1.5):
    """可组合（泛化）网络：220、221 各走一支，组合才打开 AND 门 500→33。

    单成分：220 →(w=1.0) 500(θ=1.5) 不过阈；220 →(w=1.0) 34(θ=1.0) 放电。
    双成分：220+221 各 1.0 → 500 膜电位 2.0 ≥ 1.5 过阈 → 33 放电。
    """
    net = cls(num_neurons=600)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.add_neuron(220, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(221, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(500, NeuronType.EXCITATORY, threshold=gate_threshold)
    net.add_neuron(33, NeuronType.OUTPUT, threshold=1.0)
    net.add_neuron(34, NeuronType.OUTPUT, threshold=1.0)
    net.connect(220, 500, 1.0, 1)
    net.connect(221, 500, 1.0, 1)
    net.connect(500, 33, 1.0, 1)
    net.connect(220, 34, 1.0, 1)
    net.connect(221, 34, 1.0, 1)
    return net


def _memorized_net(cls):
    """记忆表网络：220∧221 才点亮三个专属输出 99/100/101，成分各自都到不了。

    组合响应 = {220, 221, 99, 100, 101}；成分之并 = {220, 221}
    → extra = 3 / resp_c = 5 → extra_ratio = 0.6 > 0.35 → memorized。

    数量要够：判据是 extra/|resp_c|，组合响应里源神经元自己也占位
    （_OUTPUT_NEURON_MIN=32，220/221 都在统计范围内），所以专属输出至少要
    3 个才能把比值顶过 0.35。少于 3 个时该网测不出 memorized。
    """
    net = cls(num_neurons=600)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.add_neuron(220, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(221, NeuronType.EXCITATORY, threshold=1.0)
    for nid in (99, 100, 101):
        net.add_neuron(nid, NeuronType.OUTPUT, threshold=1.5)
    # 组合专属输出（单成分 w=1.0 < θ=1.5，双成分 2.0 ≥ 1.5）
    for nid in (99, 100, 101):
        net.connect(220, nid, 1.0, 1)
        net.connect(221, nid, 1.0, 1)
    return net


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_probe_injection_reaches_network(cls):
    """注入必须真的进网络：两个模式响应集一致且非空（原 bug 下向量化恒空）。

    steps=3：源(220) → 门(500,第2步) → 33(第3步)。
    """
    plain = gp._probe_combo(_composable_net(SNN), 220, 220, steps=3)
    vec = gp._probe_combo(_composable_net(cls), 220, 220, steps=3)
    assert plain, "单成分注入响应不应为空"
    assert vec == plain, f"{cls.__name__} 注入丢失：{sorted(vec)} != {sorted(plain)}"
    assert 220 in vec, "源神经元自身必须放电（注入已到达）"
    assert 34 in vec, "注入未传播到下游输出（注入丢失或级联被截断）"


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_probe_survives_instance_reuse(cls):
    """同一实例连续探测不得退化（直写路径在向量化下第 2 次起恒空）。"""
    net = _composable_net(cls)
    sizes = [len(gp._probe_combo(net, 220, 220, steps=3)) for _ in range(3)]
    assert sizes[0] > 0, "首次探测就空 → 注入未进网络"
    assert sizes[1] > 0, "第二次探测空 → _needs_sync 未置 / 注入丢失"
    assert sizes[2] > 0


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_probe_resets_inherited_state(cls):
    """副本继承生产实例的历史放电（fire_count）时，差分基线仍要干净。"""
    net = _composable_net(cls)
    net.inject_input(220, 5.0)
    for _ in range(3):
        net.step()  # 生产单例的残留：220 已放电多次
    assert net.neurons[220].fire_count > 0
    resp = gp._probe_combo(net, 220, 220, steps=3)
    # reset() 清 fire_count → 差分基线归零 → 本次窗口的放电全部计入
    assert 34 in resp, f"残留 fire_count 污染差分基线：{sorted(resp)}"


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_probe_is_gain_neutral(cls):
    """注入不得抬 gain：单个成分不能顶开阈值 2.0 的 AND 门。

    inject_weighted 会把 gain 抬到 1+0.55·s（snn.py:568），单成分传播
    1.55 > 2.0/2 → AND 门被单成分打开，线性可组合性判据失真。
    inject_input 是增益中性（只累加膜电位）。
    """
    net = _composable_net(cls, gate_threshold=2.0)
    single = gp._probe_combo(net, 220, 220, steps=3)
    assert 500 not in single, "AND 门被单成分打开 → 注入不是增益中性"
    assert 33 not in single
    combo = gp._probe_combo(_composable_net(cls, gate_threshold=2.0), 220, 221, steps=3)
    assert 500 in combo, "组合注入应打开 AND 门"
    assert 33 in combo


@pytest.mark.parametrize("cls", _classes(), ids=lambda c: c.__name__)
def test_memorized_network_is_detected(cls):
    """组合触发成分外的专属输出（记忆表特征）必须被判 memorized，而不是恒 generalizing。"""
    net = _memorized_net(cls)
    region = types.SimpleNamespace(snn=net)
    result = gp.generalization_health(
        region, test_pairs=[("220", "221")], extra_ratio_threshold=0.35)
    assert result["pairs_tested"] == 1
    assert result["memorized_pairs"] == 1, result["details"]
    assert result["verdict"] == "memorizing"
    assert result["details"][0]["extra_ratio"] > 0.35
    assert result["details"][0]["n_extra"] >= 1, "组合专属输出 99 应计入 extra"


def test_health_picks_copy_class_from_region():
    """副本必须与生产实例同类型（生产是 SNNVectorized，副本也得是）。"""
    from services.brain.snn_vectorized import SNNVectorized
    net = _composable_net(SNNVectorized)
    net_dict = net.to_dict()
    assert isinstance(gp._make_copy(net, net_dict), SNNVectorized)
    assert isinstance(gp._make_copy(SNN.from_dict(net_dict), net_dict), SNN)
    # 类型未知时退回 SNN，不得抛
    assert isinstance(gp._make_copy(object(), net_dict), SNN)


def test_health_without_semantic_slots_is_explicitly_unknown():
    """无语义映射时探针原先假报 generalizing；现在必须显式 unknown。

    兜底用的「相邻神经元 id 对」不是概念组合，测不出记忆/泛化。
    """
    net = _composable_net(SNN)
    net.add_neuron(240, NeuronType.EXCITATORY, threshold=1.0)
    net.add_neuron(241, NeuronType.EXCITATORY, threshold=1.0)
    net.connect(240, 34, 1.0, 1)
    net.connect(241, 34, 1.0, 1)
    result = gp.generalization_health(types.SimpleNamespace(snn=net))
    assert result["verdict"] == "unknown", result
    assert result["healthy"] is True  # unknown 不得冒充 unhealthy


def test_health_survives_empty_region():
    """异常兜底契约：不得抛。

    2026-12-25 改：旧版崩溃返回 verdict=unknown + healthy=True，把
    「探针坏了」显示成「一切正常」——这是最危险的失败模式（探针坏了
    却报告健康，正是本次排查中「泛化恒成立」假象的来源之一）。
    现在崩溃必须显式 verdict=error + healthy=False。
    """
    result = gp.generalization_health(types.SimpleNamespace())
    assert result["verdict"] == "error", result
    assert result["healthy"] is False, result
    assert result["error"], "崩溃必须带 error 说明"
    assert result["pairs_tested"] == 0


_BASELINE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "data",
    "snn_network_baseline.json")


@pytest.mark.skipif(not os.path.exists(_BASELINE), reason="baseline 网络不存在")
def test_health_baseline_regression():
    """生产 baseline：修好注入后不得恒判 memorizing，且响应集不得为空。

    注：baseline 的 concept_slots 若缺失，verdict 会是 unknown（语义映射缺失
    时的显式降级，见 test_health_without_semantic_slots_is_explicitly_unknown）。
    unknown 是合法结果，不得当成"泛化成立"。
    """
    from services.brain.snn_vectorized import load_snn
    net = load_snn(_BASELINE)
    if net is None:
        pytest.skip("baseline 加载失败")
    result = gp.generalization_health(types.SimpleNamespace(snn=net))
    # "additive" = 组合响应严格等于成分之并（纯加权求和），是 2026-12-25
    # 新增的失败态。生产 baseline 实测就是它：extra≈0、union_cov=1.0。
    assert result["verdict"] in ("generalizing", "mixed", "unknown",
                                 "additive"), result
    assert result["memorized_pairs"] == 0, result["details"]
    for d in result["details"]:
        assert d["n_c"] > 0, f"响应集为空 → 注入丢失: {d}"


@pytest.mark.skipif(not os.path.exists(_BASELINE), reason="baseline 网络不存在")
@pytest.mark.timeout(180)  # 18MB baseline 加载 + 15 次子网复制，实测约 40s，超 pytest.ini 的全局 30s
def test_baseline_is_detected_as_additive_not_generalizing():
    """回归护栏：生产 baseline 只能相加、不能组合，必须判 additive。

    这条是本次排查的总结论。若未来引入 AND 门后这里变回 generalizing，
    说明组合能力真的上来了；若它变成 memorizing，说明网络在背答案。
    无论哪种，变化都必须是**有意的**——所以用断言钉住当前事实。
    """
    from services.brain.snn_vectorized import load_snn
    # 必须走 SNNRegion：语义槽位（concept_slots）挂在 region 上，
    # 只传裸 net 会让 fallback_ids=True → verdict=unknown，测不到组合。
    from services.brain.snn_region import SNNRegion
    region = SNNRegion(_BASELINE)
    region.auto_save = False
    if region.snn is None:
        pytest.skip("baseline 加载失败")
    result = gp.generalization_health(region)
    assert result["verdict"] == "additive", (
        f"生产网络当前应被判为纯可加，实际 {result['verdict']}；"
        f"additive_ratio={result.get('additive_ratio')} "
        f"details={result['details']}")
    assert result["healthy"] is False
