"""services/brain/struct_externalize.py — SNN 结构外化到 Nebula 图。

用户核心想法（睡眠记忆整理）：
- SNN 获得的稳定知识/技能，自主把神经元结构以图形式融合进 Nebula Graph 大图。
- 被剪的结构不是毁灭，是外化——图是慢记忆（结构副本），SNN 是快记忆（动态）。
- 多根 DAG + 跨树边：多棵树是 DAG 的不同视图，共享叶节点是汇聚点。
- 两段式检索：图做结构候选召回（树检索），SNN 放电态做精排（权重）。
- 检索权重动态变化：SNN 知道"自己需要什么"，事物潜在联系由结构签名刻画。

本模块只做最前置一环：结构签名提取 + 语义标签。
- extract_structure_signature: SNN 局部拓扑 → 稳定可哈希签名
- structure_signature_to_semantics: 签名 → 语义标签（供图节点存储）
- signature_hash: 签名 → 64 位稳定哈希（跨会话可比对）

原则：
- 只保存语义索引，不替代主账本；失败只降级，不阻塞 BrainCore。
- 签名必须稳定（跨会话可比对），权重量化去浮点噪声。
- 核心区（<40）与概念冻结区不参与签名提取（受发育保护）。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("brain.struct_externalize")

# 签名格式版本（跨会话可比对，变更需递增）
TOPOLOGY_SIGNATURE_VERSION = 1

# 权重量化精度（去浮点噪声，保持签名稳定）
_WEIGHT_QUANT = 2


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def extract_structure_signature(snn, region: Optional[Tuple[int, int]] = None) -> str:
    """从 SNN 提取局部拓扑的结构签名。

    签名 = 排序后的边列表序列化：{src}-{tgt}:{weight_quantized}
    只提取探索区/概念区（受发育保护的边），不碰核心区。

    Args:
        snn: SNN 实例（有 out_edges / neurons 属性）。
        region: (start, end) 提取区间；默认全网络（探索区 40+）。

    Returns:
        稳定字符串签名；空区域返回 ""。
    """
    if snn is None:
        return ""
    try:
        # region 显式指定 → 以调用者范围为准（API 语义：调用者已知自己要什么）。
        # region 缺省 → 跳过核心区（<40），只提取探索区+概念区。
        explicit = region is not None
        start, end = region if explicit else (40, getattr(snn, "num_neurons", 0))
        edges: List[str] = []
        out_edges = getattr(snn, "out_edges", None)
        if not out_edges:
            return ""
        for src in range(start, end):
            src_map = out_edges.get(src, {})
            if not src_map:
                continue
            for tgt in sorted(src_map.keys()):
                conn = src_map[tgt]
                # 仅默认范围排除核心区目标（受发育冻结保护）；显式 region 不拦
                if not explicit and tgt < 40:
                    continue
                w = getattr(conn, "weight", 0.0) or 0.0
                wq = round(w, _WEIGHT_QUANT)
                edges.append(f"{src}-{tgt}:{wq}")
        edges.sort()
        return ";".join(edges)
    except Exception as exc:
        logger.debug("struct_signature_extract_failed: %s", exc)
        return ""


def signature_hash(signature: str) -> str:
    """签名 → 64 位稳定哈希（跨会话可比对、图 vid 用）。"""
    if not signature:
        return ""
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]


def pruned_subnet_signature(
    before_edges: Dict[int, Dict[int, float]],
    after_edges: Dict[int, Dict[int, float]],
) -> Tuple[str, List[Tuple[int, int, float]]]:
    """修剪前后对比 → 被剪子网的局部签名。

    结构外化的关键：只外化被剪的结构（不是全网络），
    图节点大小可控、语义聚焦（被剪=不再活跃但曾有功能）。

    Args:
        before_edges: 修剪前 {src: {tgt: weight}}
        after_edges: 修剪后 {src: {tgt: weight}}

    Returns:
        (签名, 被剪边列表)；无被剪边返回 ("", [])。
    """
    pruned: List[Tuple[int, int, float]] = []
    for src, tgts in (before_edges or {}).items():
        after_tgts = (after_edges or {}).get(src, {})
        for tgt, w in tgts.items():
            if tgt not in after_tgts:
                pruned.append((int(src), int(tgt), float(w)))
            else:
                # 权重跌破阈值视作剪掉（after 权重 ≤ 0.001）
                after_w = after_tgts.get(tgt)
                after_w = getattr(after_w, "weight", after_w)
                after_w = float(after_w or 0.0)
                if after_w <= 0.001:
                    pruned.append((int(src), int(tgt), float(w)))
    if not pruned:
        return "", []
    return edges_to_signature(pruned), pruned


def signature_source_neurons(signature: str) -> List[Tuple[int, int, float]]:
    """签名 → 源神经元列表（图结构候选的拓扑还原）。

    两段式检索第一步产出：从图召回的 BrainStruct 节点还原其拓扑，
    返回 (src, tgt, weight) 供推理侧注入。

    Args:
        signature: "src-tgt:weight;..." 格式签名。

    Returns:
        [(src, tgt, weight), ...]；空签名返回 []。
    """
    if not signature:
        return []
    out: List[Tuple[int, int, float]] = []
    for item in signature.split(";"):
        try:
            link, _, ws = item.rpartition(":")
            src_s, _, tgt_s = link.partition("-")
            w = round(float(ws or 0.0), _WEIGHT_QUANT)
            out.append((int(src_s), int(tgt_s), w))
        except (ValueError, TypeError):
            continue
    return out


def edges_to_signature(edges: List[Tuple[int, int, float]]) -> str:
    """被剪边列表 → 局部拓扑签名（sleep_prune 后外化用）。

    Args:
        edges: [(src, tgt, weight), ...] 被剪边。

    Returns:
        稳定字符串签名；空输入返回 ""。
    """
    if not edges:
        return ""
    try:
        items = []
        for src, tgt, w in edges:
            wq = round(float(w or 0.0), _WEIGHT_QUANT)
            items.append(f"{int(src)}-{int(tgt)}:{wq}")
        items.sort()
        return ";".join(items)
    except (ValueError, TypeError):
        return ""


def structure_signature_to_semantics(signature: str) -> Dict[str, Any]:
    """拓扑签名 → 语义标签（供图节点存储）。

    语义标签携带：
    - structure_hash: 签名哈希（图节点 vid 用）
    - consolidated_at: 巩固时间锚（外置到图，区分何时学）
    - signature_version: 签名格式版本
    - concepts: 从签名解析出的概念区节点（220+）——语义入口
    - edge_count / weight_sum: 结构统计

    Args:
        signature: extract_structure_signature 的输出。

    Returns:
        语义标签字典；空签名返回空字典。
    """
    if not signature:
        return {}
    try:
        edges = [e for e in signature.split(";") if e]
        concepts = []
        weight_sum = 0.0
        for e in edges:
            parts = e.split(":")
            if len(parts) != 2:
                continue
            ids = parts[0].split("-")
            if len(ids) != 2:
                continue
            try:
                src, tgt = int(ids[0]), int(ids[1])
                w = float(parts[1])
                weight_sum += w
                # 概念区节点（220+）是语义入口
                if src >= 220 or tgt >= 220:
                    concepts.append(max(src, tgt))
            except (ValueError, TypeError):
                continue
        return {
            "structure_hash": signature_hash(signature),
            "signature": signature,
            "signature_version": TOPOLOGY_SIGNATURE_VERSION,
            "consolidated_at": _iso(),
            "concepts": sorted(set(concepts)),
            "edge_count": len(edges),
            "weight_sum": round(weight_sum, _WEIGHT_QUANT),
        }
    except Exception as exc:
        logger.debug("struct_semantics_failed: %s", exc)
        return {}
