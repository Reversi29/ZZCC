"""services/brain/id_alloc.py — 全局神经元 ID 分配器（唯一分配入口）

## 为什么需要这个模块

`id_zones.py` 把所有领地**声明**在一处，但它只做「声明 + 检测」，不负责
**分配**。于是每个模块仍在各写各的：

* `ConceptRegistry.register`：`_next_slot` 自增，越界后
  `return _CONCEPT_START + _stable_hash(concept, _MAX_CONCEPT_SLOTS - _CONCEPT_START)`
  ——**落回概念区内部**的哈希槽，与已有槽撞车。
* `OutputRegistry.register`：旧行为 `return 32 + _stable_hash(action, 6)`
  直接落回 **32-37 业务决策槽**（auto_approve/reject/escalate/flag/no_action/chat），
  随后 `_ensure_dynamic_output_neuron` 把它们的 type 改成 OUTPUT、阈值改成
  1.0 → 业务决策被正面污染。2026-12-26 P2 已改成从 `_output_floor` 起分配，
  但「回退」这个模式本身还在别处活着。
* 各模块自己的 `_XXX_BASE` 常量 + `max_id+1`：与 ZONES 声明漂移
  （实测 `math.perception` 声明 24000-24026，真实占用到 24143）。

缺陷的共同形状是：**领地耗尽时静默回退到别的区**。调用方拿到的 ID 看起来
合法，实际已经踩在别人的神经元上，症状表现为「概念乱放电」「字源注入打飞
数学槽」，根因却是 ID 撞车——极难定位。

本模块的定位：**领地耗尽就抛 `IdExhausted`，绝不回退**。宁可让调用方显式
处理（扩容领地 / 上报），也不要静默污染决策槽。

## 能力

    from services.brain import id_alloc

    # 1) 从真实占用推导空闲（注册表 + 可选网络文件）
    used = id_alloc.collect_used(include_network=False)

    # 2) 在领地内分配（越界即 IdExhausted）
    nids = id_alloc.allocate("plan.attractor", 2)      # → [22234, 22235]

    # 3) 已有模块的领地声明（不真分配，只登记）
    id_alloc.claim(24000, "math.perception", owner="math_perception")

    # 4) 全仓审计
    rep = id_alloc.audit()
    rep["conflicts"]        # 注册表层真实撞车（nid → 多个认领方）
    rep["zone_usage"]       # 每领地 {declared, used, free, pct}
    rep["empty_blocks"]     # 最大的连续空闲块
    rep["exhausted_zones"]  # 已满领地
    rep["zone_overflow"]    # 真实占用越出声明上界的领地（漂移检测）

## 导入约定（重要）

`services/brain/__init__.py` 会整栈导入 broker/core/snn_region…，实测 12-47 秒。
本模块是叶子模块，**不依赖包 __init__**：优先按文件路径直接加载同级
`id_zones.py`（实测 0.05 秒），只有找不到文件时才退回包导入。单测因此
可以 `importlib.util.spec_from_file_location` 直接加载本模块，不必等包导入。

## 确定性

同样的 `used` 集合 → 同样的分配结果（按 ID 升序；优先取最低起点的连续段）。
这是分配器的硬要求：重启后同一模块必须拿到同一批 nid，否则已连接的边
（实测字源通道 232 个 nid 涉及 2456 条边）全部指向错误目标。
"""

from __future__ import annotations

import json
import logging
import os
from bisect import bisect_left
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ── id_zones：声明层（唯一事实来源）───────────────────────────


def _import_id_zones():
    """加载 id_zones，避开 `services/brain/__init__.py` 的整栈导入。

    顺序：
      1. sys.modules 里已有（生产上被包导入过）→ 直接用；
      2. 同级文件直接按路径加载（0.05s，推荐路径）；
      3. 最后才退回 `from services.brain import id_zones`（12s+）。
    """
    import sys

    for name in ("services.brain.id_zones", "id_zones"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "ZONES"):
            return mod

    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "id_zones.py")
    if os.path.exists(path):
        import importlib.util

        # 父包已在 sys.modules 里（生产上包导入过）才占用正式模块名；
        # 否则用私有名，避免抢先注册一个「没有父包」的替身，让之后真正的
        # `services.brain.id_zones` 包导入拿到脏模块。
        parent_loaded = "services.brain" in sys.modules
        mod_name = ("services.brain.id_zones" if parent_loaded
                    else "id_alloc._id_zones")
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            return mod

    from services.brain import id_zones as mod  # type: ignore  # 兜底：慢路径

    return mod


