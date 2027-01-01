"""声明式子网专属区（id_zones.SUBNET_ZONES）不被发育器随机探索碰（2027-01-01）。

背景
----
latch 上线后检查存档发现：latch 的复位节点 45274（设计上「只当 clear_on 触发者、
不连边」）被概念区探索连到了 9932（w=0.453, step=5）；而且 45270-45275 六个节点
都在 `_dev_zones()["concept"]` 源池与 `_concept_targets()` 目标池里——发育器随时
可以再给它们长随机边（改权重 / 改时序 / 破坏 clear_on 语义）。

修复：`id_zones.SUBNET_ZONES` 声明「声明式子网专属区」，`subnet_zone_ids()` 给出
覆盖的 nid 集合；发育器四处排除：`_dev_zones`（源池）、`_concept_targets`（目标池）、
`_zone_targets`（目标池）、`_pick_inh_targets`（抑制靶点）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Neuron, NeuronType  # noqa: E402
from services.brain import development as dev_mod  # noqa: E402
from services.brain.development import DevelopmentDriver  # noqa: E402
from services.brain import id_zones  # noqa: E402


def _make_net(n=400):
    net = SNN()
    for i in range(n):
        nt = NeuronType.INPUT if i < 200 else NeuronType.EXCITATORY
        net.neurons.append(Neuron(id=i, neuron_type=nt, threshold=1.0))
        net.out_edges[i] = {}
    net.num_neurons = n
    # 全部登记为「已注册」——否则 _is_fill() 会把无边节点当 gap-fill 填充而排除
    net._registered_at = set(range(n))
    return net


def test_subnet_zone_ids_covers_declared_blocks():
    """SUBnet_ZONES 覆盖 clock.subnet(45210-45212) 与 latch.subnet(45270-45275)。"""
    ids = id_zones.subnet_zone_ids()
    for nid in (45210, 45211, 45212, 45270, 45271, 45272, 45273, 45274, 45275):
        assert nid in ids, "%d 应属声明式子网专属区" % nid
    # 尾部动态分配区（num_neurons 抬升后从 45276 起长）不能被误排除
    assert 45276 not in ids
    assert 208 not in ids        # 读出 208 在 readout.clock 单点区，不在 subnet 区


def test_dev_zones_excludes_declared_subnet_ids(monkeypatch):
    net = _make_net(400)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({250, 251}))
    d = DevelopmentDriver(net)
    pool = d._dev_zones()["concept"]
    assert 250 not in pool and 251 not in pool
    assert 252 in pool, "非专属区节点仍应参与探索"


def test_concept_targets_excludes_declared_subnet_ids(monkeypatch):
    net = _make_net(400)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({250}))
    d = DevelopmentDriver(net)
    tg = d._concept_targets()
    assert 250 not in tg
    assert 300 in tg


def test_zone_targets_excludes_declared_subnet_ids(monkeypatch):
    net = _make_net(400)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({250}))
    d = DevelopmentDriver(net)
    tg = d._zone_targets("concept")
    assert 250 not in tg


def test_inh_targets_exclude_declared_subnet_ids(monkeypatch):
    net = _make_net(400)
    net.neurons[300] = Neuron(id=300, neuron_type=NeuronType.INHIBITORY,
                              threshold=1.0)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({250}))
    d = DevelopmentDriver(net)
    cands = d._pick_inh_targets(300, zone=(200, 399))
    assert 250 not in cands


def test_evolve_steps_freezes_declared_subnet_edges(monkeypatch):
    """专属区边的 step 不被步长演化改写（实测 45148→45272 被改成 5 → latch 静默）。

    单条候选 + 时延证据 → 无保护时会被映射到 step=4；有保护则 step 恒 1。
    """
    def _net():
        net = _make_net(400)
        net.connect(250, 300, weight=0.6, step=1)
        net._recent_fire = {250: [10, 20, 30], 300: [11, 21, 31]}
        return net

    net = _net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({250}))
    d = DevelopmentDriver(net)
    assert d._evolve_steps(0) == 0
    assert net.out_edges[250][300].step == 1

    net2 = _net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d2 = DevelopmentDriver(net2)
    assert d2._evolve_steps(0) == 1
    assert net2.out_edges[250][300].step != 1


def test_evolve_steps_freezes_declared_config_edges(monkeypatch):
    """snn_subnets.json `edges` 里声明的边 step 不被步长演化改写（2027-01-01）。

    实测：logic_bit 中继叠加边 45153/45154→45463 声明 step=1（端点在概念区、
    无放电证据）被按权重分位改到 step 5 → 脉冲永远赶不上同一窗口的使能。
    """
    def _net():
        net = _make_net(400)
        net.connect(250, 300, weight=0.45, step=1)
        net._recent_fire = {250: [10, 20, 30], 300: [11, 21, 31]}
        return net

    net = _net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    monkeypatch.setattr(dev_mod, "_declared_edge_pairs",
                        lambda: frozenset({(250, 300)}))
    d = DevelopmentDriver(net)
    assert d._evolve_steps(0) == 0
    assert net.out_edges[250][300].step == 1

    net2 = _net()
    monkeypatch.setattr(dev_mod, "_declared_edge_pairs", lambda: frozenset())
    d2 = DevelopmentDriver(net2)
    assert d2._evolve_steps(0) == 1
    assert net2.out_edges[250][300].step != 1


def test_declared_edge_pairs_reads_config(monkeypatch, tmp_path):
    """_declared_edge_pairs 从配置 edges 读出 (src, tgt) 集合。"""
    p = tmp_path / "subnets.json"
    p.write_text(
        '{"version":1,"edges":[{"src":250,"tgt":300,"weight":0.45,"step":1}],'
        '"subnets":[]}', encoding="utf-8")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(p))
    assert dev_mod._declared_edge_pairs() == frozenset({(250, 300)})


def test_declared_edge_pairs_survives_schema_error(monkeypatch, tmp_path):
    """配置有 schema 错误时仍能读出声明边（2027-01-01 线上事故回归）。

    同一条边同时出现在 edges 与 edges_drop → load_subnet_config 抛 ValueError；
    旧实现整函数返回空集 → 冻结失效 → 3 条中继边 step 被改到 5。
    现在直接读原始 JSON，schema 非法只影响「应用」，不影响「冻结」。
    """
    p = tmp_path / "subnets_bad.json"
    p.write_text(
        '{"version":1,"edges":[{"src":250,"tgt":300,"weight":0.45,"step":1}],'
        '"edges_drop":[{"src":250,"tgt":300}],"subnets":[]}', encoding="utf-8")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(p))
    assert dev_mod._declared_edge_pairs() == frozenset({(250, 300)})


def test_declared_edge_pairs_bad_json_returns_empty(monkeypatch, tmp_path):
    """文件不是合法 JSON / 不存在 → 空集（不抛、不冻结）。"""
    p = tmp_path / "broken.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(p))
    assert dev_mod._declared_edge_pairs() == frozenset()
    monkeypatch.setenv("BRAIN_SNN_SUBNET_CONFIG", str(tmp_path / "nope.json"))
    assert dev_mod._declared_edge_pairs() == frozenset()


def test_repair_dormant_inhibitory_skips_declared_subnet_inh(monkeypatch):
    """声明式子网的抑制神经元（bind_readout 的 inh_0..3）不被当休眠抑制重连（2027-01-01 §8.20）。

    整合结构的 inh_b 只接收「该位=1 的 HOLD」+ 抑制数字槽（手写拓扑）；发育器
    若把它当休眠抑制自动接入无关兴奋输入，会让 0 位抑制误触发把数字槽压灭。
    """
    net = _make_net(400)
    net.neurons[300] = Neuron(id=300, neuron_type=NeuronType.INHIBITORY,
                              threshold=0.5, subnet="bind_readout")
    net.neurons[301] = Neuron(id=301, neuron_type=NeuronType.INHIBITORY,
                              threshold=0.5)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d = DevelopmentDriver(net)
    d._repair_dormant_inhibitory()
    assert not net.in_edges.get(300), "声明式子网抑制神经元不得被发育器接入"
    assert net.in_edges.get(301), "对照组：普通休眠抑制仍应被修复"


def test_repair_dormant_inhibitory_skips_zone_ids_without_subnet_tag(monkeypatch):
    """即使神经元没打 subnet 标签，落在声明的专属区里也跳过（双保险）。"""
    net = _make_net(400)
    net.neurons[300] = Neuron(id=300, neuron_type=NeuronType.INHIBITORY,
                              threshold=0.5)
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset({300}))
    d = DevelopmentDriver(net)
    d._repair_dormant_inhibitory()
    assert not net.in_edges.get(300)


# ── 2027-01-01 §8.20 上线事故：声明式子网抑制神经元被当「死抑制」重连 ──
# 现场：bind_readout 的 inh_0..3（46205-46208）fire_count==0 → _fill_inhibition_gaps
# 先 pop 掉全部出边（含声明边）再随机接活跃兴奋 → 12 条 undeclared 边、声明边被删。


def _declared_dead_inh_net():
    net = _make_net(400)
    net._registered_at = {}          # 生产是 dict（id → 注册时刻）
    net.neurons[300] = Neuron(id=300, neuron_type=NeuronType.INHIBITORY,
                              threshold=0.5, subnet="bind_readout")
    net.neurons[301] = Neuron(id=301, neuron_type=NeuronType.INHIBITORY,
                              threshold=0.5)
    net.connect(300, 350, weight=1.0, step=1)   # 声明边（手写拓扑）
    net.connect(301, 350, weight=1.0, step=1)   # 普通死抑制的旧边（可重连）
    return net


def test_fill_inhibition_gaps_keeps_declared_subnet_dead_inh(monkeypatch):
    """_fill_inhibition_gaps 的死抑制重连不得碰声明式子网成员（声明边原样保留）。"""
    net = _declared_dead_inh_net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d = DevelopmentDriver(net)
    res = d._fill_inhibition_gaps(target_ratio=10000)   # 大 ratio → 不新建
    assert res["dead_candidates"] == 1, "只有普通死抑制 301 算候选"
    assert res["repaired"] == 1
    assert set(net.out_edges.get(300, {})) == {350}, "声明边被删/被加边"
    assert net.out_edges.get(301), "对照组：普通死抑制应被重连"
    assert 350 not in net.out_edges[301], "对照组旧边应被替换"


def test_dead_inh_pool_excludes_declared_subnet(monkeypatch):
    """死抑制复用池不收录声明式子网成员（_next_inh_id 不会把它交给 _revive_dead_inh）。"""
    net = _declared_dead_inh_net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d = DevelopmentDriver(net)
    pool = d._dead_inh_pool()
    assert 300 not in pool and 301 in pool
    nid, reused = d._next_inh_id()
    assert (nid, reused) == (301, True)


def test_revive_dead_inh_refuses_declared_subnet(monkeypatch):
    """即便被直接调用，_revive_dead_inh 也拒绝复活声明式子网成员（边不动）。"""
    net = _declared_dead_inh_net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d = DevelopmentDriver(net)
    assert d._revive_dead_inh(300) == 0
    assert set(net.out_edges.get(300, {})) == {350}


def test_recycle_zero_neurons_skips_declared_subnet_lowact_inh(monkeypatch):
    """低活性抑制回收不回收声明式子网成员（fire_count==0 是手写拓扑的正常状态）。"""
    net = _declared_dead_inh_net()
    monkeypatch.setattr(dev_mod, "_declared_subnet_ids", lambda: frozenset())
    d = DevelopmentDriver(net)
    d.recycle_zero_neurons(time=1000, batch=10)
    assert 300 not in net._recycled
    assert net.neurons[300].threshold == 0.5
    assert 301 in net._recycled, "对照组：普通低活性抑制应被回收"
