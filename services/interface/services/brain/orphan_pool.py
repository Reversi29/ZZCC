"""services/brain/orphan_pool.py — 孤岛池：小连通分量的只读索引 + 受控征用 + 空闲中继

背景（2026-12-30 排查）
----------------------
拓扑图外围有 4400+ 个与主分量不连通的小网络（2-15 节点，树形，单向，
边权重全在 0.35-0.55，12460/12469 从未放电）。成因：

  · semantic_domain 稀疏分配域/中继神经元时从 num_neurons 起跳，gap-fill
    出约 1.9 万默认 EXC 神经元（threshold 1.0、无边、不在 registered_at）；
  · development._explore_zone 概念区把「无边无入」的死端当优先源，随机
    连到概念区另一个随机节点 —— 同轮内死端串死端，长成 2-15 节点的树；
  · 这些边的权重 0.35-0.55 < 中继阈值 1.0，单脉冲传不过去 → 永不放电 →
    无 STDP 强化 → _evolve_steps 把无证据弱边按权重分位推到 step 5/6 →
    更传不到 → 自锁；keep_weight=0.2 < 0.35，修剪也不碰它们。

SNN 自身没有「连通分量」概念（每个节点只知道自己连了谁），所以「让大网知道
孤岛的存在」必须靠一层 SNN 之外的**结构索引**（本模块）：

  1. OrphanPool        —— 只读：并查集分量 → 小分量最长有向路径 → 池条目
  2. recruit()         —— 受控征用：把池中一条路径接成 src→…→dst 的定向链，
                          总延迟归一为 need_delay，权重/阈值归一为「能传导」
  3. verify / release  —— 验收：观察窗口内链上 fire_count 上升 → 保留；否则还原释放
  4. free_relay_nodes  —— 培育（development._cultivate_chains）用的空闲中继节点

设计约束
--------
· 池只读：不改图；只有 recruit / release 显式动作才写图，且必须过 ledger 记账。
· 不新建神经元：征用与培育都只用**已存在**的空闲节点，杜绝新的 gap-fill 来源。
· 可回滚：recruit 前记录原 (step, weight, threshold, 登记状态)，release 逐条还原。
"""
from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("brain.orphan_pool")

POOL_MAX_COMP = 64                 # ≤ 此规模的连通分量视为孤岛（与 graph_layout._SMALL_COMP_MAX 同）
RELAY_MIN_ID = 220                 # 空闲中继候选最小 id（<220 是核心/发育区，不征用）
_EXPR_MODE_BASE = 2940             # 表达模式专属槽（不征用）
_EXPR_MODE_END = 2943
DEFAULT_RELAY_WEIGHT = 1.2         # 中继边权重（> 中继阈值 0.6，单脉冲必过）
DEFAULT_RELAY_THRESHOLD = 0.6      # 中继神经元阈值（原 1.0，降阈使链能传导）
DEFAULT_STEP_MAX = 6               # 单边步长上限（与 production step 分布一致）
DEFAULT_DST_WEIGHT = 0.9           # 末跳权重（亚阈值：单发不触发决策，靠空间求和）
DEFAULT_NEED_DELAY = 6             # 未指定总延迟时的默认值
RECRUIT_PROVENANCE = "recruit:orphan"  # 征用边的 provenance 标记（发育不重写其步长）


def _type_val(n: Any) -> str:
    """取神经元类型字符串（兼容枚举与字符串存储）。"""
    t = getattr(n, "neuron_type", None)
    if t is None:
        return "exc"
    return t.value if hasattr(t, "value") else str(t)


def split_steps(total: int, hops: int, step_max: int = DEFAULT_STEP_MAX) -> List[int]:
    """把 total 步总延迟均摊到 hops 节上（每节 ∈ [1, step_max]，余数给前几节）。"""
    if hops <= 0:
        return []
    if total < hops or total > hops * step_max:
        raise ValueError(
            f"total={total} 无法均摊到 {hops} 节（每节需 ∈[1,{step_max}]）")
    base, rem = divmod(int(total), int(hops))
    return [base + 1] * rem + [base] * (hops - rem)


# ── 池条目 ───────────────────────────────────────────────────────────
@dataclass
class OrphanPath:
    """池中一条候选路径（小分量里最长有向链，head → … → tail）。"""
    comp_id: int
    nodes: Tuple[int, ...]          # head → … → tail 顺序
    steps: Tuple[int, ...]          # 与 nodes 相邻对一一对应（len = hops）
    weights: Tuple[float, ...]
    size: int = 0                   # 分量节点数
    extra_edges: int = 0            # 不在路径上的边数（分支）
    status: str = "free"            # free / reserved / used
    consumer: Optional[str] = None

    @property
    def hops(self) -> int:
        return len(self.nodes) - 1

    @property
    def head(self) -> int:
        return self.nodes[0]

    @property
    def tail(self) -> int:
        return self.nodes[-1]

    @property
    def step_sum(self) -> int:
        return int(sum(self.steps))

    @property
    def gain(self) -> float:
        """信号强度估计：权重连乘（0.5^hops，孤岛典型 hops=3 → 0.125）。"""
        g = 1.0
        for w in self.weights:
            g *= max(0.0, float(w))
        return g

    def edges(self) -> List[Tuple[int, int]]:
        return [(self.nodes[i], self.nodes[i + 1]) for i in range(self.hops)]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "comp_id": self.comp_id,
            "nodes": list(self.nodes),
            "head": self.head,
            "tail": self.tail,
            "hops": self.hops,
            "step_sum": self.step_sum,
            "gain": round(self.gain, 4),
            "size": self.size,
            "extra_edges": self.extra_edges,
            "status": self.status,
            "consumer": self.consumer,
        }


# ── 只读索引 ─────────────────────────────────────────────────────────
class OrphanPool:
    """小连通分量索引（只读）。"""

    def __init__(self, nodes: Iterable[int], edges: Iterable[Sequence],
                 node_types: Optional[Dict[int, str]] = None,
                 max_comp: int = POOL_MAX_COMP):
        self.max_comp = int(max_comp)
        self.node_types: Dict[int, str] = dict(node_types or {})
        self.paths: List[OrphanPath] = []
        self.isolated: List[int] = []
        self.main_size = 0
        self.cyclic_comps = 0
        self.n_components = 0
        self.n_small_nodes = 0
        self.built_at = time.time()
        self._by_comp: Dict[int, OrphanPath] = {}
        self._build(nodes, edges)

    # -- 构建 --------------------------------------------------------
    def _build(self, nodes: Iterable[int], edges: Iterable[Sequence]) -> None:
        ids = list(dict.fromkeys(int(n) for n in nodes))
        idx = {nid: i for i, nid in enumerate(ids)}
        n = len(ids)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        adj_out: Dict[int, List[Tuple[int, float, int]]] = collections.defaultdict(list)
        adj_in: Dict[int, List[int]] = collections.defaultdict(list)
        seen_edge: Dict[Tuple[int, int], Tuple[float, int]] = {}
        for e in edges:
            s, t = int(e[0]), int(e[1])
            a = idx.get(s)
            b = idx.get(t)
            if a is None or b is None or a == b:
                continue
            w = float(e[2]) if len(e) > 2 else 0.5
            st = int(e[3]) if len(e) > 3 else 1
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb
            key = (a, b)
            prev = seen_edge.get(key)
            if prev is None or st < prev[1]:
                seen_edge[key] = (w, st)
        for (a, b), (w, st) in seen_edge.items():
            adj_out[a].append((b, w, st))
            adj_in[b].append(a)

        groups: Dict[int, List[int]] = collections.defaultdict(list)
        for i in range(n):
            groups[find(i)].append(i)
        comps = sorted(groups.values(), key=len, reverse=True)
        self.n_components = len(comps)
        big = comps[0] if (comps and len(comps[0]) > self.max_comp) else None
        self.main_size = len(big) if big is not None else 0

        for comp in comps:
            if comp is big:
                continue
            if len(comp) == 1:
                self.isolated.append(ids[comp[0]])
                continue
            self.n_small_nodes += len(comp)
            comp_set = set(comp)
            comp_edges = sum(
                len([1 for v, _w, _s in adj_out[u] if v in comp_set]) for u in comp)
            res = self._longest_path(comp, comp_set, adj_out, adj_in)
            if res is None:
                self.cyclic_comps += 1
                continue
            path_local, steps, weights = res
            comp_id = len(self.paths)
            p = OrphanPath(
                comp_id=comp_id,
                nodes=tuple(ids[i] for i in path_local),
                steps=tuple(steps),
                weights=tuple(weights),
                size=len(comp),
                extra_edges=max(0, comp_edges - len(steps)),
            )
            self.paths.append(p)
            self._by_comp[comp_id] = p
        self.isolated.sort()

    @staticmethod
    def _longest_path(comp: List[int], comp_set: Set[int],
                      adj_out: Dict[int, List[Tuple[int, float, int]]],
                      adj_in: Dict[int, List[int]]):
        """分量内最长有向简单路径（DAG 上 DP；含环返回 None）。"""
        indeg = {u: sum(1 for p in adj_in[u] if p in comp_set) for u in comp}
        dq = collections.deque(u for u in comp if indeg[u] == 0)
        topo: List[int] = []
        while dq:
            u = dq.popleft()
            topo.append(u)
            for v, _w, _s in adj_out[u]:
                if v not in comp_set:
                    continue
                indeg[v] -= 1
                if indeg[v] == 0:
                    dq.append(v)
        if len(topo) != len(comp):
            return None
        best: Dict[int, Tuple[int, float, int, Optional[int], float, int]] = {}
        for u in reversed(topo):
            bh, bg, bs, bn, bw, bst = 0, 1.0, 0, None, 0.0, 0
            for v, w, st in adj_out[u]:
                if v not in comp_set:
                    continue
                h, g, s, _n, _w, _st = best[v]
                ch = h + 1
                cg = g * w
                if (ch, cg) > (bh, bg):
                    bh, bg, bs, bn, bw, bst = ch, cg, s + st, v, w, st
            best[u] = (bh, bg, bs, bn, bw, bst)
        start = max(comp, key=lambda u: (best[u][0], best[u][1], -u))
        if best[start][0] == 0:
            return None
        nodes = [start]
        steps: List[int] = []
        weights: List[float] = []
        u = start
        while best[u][3] is not None:
            nxt = best[u][3]
            steps.append(best[u][5])
            weights.append(best[u][4])
            nodes.append(nxt)
            u = nxt
        return nodes, steps, weights

    # -- 查询 --------------------------------------------------------
    def free_paths(self, min_hops: int = 1, max_hops: Optional[int] = None) -> List[OrphanPath]:
        out = [p for p in self.paths
               if p.status == "free" and p.hops >= min_hops
               and (max_hops is None or p.hops <= max_hops)]
        return out

    def pick(self, need_hops: Optional[int] = None, *,
             min_hops: int = 1, max_hops: Optional[int] = None,
             free_only: bool = True) -> Optional[OrphanPath]:
        """挑一条路径：给定 need_hops 时取最接近的（平手取 gain 高），否则取 gain 最高。"""
        cands = (self.free_paths(min_hops, max_hops) if free_only
                 else [p for p in self.paths if p.hops >= min_hops
                       and (max_hops is None or p.hops <= max_hops)])
        if not cands:
            return None
        if need_hops is not None:
            return min(cands, key=lambda p: (abs(p.hops - need_hops), -p.gain, p.comp_id))
        return max(cands, key=lambda p: (p.gain, p.hops, -p.comp_id))

    def get(self, comp_id: int) -> Optional[OrphanPath]:
        return self._by_comp.get(comp_id)

    def reserve(self, comp_id: int, consumer: str) -> bool:
        p = self._by_comp.get(comp_id)
        if p is None or p.status != "free":
            return False
        p.status = "reserved"
        p.consumer = consumer
        return True

    def mark_used(self, comp_id: int) -> None:
        p = self._by_comp.get(comp_id)
        if p is not None:
            p.status = "used"

    def release(self, comp_id: int) -> bool:
        p = self._by_comp.get(comp_id)
        if p is None or p.status != "reserved":
            return False
        p.status = "free"
        p.consumer = None
        return True

    def summary(self) -> Dict[str, Any]:
        hops_hist: Dict[int, int] = collections.Counter(p.hops for p in self.paths)
        free = [p for p in self.paths if p.status == "free"]
        return {
            "built_at": round(self.built_at, 3),
            "max_comp": self.max_comp,
            "components": self.n_components,
            "main_size": self.main_size,
            "small_paths": len(self.paths),
            "small_nodes": self.n_small_nodes,
            "isolated": len(self.isolated),
            "cyclic_comps": self.cyclic_comps,
            "free": len(free),
            "reserved": sum(1 for p in self.paths if p.status == "reserved"),
            "used": sum(1 for p in self.paths if p.status == "used"),
            "hops_hist": {int(k): int(v) for k, v in sorted(hops_hist.items())},
            "avg_gain": round(
                sum(p.gain for p in free) / len(free), 4) if free else 0.0,
        }

    def to_dict(self, limit: int = 200, free_only: bool = False) -> Dict[str, Any]:
        items = self.paths if not free_only else [p for p in self.paths if p.status == "free"]
        items = sorted(items, key=lambda p: (-p.gain, p.comp_id))
        return {
            "summary": self.summary(),
            "paths": [p.to_dict() for p in items[:limit]],
            "isolated_sample": self.isolated[:limit],
        }


# ── 空闲中继节点（培育/征用共用）────────────────────────────────────
def is_expression_mode_zone(nid: int) -> bool:
    return _EXPR_MODE_BASE <= int(nid) <= _EXPR_MODE_END


def free_relay_nodes(snn, *, min_id: int = RELAY_MIN_ID,
                     limit: Optional[int] = None,
                     exclude: Optional[Set[int]] = None) -> List[int]:
    """空闲中继候选：无入无出、未登记、EXC、非专用槽（不新建，只用已有节点）。"""
    reg = getattr(snn, "_registered_at", {}) or {}
    recycled = getattr(snn, "_recycled", set()) or set()
    out_edges = snn.out_edges
    in_edges = snn.in_edges
    ex = exclude or set()
    res: List[int] = []
    for n in snn.neurons:
        nid = n.id
        if nid < min_id or nid in reg or nid in recycled or nid in ex:
            continue
        if is_expression_mode_zone(nid):
            continue
        if _type_val(n) != "exc":
            continue
        if out_edges.get(nid) or in_edges.get(nid):
            continue
        res.append(nid)
        if limit is not None and len(res) >= limit:
            break
    return res


def reachable_from(snn, sources: Iterable[int]) -> Set[int]:
    """从 sources 出发沿出边可达的节点集（含 sources；BFS，只读）。"""
    seen: Set[int] = {int(s) for s in sources}
    dq = collections.deque(seen)
    out_edges = snn.out_edges
    while dq:
        u = dq.popleft()
        for v in out_edges.get(u, ()):
            if v not in seen:
                seen.add(v)
                dq.append(v)
    return seen


# ── 征用台账 ─────────────────────────────────────────────────────────
@dataclass
class RecruitRecord:
    """一次征用的完整记账（可回滚）。"""
    rid: str
    consumer: str
    comp_id: int
    nodes: Tuple[int, ...]                    # 链上节点（含首尾中继，不含 src/dst）
    steps: Tuple[int, ...]                    # 每条边（含新增首尾边）的 step
    src: Optional[int] = None
    dst: Optional[int] = None
    need_delay: Optional[int] = None
    status: str = "probation"                 # probation / used / released
    ticks: int = 0
    created_at: float = field(default_factory=time.time)
    fire_base: Dict[int, int] = field(default_factory=dict)
    orig: List[Tuple[int, int, int, float, str]] = field(default_factory=list)
    added: List[Tuple[int, int]] = field(default_factory=list)
    orig_threshold: Dict[int, float] = field(default_factory=dict)
    newly_registered: List[int] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rid": self.rid,
            "consumer": self.consumer,
            "comp_id": self.comp_id,
            "nodes": list(self.nodes),
            "steps": list(self.steps),
            "src": self.src,
            "dst": self.dst,
            "need_delay": self.need_delay,
            "status": self.status,
            "ticks": self.ticks,
            "created_at": round(self.created_at, 3),
            "added": [list(e) for e in self.added],
            "orig": [list(e) for e in self.orig],
            "orig_threshold": {str(k): v for k, v in self.orig_threshold.items()},
            "newly_registered": list(self.newly_registered),
            "fire_base": {str(k): v for k, v in self.fire_base.items()},
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RecruitRecord":
        return cls(
            rid=str(d.get("rid") or ""),
            consumer=str(d.get("consumer") or "recruit"),
            comp_id=int(d.get("comp_id", -1)),
            nodes=tuple(int(x) for x in (d.get("nodes") or [])),
            steps=tuple(int(x) for x in (d.get("steps") or [])),
            src=(int(d["src"]) if d.get("src") is not None else None),
            dst=(int(d["dst"]) if d.get("dst") is not None else None),
            need_delay=(int(d["need_delay"]) if d.get("need_delay") is not None else None),
            status=str(d.get("status") or "probation"),
            ticks=int(d.get("ticks", 0)),
            created_at=float(d.get("created_at", time.time())),
            fire_base={int(k): int(v) for k, v in (d.get("fire_base") or {}).items()},
            orig=[(int(a), int(b), int(c), float(w), str(pv))
                  for a, b, c, w, pv in (d.get("orig") or [])],
            added=[(int(a), int(b)) for a, b in (d.get("added") or [])],
            orig_threshold={int(k): float(v)
                            for k, v in (d.get("orig_threshold") or {}).items()},
            newly_registered=[int(x) for x in (d.get("newly_registered") or [])],
            note=str(d.get("note") or ""),
        )


class RecruitLedger:
    """征用台账（probation 记录 + 原子落盘）。"""

    def __init__(self, path: Optional[str] = None, max_records: int = 500):
        self.path = path
        self.max_records = int(max_records)
        self._records: List[RecruitRecord] = []
        self._lock = threading.RLock()
        if path and os.path.exists(path):
            self._load()

    # -- 持久化 ------------------------------------------------------
    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._records = [RecruitRecord.from_dict(r)
                             for r in (data.get("records") or [])]
        except Exception as exc:
            logger.warning("orphan_pool: ledger load failed (%s): %s", self.path, exc)
            self._records = []

    def save(self) -> None:
        if not self.path:
            return
        try:
            body = json.dumps(
                {"updated_at": time.time(),
                 "records": [r.to_dict() for r in self._records]},
                ensure_ascii=False)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, self.path)
        except Exception as exc:
            logger.warning("orphan_pool: ledger save failed (%s): %s", self.path, exc)

    # -- 读写 --------------------------------------------------------
    def add(self, rec: RecruitRecord) -> None:
        with self._lock:
            self._records.append(rec)
            if len(self._records) > self.max_records:
                self._records = self._records[-self.max_records:]
            self.save()

    def add_many(self, recs: Iterable[RecruitRecord], *, grow: bool = False) -> None:
        """批量记账（只落盘一次）；grow=True 时放宽容量以保留全部记录（存量回收用）。"""
        recs = list(recs)
        if not recs:
            return
        with self._lock:
            self._records.extend(recs)
            if grow:
                self.max_records = max(self.max_records, len(self._records))
            if len(self._records) > self.max_records:
                self._records = self._records[-self.max_records:]
            self.save()

    def records(self) -> List[RecruitRecord]:
        with self._lock:
            return list(self._records)

    def probation(self) -> List[RecruitRecord]:
        return [r for r in self.records() if r.status == "probation"]

    def stats(self) -> Dict[str, Any]:
        recs = self.records()
        return {
            "total": len(recs),
            "probation": sum(1 for r in recs if r.status == "probation"),
            "used": sum(1 for r in recs if r.status == "used"),
            "released": sum(1 for r in recs if r.status == "released"),
            "reclaimed": sum(1 for r in recs if r.status == "reclaimed"),
            "last": [r.to_dict() for r in recs[-5:]],
        }


# ── 征用 / 验收 / 释放 ───────────────────────────────────────────────
def activate_relay(snn, nid: int, threshold: float) -> None:
    """把空闲节点登记为低阈值中继（add_neuron 同时写 registered_at）。"""
    from services.brain.snn import NeuronType
    n = snn.neurons[nid]
    reg = getattr(snn, "_registered_at", None)
    if reg is None:
        snn._registered_at = reg = {}
    if nid not in reg:
        snn.add_neuron(nid, NeuronType.EXCITATORY, threshold=threshold, decay=0.95)
    else:
        n.threshold = threshold


def _restore_relay(snn, nid: int, threshold: float, was_registered: bool) -> None:
    try:
        snn.neurons[nid].threshold = threshold
    except Exception:
        pass
    if not was_registered:
        reg = getattr(snn, "_registered_at", None)
        if reg is not None:
            reg.pop(nid, None)


def recruit(snn, need_delay: Optional[int] = None,
            src: Optional[int] = None, dst: Optional[int] = None,
            *, consumer: str = "recruit",
            pool: Optional[OrphanPool] = None,
            ledger: Optional[RecruitLedger] = None,
            relay_weight: float = DEFAULT_RELAY_WEIGHT,
            relay_threshold: float = DEFAULT_RELAY_THRESHOLD,
            dst_weight: Optional[float] = None,
            step_max: int = DEFAULT_STEP_MAX,
            dry_run: bool = False) -> Dict[str, Any]:
    """从孤岛池征用一条定向链：src → head → … → tail → dst。

    参数
    ----
    need_delay : 期望总延迟（步）。每节 ∈[1, step_max]，总延迟均摊到全部边。
                 缺省时按路径原步长接（仅补首尾边，step=1）。
    src / dst  : 可选端点；只接 head / tail（池路径中段不动）。
    dry_run    : True 只返回计划，不写图、不记账。

    返回 {"ok": True, "record": {...}, "plan": [...]} 或 {"ok": False, "error": "..."}。
    """
    pool = pool or get_pool(snn)
    if src is None and dst is None and need_delay is None:
        need_delay = DEFAULT_NEED_DELAY
    if src is not None and dst is not None and int(src) == int(dst):
        return {"ok": False, "error": "src == dst"}
    added_edges = (1 if src is not None else 0) + (1 if dst is not None else 0)

    def _compatible(p: OrphanPath) -> bool:
        if src is not None and p.head in snn.out_edges.get(int(src), {}):
            return False
        if dst is not None and p.tail == int(dst):
            return False
        return True

    cands = [p for p in pool.free_paths() if _compatible(p)]
    if not cands:
        return {"ok": False, "error": "orphan pool has no free compatible path"}

    if need_delay is not None:
        total = int(need_delay)

        def _score(p: OrphanPath) -> Tuple[int, int, float, int]:
            h = p.hops + added_edges
            if h > total:
                return (1, 0, 0.0, p.comp_id)      # 跳数比总延迟还多，装不下
            if total > h * step_max:
                return (1, 1, 0.0, p.comp_id)      # 总延迟太大，均摊会超单边上限
            return (0, abs(h - total), -p.gain, p.comp_id)

        p = min(cands, key=_score)
        if _score(p)[0] == 1:
            return {"ok": False,
                    "error": f"need_delay={total} 与可用路径 hops 不匹配 "
                             f"(free paths hops: "
                             f"{sorted({q.hops for q in cands})[:8]})"}
        steps_all = split_steps(total, p.hops + added_edges, step_max)
    else:
        p = max(cands, key=lambda x: (x.gain, x.hops, -x.comp_id))
        # 缺省 need_delay：保留路径原步长，新增首尾边 step=1
        steps_all = ([1] if src is not None else []) + list(p.steps) + \
                    ([1] if dst is not None else [])

    lead_step = steps_all[0] if src is not None else None
    rest = steps_all[1:] if src is not None else list(steps_all)
    tail_step = rest[-1] if dst is not None else None
    path_steps = list(rest[:-1]) if dst is not None else list(rest)
    if len(path_steps) != p.hops:
        return {"ok": False, "error": "internal step plan mismatch"}

    plan = []
    if src is not None:
        plan.append({"u": int(src), "v": p.head, "step": lead_step, "weight": relay_weight})
    for (u, v), st in zip(p.edges(), path_steps):
        plan.append({"u": u, "v": v, "step": st, "weight": relay_weight})
    if dst is not None:
        plan.append({"u": p.tail, "v": int(dst), "step": tail_step,
                     "weight": (dst_weight if dst_weight is not None else DEFAULT_DST_WEIGHT)})

    if dry_run:
        return {"ok": True, "dry_run": True, "path": p.to_dict(),
                "plan": plan, "total_delay": int(sum(x["step"] for x in plan))}

    # 1) 记录原状（回滚用）
    orig: List[Tuple[int, int, int, float, str]] = []
    for u, v in p.edges():
        conn = snn.out_edges.get(u, {}).get(v)
        if conn is None:
            return {"ok": False, "error": f"pool edge ({u}->{v}) vanished"}
        orig.append((u, v, int(conn.step), float(conn.weight),
                     str(getattr(conn, "provenance", "native"))))
    orig_thr = {nid: float(snn.neurons[nid].threshold) for nid in p.nodes}
    reg = getattr(snn, "_registered_at", {}) or {}
    newly_reg = [nid for nid in p.nodes if nid not in reg]

    if not pool.reserve(p.comp_id, consumer):
        return {"ok": False, "error": f"reserve failed (comp {p.comp_id} not free)"}

    try:
        for nid in p.nodes:
            activate_relay(snn, nid, relay_threshold)
        for (u, v, _os, _ow, _op), st in zip(orig, path_steps):
            snn.set_step(u, v, st)
            snn.set_weight(u, v, relay_weight)
            # 标 provenance：步长/权重是刻意归一的结果，不参与发育的分位重写
            conn = snn.out_edges[u][v]
            conn.provenance = RECRUIT_PROVENANCE
        added: List[Tuple[int, int]] = []
        if src is not None:
            if not snn.connect(int(src), p.head, weight=relay_weight, step=lead_step,
                               provenance=RECRUIT_PROVENANCE):
                raise RuntimeError("connect(src->head) failed")
            added.append((int(src), p.head))
        if dst is not None:
            dw = dst_weight if dst_weight is not None else DEFAULT_DST_WEIGHT
            if not snn.connect(p.tail, int(dst), weight=dw, step=tail_step,
                               provenance=RECRUIT_PROVENANCE):
                raise RuntimeError("connect(tail->dst) failed")
            added.append((p.tail, int(dst)))
    except Exception as exc:
        # 半途失败：还原已写部分
        for u, v, os_, ow, op_ in orig:
            snn.set_step(u, v, os_)
            snn.set_weight(u, v, ow)
            try:
                snn.out_edges[u][v].provenance = op_
            except Exception:
                pass
        pool.release(p.comp_id)
        return {"ok": False, "error": str(exc)}

    rec = RecruitRecord(
        rid=uuid.uuid4().hex[:12],
        consumer=str(consumer),
        comp_id=p.comp_id,
        nodes=tuple(p.nodes),
        steps=tuple(int(x["step"]) for x in plan),
        src=(int(src) if src is not None else None),
        dst=(int(dst) if dst is not None else None),
        need_delay=(int(need_delay) if need_delay is not None else None),
        fire_base={nid: int(snn.neurons[nid].fire_count) for nid in p.nodes},
        orig=orig,
        added=added,
        orig_threshold=orig_thr,
        newly_registered=newly_reg,
        note=f"hops={p.hops} total_delay={sum(int(x['step']) for x in plan)}",
    )
    if ledger is not None:
        ledger.add(rec)
    logger.info(
        "orphan_pool: recruited comp=%s (%d hops, delay=%d) src=%s dst=%s consumer=%s",
        p.comp_id, p.hops, sum(rec.steps), src, dst, consumer)
    return {"ok": True, "record": rec.to_dict(), "plan": plan,
            "path": p.to_dict()}


