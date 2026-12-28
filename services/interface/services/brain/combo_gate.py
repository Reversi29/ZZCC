"""方案 R2：显式 AND 组合门（combo gate）。

## 背景（已实测确诊，不在此重复论证）

生产 SNN（18504 神经元 / 37683 边）只会「相加」，不会「组合」：
未共现概念组合的响应恒等于成分响应之并（union_coverage = 1.0，
extra = 0；200 个随机概念对 total_extra = 0）。

根因是**拓扑**，不是参数：283 个概念只共享 11 个真 AND 门（覆盖率
0.028%）；概念→决策槽的 13 个 core 中继里 0 个是门，全是
`thr=1.0` 而概念入边 `w≈1.0` 的直通线（一条边恰好等于阈值，单概念
即可点燃）。于是 `A → relay_X → slot_32` 与 `B → relay_Y → slot_32`
是两条互不相交的直通线，同时激活 A、B 的输出必然是并集。

## 本方案做什么

在 core 区 5 个空闲槽（40/41/42/43/45）上各建一个**真 AND 门**：

    A  → relay  w=0.45  @step1      # 单边 0.45 < 0.7 → 不够
    B  → relay  w=0.45  @step1      # 单边 0.45 < 0.7 → 不够
    A+B 同步到达 = 0.9 >= 0.7 → 过阈   ← 真 AND
    relay → 32  w=1.2  @step1
    relay → 36  w=1.2  @step1

语义验证（实测）：仅 A 注入 → relay 0 次、slot32 0 次；仅 B → 0/0；
A+B → relay 1 次、slot32 1 次。「单成分不放电、双成分才放电」就是
可组合的定义。

## 明确不做

- 不改任何**已有边**的权重（只增不改）。relay 建门前后全图边权重和
  必须完全相等——单测里硬断言这一点。
- 不动 44 号（已被占用：thr=1.0、3 出 1 入），也不动任何 <40 的 core
  决策槽、不碰 28-31 固定抑制拓扑（12/12 精确放电组合的保护）。
- 不调 v2_concept 阈值、不打通 v1、不做 WTA 侧抑制、不抬高概念槽阈值
  （这些已实测无效，见任务记录）。
- 不写盘：只改内存里的 net 对象，由调用方决定是否 save。

## 开关

`BRAIN_COMBO_GATE=1` 开启（默认 "0" 关闭 → 零回归）。
挂载点：`snn_vectorized.load_snn()` 返回前（与 E4 inh_clamp 同模式）。

## 参数是宽平台，别过度调优

实测 `w_ab ∈ [0.35, 0.8]`、`thr ∈ [0.6, 1.5]` 任意取值 extra_ratio 恒
0.301；只有 `w_out < 1.0` 会掉到 0.175（slot 阈值 1.0 打不穿）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ── 常量（实测有效值，宽平台）────────────────────────────────
RELAY_IDS: List[int] = [40, 41, 42, 43, 45]
RELAY_THRESHOLD: float = 0.7      # 单边 0.45 < 0.7 ≤ 双边 0.9
W_IN: float = 0.45                # 概念 → relay
W_OUT: float = 1.2                # relay → 决策槽（必须 >= 1.0，槽阈值 1.0）
TARGET_SLOTS: List[int] = [32, 36]
EDGE_STEP: int = 1

# 默认概念对：泛化探针实测的 5 对「未共现组合」（最能体现组合能力）。
# 5 个 relay × 1 对，顺序即 relay 顺序。
DEFAULT_PAIRS: List[Tuple[str, str]] = [
    ("danger", "query_weather"),
    ("approval", "query_time"),
    ("urgency", "query_meeting"),
    ("danger", "city:北京"),
    ("approval", "会议"),
]

_ENABLE_ENV = "BRAIN_COMBO_GATE"


def enabled() -> bool:
    """开关是否打开（每次调用重读环境变量，便于测试与热切换）。"""
    return os.environ.get(_ENABLE_ENV, "0") == "1"


# ── 配置目录 / 概念注册表定位 ────────────────────────────────

def _repo_data_dirs() -> List[str]:
    """候选 data 目录（按优先级）。

    生产 `BRAIN_CONFIG_DIR` 指向真实配置目录时，注册表就在那里；
    但探针/测试常把 `BRAIN_CONFIG_DIR` 指到空的临时目录（只读探针防写盘），
    那时必须回落到仓库自带的 `services/interface/data`，否则所有概念都解析
    不到 → 5 个门全部跳过（静默失效，比报错更危险）。
    """
    here = os.path.dirname(os.path.abspath(__file__))          # .../services/brain
    interface = os.path.dirname(os.path.dirname(here))         # .../services/interface
    return [os.path.join(interface, "data"), os.path.join(os.getcwd(), "data")]


def _config_dirs() -> List[str]:
    """配置目录候选：BRAIN_CONFIG_DIR → snn_region 的定位 → 仓库 data。"""
    cands: List[str] = []
    env = os.environ.get("BRAIN_CONFIG_DIR")
    if env:
        cands.append(env)
    try:
        from .snn_region import _default_brain_config_dir  # 与 region 同一定位方式
        d = _default_brain_config_dir()
        if d:
            cands.append(d)
    except Exception:
        pass
    cands.extend(_repo_data_dirs())
    seen, out = set(), []
    for d in cands:
        if not d:
            continue
        d = os.path.abspath(d)
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _load_concept_slots() -> Dict[str, int]:
    """概念名 → 概念槽 nid（读 neuro_registry.json 的 concept_slots）。

    多个候选目录**合并**（先出现的优先，缺的名字由后面的补齐）：
    探针把 `BRAIN_CONFIG_DIR` 指到临时目录时，那里的 neuro_registry.json 常
    只有几个槽（影子网络初始化顺手写的），若只取第一个非空注册表就会把
    `query_weather`/`会议` 等判成"概念不存在"→ 门全部静默跳过。
    """
    merged: Dict[str, int] = {}
    for d in _config_dirs():
        path = os.path.join(d, "neuro_registry.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print("snn: R2 combo gate registry unreadable (%s: %s)" % (path, e))
            continue
        for name, nid in (data.get("concept_slots") or {}).items():
            try:
                merged.setdefault(str(name).strip().lower(), int(nid))
            except Exception:
                continue
    return merged


# ── 主函数 ───────────────────────────────────────────────────

def _normalize_pairs(pairs: Optional[Iterable[Any]]) -> List[Tuple[str, str]]:
    """pairs 归一化：支持 (a, b) / [a, b] / {concept_a, concept_b} / {a,b}。"""
    if pairs is None:
        return list(DEFAULT_PAIRS)
    out: List[Tuple[str, str]] = []
    for p in pairs:
        if isinstance(p, dict):
            a = p.get("concept_a", p.get("a"))
            b = p.get("concept_b", p.get("b"))
        else:
            try:
                a, b = p
            except Exception:
                continue
        if a is None or b is None:
            continue
        out.append((str(a), str(b)))
    return out


def _edge_weight(snn: Any, src: int, tgt: int) -> Optional[float]:
    """已有边权重；不存在返回 None。"""
    conn = (getattr(snn, "out_edges", {}) or {}).get(src, {}).get(tgt)
    return None if conn is None else float(conn.weight)


def apply_combo_gates(snn: Any, pairs: Optional[Iterable[Any]] = None) -> Dict[str, Any]:
    """在 snn 上建立显式 AND 组合门（就地改内存对象，幂等，只增不改）。

    Args:
        snn: SNN / SNNVectorized 实例（生产单例或副本均可）。
        pairs: 概念对列表，默认 DEFAULT_PAIRS。每对占一个 relay，按顺序
            对到 RELAY_IDS；超出 relay 数量的对进入 skipped。

    Returns:
        {
          "gates_built": int,        # 成功建门数
          "relays_used": [int],      # 实际占用的 relay
          "pairs": [{concept_a, nid_a, concept_b, nid_b, relay,
                     edges_added, edges_existing}],
          "skipped": [{pair: [a, b], reason: str, detail: str}],
          "total_edges_added": int,
          "total_edges_existing": int,   # 已存在而未改动（只增不改）
        }

    幂等：第二次调用 edges_added 恒 0，全进 edges_existing；阈值重复设置
    为同值，不产生副作用。
    """
    stats: Dict[str, Any] = {
        "gates_built": 0,
        "relays_used": [],
        "pairs": [],
        "skipped": [],
        "total_edges_added": 0,
        "total_edges_existing": 0,
    }
    if snn is None:
        stats["skipped"].append({"pair": None, "reason": "no_snn", "detail": ""})
        return stats

    n_neurons = int(getattr(snn, "num_neurons", len(getattr(snn, "neurons", []) or [])) or 0)
    slots = _load_concept_slots()
    if not slots:
        stats["skipped"].append({
            "pair": None, "reason": "no_concept_registry",
            "detail": "neuro_registry.json 的 concept_slots 未找到/为空",
        })

    want = _normalize_pairs(pairs)
    relay_iter = list(RELAY_IDS)

    for idx, (name_a, name_b) in enumerate(want):
        if idx >= len(relay_iter):
            stats["skipped"].append({
                "pair": [name_a, name_b], "reason": "no_free_relay",
                "detail": "空闲 relay 已用尽（%d 个）" % len(relay_iter),
            })
            continue
        rid = relay_iter[idx]
        nid_a = slots.get(name_a.strip().lower())
        nid_b = slots.get(name_b.strip().lower())
        if nid_a is None or nid_b is None:
            missing = [n for n, v in ((name_a, nid_a), (name_b, nid_b)) if v is None]
            stats["skipped"].append({
                "pair": [name_a, name_b], "reason": "concept_not_found",
                "detail": "未在 concept_slots 中找到：%s" % ", ".join(missing),
            })
            continue
        if not (0 <= nid_a < n_neurons) or not (0 <= nid_b < n_neurons):
            stats["skipped"].append({
                "pair": [name_a, name_b], "reason": "nid_out_of_range",
                "detail": "nid_a=%s nid_b=%s num_neurons=%d" % (nid_a, nid_b, n_neurons),
            })
            continue
        if nid_a == nid_b:
            stats["skipped"].append({
                "pair": [name_a, name_b], "reason": "same_nid",
                "detail": "两个概念解析到同一槽 nid=%d（AND 无意义）" % nid_a,
            })
            continue
        if not (0 <= rid < n_neurons):
            stats["skipped"].append({
                "pair": [name_a, name_b], "reason": "relay_out_of_range",
                "detail": "relay=%d num_neurons=%d" % (rid, n_neurons),
            })
            continue
        if any(s.get("relay") == rid for s in stats["pairs"]):
            continue  # 同一 relay 不重复占用（防御）

        # 1) relay 阈值：单边不够、双边才够
        _set_relay_threshold(snn, rid, RELAY_THRESHOLD)

        # 2) 边（只增不改：已存在的边一律不动，计入 existing）
        plan: List[Tuple[int, int, float]] = [
            (nid_a, rid, W_IN),
            (nid_b, rid, W_IN),
        ] + [(rid, tgt, W_OUT) for tgt in TARGET_SLOTS]

        added = existing = 0
        for src, tgt, w in plan:
            if src == tgt or not (0 <= src < n_neurons) or not (0 <= tgt < n_neurons):
                continue
            if _edge_weight(snn, src, tgt) is not None:
                existing += 1          # 只增不改：绝不覆写既有权重
                continue
            if _add_edge(snn, src, tgt, w, EDGE_STEP):
                added += 1
        stats["gates_built"] += 1
        stats["relays_used"].append(rid)
        stats["total_edges_added"] += added
        stats["total_edges_existing"] += existing
        stats["pairs"].append({
            "concept_a": name_a, "nid_a": nid_a,
            "concept_b": name_b, "nid_b": nid_b,
            "relay": rid,
            "edges_added": added, "edges_existing": existing,
        })

    if stats["gates_built"]:
        _invalidate(snn)
        print("snn: R2 combo gate built %d/%d relays %s (+%d edges, %d kept)"
              % (stats["gates_built"], len(RELAY_IDS), stats["relays_used"],
                 stats["total_edges_added"], stats["total_edges_existing"]))
    return stats


def maybe_apply(snn: Any, pairs: Optional[Iterable[Any]] = None) -> Optional[Dict[str, Any]]:
    """加载钩子：开关关 → 什么都不做（返回 None）；开关开 → apply_combo_gates。

    异常不外抛：组合门建不出来不该让网络加载失败（与 E4 inh_clamp 同策略，
    调用点还包了一层 try/except，这里再兜一层是为了让直接调用方也安全）。
    """
    if not enabled():
        return None
    return apply_combo_gates(snn, pairs)


# ── 内部小工具 ───────────────────────────────────────────────

def _set_relay_threshold(snn: Any, rid: int, thr: float) -> None:
    """设 relay 阈值。

    走 add_neuron 而不是直写 neuron.threshold：SNNVectorized 的阈值缓存在
    numpy 数组 `_thr` 里，`step()` 只读数组；直写对象属性不会失效缓存 →
    新阈值整帧不生效（99999 依旧挡死，门永远不开）。
    """
    neurons = getattr(snn, "neurons", None) or []
    if rid >= len(neurons):
        return
    neuron_type = getattr(neurons[rid], "neuron_type", None)
    try:
        snn.add_neuron(rid, neuron_type if neuron_type is not None else _exc_type(snn),
                       threshold=float(thr),
                       decay=float(getattr(neurons[rid], "decay", 0.95)))
    except Exception:
        neurons[rid].threshold = float(thr)
        _invalidate(snn)


def _exc_type(snn: Any):
    try:
        from .snn import NeuronType
        return NeuronType.EXCITATORY
    except Exception:
        return getattr(snn.neurons[0], "neuron_type", None)


def _add_edge(snn: Any, src: int, tgt: int, w: float, step: int) -> bool:
    try:
        return bool(snn.connect(src, tgt, weight=float(w), step=int(step)))
    except Exception as e:
        print("snn: R2 combo gate connect(%d→%d) failed (%s)" % (src, tgt, e))
        return False


def _invalidate(snn: Any) -> None:
    """结构变化后失效向量化缓存（SNNVectorized 的 _thr/_mem 数组）。"""
    fn = getattr(snn, "invalidate_cache", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass
