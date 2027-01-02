"""services/brain/id_zones.py — 全仓神经元 ID 领地声明（唯一事实来源）

## 为什么需要这个模块

ZZCC 的 SNN 网络有 40 多个模块，每个模块自己声明 `_XXX_BASE` 常量并用
`max_id+1` 或固定 BASE 分配 nid。**全仓没有统一的 ID 分配器**，于是同一段
nid 被两个模块各认领一次，症状极隐蔽：

    2026-12-26 实测：`etymology_channel._SHU_TYPE_BASE = 240` 与
    `math_trainer.CONCEPT_NID` 的 240-245 完全重叠。字「几」被判六书
    「象形」→ 槽 241，而 241 就是 `math_sqrt` 概念槽 → 字源通道把 241
    直接注入 input_neurons → **任何含「几」的算式都误放电 math_sqrt**
    （「3加5等于几」恒判 sqrt）。表面看是「概念乱放电」，根因是 ID 撞车。

同类撞车还有：concept_slots 的 12 个槽（490-500 spatial_bin_* + 501
motion_low）与 etymology_struct（490-721）重叠。

## 本模块的定位

**不是迁移工具**——迁移一个已连接的 nid 要重写它全部的入边/出边（实测
etymology 232 个 nid 涉及 2456 条边），风险远大于收益。

本模块做三件事：

1. **声明**：把每个模块的领地写在一处（`ZONES`），单一事实来源。
2. **检测**：`find_conflicts()` 扫描所有已注册 nid，找出被两个模块同时
   认领的 ID，启动期告警（`audit_on_startup()`）。
3. **保留新区**：`next_free_block()` 给出一个空闲 nid 块，新模块从这里
   分配，不再往概念区里塞。

哲学：ID 是**命名空间**，不是「哪个模块先创建谁就拥有」。命名空间必须
显式声明、可检测、可审计；隐式 `max_id+1` 分配是缺陷来源。

## 用法

    from services.brain import id_zones
    id_zones.audit_on_startup()          # 启动时调一次（只打日志，不抛异常）
    conflicts = id_zones.find_conflicts()  # 程序里查冲突
"""

from __future__ import annotations

import logging
import os
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 领地声明 ────────────────────────────────────────────────
# 每项：zone 名 → (lo, hi, 说明)。**左闭右开 [lo, hi)**。
# 只收录「按 ID 区间认领」的模块；用表查映射的（如 semantic_domain 的
# struct_to_domain）不是区间声明，不在此列。
ZONES: Dict[str, Tuple[int, int, str]] = {
    # 核心决策区（不可被任何模块复用）
    "core.decision":     (0,    200,   "决策槽/输入类型/动作槽 0-199，核心区"),
    # 概念区（220-540）；概念中继 2026-12-29 起改为**尾部动态分配**
    # （映射持久化于 neuro_registry.json 的 concept_relays），不再占 230-550
    # ——那段被概念槽（220-503）与字源槽（250-732）占满，是 A 类撞车根因。
    "concept.slot":      (220,  540,   "概念输入槽（_CONCEPT_START）"),
    "concept.relay":     (540,  1000000, "概念中继（尾部动态分配，映射见 concept_relays）"),
    # 学到的结构区
    "learn.region":      (2000, 5000,  "learning 区"),
    # 视觉 V1 / V2
    "v1.region":         (5000, 6000,  "V1 感知层"),
    "v2.concept":        (6000, 6050,  "V2 概念区"),
    "v2.free":           (6052, 7000,  "V2 自由区"),
    # 输出区（7000+，无界——这是 P1 修过的增殖源）
    "output.region":     (7000, 1000000, "输出区"),
    # 字源通道
    "etymology.input":   (240,  250,   "字源输入槽（_ETYMOLOGY_INPUT_BASE）"),
    "etymology.shu":     (240,  246,   "六书类型固定槽（_SHU_TYPE_BASE）"),
    "etymology.oracle":  (246,  247,   "甲骨文差异标记（_ORACLE_MARKER_NID）"),
    "etymology.dynamic": (250,  732,   "动态部首/声符（_DYNAMIC_STRUCT_BASE）"),
    "etymology.relay":   (250,  258,   "字源中继（_ETYMOLOGY_RELAY_BASE）"),
    # 音素通道
    "phoneme.input":     (1000, 1060,  "音素输入（_PHONEME_INPUT_BASE）"),
    "phoneme.fixed":     (1060, 1070,  "音素固定槽"),
    "phoneme.relay":     (1070, 1080,  "音素中继"),
    "phoneme.timbre":    (1080, 1088,  "音色"),
    "phoneme.f0":        (1088, 1092,  "基频轨迹"),
    "phoneme.pause":     (1092, 1100,  "停顿"),
    # 数学感知（2026-12-26 接入）
    "math.perception":   (24000, 24026, "数学感知槽（MATH_BASE..SLOT_END）"),
    # 其他
    "semantic.domain":   (260,  280,   "语义域神经元（_DOMAIN_NEURON_BASE）"),
    "plan.attractor":    (22234, 22270, "规划吸引子（_PLAN_BASE，2026-12-26 从 240 迁出）"),
    "bitcode.pool":      (600,  620,   "bitcode 池（BIT_POOL_START）"),
    # 读出神经元（单点区）：snn_subnets.json 里 clock 子网 [22234,22235] 的
    # 读出神经元 208（EXC, thr=1.0, 无出边, subnet="readout"）。登记为专属区，
    # 避免 id_alloc 把 208 当空闲 id 再分配出去。
    "readout.clock":     (208,  209,   "时钟子网专用读出神经元（208）"),
    # 时钟子网专属区（2026-12-31 新增）：网络尾 45210 起划一段固定块，
    # 放 2 节点 persist 环 + 1 个种子输入神经元（由 data/snn_subnets.json 的
    # 顶层 neurons/edges/firings 声明式创建）。内部 0..45209 无空洞且必须
    # 避开 plan.attractor (22234,22270) 等既有区，所以只能落在网络尾。
    # **只能开 3 个槽**：`concept.relay`/`output.region` 等尾部动态分配从
    # `num_neurons` 起顺序取号（实测建出这 3 个后 num_neurons=45213，随后
    # 运行期新神经元就从 45213 开始长），多开的部分会被动态分配占掉。
    # 读出神经元复用 readout.clock 的 208，不在此区内。
    "clock.subnet":      (45210, 45213, "时钟子网：2 节点 persist 环 + 种子输入（45210-45212）"),
    # ── latch 子网（2026-12-31，B 方案第二步）──
    # 8 神经元最小 latch 的 6 个新节点（时钟环复用 clock.subnet 的 45210/45211，
    # 读出复用 45210 这条沿，不再另开环）：45270 保持位 H0、45271 保持位 H1、
    # 45272 置位 S0、45273 置位 S1、45274 复位 R、45275 读出 O。
    # 取号时实测主网与影子网 `num_neurons` 均为 45270（0..45269 无空洞），
    # 建出这 6 个后 num_neurons 抬到 45276，尾部动态分配从 45276 起长。
    # **同样只能开 6 个槽**（多开的部分会被运行期动态分配占掉，见上）。
    "latch.subnet":      (45270, 45276, "latch 子网：2 位保持 + 2 路置位 + 复位 + 读出（45270-45275）"),
    # ── 位读出对（2027-01-01 第七步：每 bit 一条读出）──
    # bit2 那条读出的 4 个节点，取当时主网尾 num_neurons=45809 顺序分配：
    # 45809 O1（位读出）、45810 logic_bit2 概念槽、45811 logic_bit2 中继、
    # 45812 logic_bit2 读出槽（output）。声明在 data/snn_subnets.json。
    "latch.readout":     (45809, 45813, "位读出对：bit2 的 O1/概念槽/中继/读出槽（45809-45812）"),
    # ── 整合结构（2027-01-01 Phase 1+2：bind.result 真 AND 门 + 数字字槽）──
    # 取当时主网尾 num_neurons=46183 顺序分配 31 个节点（声明在
    # data/snn_subnets.json）：
    #   bit1 读出链 46183-46188（S/H/O/槽/中继/读出槽）
    #   bit0 读出链 46189-46194
    #   数字字槽 lexeme:零…九 46195-46204（output）
    #   0 位抑制神经元 inh_0..3 46205-46208（type=inh）
    #   bit_valid 46209 / bind_l 46210 / lexeme:结果是 46211 /
    #   bind_g 46212 / bind:result 46213
    "bind.readout":      (46183, 46214, "整合结构：bit1/bit0 读出 + 数字字槽 + 抑制 + 绑定门（46183-46213）"),
    # ── 整合结构 Phase 3 + 模板泛化（2027-01-02）──
    # 取当时主网尾 num_neurons=47130 顺序分配 10 个节点（声明在
    # data/snn_subnets.json 的子网 bind_templates）：
    #   两位数字字槽 十/十一/十二/十三/十四/十五 47130-47135（output）
    #   lexeme:一共 47136（output，R 路） / bind:sum 的 G 47137 /
    #   bind:sum 47138（output）/ 线索输入槽 47139（input）
    "bind.templates":    (47130, 47140, "整合模板：两位数字字槽 十…十五 + bind:sum 门（47130-47139）"),
}