id_zones = _import_id_zones()

#: 领地声明：zone → (lo, hi, desc)，左闭右开
ZONES: Dict[str, Tuple[int, int, str]] = id_zones.ZONES

# ── 常量 ─────────────────────────────────────────────────────

#: 注册表文件（相对配置目录）
REGISTRY_FILES: Tuple[str, ...] = (
    "neuro_registry.json",
    "etymology_channel.json",
    "phoneme_channel.json",
)

#: 注册表内按 nid 索引的表名
REGISTRY_TABLES: Tuple[str, ...] = (
    "concept_slots",
    "output_actions",
    "input_types",
    "struct_nid",
)

NETWORK_FILE = "snn_network.json"

#: 业务决策槽 32-37（auto_approve/reject/escalate/flag/no_action/chat）
#: + 38-39（v3 补丁标记）。任何自动分配都不得落在这里——这是 P2 缺陷的
#: 原始受害区。`allocate` 默认把它们当「已占用」，除非显式
#: `allow_protected=True`（只有创建固定槽的代码才该这么传）。
PROTECTED_IDS: frozenset = frozenset(range(32, 38)) | frozenset({38, 39})

#: 领地漂移检测窗口：声明上界之后多看多少个 nid
_DRIFT_WINDOW = 256


# ── 异常 ─────────────────────────────────────────────────────


class IdExhausted(Exception):
    """领地内没有足够空闲 ID。

    **绝不**在内部回退到别的区（尤其 32-37 决策槽）。调用方必须显式处理：
    扩领地 / 换 zone / 上报，而不是拿一个看起来合法的哈希 ID。

    Attributes:
        zone: 领地名
        requested: 请求数量
        available: 领地内实际空闲数量
        lo, hi: 领地区间 [lo, hi)
    """

    def __init__(self, zone: str, requested: int, available: int,
                 lo: int, hi: int) -> None:
        self.zone = zone
        self.requested = requested
        self.available = available
        self.lo = lo
        self.hi = hi
        super().__init__(
            "id_alloc: zone %r exhausted — requested %d, available %d in [%d, %d)"
            % (zone, requested, available, lo, hi)
        )


class UnknownZone(KeyError):
    """zone 名不在 ZONES 里（拼错或未声明）。"""

    def __init__(self, zone: str) -> None:
        self.zone = zone
        super().__init__(
            "id_alloc: unknown zone %r (declared: %s)"
            % (zone, ", ".join(sorted(ZONES)))
        )


# ── 目录定位 ─────────────────────────────────────────────────


def repo_data_dir() -> str:
    """仓库自带 data 目录：services/interface/data（本文件在 services/brain 下）。"""
    here = os.path.dirname(os.path.abspath(__file__))      # .../interface/services/brain
    interface = os.path.dirname(os.path.dirname(here))     # .../interface
    return os.path.join(interface, "data")