def verify(snn, rec: RecruitRecord, pool: Optional[OrphanPool] = None) -> bool:
    """验收：链上任一节点 fire_count 相对征用基线上升 → used（保留）。"""
    fired = [nid for nid, base in rec.fire_base.items()
             if int(snn.neurons[nid].fire_count) > int(base)]
    if not fired:
        return False
    rec.status = "used"
    if pool is not None:
        pool.mark_used(rec.comp_id)
    return True


def release(snn, rec: RecruitRecord, pool: Optional[OrphanPool] = None) -> bool:
    """释放：断新增边、还原路径边 (step, weight) 与中继阈值/登记状态。"""
    for u, v in rec.added:
        snn.disconnect(int(u), int(v))
    for u, v, st, w, prov in rec.orig:
        snn.set_step(int(u), int(v), int(st))
        snn.set_weight(int(u), int(v), float(w))
        try:
            snn.out_edges[int(u)][int(v)].provenance = prov
        except Exception:
            pass
    reg = getattr(snn, "_registered_at", {}) or {}
    for nid in rec.nodes:
        _restore_relay(snn, nid, float(rec.orig_threshold.get(nid, 1.0)),
                       nid not in rec.newly_registered)
    rec.status = "released"
    if pool is not None:
        pool.release(rec.comp_id)
    logger.info("orphan_pool: released comp=%s (%s)", rec.comp_id, rec.rid)
    return True