# 冲突白名单：某些「重叠」是设计上有意的。键是 frozenset(zone_a, zone_b)。
# concept.relay 与 output.region 共享尾部：中继与动态输出槽都从
# `num_neurons` 起顺序分配（分配即 add_neuron 使 num_neurons+1），
# 实际 nid 由各自的 registry 映射决定，不会撞车。
_ALLOWED_OVERLAP: frozenset = frozenset({
    frozenset(("concept.relay", "output.region")),
    # clock.subnet 是尾部固定静态块（45210-45212）：concept.relay / output.region
    # 都从 `num_neurons` 起顺序分配（floor = max(num_neurons, ...)），而时钟神经元
    # 一旦声明创建，num_neurons 就抬到 45213，中继/输出槽从 45213 起长，
    # 不会再落进这 3 个槽，故与两个尾部动态区的区间重叠是设计上有意的
    # （与上面那条同理）。
    frozenset(("clock.subnet", "concept.relay")),
    frozenset(("clock.subnet", "output.region")),
    # latch.subnet 同理：尾部固定静态块（45270-45275），建出即把 num_neurons 抬到
    # 45276，中继/输出槽从 45276 起长，不会再落进这 6 个槽。
    frozenset(("latch.subnet", "concept.relay")),
    frozenset(("latch.subnet", "output.region")),
    # latch.readout 同理：位读出对 45809-45812 是尾部固定静态块，建出即把
    # num_neurons 抬到 45813，中继/输出槽从 45813 起长。
    frozenset(("latch.readout", "concept.relay")),
    frozenset(("latch.readout", "output.region")),
    # bind.readout 同理：整合结构 46183-46213 是尾部固定静态块，建出即把
    # num_neurons 抬到 46214，中继/输出槽从 46214 起长。
    frozenset(("bind.readout", "concept.relay")),
    frozenset(("bind.readout", "output.region")),
    # bind.templates 同理：47130-47139 是尾部固定静态块，建出即把 num_neurons
    # 抬到 47140，中继/输出槽从 47140 起长。
    frozenset(("bind.templates", "concept.relay")),
    frozenset(("bind.templates", "output.region")),
})

#: 声明式子网专属区（2027-01-01）。**发育器的随机探索 / 增殖 / 抑制补齐
#: 一律不得进入这些区间**——它们是 snn_subnets.json 声明创建的静态拓扑，
#: 被随机边改写会破坏时序（实测：latch 的复位节点 45274 被探索连到 9932；
#: 时钟环的边被步长演化改过 6→3）。新增声明式子网时要把它的 zone 名
#: 加进来，否则发育器会把它的节点当普通概念神经元对待。
SUBNET_ZONES: Tuple[str, ...] = (
    "clock.subnet", "latch.subnet", "latch.readout", "bind.readout",
    "bind.templates")


def subnet_zone_ids() -> frozenset:
    """声明式子网专属区覆盖的全部 nid（供发育器排除）。"""
    out = set()
    for _name in SUBNET_ZONES:
        _lo, _hi, _ = ZONES[_name]
        out.update(range(int(_lo), int(_hi)))
    return frozenset(out)


def _overlap(a: Tuple[int, int, str], b: Tuple[int, int, str]) -> Optional[Tuple[int, int]]:
    """两个 [lo, hi) 区间的交集，空则 None。"""
    lo = max(a[0], b[0])
    hi = min(a[1], b[1])
    return (lo, hi) if lo < hi else None


def static_conflicts() -> List[Dict[str, object]]:
    """声明层冲突：两个 zone 的区间本身重叠。

    注意：**不是所有重叠都是 bug**——`concept.slot`(220-540) 与
    `etymology.input`(240-250) 重叠是真实撞车（历史遗留）。这里只报告，不自动修。
    2026-12-29 起 `concept.relay` 改为尾部动态分配（540-1000000），
    与 `output.region` 的重叠在 `_ALLOWED_OVERLAP` 中声明为有意共享尾部。
    """
    out: List[Dict[str, object]] = []
    names = list(ZONES.keys())
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if frozenset((a, b)) in _ALLOWED_OVERLAP:
                continue
            ov = _overlap(ZONES[a], ZONES[b])
            if ov:
                out.append({
                    "a": a, "b": b, "range": ov,
                    "size": ov[1] - ov[0],
                    "desc_a": ZONES[a][2], "desc_b": ZONES[b][2],
                })
    out.sort(key=lambda d: -int(d["size"]))  # type: ignore[arg-type]
    return out


def find_conflicts(registry_path: Optional[str] = None) -> List[Dict[str, object]]:
    """实际注册层冲突：同一 nid 被两个「注册表」同时认领。

    读 `neuro_registry.json`（concept_slots/output_actions/input_types）与
    `etymology_channel.json`（struct_nid）、`phoneme_channel.json`
    （struct_nid），两两求交。

    返回 [{nid, claims: [表名, ...]}]，只报真实撞车。
    """
    import json

    config_dir = os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data")

    def _load(name: str) -> Dict[str, int]:
        p = os.path.join(config_dir, name)
        if not os.path.exists(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            return {}
        out: Dict[str, int] = {}
        for key in ("concept_slots", "output_actions", "input_types", "struct_nid",
                    "concept_relays"):
            v = d.get(key)
            if isinstance(v, dict):
                for k, nid in v.items():
                    if isinstance(nid, int):
                        out[f"{name}:{key}:{k}"] = nid
        return out

    claims_by_nid: Dict[int, List[str]] = {}
    for fname in ("neuro_registry.json", "etymology_channel.json",
                  "phoneme_channel.json"):
        for claim, nid in _load(fname).items():
            claims_by_nid.setdefault(nid, []).append(claim)

    conflicts: List[Dict[str, object]] = []
    for nid, claims in sorted(claims_by_nid.items()):
        if len(claims) > 1:
            conflicts.append({"nid": nid, "claims": sorted(claims)})
    return conflicts


def zone_of(nid: int) -> Optional[str]:
    """nid 落在哪个声明区（多区重叠时返回第一个匹配）。"""
    for name, (lo, hi, _desc) in ZONES.items():
        if lo <= nid < hi:
            return name
    return None


def zone_claims(lo: int, hi: int) -> List[str]:
    """与 [lo, hi) 有交集的全部声明区名。"""
    out = []
    for name, (zlo, zhi, _desc) in ZONES.items():
        if max(lo, zlo) < min(hi, zhi):
            out.append(name)
    return out


def next_free_block(start: int, size: int,
                    used: Optional[Iterable[int]] = None) -> int:
    """从 start 起找一个连续 size 个空闲 nid 的块。

    用于**新模块**分配，避免再往概念区里塞。used 是已知占用的 nid 集合
    （传 snn.neurons 的 keys 或 registry 的全部 value）。
    """
    used_set = set(used or ())
    nid = start
    run = 0
    while True:
        if nid in used_set:
            run = 0
        else:
            run += 1
            if run >= size:
                return nid - run + 1
        nid += 1
        if nid > start + 1_000_000:  # 防御：不可能有这么大的空洞
            raise RuntimeError(f"next_free_block: no free block of {size} from {start}")


def audit_on_startup() -> int:
    """启动期审计：声明层 + 注册层冲突，打日志。返回注册层冲突数。

    只打日志不抛异常——生产上不能因为 ID 审计把服务启动搞挂。调用方拿
    返回值自行决定是否告警升级。
    """
    reg = find_conflicts()
    if reg:
        logger.warning(
            "id_zones: %d 个 nid 被多个注册表同时认领（ID 冲突）: %s",
            len(reg),
            ", ".join(f"{c['nid']}←{c['claims']}" for c in reg[:10]),
        )
    st = static_conflicts()
    if st:
        logger.info("id_zones: %d 处声明层区间重叠（可能是有意的层级复用）", len(st))
    return len(reg)