def _dedupe(paths: Iterable[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for p in paths:
        if not p:
            continue
        a = os.path.abspath(p)
        if a in seen:
            continue
        seen.add(a)
        out.append(a)
    return out


def registry_dirs(registry_path: Optional[str] = None) -> List[str]:
    """注册表目录候选。

    * 显式给 `registry_path`（目录或某个 json 文件）→ **只用它**；
    * 否则 `BRAIN_CONFIG_DIR` 优先，再补仓库自带 `services/interface/data`
      （探针/单测把 BRAIN_CONFIG_DIR 指到空临时目录时，仍能读到真实注册表；
      与 `combo_gate._config_dirs` 同哲学：静默读空比报错更危险）。
    """
    if registry_path:
        p = os.path.abspath(registry_path)
        # 是目录（存在）→ 目录；否则一律当文件路径取父目录
        # （不存在也可能是调用方给的「某 json 文件」路径）
        if os.path.isdir(p):
            return [p]
        return [os.path.dirname(p)]
    cands: List[str] = []
    env = os.environ.get("BRAIN_CONFIG_DIR")
    if env:
        cands.append(env)
    cands.append(repo_data_dir())
    return [d for d in _dedupe(cands) if os.path.isdir(d)]


# ── 注册表读取 ───────────────────────────────────────────────


def read_claims(registry_path: Optional[str] = None) -> Dict[str, Tuple[int, str]]:
    """读三份注册表，返回 claim_key → (nid, 源文件路径)。

    claim_key 形如 `neuro_registry.json:concept_slots:danger`。同名 claim 在
    多个候选目录出现时**先出现的目录优先**（BRAIN_CONFIG_DIR 覆盖仓库 data），
    避免同一个名字在两个目录各有一份 nid 被当成两次认领。
    """
    claims: Dict[str, Tuple[int, str]] = {}
    for d in registry_dirs(registry_path):
        for fname in REGISTRY_FILES:
            path = os.path.join(d, fname)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:  # 注册表坏了不能让分配器崩
                logger.warning("id_alloc: registry unreadable (%s: %s)", path, exc)
                continue
            if not isinstance(data, dict):
                continue
            for table in REGISTRY_TABLES:
                tbl = data.get(table)
                if not isinstance(tbl, dict):
                    continue
                for name, nid in tbl.items():
                    if isinstance(nid, bool) or not isinstance(nid, int):
                        continue
                    key = "%s:%s:%s" % (fname, table, name)
                    claims.setdefault(key, (nid, path))
    return claims


def claims_by_nid(registry_path: Optional[str] = None) -> Dict[int, List[str]]:
    """nid → 认领它的 claim_key 列表（升序）。"""
    out: Dict[int, List[str]] = {}
    for key, (nid, _path) in read_claims(registry_path).items():
        out.setdefault(nid, []).append(key)
    for nid in out:
        out[nid].sort()
    return out


def find_conflicts(registry_path: Optional[str] = None) -> List[Dict[str, object]]:
    """注册表层真实撞车：同一 nid 被多个注册表/表同时认领。

    返回 `[{nid, claims}]`，按 nid 升序。2026-12-26 实测真实注册表上有
    12 处（concept_slots 的 490-501 与 etymology_channel.struct_nid 重叠）；
    2027-01-01 注册表重写后 concept_slots 收敛到 220 起 24 个槽，真实冲突
    归零 —— 检测逻辑本身由 test_id_alloc 的 490-501 形态用例锁定。
    """
    out: List[Dict[str, object]] = []
    for nid, keys in sorted(claims_by_nid(registry_path).items()):
        if len(keys) > 1:
            out.append({"nid": nid, "claims": keys})
    return out


def registry_used(registry_path: Optional[str] = None) -> Set[int]:
    """注册表里出现的全部 nid。"""
    return {nid for nid, _p in read_claims(registry_path).values()}


# ── 网络文件读取（可选，34MB，慢）─────────────────────────────


def _network_path(network_path: Optional[str] = None,
                  registry_path: Optional[str] = None) -> Optional[str]:
    """定位 snn_network.json。

    显式 `network_path` 优先；否则只在 `registry_dirs(registry_path)` 里找。
    传入 `registry_path` 时**不会**回落到仓库 data —— 单测/探针指定了临时
    目录就必须只看那里，否则会意外加载 34MB 真实网络。
    """
    if network_path:
        p = os.path.abspath(network_path)
        return p if os.path.exists(p) else None
    for d in registry_dirs(registry_path):
        p = os.path.join(d, NETWORK_FILE)
        if os.path.exists(p):
            return p
    return None


def network_ids(network_path: Optional[str] = None,
                registry_path: Optional[str] = None) -> Set[int]:
    """网络文件里「存在的神经元」ID 集合。

    取 neurons[].id ∪ edges 的 source/target ∪ registered_at 的键。
    注意 recycled_nodes **不算占用**（它们是可以被复用的空位）。
    """
    p = _network_path(network_path, registry_path)
    if p is None:
        logger.info("id_alloc: no %s found, network occupancy skipped", NETWORK_FILE)
        return set()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        logger.warning("id_alloc: network unreadable (%s: %s)", p, exc)
        return set()
    if not isinstance(data, dict):
        return set()

    ids: Set[int] = set()
    for n in data.get("neurons") or ():
        nid = n.get("id") if isinstance(n, dict) else n
        if isinstance(nid, int) and not isinstance(nid, bool):
            ids.add(nid)
    for e in data.get("edges") or ():
        if not isinstance(e, dict):
            continue
        for k in ("source", "target"):
            v = e.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                ids.add(v)
    ra = data.get("registered_at")
    if isinstance(ra, dict):
        for k in ra:
            try:
                ids.add(int(k))
            except (TypeError, ValueError):
                continue
    return ids


# ── claim 台账（已有模块的领地声明）───────────────────────────


class Claim:
    """某个 nid 归某个模块使用的显式声明。

    刻意不用 `@dataclass`：本模块常被 `importlib.util.spec_from_file_location`
    按路径加载（避免拖进 `services/brain/__init__.py` 的整栈导入），此时模块
    可能没注册进 `sys.modules`，Python 3.14 的 dataclass 处理会
    `sys.modules.get(cls.__module__).__dict__` → AttributeError。普通类对
    加载方式不敏感。
    """

    __slots__ = ("nid", "zone", "owner", "note", "out_of_declared")

    def __init__(self, nid: int, zone: str, owner: str, note: str = "",
                 out_of_declared: bool = False) -> None:
        self.nid = nid
        self.zone = zone
        self.owner = owner
        self.note = note
        self.out_of_declared = out_of_declared   # True = 落在声明区间外（领地漂移）

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Claim):
            return NotImplemented
        return (self.nid, self.zone, self.owner, self.note,
                self.out_of_declared) == (other.nid, other.zone, other.owner,
                                          other.note, other.out_of_declared)

    def __hash__(self) -> int:
        return hash((self.nid, self.zone, self.owner, self.note,
                     self.out_of_declared))

    def __repr__(self) -> str:
        return ("Claim(nid=%r, zone=%r, owner=%r, note=%r, out_of_declared=%r)"
                % (self.nid, self.zone, self.owner, self.note,
                   self.out_of_declared))

    def as_dict(self) -> Dict[str, object]:
        return {
            "nid": self.nid,
            "zone": self.zone,
            "owner": self.owner,
            "note": self.note,
            "out_of_declared": self.out_of_declared,
        }


_CLAIMS: Dict[int, List[Claim]] = {}


def claim(nid: int, zone: str, owner: str, note: str = "") -> Claim:
    """显式声明 `nid` 属于 `zone` 的 `owner`（不分配，只登记）。

    用于把已有模块「已经写死的 BASE + 偏移」登记进来，让 audit 能看见。
    幂等：同一 (nid, zone, owner) 重复登记不会产生两条。

    落在声明区间外**不报错**（真实存在漂移，如 math.perception 实际用到
    24143），但会在 claim 记录里打 `out_of_declared=True` 并 warn，
    audit 的 `zone_overflow` 会汇总。
    """
    if zone not in ZONES:
        raise UnknownZone(zone)
    lo, hi, _desc = ZONES[zone]
    outside = not (lo <= nid < hi)
    if outside:
        logger.warning("id_alloc: claim %d outside declared zone %r [%d, %d)",
                       nid, zone, lo, hi)
    rec = Claim(nid=nid, zone=zone, owner=owner, note=note,
                out_of_declared=outside)
    bucket = _CLAIMS.setdefault(nid, [])
    for existing in bucket:
        if (existing.zone, existing.owner, existing.note) == (zone, owner, note):
            return existing
    bucket.append(rec)
    return rec


def claims() -> List[Claim]:
    """全部 claim 记录，按 (nid, owner) 升序。"""
    return sorted((c for v in _CLAIMS.values() for c in v),
                  key=lambda c: (c.nid, c.owner))


def claims_by_zone() -> Dict[str, List[Claim]]:
    out: Dict[str, List[Claim]] = {}
    for c in claims():
        out.setdefault(c.zone, []).append(c)
    return out


def claimed_ids() -> Set[int]:
    return set(_CLAIMS)


def clear_claims() -> None:
    """清空进程内 claim 台账（单测隔离用）。"""
    _CLAIMS.clear()


# ── 占用推导 ─────────────────────────────────────────────────


def collect_used(registry_path: Optional[str] = None,
                 include_network: bool = False,
                 network_path: Optional[str] = None,
                 include_claims: bool = True) -> Set[int]:
    """从真实来源推导「已占用」nid 集合。

    = 三份注册表的全部 nid
    ∪ 进程内 claim 台账（include_claims）
    ∪ 网络文件 neurons/edges/registered_at（include_network，34MB，慢）

    **不要只信 ZONES 声明**：声明是「谁认领了哪段」，真实占用才是「谁在用
    哪个 ID」。两者漂移正是 bug 温床。
    """
    used = registry_used(registry_path)
    if include_claims:
        used |= claimed_ids()
    if include_network:
        used |= network_ids(network_path, registry_path)
    return used


def describe_used(registry_path: Optional[str] = None,
                  include_network: bool = False,
                  network_path: Optional[str] = None) -> Dict[str, object]:
    """占用来源明细（audit 用）。"""
    reg = registry_used(registry_path)
    cl = claimed_ids()
    net = network_ids(network_path, registry_path) if include_network else set()
    return {
        "registry_dirs": registry_dirs(registry_path),
        "registry_ids": len(reg),
        "claimed_ids": len(cl),
        "network_ids": len(net),
        "network_path": (_network_path(network_path, registry_path)
                         if include_network else None),
        "total": len(reg | cl | net),
    }



def resolve_used(used: Optional[Iterable[int]] = None,
                 registry_path: Optional[str] = None,
                 include_network: Optional[bool] = None,
                 network_path: Optional[str] = None) -> Set[int]:
    """把「调用方给的 used」与「claim 台账」合成最终占用集合。

    claim 台账是显式声明（已有模块登记「这段归我」），无论调用方是否传
    `used` 都要计入——否则刚 claim 过的 ID 会被下一次 allocate 分出去。

    2026-12-26 修（安全默认）：`used=None` 时 **默认把网络文件也计入**
    （include_network=None → True）。原来的默认只看注册表（689 个 nid），
    而生产网络有 22270 个 nid —— 实测 `allocate("plan.attractor", 2)`
    会返回 `[22234, 22235]`，而这两个 nid 在真实网络里**已被占用**。
    分配器返回已占用的 ID 是最危险的失效模式，必须默认关掉。
    `network_ids()` 实测只要 0.04s（不是文档说的 34MB 慢），没有理由不默认开。
    调用方显式传 `include_network=False` 时仍按 false 处理。
    """
    inc = True if include_network is None else bool(include_network)
    base: Set[int] = (collect_used(registry_path, inc, network_path)
                      if used is None else set(used))
    return base | claimed_ids()


# ── 空闲段扫描 ───────────────────────────────────────────────


def _runs_from_sorted(sorted_used: List[int], lo: int, hi: int
                      ) -> Iterator[Tuple[int, int]]:
    """[lo, hi) 内极大空闲连续段，升序产出 (start, end_inclusive)。"""
    i = bisect_left(sorted_used, lo)
    cur = lo
    n = len(sorted_used)
    while i < n and sorted_used[i] < hi:
        v = sorted_used[i]
        if v > cur:
            yield (cur, v - 1)
        cur = v + 1
        i += 1
    if cur < hi:
        yield (cur, hi - 1)


def free_runs(lo: int, hi: int, used: Optional[Iterable[int]] = None,
              *, resolve: bool = True) -> List[Tuple[int, int]]:
    """[lo, hi) 内的空闲连续段列表。used=None 时从真实来源推导。"""
    used_set = resolve_used(used if resolve else set(used or ()))
    return list(_runs_from_sorted(sorted(used_set), lo, hi))


def free_ids(zone: str, used: Optional[Iterable[int]] = None) -> List[int]:
    """某领地内全部空闲 nid（升序，含 protected 排除）。"""
    lo, hi = _zone_range(zone)
    used_set = resolve_used(used)
    used_set |= PROTECTED_IDS
    return [nid for s, e in _runs_from_sorted(sorted(used_set), lo, hi)
            for nid in range(s, e + 1)]


def _zone_range(zone: str) -> Tuple[int, int]:
    if zone not in ZONES:
        raise UnknownZone(zone)
    lo, hi, _desc = ZONES[zone]
    return lo, hi


# ── 分配 ─────────────────────────────────────────────────────


def allocate(zone: str, count: int = 1,
             used: Optional[Iterable[int]] = None,
             *, owner: Optional[str] = None,
             exclude: Iterable[int] = (),
             allow_protected: bool = False) -> List[int]:
    """在 `zone` 内分配 `count` 个空闲 ID，返回升序列表。

    策略（确定性）：
      1. 优先取**最低起点**的、长度 ≥ count 的连续空闲段；
      2. 没有足够长的段时，退化为「按 ID 升序取前 count 个空闲」
         （尽量连续，但不保证）；
      3. 领地内空闲不足 → `IdExhausted`。

    **绝不跨区回退。** 领地满就是满——这是本模块存在的唯一理由：
    `OutputRegistry.register` / `ConceptRegistry.register` 耗尽时把 ID 哈希
    回固定区（32-37 / 概念区内部）会静默污染别人的神经元。

    Args:
        zone: ZONES 中的领地名
        count: 要分配几个
        used: 已占用集合；None = `collect_used()`（真实注册表 + claim 台账）
        owner: 若给出，分配结果自动 `claim()` 登记
        exclude: 额外视为占用的 ID（调用方本地黑名单）
        allow_protected: 是否允许落到 32-39 受保护区（默认不允许）
    """
    if count <= 0:
        raise ValueError("id_alloc.allocate: count must be > 0 (got %r)" % (count,))
    lo, hi = _zone_range(zone)
    size = hi - lo
    if count > size:
        raise IdExhausted(zone, count, 0, lo, hi)

    used_set: Set[int] = resolve_used(used)
    used_set |= set(exclude)
    if not allow_protected:
        used_set |= PROTECTED_IDS

    runs = list(_runs_from_sorted(sorted(used_set), lo, hi))

    for s, e in runs:
        if e - s + 1 >= count:
            picked = list(range(s, s + count))
            break
    else:
        avail = [nid for s, e in runs for nid in range(s, e + 1)]
        if len(avail) < count:
            raise IdExhausted(zone, count, len(avail), lo, hi)
        picked = avail[:count]

    # 自检：结果必须全在领地内（防止将来改策略时跨区）
    for nid in picked:
        if not (lo <= nid < hi):
            raise IdExhausted(zone, count, 0, lo, hi)

    if owner:
        for nid in picked:
            claim(nid, zone, owner, note="allocate")
    return picked


def allocate_contiguous(zone: str, count: int = 1,
                        used: Optional[Iterable[int]] = None,
                        **kwargs) -> List[int]:
    """只接受连续段：没有足够长的段就抛 `IdExhausted`（不退化）。"""
    lo, hi = _zone_range(zone)
    used_set: Set[int] = resolve_used(used)
    used_set |= set(kwargs.pop("exclude", ()) or ())
    if not kwargs.pop("allow_protected", False):
        used_set |= PROTECTED_IDS
    for s, e in _runs_from_sorted(sorted(used_set), lo, hi):
        if e - s + 1 >= count:
            picked = list(range(s, s + count))
            owner = kwargs.pop("owner", None)
            if owner:
                for nid in picked:
                    claim(nid, zone, owner, note="allocate_contiguous")
            return picked
    raise IdExhausted(zone, count, 0, lo, hi)


def next_free_block(size: int,
                    used: Optional[Iterable[int]] = None,
                    *, lo: int = 0,
                    hi: Optional[int] = None,
                    exclude: Iterable[int] = (),
                    allow_protected: bool = False) -> Optional[Tuple[int, int]]:
    """全仓找最大的连续空闲块，返回其中前 `size` 个 ID 的 (start, end_inclusive)。

    平手（同样大小）取起点最小者 → 确定性。没有足够大的块返回 None。

    Args:
        size: 需要的连续长度
        used: 已占用集合；None = 从真实来源推导
        lo/hi: 扫描范围（默认 0 到最大声明上界）
        exclude: 额外占用
    """
    if size <= 0:
        raise ValueError("id_alloc.next_free_block: size must be > 0 (got %r)" % (size,))
    if hi is None:
        hi = max(z[1] for z in ZONES.values())
    used_set: Set[int] = resolve_used(used)
    used_set |= set(exclude)
    if not allow_protected:
        used_set |= PROTECTED_IDS
    runs = list(_runs_from_sorted(sorted(used_set), lo, hi))
    if not runs:
        return None
    best = max(runs, key=lambda r: (r[1] - r[0] + 1, -r[0]))
    if best[1] - best[0] + 1 < size:
        return None
    return (best[0], best[0] + size - 1)


# ── 审计 ─────────────────────────────────────────────────────


def zone_usage(zone: str, used: Optional[Iterable[int]] = None) -> Dict[str, object]:
    """单个领地的用量：{declared, used, free, pct}。"""
    lo, hi = _zone_range(zone)
    used_set = resolve_used(used)
    n_used = sum(1 for nid in used_set if lo <= nid < hi)
    declared = hi - lo
    return {
        "declared": declared,
        "used": n_used,
        "free": declared - n_used,
        "pct": round(100.0 * n_used / declared, 2) if declared else 0.0,
    }


def _zone_overflow(used: Set[int], window: int = _DRIFT_WINDOW
                   ) -> List[Dict[str, object]]:
    """真实占用落在「任何声明区之外」、但紧邻某个领地之后的 id（漂移检测）。

    实测价值：当年 `phoneme_channel.json` 里有 1100-1109 这 10 个 nid，而
    phoneme.* 的声明最远只到 1100（`phoneme.pause`），这段**没有任何区认领**
    —— 别的模块来分配时会把它们当空闲，直接撞进音素槽。后来 `concept.relay`
    声明 [540, 1000000) 把这段兜住了（不再是漂移）；目前全 ZONES 未被覆盖的
    空档只剩 200-207、209-219（core.decision 与 readout.clock 之间的缝）。

    判定规则：
      * `hi <= nid < hi + window`；
      * `nid` 不在**任何**声明区内（被邻区覆盖的属于别区地盘，交
        `declared_conflicts` 报）；
      * 同一段越界只报一次（归属上界最贴近的那个区）。

    注：`math.perception` 声明 24000-24026 而实际用到 24143，这段落在
    `output.region`(7000-1000000) 声明范围内，靠区间判定发现不了；用
    `claim(24143, "math.perception", owner=...)` 登记后 `out_of_declared=True`
    即可在 `claims` / `zone_usage` 里看见。
    """
    candidates: List[Dict[str, object]] = []
    for name, (_lo, hi, _desc) in ZONES.items():
        beyond = sorted(n for n in used
                        if hi <= n < hi + window
                        and id_zones.zone_of(n) is None)
        if beyond:
            candidates.append({
                "zone": name,
                "declared_hi": hi,
                "used_beyond": len(beyond),
                "min_beyond": beyond[0],
                "max_beyond": beyond[-1],
            })

    deduped: Dict[Tuple[int, int, int], Dict[str, object]] = {}
    for c in candidates:
        key = (int(c["min_beyond"]), int(c["max_beyond"]), int(c["used_beyond"]))  # type: ignore[arg-type]
        prev = deduped.get(key)
        if prev is None or int(c["declared_hi"]) > int(prev["declared_hi"]):  # type: ignore[arg-type]
            deduped[key] = c

    out = list(deduped.values())
    out.sort(key=lambda d: (-int(d["used_beyond"]), str(d["zone"])))  # type: ignore[arg-type]
    return out


def audit(registry_path: Optional[str] = None,
          include_network: bool = False,
          network_path: Optional[str] = None,
          used: Optional[Iterable[int]] = None,
          *,
          empty_block_limit: int = 20) -> Dict[str, object]:
    """全仓 ID 审计。

    Returns:
        {
          "conflicts": [{"nid", "claims"}],            # 注册表层真实撞车
          "empty_blocks": [{"zone","lo","hi","size"}], # 最大连续空闲块（降序）
          "zone_usage": {zone: {declared, used, free, pct}},
          "exhausted_zones": [zone, ...],              # free == 0
          "declared_conflicts": [...],                 # ZONES 区间重叠（id_zones）
          "zone_overflow": [...],                      # 真实占用越出声明上界
          "claims": [{"nid","zone","owner",...}],      # 进程内 claim 台账
          "sources": {...},                            # 占用来源明细
          "used_count": int,
          "network_included": bool,
        }
    """
    used_set: Set[int] = resolve_used(used, registry_path,
                                     include_network, network_path)
    sorted_used = sorted(used_set)

    usage: Dict[str, Dict[str, object]] = {}
    blocks: List[Dict[str, object]] = []
    exhausted: List[str] = []
    for name in sorted(ZONES):
        lo, hi, _desc = ZONES[name]
        declared = hi - lo
        n_used = sum(1 for nid in used_set if lo <= nid < hi)
        usage[name] = {
            "declared": declared,
            "used": n_used,
            "free": declared - n_used,
            "pct": round(100.0 * n_used / declared, 2) if declared else 0.0,
        }
        if declared - n_used <= 0:
            exhausted.append(name)
        for s, e in _runs_from_sorted(sorted_used, lo, hi):
            blocks.append({"zone": name, "lo": s, "hi": e, "size": e - s + 1})

    blocks.sort(key=lambda b: (-int(b["size"]), str(b["zone"]), int(b["lo"])))  # type: ignore[arg-type]

    return {
        "conflicts": find_conflicts(registry_path),
        "empty_blocks": blocks[:max(0, empty_block_limit)],
        "zone_usage": usage,
        "exhausted_zones": exhausted,
        "declared_conflicts": id_zones.static_conflicts(),
        "zone_overflow": _zone_overflow(used_set),
        "claims": [c.as_dict() for c in claims()],
        "sources": describe_used(registry_path, include_network, network_path),
        "used_count": len(used_set),
        "network_included": bool(include_network),
    }


def format_report(result: Dict[str, object], top: int = 10) -> str:
    """把 audit 结果排成人读文本（启动日志 / 报告用）。"""
    lines: List[str] = []
    lines.append("== id_alloc audit ==")
    lines.append("used nids: %d (network included: %s)"
                 % (result.get("used_count", 0), result.get("network_included")))
    src = result.get("sources") or {}
    if isinstance(src, dict):
        lines.append("sources: registry=%s claimed=%s network=%s dirs=%s"
                     % (src.get("registry_ids"), src.get("claimed_ids"),
                        src.get("network_ids"), src.get("registry_dirs")))

    conflicts = result.get("conflicts") or []
    lines.append("registry conflicts: %d" % len(conflicts))
    for c in list(conflicts)[:top]:  # type: ignore[index]
        lines.append("  nid %s ← %s" % (c["nid"], c["claims"]))

    ov = result.get("zone_overflow") or []
    if ov:
        lines.append("zone overflow (真实占用越出声明上界): %d" % len(ov))
        for d in list(ov)[:top]:  # type: ignore[index]
            lines.append("  %s: declared_hi=%s used_beyond=%s max=%s"
                         % (d["zone"], d["declared_hi"], d["used_beyond"],
                            d["max_beyond"]))

    ex = result.get("exhausted_zones") or []
    if ex:
        lines.append("exhausted zones: %s" % ", ".join(str(z) for z in ex))

    usage = result.get("zone_usage") or {}
    if isinstance(usage, dict):
        lines.append("zone usage:")
        for name in sorted(usage):
            u = usage[name]
            lines.append("  %-18s %6s/%-6s free=%-6s %5.2f%%"
                         % (name, u["used"], u["declared"], u["free"], u["pct"]))

    blocks = result.get("empty_blocks") or []
    if blocks:
        lines.append("largest free blocks:")
        for b in list(blocks)[:top]:  # type: ignore[index]
            lines.append("  %-18s [%s, %s] size=%s"
                         % (b["zone"], b["lo"], b["hi"], b["size"]))
    return "\n".join(lines)


def audit_on_startup(registry_path: Optional[str] = None,
                     include_network: bool = False) -> Dict[str, object]:
    """启动期审计：只打日志，不抛异常（不能因为 ID 审计把服务启动搞挂）。"""
    result = audit(registry_path, include_network)
    n_conf = len(result.get("conflicts") or [])
    if n_conf:
        logger.warning("id_alloc: %d 个 nid 被多个注册表同时认领（ID 冲突）",
                       n_conf)
    ov = result.get("zone_overflow") or []
    if ov:
        logger.info("id_alloc: %d 个领地的真实占用越出声明上界", len(ov))
    return result


__all__ = [
    # 数据
    "ZONES", "PROTECTED_IDS", "REGISTRY_FILES", "REGISTRY_TABLES",
    "NETWORK_FILE", "Claim",
    # 异常
    "IdExhausted", "UnknownZone",
    # 目录 / 读取
    "repo_data_dir", "registry_dirs", "read_claims", "claims_by_nid",
    "find_conflicts", "registry_used", "network_ids",
    # claim 台账
    "claim", "claims", "claims_by_zone", "claimed_ids", "clear_claims",
    # 占用
    "collect_used", "describe_used", "resolve_used", "free_runs", "free_ids", "zone_usage",
    # 分配
    "allocate", "allocate_contiguous", "next_free_block",
    # 审计
    "audit", "format_report", "audit_on_startup",
]