def _component_nodes(snn, start: int, limit: int) -> Set[int]:
    """无向 BFS：start 所在连通分量（节点数 > limit → 返回空集，表示已并入大网）。"""
    seen: Set[int] = {int(start)}
    dq = collections.deque([int(start)])
    out_edges = snn.out_edges
    in_edges = getattr(snn, "in_edges", {}) or {}
    while dq:
        u = dq.popleft()
        for v in out_edges.get(u, ()):
            if v not in seen:
                seen.add(int(v))
                dq.append(int(v))
                if len(seen) > limit:
                    return set()
        for v in in_edges.get(u, ()):
            if v not in seen:
                seen.add(int(v))
                dq.append(int(v))
                if len(seen) > limit:
                    return set()
    return seen


def reclaim(snn, *, pool: Optional[OrphanPool] = None,
            ledger: Optional[RecruitLedger] = None,
            max_paths: Optional[int] = None, dry_run: bool = False,
            consumer: str = "reclaim", only_idle: bool = True) -> Dict[str, Any]:
    """存量孤岛回收（清存量）：把空闲小分量拆成孤立节点，节点回空闲中继池。

    与 recruit（征用）的区别：recruit 是「把一条路径接进主网」；reclaim 是
    「把没人用的垃圾小树拆掉」，不删节点、只断边——节点本来就是未登记的填充
    EXC，断边后自动成为 `free_relay_nodes`，供培育/征用当空闲中继。

    只处理：池里 status == "free" 的路径；only_idle=True 时还要求分量内
    所有节点 `fire_count == 0`（从没放过电的才是垃圾；有放电史的留给征用/培育）。
    每个分量：无向 BFS 取完整节点集（超 max_comp → 说明已并入主网，跳过）→
    记录原边 (step, weight, provenance) 与原阈值（可 undo_reclaim 回滚）→
    断开分量内全部边（含分支，不只是最长路径）→ 池条目标 used + 台账记 reclaimed。

    返回 {"ok": True, "reclaimed": n, "edges_removed": m, "skipped": k,
          "nodes_freed": x, "records": [...], "dry_run": bool}。
    """
    pool = pool or get_pool(snn)
    out_edges = snn.out_edges
    cands = []
    for p in pool.free_paths():
        if only_idle:
            try:
                if any(int(snn.neurons[nid].fire_count) > 0 for nid in p.nodes):
                    continue
            except Exception:
                continue
        cands.append(p)
    if max_paths is not None:
        cands = cands[:max(0, int(max_paths))]

    recs: List[RecruitRecord] = []
    new_recs: List[RecruitRecord] = []
    edges_removed = 0
    nodes_freed = 0
    skipped = 0
    for p in cands:
        comp = _component_nodes(snn, p.head, int(pool.max_comp))
        if not comp:
            skipped += 1
            continue
        orig: List[Tuple[int, int, int, float, str]] = []
        for u in sorted(comp):
            for v, conn in list(out_edges.get(u, {}).items()):
                if int(v) in comp:
                    orig.append((int(u), int(v), int(conn.step), float(conn.weight),
                                 str(getattr(conn, "provenance", "native"))))
        if dry_run:
            edges_removed += len(orig)
            nodes_freed += len(comp)
            recs.append({"comp_id": p.comp_id, "nodes": len(comp),
                         "edges": len(orig), "status": "dry_run"})
            continue
        orig_thr = {nid: float(snn.neurons[nid].threshold) for nid in comp}
        for u, v, _st, _w, _pv in orig:
            try:
                snn.disconnect(int(u), int(v))
            except Exception as exc:
                logger.warning("orphan_pool: reclaim disconnect %s->%s failed: %s",
                               u, v, exc)
        rec = RecruitRecord(
            rid=uuid.uuid4().hex[:12],
            consumer=str(consumer),
            comp_id=p.comp_id,
            nodes=tuple(sorted(comp)),
            steps=(),
            orig=orig,
            orig_threshold=orig_thr,
            status="reclaimed",
            note=f"reclaimed edges={len(orig)}",
        )
        p.status = "used"
        p.consumer = str(consumer)
        recs.append(rec.to_dict())
        new_recs.append(rec)
        edges_removed += len(orig)
        nodes_freed += len(comp)
    if ledger is not None and new_recs:
        # 批量落盘一次；grow=True 保留全部回收记录（否则超 500 条会把早期记录裁掉、无法回滚）
        ledger.add_many(new_recs, grow=True)
    logger.info("orphan_pool: reclaim %d paths (%d edges removed, %d nodes freed, %d skipped, dry_run=%s)",
                len(cands), edges_removed, nodes_freed, skipped, dry_run)
    return {"ok": True, "reclaimed": len(cands) - skipped if not dry_run else len(recs),
            "edges_removed": edges_removed, "skipped": skipped,
            "nodes_freed": nodes_freed, "records": recs[:50],
            "records_total": len(recs), "dry_run": bool(dry_run)}


