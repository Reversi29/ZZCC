"""services/brain/test_id_alloc.py — id_alloc 单测

跑法：
    cd /Users/mac/ZZCC/services
    mkdir -p /tmp/idalloc_cfg
    BRAIN_CONFIG_DIR=/tmp/idalloc_cfg PYTHONPATH=interface \
        python3 -m pytest interface/services/brain/test_id_alloc.py -q --timeout=120

注意：**不要** `from services.brain import id_alloc` —— 那会触发
`services/brain/__init__.py` 整栈导入（broker/core/snn_region…，实测 12-47 秒）。
这里用 `importlib.util.spec_from_file_location` 按文件直接加载（实测 0.05 秒）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD_PATH = os.path.join(_HERE, "id_alloc.py")

_spec = importlib.util.spec_from_file_location("id_alloc", _MOD_PATH)
id_alloc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(id_alloc)  # type: ignore[union-attr]

REAL_DATA_DIR = id_alloc.repo_data_dir()
PLAN_ZONE = "plan.attractor"          # [22234, 22270)
MATH_ZONE = "math.perception"         # [24000, 24026)
DECISION_ZONE = "core.decision"       # [0, 200)


# ── 0. 加载方式 ───────────────────────────────────────────────


def test_loaded_by_path_without_package_import():
    """按路径加载 id_alloc，不会拖进 services/brain/__init__ 的重模块。

    注：pytest 自己会以 `interface.services.brain.test_id_alloc` 导入测试文件，
    从而触发 `interface.services.brain.__init__`（整栈导入），所以本测试放在
    **干净子进程**里跑，只验证「按路径加载 id_alloc」本身的行为。
    """
    import subprocess
    import textwrap

    code = textwrap.dedent(
        """
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location(
            "id_alloc", %r)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        heavy = [k for k in ("services.brain.core", "services.brain.snn_region",
                             "services.brain.broker", "services.brain.reasoning")
                 if k in sys.modules]
        print("HEAVY:" + ",".join(heavy))
        print("ZONES:" + str(len(m.ZONES)))
        print("PLAN:" + str(m.ZONES["plan.attractor"][:2]))
        print("READOUT:" + str(m.ZONES["readout.clock"][:2]))
        print("CLOCK:" + str(m.ZONES["clock.subnet"][:2]))
        print("LATCH:" + str(m.ZONES["latch.subnet"][:2]))
        """
    ) % _MOD_PATH
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "HEAVY:" in proc.stdout
    assert proc.stdout.strip().splitlines()[0] == "HEAVY:"
    assert "ZONES:29" in proc.stdout
    assert "PLAN:(22234, 22270)" in proc.stdout
    assert "READOUT:(208, 209)" in proc.stdout
    assert "CLOCK:(45210, 45213)" in proc.stdout
    assert "LATCH:(45270, 45276)" in proc.stdout


# ── 1. 正常分配 / 连续 / 不重复 ───────────────────────────────


def test_allocate_basic_in_zone():
    used = set()
    got = id_alloc.allocate(PLAN_ZONE, 1, used=used)
    assert got == [22234]
    lo, hi, _ = id_alloc.ZONES[PLAN_ZONE]
    assert all(lo <= n < hi for n in got)


def test_allocate_contiguous_and_no_duplicates():
    used = set()
    a = id_alloc.allocate(PLAN_ZONE, 3, used=used)
    assert a == [22234, 22235, 22236]
    assert a == sorted(a)
    used |= set(a)

    b = id_alloc.allocate(PLAN_ZONE, 2, used=used)
    assert b == [22237, 22238]
    assert set(a) & set(b) == set()
    used |= set(b)

    c = id_alloc.allocate(PLAN_ZONE, 4, used=used)
    assert c == [22239, 22240, 22241, 22242]
    assert len(set(a + b + c)) == 9


def test_allocate_count_larger_than_zone_raises():
    lo, hi, _ = id_alloc.ZONES[MATH_ZONE]
    with pytest.raises(id_alloc.IdExhausted) as ei:
        id_alloc.allocate(MATH_ZONE, hi - lo + 1, used=set())
    assert ei.value.zone == MATH_ZONE
    assert ei.value.requested == hi - lo + 1


def test_allocate_zero_count_is_value_error():
    with pytest.raises(ValueError):
        id_alloc.allocate(PLAN_ZONE, 0, used=set())


# ── 2. 耗尽 → IdExhausted，绝不回退 ──────────────────────────


def test_exhausted_zone_raises_and_never_falls_back():
    lo, hi, _ = id_alloc.ZONES[MATH_ZONE]
    used = set(range(lo, hi))
    with pytest.raises(id_alloc.IdExhausted) as ei:
        id_alloc.allocate(MATH_ZONE, 1, used=used)
    assert ei.value.zone == MATH_ZONE
    assert ei.value.available == 0
    # 关键：没有返回值，也就不可能落到 32-37 业务决策槽
    assert not hasattr(ei.value, "nid")


def test_protected_decision_slots_are_never_allocated():
    """32-37（决策）+ 38-39（补丁标记）永远不被自动分配。"""
    used = set(range(0, 200)) - id_alloc.PROTECTED_IDS
    with pytest.raises(id_alloc.IdExhausted):
        id_alloc.allocate(DECISION_ZONE, 1, used=used)

    # 即使 allow_protected=True 也不该被默认路径碰到
    got = id_alloc.allocate(DECISION_ZONE, 1, used=used, allow_protected=True)
    assert got == [32]  # 显式 opt-in 才允许


def test_protected_ids_excluded_even_when_not_in_used():
    got = id_alloc.allocate(DECISION_ZONE, 5, used=set())
    assert got == [0, 1, 2, 3, 4]
    assert not (set(got) & set(id_alloc.PROTECTED_IDS))


def test_allocate_contiguous_refuses_fragmented_zone():
    """碎片化到没有足够长的连续段 → allocate_contiguous 抛，不退化。"""
    used = set(range(22234, 22270))
    used -= {22250, 22260}          # 只剩两个孤立空位
    with pytest.raises(id_alloc.IdExhausted):
        id_alloc.allocate_contiguous(PLAN_ZONE, 2, used=used)
    # 宽松 allocate 可以退化取这两个孤立位
    assert id_alloc.allocate(PLAN_ZONE, 2, used=used) == [22250, 22260]


# ── 3. 已占用 ID 被跳过 ───────────────────────────────────────


def test_used_ids_are_skipped():
    used = {22234, 22235, 22240}
    got = id_alloc.allocate(PLAN_ZONE, 3, used=used)
    assert got == [22236, 22237, 22238]
    assert not (set(got) & used)

    got2 = id_alloc.allocate(PLAN_ZONE, 3, used=used | set(got))
    # 22239 只剩单点，22241-22269 是 29 长的连续段 → 优先取连续段
    assert got2 == [22241, 22242, 22243]
    assert not (set(got2) & (used | set(got)))


def test_exclude_argument_is_honored():
    got = id_alloc.allocate(PLAN_ZONE, 2, used=set(), exclude={22234})
    assert got == [22235, 22236]


def test_unknown_zone_raises():
    with pytest.raises(id_alloc.UnknownZone):
        id_alloc.allocate("no.such.zone", 1, used=set())
    with pytest.raises(id_alloc.UnknownZone):
        id_alloc.claim(1, "no.such.zone", owner="x")


# ── 4. claim 台账 ─────────────────────────────────────────────


def test_claim_visible_in_audit():
    id_alloc.clear_claims()
    try:
        rec = id_alloc.claim(24000, MATH_ZONE, owner="math_perception",
                             note="MATH_BASE")
        assert rec.nid == 24000
        assert rec.zone == MATH_ZONE
        assert rec.out_of_declared is False

        rep = id_alloc.audit(registry_path=os.path.join(REAL_DATA_DIR, "x"),
                             used=set())
        seen = {(c["nid"], c["zone"], c["owner"]) for c in rep["claims"]}
        assert (24000, MATH_ZONE, "math_perception") in seen

        # 领地用量把 claim 计入
        usage = rep["zone_usage"][MATH_ZONE]
        assert usage["used"] >= 1
        assert usage["free"] == usage["declared"] - usage["used"]

        # 幂等
        id_alloc.claim(24000, MATH_ZONE, owner="math_perception", note="MATH_BASE")
        assert len([c for c in id_alloc.claims()
                    if c.nid == 24000 and c.owner == "math_perception"]) == 1
    finally:
        id_alloc.clear_claims()


def test_claim_outside_declared_range_is_flagged():
    id_alloc.clear_claims()
    try:
        rec = id_alloc.claim(24143, MATH_ZONE, owner="math_perception")
        assert rec.out_of_declared is True
    finally:
        id_alloc.clear_claims()


def test_allocate_with_owner_records_claims():
    id_alloc.clear_claims()
    try:
        got = id_alloc.allocate(PLAN_ZONE, 2, used=set(), owner="plan_attractor")
        assert got == [22234, 22235]
        owned = {c.nid for c in id_alloc.claims() if c.owner == "plan_attractor"}
        assert {22234, 22235} <= owned
        assert id_alloc.claimed_ids() >= {22234, 22235}
    finally:
        id_alloc.clear_claims()


# ── 5. audit：490-501 撞车形态（自造注册表，不依赖可变运行数据）─────
#
# 注：2026-12-26 实测真实注册表上确有 12 处撞车（concept_slots 的
# 490-500 spatial_bin_* + 501 motion_low 与 etymology_channel.struct_nid
# 的 490-501 完全重叠）。2027-01-01 注册表重写后 concept_slots 只剩 220 起
# 的 24 个槽，真实冲突数归零 —— 断言若继续读 data/ 就会随运行数据漂移。
# 这里改为复刻当年的键名/取值形态写进 tmp_path，锁住的是「检测逻辑」本身。

REAL_CONFLICT_NIDS = set(range(490, 502))


def _write_490_501_registry(tmp_path):
    """复刻历史真实撞车：concept_slots 490-500 spatial_bin_83..93 + 501 motion_low，
    与 etymology_channel.struct_nid 490-501（rad:水 … sheng:余）逐位重叠。"""
    concept = {f"spatial_bin_{83 + i}": 490 + i for i in range(11)}
    concept["motion_low"] = 501
    (tmp_path / "neuro_registry.json").write_text(json.dumps({
        "concept_slots": concept,
        "next_concept_slot": 502,
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "etymology_channel.json").write_text(json.dumps({
        "struct_nid": {
            "rad:水": 490, "sheng:工": 491, "sheng:可": 492, "sheng:胡": 493,
            "sheng:每": 494, "rad:女": 495, "rad:子": 496, "sheng:亦": 497,
            "rad:是": 498, "rad:了": 499, "rad:𨸏": 500, "sheng:余": 501,
        },
        "next_dynamic": 502,
    }, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_audit_reports_490_501_conflict_shape(tmp_path):
    """490-501 共 12 个 nid 被 concept_slots 与 struct_nid 同时认领（形态锁定）。"""
    rep = id_alloc.audit(registry_path=str(_write_490_501_registry(tmp_path)),
                         used=set())
    conflicts = rep["conflicts"]
    nids = {c["nid"] for c in conflicts}
    assert REAL_CONFLICT_NIDS <= nids
    assert len(conflicts) == 12

    hit = {c["nid"]: c["claims"] for c in conflicts if c["nid"] in REAL_CONFLICT_NIDS}
    for nid in REAL_CONFLICT_NIDS:
        claims = hit[nid]
        assert any("concept_slots" in k for k in claims)
        assert any("etymology_channel" in k and "struct_nid" in k for k in claims)

    # 具体对应关系抽查
    assert any("spatial_bin_83" in k for k in hit[490])
    assert any("rad:水" in k for k in hit[490])
    assert any("motion_low" in k for k in hit[501])
    assert any("sheng:余" in k for k in hit[501])


def test_audit_real_registry_shape_is_well_formed():
    """真实注册表只查结构不查数值：冲突列表里每条都必须是 ≥2 个来源。"""
    rep = id_alloc.audit(registry_path=REAL_DATA_DIR, used=set())
    assert rep["sources"]["registry_ids"] > 0
    assert isinstance(rep["conflicts"], list)
    for c in rep["conflicts"]:
        assert len(c["claims"]) > 1
        assert all(isinstance(k, str) and k for k in c["claims"])


def test_audit_reports_declared_conflicts_and_usage_shape():
    rep = id_alloc.audit(registry_path=REAL_DATA_DIR, used=set())
    for key in ("conflicts", "empty_blocks", "zone_usage", "exhausted_zones"):
        assert key in rep
    for name, u in rep["zone_usage"].items():
        assert set(u) == {"declared", "used", "free", "pct"}
        assert u["declared"] == u["used"] + u["free"]
    # 全部声明区（数量随 ZONES 动态变化）都有 usage
    assert len(rep["zone_usage"]) == len(id_alloc.ZONES)


def test_audit_on_fake_registry(tmp_path):
    """构造假注册表：跨文件 + 跨表各一处撞车，其余不撞。"""
    (tmp_path / "neuro_registry.json").write_text(json.dumps({
        "concept_slots": {"foo": 10, "bar": 11},
        "output_actions": {"lex": 12},
        "input_types": {"chat": 40},
        "next_concept_slot": 13,
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "etymology_channel.json").write_text(json.dumps({
        "struct_nid": {"rad:水": 10, "rad:火": 99}, "next_dynamic": 100,
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "phoneme_channel.json").write_text(json.dumps({
        "struct_nid": {"init:j": 1000, "fin:i": 11}, "next_dynamic": 1001,
    }, ensure_ascii=False), encoding="utf-8")

    rep = id_alloc.audit(registry_path=str(tmp_path), used=set())
    hit = {c["nid"]: c["claims"] for c in rep["conflicts"]}
    assert set(hit) == {10, 11}
    assert any("concept_slots" in k for k in hit[10])
    assert any("etymology_channel" in k for k in hit[10])
    assert any("concept_slots" in k for k in hit[11])
    assert any("phoneme_channel" in k for k in hit[11])
    # 8 条 claim，去重后 6 个不同 nid：10,11,12,40,99,1000
    assert rep["sources"]["registry_ids"] == 6


def test_audit_reports_math_perception_drift_via_claim(tmp_path):
    """math.perception 声明 24000-24026，但 math_perception.SLOT_END = 24143。

    这段落在 output.region(7000-1000000) 声明范围内，区间判定看不见 —— 靠
    `claim(..., out_of_declared=True)` 显式登记，audit 的 claims 里能看见。
    """
    id_alloc.clear_claims()
    try:
        for nid in range(24000, 24144):
            id_alloc.claim(nid, MATH_ZONE, owner="math_perception")
        rep = id_alloc.audit(registry_path=str(tmp_path), used=set())
        drifted = [c for c in rep["claims"] if c["out_of_declared"]]
        assert len(drifted) == 24143 - 24026 + 1
        assert {c["nid"] for c in drifted} == set(range(24026, 24144))
        # 声明区间内的 26 个不算漂移
        inside = [c for c in rep["claims"] if not c["out_of_declared"]]
        assert len(inside) == 26
        # 用量把 claim 计入（含越界部分）
        assert rep["zone_usage"][MATH_ZONE]["used"] == 26
    finally:
        id_alloc.clear_claims()


def test_zone_overflow_unclaimed_only(tmp_path):
    """越界 = 占用落在任何声明区之外；被邻区/兜底大区覆盖的不算漂移。

    注：旧版用 1100-1109 当「无人认领空档」（当时 phoneme.pause 上界 1100），
    但 `concept.relay` 声明 [540, 1000000) 之后该段已被兜底覆盖 → 不再漂移。
    现改选真正未被任何区覆盖的空档 200-207 / 209-219。
    """
    # 200-207：core.decision [0,200) 之后、readout.clock [208,209) 之前的空档
    # → 归到上界最贴近的 core.decision
    rep = id_alloc.audit(registry_path=str(tmp_path),
                         used=set(range(200, 208)))
    ov = rep["zone_overflow"]
    assert len(ov) == 1
    assert ov[0]["zone"] == "core.decision"
    assert ov[0]["min_beyond"] == 200 and ov[0]["max_beyond"] == 207
    assert ov[0]["used_beyond"] == 8

    # 209-219 同时落在 core.decision(hi=200) 与 readout.clock(hi=209) 的漂移
    # 窗口里 → 去重后只报一次，归属上界更贴近的 readout.clock
    rep1 = id_alloc.audit(registry_path=str(tmp_path),
                          used=set(range(209, 220)))
    ov1 = rep1["zone_overflow"]
    assert len(ov1) == 1
    assert ov1[0]["zone"] == "readout.clock"
    assert ov1[0]["min_beyond"] == 209 and ov1[0]["max_beyond"] == 219
    assert ov1[0]["used_beyond"] == 11

    # 1100-1109 落在 concept.relay 声明 [540,1000000) 内 → 被兜底覆盖不算漂移
    rep2 = id_alloc.audit(registry_path=str(tmp_path),
                          used=set(range(1100, 1110)))
    assert rep2["zone_overflow"] == []

    # 7000-7099 属于 output.region 的声明范围，不算任何区的漂移
    rep3 = id_alloc.audit(registry_path=str(tmp_path),
                          used=set(range(7000, 7100)))
    assert rep3["zone_overflow"] == []


def test_audit_exhausted_zones(tmp_path):
    lo, hi, _ = id_alloc.ZONES[MATH_ZONE]
    used = set(range(lo, hi))
    rep = id_alloc.audit(registry_path=str(tmp_path), used=used)
    assert MATH_ZONE in rep["exhausted_zones"]
    assert rep["zone_usage"][MATH_ZONE]["free"] == 0


# ── 6. next_free_block ────────────────────────────────────────


def test_next_free_block_is_actually_free():
    used = {0, 1, 2, 5, 6, 7, 8, 9}
    blk = id_alloc.next_free_block(3, used=used, hi=50)
    assert blk == (10, 12)
    assert not (set(range(blk[0], blk[1] + 1)) & used)

    # 返回的确实是最大块（大小 10 vs 3）
    blk2 = id_alloc.next_free_block(1, used=used, hi=50)
    assert blk2 == (10, 10)


def test_next_free_block_none_when_no_room():
    used = set(range(0, 100))
    assert id_alloc.next_free_block(1, used=used, hi=100) is None
    assert id_alloc.next_free_block(200, used=set(), hi=100) is None


def test_next_free_block_deterministic_tie_break():
    """受保护区 32-39 默认算占用，切断了 15-59；最大块是 40-59。"""
    used = {10, 11, 12, 13, 14}
    blk = id_alloc.next_free_block(10, used=used, hi=60)
    assert blk == (40, 49)
    assert not (set(range(blk[0], blk[1] + 1)) & (used | id_alloc.PROTECTED_IDS))

    # allow_protected=True 时 15-59 连成一片，起点 15
    blk2 = id_alloc.next_free_block(10, used=used, hi=60, allow_protected=True)
    assert blk2 == (15, 24)


def test_next_free_block_tie_break_same_size():
    """同样大小 → 取起点最小的（确定性）。"""
    used = {0, 5} | set(id_alloc.PROTECTED_IDS)
    blk = id_alloc.next_free_block(4, used=used, hi=10, allow_protected=True)
    # 空闲段：1-4(4)、6-9(4) → 平手取起点小的
    assert blk == (1, 4)


# ── 7. 确定性 ─────────────────────────────────────────────────


def test_allocate_deterministic_same_input_same_output():
    used = {22234, 22238, 22239, 22245}
    first = id_alloc.allocate(PLAN_ZONE, 3, used=used)
    for _ in range(5):
        assert id_alloc.allocate(PLAN_ZONE, 3, used=used) == first
    assert first == [22235, 22236, 22237]
    # 传入顺序不影响结果（set 无序 → 内部排序）
    assert id_alloc.allocate(PLAN_ZONE, 3, used=list(reversed(sorted(used)))) == first


def test_audit_is_deterministic():
    rep1 = id_alloc.audit(registry_path=REAL_DATA_DIR, used=set())
    rep2 = id_alloc.audit(registry_path=REAL_DATA_DIR, used=set())
    assert rep1 == rep2


# ── 8. include_network 分支（小网络，不读 34MB）───────────────


def _write_small_network(tmp_path, n=100):
    neurons = [{"id": i, "type": "exc"} for i in range(n)]
    edges = [{"source": i, "target": i + 1, "weight": 0.5}
             for i in range(n - 1)]
    data = {
        "topology_version": 2,
        "num_neurons": n,
        "neurons": neurons,
        "edges": edges,
        "registered_at": {str(i): i for i in range(0, n, 10)},
        "recycled_nodes": [7, 8],
    }
    p = tmp_path / "snn_network.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_include_network_small_network(tmp_path):
    net = _write_small_network(tmp_path, 100)
    ids = id_alloc.network_ids(net)
    assert ids == set(range(100))

    used = id_alloc.collect_used(registry_path=str(tmp_path),
                                 include_network=True, network_path=net)
    assert set(range(100)) <= used
    # 注册表目录是 tmp（空），所以网络是唯一来源
    assert id_alloc.registry_used(str(tmp_path)) == set()

    got = id_alloc.allocate(DECISION_ZONE, 1, used=used)
    assert got == [100]          # 跳过 0-99 的网络占用

    rep = id_alloc.audit(registry_path=str(tmp_path),
                         include_network=True, network_path=net)
    assert rep["network_included"] is True
    assert rep["sources"]["network_ids"] == 100
    assert rep["zone_usage"][DECISION_ZONE]["used"] == 100


def test_allocate_default_used_excludes_network(monkeypatch):
    """回归（2026-12-26）：`allocate()` 默认 used=None 必须把网络占用计入。

    原实现走 `collect_used(include_network=False)`，只看注册表 689 个 nid，
    而生产网络有 22270 个 —— 实测 `allocate("plan.attractor", 2)` 返回
    `[22234, 22235]`，这两个 nid 在真实网络里已被占用。分配器返回已占用的
    ID 是最危险的失效模式，这条护栏锁住安全默认。
    """
    id_alloc.clear_claims()
    # 伪造「网络已占用 22234-22260」，注册表为空
    monkeypatch.setattr(id_alloc, "network_ids", lambda *a, **k: set(range(22234, 22261)))
    monkeypatch.setattr(id_alloc, "registry_used", lambda *a, **k: set())
    try:
        got = id_alloc.allocate(PLAN_ZONE, 2)
        assert not (set(got) & set(range(22234, 22261))), f"分配到了网络已占用的 id: {got}"
        # 显式传 used 时仍尊重调用方（不强制并网络）
        explicit = id_alloc.allocate(PLAN_ZONE, 2, used=set())
        assert explicit == [22234, 22235]
    finally:
        id_alloc.clear_claims()


def test_include_network_missing_file_is_graceful(tmp_path):
    ids = id_alloc.network_ids(str(tmp_path / "nope.json"))
    assert ids == set()
    used = id_alloc.collect_used(registry_path=str(tmp_path),
                                 include_network=True)
    assert used == set()


def test_collect_used_merges_registry_and_claims():
    id_alloc.clear_claims()
    try:
        id_alloc.claim(24001, MATH_ZONE, owner="probe")
        used = id_alloc.collect_used(registry_path=REAL_DATA_DIR,
                                     include_network=False)
        assert 24001 in used
        assert 490 in used          # 来自真实注册表
        assert 22234 not in used    # 未注册、未 claim
    finally:
        id_alloc.clear_claims()


# ── 9. 辅助 API ───────────────────────────────────────────────


def test_free_runs_and_free_ids():
    used = {22234, 22235, 22237}
    runs = id_alloc.free_runs(22234, 22240, used)
    assert runs == [(22236, 22236), (22238, 22239)]

    ids = id_alloc.free_ids(PLAN_ZONE, used={22234, 22235, 22237})
    assert ids[:3] == [22236, 22238, 22239]
    assert not (set(ids) & {22234, 22235, 22237})


def test_zone_usage_matches_audit():
    u = id_alloc.zone_usage(PLAN_ZONE, used={22234, 22235, 22240})
    assert u == {"declared": 36, "used": 3, "free": 33, "pct": 8.33}


def test_format_report_contains_key_sections(tmp_path):
    rep = id_alloc.audit(registry_path=str(_write_490_501_registry(tmp_path)),
                         used=set())
    text = id_alloc.format_report(rep, top=5)
    assert "id_alloc audit" in text
    assert "registry conflicts: 12" in text
    assert "plan.attractor" in text


def test_audit_on_startup_does_not_raise(tmp_path):
    rep = id_alloc.audit_on_startup(registry_path=str(tmp_path))
    assert rep["used_count"] == 0