def undo_reclaim(snn, rec: RecruitRecord, pool: Optional[OrphanPool] = None) -> bool:
    """回滚一次 reclaim：按记录恢复分量内原边 (step, weight, provenance) 与原阈值。"""
    if rec.status != "reclaimed":
        return False
    for u, v, st, w, prov in rec.orig:
        try:
            snn.connect(int(u), int(v), weight=float(w), step=int(st),
                        provenance=str(prov))
        except Exception as exc:
            logger.warning("orphan_pool: undo_reclaim connect %s->%s failed: %s",
                           u, v, exc)
    for nid in rec.nodes:
        _restore_relay(snn, int(nid), float(rec.orig_threshold.get(int(nid), 1.0)),
                       nid not in rec.newly_registered)
    rec.status = "released"
    if pool is not None:
        p = pool.get(rec.comp_id)
        if p is not None:
            p.status = "free"
            p.consumer = None
    logger.info("orphan_pool: undo_reclaim comp=%s (%s)", rec.comp_id, rec.rid)
    return True


def sweep(snn, ledger: RecruitLedger, pool: Optional[OrphanPool] = None,
          probation_ticks: int = 3) -> Dict[str, int]:
    """推进 probation 台账：放电验收 → used；超窗未放电 → release。

    无 probation 记录时零开销（不建池）。
    """
    if not ledger.probation():
        return {"used": 0, "released": 0, "probation": 0}
    if pool is None:
        pool = get_pool(snn, force=True)
        apply_ledger(pool, ledger)
    n_used = n_released = 0
    changed = False
    for rec in ledger.probation():
        if verify(snn, rec, pool):
            n_used += 1
            changed = True
            continue
        rec.ticks += 1
        changed = True
        if rec.ticks >= int(probation_ticks):
            release(snn, rec, pool)
            n_released += 1
    if changed:
        ledger.save()
    return {"used": n_used, "released": n_released,
            "probation": len(ledger.probation())}


# ── 活 SNN 的池缓存 ─────────────────────────────────────────────────
_POOL_CACHE: Dict[str, Any] = {}
_POOL_LOCK = threading.RLock()


def build_pool(snn, *, max_comp: int = POOL_MAX_COMP) -> OrphanPool:
    """从活 SNN 构建孤岛池（只读）。"""
    nodes = [n.id for n in snn.neurons]
    edges: List[Tuple[int, int, float, int]] = []
    for s, tgts in snn.out_edges.items():
        for t, conn in tgts.items():
            edges.append((s, t, float(conn.weight), int(conn.step)))
    types = {n.id: _type_val(n) for n in snn.neurons}
    return OrphanPool(nodes, edges, types, max_comp=max_comp)


def get_pool(snn, *, max_comp: int = POOL_MAX_COMP, max_age: float = 300.0,
             force: bool = False) -> OrphanPool:
    """带 TTL 缓存的池（key = id(snn)；TTL 内命中直接返回）。"""
    key = f"{id(snn)}:{int(max_comp)}"
    now = time.time()
    with _POOL_LOCK:
        hit = _POOL_CACHE.get(key)
        if (not force and hit is not None
                and (now - hit["ts"]) < float(max_age)
                and hit.get("pool") is not None):
            return hit["pool"]
        pool = build_pool(snn, max_comp=max_comp)
        _POOL_CACHE[key] = {"ts": now, "pool": pool}
        return pool


def apply_ledger(pool: OrphanPool, ledger: RecruitLedger) -> None:
    """池重建后按台账恢复占用状态（probation→reserved，used→used）。"""
    for rec in ledger.records():
        if rec.status == "probation":
            pool.reserve(rec.comp_id, rec.consumer)
        elif rec.status == "used":
            pool.mark_used(rec.comp_id)


def reset_cache() -> None:
    """测试用：清空池缓存。"""
    with _POOL_LOCK:
        _POOL_CACHE.clear()
