"""services/brain/semantic.py — 类脑语义记忆（NebulaGraph 后端）。

原则：
- 只保存语义索引，不替代 PostgreSQL 主账本。
- 启动/查询失败只降级，不阻塞 BrainCore 或 /brain/* 主路径。
- 用固定 space/tag/edge，避免依赖业务方先手建 schema。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services.brain.memory import _infer_module, _signal_keywords
from services.brain.struct_externalize import signature_hash

logger = logging.getLogger("brain.semantic")

DEFAULT_SPACE = "brain_semantic"
SIGNAL_TAG = "BrainSignal"
DECISION_TAG = "BrainDecision"
RELATION_EDGE = "RELATES_TO"

# ── 结构外化（2026-12-16，睡眠记忆整理）──
# SNN 稳定知识/技能的神经元结构，以图节点形式外化到 Nebula。
# 被剪的结构不是毁灭，是外化——图是慢记忆（结构副本），SNN 是快记忆（动态）。
STRUCT_TAG = "BrainStruct"

STRUCT_COLS = [
    ("structure_hash", "string"),   # 签名哈希（图 vid 用）
    ("signature", "string"),        # 完整拓扑签名（跨会话可比对）
    ("signature_version", "int64"), # 签名格式版本
    ("consolidated_at", "string"),  # 巩固时间锚（外置到图，区分何时学）
    ("edge_count", "int64"),        # 结构统计
    ("weight_sum", "double"),
    ("concepts", "string"),         # 概念区节点（JSON，语义入口）
    ("source_episode", "string"),   # 来源 episode（来自哪次真实经验）
    ("stability", "double"),        # 结构稳定性（0-1，越高越固化）
    ("region", "string"),           # 提取区间（如 "40-219"）
]

# 结构-语义关联边（结构快照 → 语义概念/决策）
STRUCT_RELATION_EDGE = "STRUCT_OF"

STRUCT_RELATION_COLS = [
    ("relation_type", "string"),
    ("confidence", "double"),
    ("created_at", "string"),
]

# ── 多树 + 跨树边（2026-12-17，缺口 4）──
# 树边：parent_struct → child_struct（同一概念树内，父包含子结构，共享神经元多）
# 跨树边：struct_a → struct_b（不同概念树间联想，共享神经元少但 >0）
STRUCT_TREE_EDGE = "STRUCT_TREE"
STRUCT_LINK_EDGE = "STRUCT_LINK"

# 树父子判定阈值：共享神经元数 ≥ 此值为树边，< 此值但 >0 为跨树联想边
STRUCT_TREE_SHARE_MIN = 2
STRUCT_LINK_SHARE_MIN = 1


def _parse_concepts(val: Any) -> List[int]:
    """解析 concepts 字段（JSON 数组字符串或 list）为 nid 列表。"""
    if not val:
        return []
    if isinstance(val, (list, tuple)):
        raw = list(val)
    else:
        try:
            raw = json.loads(str(val))
        except (ValueError, TypeError):
            return []
        if not isinstance(raw, (list, tuple)):
            return []
    out: List[int] = []
    for x in raw:
        try:
            out.append(int(x))
        except (ValueError, TypeError):
            continue
    return out


def classify_struct_edge(share: int, same_domain: bool,
                          union_size: int) -> Tuple[Optional[str], float]:
    """判定结构间边类型与置信度（纯函数，可单测）。

    规则（概念同域优化）：
    - 同域且共享 ≥ STRUCT_TREE_SHARE_MIN → STRUCT_TREE 树边
    - 异域 → 永不树边（最多跨树联想），即使共享 ≥ 阈值
    - 共享 < 阈值 → STRUCT_LINK 跨树边
    - 共享 ≤ 0 → (None, 0.0)（无边）
    置信度 = 共享度；异域联想再乘 0.5 衰减（弱于同树边）。

    Returns:
        (edge_type, confidence)；无边返回 (None, 0.0)
    """
    if share <= 0:
        return (None, 0.0)
    if same_domain and share >= STRUCT_TREE_SHARE_MIN:
        return (STRUCT_TREE_EDGE, round(share / max(union_size, 1), 3))
    # 跨树联想边（异域共享 / 同域共享不足）
    conf = round(share / max(union_size, 1), 3)
    if not same_domain:
        conf = round(conf * 0.5, 4)
    return (STRUCT_LINK_EDGE, conf)

SIGNAL_COLS = [
    ("signal_type", "string"),
    ("module", "string"),
    ("source", "string"),
    ("urgency", "int64"),
    ("keyword", "string"),
    ("confidence", "double"),
    ("created_at", "string"),
    ("updated_at", "string"),
    ("payload", "string"),
]

DECISION_COLS = [
    ("decision", "string"),
    ("reasoning_level", "int64"),
    ("confidence", "double"),
    ("outcome", "string"),
    ("reasoning", "string"),
    ("created_at", "string"),
    ("updated_at", "string"),
    ("cognition", "string"),
]

RELATION_COLS = [
    ("relation_type", "string"),
    ("signal_id", "string"),
    ("confidence", "double"),
    ("created_at", "string"),
    ("updated_at", "string"),
    ("summary", "string"),
]


def _enabled() -> bool:
    return os.getenv("BRAIN_SEMANTIC_ENABLED", "1").lower() not in {"0", "false", "off", "no"}


def _space() -> str:
    return os.getenv("BRAIN_SEMANTIC_SPACE", DEFAULT_SPACE)


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _signal_vid(signal: Dict[str, Any]) -> str:
    sid = signal.get("id") or signal.get("signal_id") or hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return f"signal_{sid}"[:63]


def _decision_vid(signal: Dict[str, Any], cognition: Dict[str, Any]) -> str:
    sid = signal.get("id") or signal.get("signal_id") or hashlib.sha256(json.dumps(signal, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    decision = str(cognition.get("decision") or "no_action").replace("/", "_")[:40]
    return f"decision_{sid}_{decision}"[:63]


def _keyword(signal: Dict[str, Any]) -> str:
    keywords = _signal_keywords(signal)
    return "|".join(keywords[:5])


class SemanticMemory:
    """NebulaGraph-backed semantic memory facade."""

    def __init__(self, enabled: bool | None = None, space: Optional[str] = None):
        self.enabled = _enabled() if enabled is None else enabled
        self.space = space or _space()
        self.stats = {
            "enabled": self.enabled,
            "space": self.space,
            "writes": 0,
            "retrieves": 0,
            "errors": 0,
            "last_error": "",
            "last_write_at": None,
            "last_retrieve_at": None,
        }
        self._schema_ready = False
        self._client = None

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "space": self.space,
            "schema_ready": self._schema_ready,
            **{k: v for k, v in self.stats.items() if k not in {"enabled", "space"}},
        }

    def _client_obj(self):
        from modules import nebula_client as neb

        if self._client is None:
            self._client = neb.get_client()
        return self._client

    def struct_health(self) -> Dict[str, Any]:
        """图记忆结构健康（部署监测）。

        返回 BrainStruct 节点数、树边数、跨树边数、最近写入与召回。
        用于确认「睡眠外化」链路是否真实在跑（writes/retrieves 增长）。
        失败只降级，不抛异常。
        """
        out: Dict[str, Any] = {
            "enabled": self.enabled,
            "struct_nodes": 0,
            "tree_edges": 0,
            "link_edges": 0,
            "last_write_at": self.stats.get("last_write_at"),
            "last_retrieve_at": self.stats.get("last_retrieve_at"),
            "writes": self.stats.get("writes", 0),
            "retrieves": self.stats.get("retrieves", 0),
            "errors": self.stats.get("errors", 0),
            "last_error": self.stats.get("last_error"),
            "recent_vids": [],
            "ok": False,
        }
        if not self.enabled:
            return out
        try:
            from services import graph as g
            client = self._client_obj()
            with client.session() as sess:
                self._ensure_schema_sync(sess)
                # 节点数 + 最近节点（consolidated_at 倒序）
                nql_nodes = (
                    f'LOOKUP ON {STRUCT_TAG} YIELD id(vertex) AS vid, '
                    f'{STRUCT_TAG}.consolidated_at AS consolidated_at, '
                    f'{STRUCT_TAG}.stability AS stability;'
                )
                resp = client.query(sess, self.space, nql_nodes)
                rows = g._rows_to_dicts(resp)
                vids = [str(r.get("vid") or "") for r in rows if r.get("vid")]
                out["struct_nodes"] = len(vids)
                # 最近 5 个（按巩固时间倒序）
                try:
                    rows.sort(key=lambda r: str(r.get("consolidated_at") or ""),
                              reverse=True)
                    out["recent_vids"] = [
                        {"vid": str(r.get("vid") or ""),
                         "consolidated_at": str(r.get("consolidated_at") or ""),
                         "stability": r.get("stability")}
                        for r in rows[:5]
                    ]
                except (TypeError, ValueError):
                    pass
                # 边数（按 etype 统计出边）
                for key, etype in (("tree_edges", STRUCT_TREE_EDGE),
                                  ("link_edges", STRUCT_LINK_EDGE)):
                    # 边数（按 etype 统计）：MATCH 聚合（LOOKUP/SHOW EDGES 均不支持边计数）
                    try:
                        nql_edge = f'MATCH (v)-[:{etype}]->() RETURN count(v) AS c;'
                        resp2 = client.query(sess, self.space, nql_edge)
                        rows2 = g._rows_to_dicts(resp2)
                        if rows2:
                            out[key] = int(rows2[0].get("c") or 0)
                    except Exception:
                        out[key] = -1  # 查询失败标记
            out["ok"] = True
            return out
        except Exception as exc:
            out["last_error"] = str(exc)[:512]
            out["errors"] = int(out.get("errors") or 0)
            return out

    def _run_sync(self, fn, *args, **kwargs):
        return asyncio.to_thread(fn, *args, **kwargs)

    def _with_session(self, fn):
        client = self._client_obj()
        with client.session() as sess:
            return fn(sess)

    def _ensure_schema_sync(self, sess) -> None:
        from services import graph as g

        client = self._client_obj()
        try:
            client._run(sess, f'USE `{self.space}`; YIELD 1;')
        except Exception:
            g.create_space(client, sess, self.space)
            g.wait_space(client, sess, self.space, timeout=30)
        g.create_tag(client, sess, self.space, SIGNAL_TAG, SIGNAL_COLS)
        g.create_tag(client, sess, self.space, DECISION_TAG, DECISION_COLS)
        # 结构外化：SNN 稳定知识/技能 → BrainStruct 图节点（睡眠记忆整理）
        g.create_tag(client, sess, self.space, STRUCT_TAG, STRUCT_COLS)
        g.create_edge_type(client, sess, self.space, RELATION_EDGE, RELATION_COLS)
        g.create_edge_type(client, sess, self.space, STRUCT_RELATION_EDGE, STRUCT_RELATION_COLS)
        # 多树 + 跨树边（2026-12-17，缺口 4）：树边（父子）+ 跨树联想边
        g.create_edge_type(client, sess, self.space, STRUCT_TREE_EDGE, STRUCT_RELATION_COLS)
        g.create_edge_type(client, sess, self.space, STRUCT_LINK_EDGE, STRUCT_RELATION_COLS)
        # LOOKUP 需要索引；索引写性能较低，但语义记忆查询依赖它。
        index_stmts = [
            f"CREATE TAG INDEX IF NOT EXISTS `{self.space}_idx_brainsignal_module` ON {SIGNAL_TAG}(`module`(128));",
            f"CREATE TAG INDEX IF NOT EXISTS `{self.space}_idx_brainsignal_type` ON {SIGNAL_TAG}(`signal_type`(128));",
            f"CREATE TAG INDEX IF NOT EXISTS `{self.space}_idx_braindecision_decision` ON {DECISION_TAG}(`decision`(128));",
            # 结构检索索引：按签名哈希精确召回 + 按巩固时间排序
            f"CREATE TAG INDEX IF NOT EXISTS `{self.space}_idx_brainstruct_hash` ON {STRUCT_TAG}(`structure_hash`(64));",
            f"CREATE TAG INDEX IF NOT EXISTS `{self.space}_idx_brainstruct_consolidated` ON {STRUCT_TAG}(`consolidated_at`(64));",
        ]
        for stmt in index_stmts:
            try:
                client._run(sess, f"USE `{self.space}`; {stmt}")
            except Exception as exc:
                logger.debug("brain_semantic_create_index_failed: %s stmt=%s", exc, stmt)
        self._schema_ready = True

    async def ensure_schema(self) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": True, "enabled": False, "skipped": True}
        try:
            await self._run_sync(self._with_session, self._ensure_schema_sync)
            return {"ok": True, "enabled": True, "space": self.space, "schema_ready": True}
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_semantic_schema_failed: %s", exc)
            return {"ok": False, "enabled": True, "space": self.space, "error": str(exc)}

    async def retrieve(self, signal: Dict[str, Any], limit: int = 10) -> Dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "vertices": [], "edges": []}
        self.stats["retrieves"] += 1
        self.stats["last_retrieve_at"] = _iso()
        try:
            data = await self._run_sync(self._retrieve_sync, signal, limit)
            data["enabled"] = True
            return data
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_semantic_retrieve_failed: %s", exc)
            return {"enabled": True, "vertices": [], "edges": [], "error": str(exc)}

    async def remember(
        self,
        signal: Dict[str, Any],
        cognition: Dict[str, Any],
        action_results: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": True, "enabled": False, "skipped": True}
        self.stats["writes"] += 1
        self.stats["last_write_at"] = _iso()
        signal_vid = _signal_vid(signal)
        decision_vid = _decision_vid(signal, cognition)
        action_results = action_results or []
        success_count = sum(1 for r in action_results if r.get("ok"))
        total_actions = len(action_results)
        outcome = "unknown"
        if cognition.get("reasoning_level") == 1 and total_actions == 0:
            outcome = "no_action"
        elif total_actions > 0 and success_count == total_actions:
            outcome = "success"
        elif total_actions > 0 and success_count < total_actions:
            outcome = "partial"
        try:
            result = await self._run_sync(self._remember_sync, signal_vid, decision_vid, signal, cognition, outcome)
            result["enabled"] = True
            return {"ok": True, **result}
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_semantic_remember_failed: %s", exc)
            return {"ok": False, "enabled": True, "error": str(exc)}

    # ── 结构外化（2026-12-16，睡眠记忆整理）──
    # SNN 稳定知识/技能的神经元结构，以图节点形式外化到 Nebula。
    # 图是慢记忆（结构副本），SNN 是快记忆（动态）；被剪不是毁灭，是外化。

    async def remember_struct(self, struct: Dict[str, Any]) -> Dict[str, Any]:
        """把 SNN 结构快照写成 Nebula 图节点（BrainStruct tag）。

        Args:
            struct: {
                "signature": 拓扑签名,
                "structure_hash": 签名哈希（图 vid 用）,
                "consolidated_at": 巩固时间,
                "concepts": [概念 nid],
                "source_episode": 来源 episode,
                "stability": 稳定性 0-1,
                "region": 提取区间,
                "edge_count": 边数,
                "weight_sum": 权重和,
            }

        Returns:
            {"ok": True, "vid": ...} 或 {"ok": False, "error": ...}
        """
        if not self.enabled:
            return {"ok": True, "enabled": False, "skipped": True}
        if not struct.get("signature"):
            return {"ok": False, "error": "empty_signature", "skipped": True}
        self.stats["writes"] += 1
        self.stats["last_write_at"] = _iso()
        try:
            result = await self._run_sync(self._remember_struct_sync, struct)
            result["enabled"] = True
            return {"ok": True, **result}
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_struct_remember_failed: %s", exc)
            return {"ok": False, "enabled": True, "error": str(exc)}

    async def retrieve_struct(self, structure_hash: str, limit: int = 10) -> Dict[str, Any]:
        """按结构签名哈希召回图节点（跨会话可比对）。

        Args:
            structure_hash: 签名哈希（signature_hash 输出）
            limit: 召回上限

        Returns:
            {"enabled": True, "vertices": [...], "edges": [...]}
        """
        if not self.enabled:
            return {"enabled": False, "vertices": [], "edges": []}
        if not structure_hash:
            return {"enabled": True, "vertices": [], "edges": [], "error": "empty_hash"}
        self.stats["retrieves"] += 1
        self.stats["last_retrieve_at"] = _iso()
        try:
            data = await self._run_sync(self._retrieve_struct_sync, structure_hash, limit)
            data["enabled"] = True
            return data
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_struct_retrieve_failed: %s", exc)
            return {"enabled": True, "vertices": [], "edges": [], "error": str(exc)}

    async def recall_struct_by_concept(self, concept_nid: int, limit: int = 10) -> Dict[str, Any]:
        """按概念节点召回相关结构（联想入口——多个树可能指向同一图）。

        两段式检索的第一步：图做结构候选召回（树检索），
        SNN 放电态做精排（决定哪个候选真正驱动决策）。

        Args:
            concept_nid: 概念区节点 ID（220+）
            limit: 召回上限

        Returns:
            {"enabled": True, "vertices": [...], "edges": [...]}
        """
        if not self.enabled:
            return {"enabled": False, "vertices": [], "edges": []}
        self.stats["retrieves"] += 1
        self.stats["last_retrieve_at"] = _iso()
        try:
            data = await self._run_sync(self._recall_struct_by_concept_sync, concept_nid, limit)
            data["enabled"] = True
            return data
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_struct_recall_failed: %s", exc)
            return {"enabled": True, "vertices": [], "edges": [], "error": str(exc)}

    async def recall_structs_tree(self, concept_nids: List[int], limit: int = 12,
                                  tree_depth: int = 2) -> Dict[str, Any]:
        """多树 + 跨树边召回（缺口 4）。

        从概念命中的根结构出发，沿 STRUCT_TREE 树边下探 + STRUCT_LINK 跨树边
        联想，返回关联结构候选集合（去重、按稳定性排序）。

        Args:
            concept_nids: 概念区节点 ID 列表（多概念→多树）
            limit: 召回上限
            tree_depth: 树边下探深度

        Returns:
            {"enabled": True, "vertices": [...], "edges": [...], "root_vids": [...]}
        """
        if not self.enabled:
            return {"enabled": False, "vertices": [], "edges": [], "root_vids": []}
        if not concept_nids:
            return {"enabled": True, "vertices": [], "edges": [], "root_vids": []}
        self.stats["retrieves"] += 1
        self.stats["last_retrieve_at"] = _iso()
        try:
            data = await self._run_sync(
                self._recall_structs_tree_sync, concept_nids, limit, tree_depth)
            data["enabled"] = True
            return data
        except Exception as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(exc)
            logger.warning("brain_struct_tree_recall_failed: %s", exc)
            return {"enabled": True, "vertices": [], "edges": [], "root_vids": [], "error": str(exc)}

    def _retrieve_sync(self, signal: Dict[str, Any], limit: int) -> Dict[str, Any]:
        from services import graph as g

        client = self._client_obj()
        vid = _signal_vid(signal)
        module = _infer_module(signal)
        signal_type = str(signal.get("type") or "")
        decision = str(signal.get("decision") or signal.get("payload", {}).get("decision") or "")
        with client.session() as sess:
            self._ensure_schema_sync(sess)
            vertices: List[dict] = []
            edges: List[dict] = []
            try:
                vertices.extend(g.fetch_vertex(client, sess, self.space, vid))
            except Exception as exc:
                logger.debug("brain_semantic_fetch_vertex_failed: %s", exc)
            for nql in [
                f'LOOKUP ON {SIGNAL_TAG} WHERE {SIGNAL_TAG}.`module` == "{module}" '
                "YIELD id(vertex) AS vid, "
                "BrainSignal.signal_type AS signal_type, BrainSignal.`module` AS module, "
                "BrainSignal.source AS source, BrainSignal.urgency AS urgency, "
                "BrainSignal.keyword AS keyword, BrainSignal.confidence AS confidence, "
                "BrainSignal.created_at AS created_at, BrainSignal.updated_at AS updated_at, "
                "BrainSignal.payload AS payload;",
                f'LOOKUP ON {SIGNAL_TAG} WHERE {SIGNAL_TAG}.`signal_type` == "{signal_type}" '
                "YIELD id(vertex) AS vid, "
                "BrainSignal.signal_type AS signal_type, BrainSignal.`module` AS module, "
                "BrainSignal.source AS source, BrainSignal.urgency AS urgency, "
                "BrainSignal.keyword AS keyword, BrainSignal.confidence AS confidence, "
                "BrainSignal.created_at AS created_at, BrainSignal.updated_at AS updated_at, "
                "BrainSignal.payload AS payload;" if signal_type else None,
                f'LOOKUP ON {DECISION_TAG} WHERE {DECISION_TAG}.`decision` == "{decision}" '
                "YIELD id(vertex) AS vid, "
                "BrainDecision.decision AS decision, BrainDecision.reasoning_level AS reasoning_level, "
                "BrainDecision.confidence AS confidence, BrainDecision.outcome AS outcome, "
                "BrainDecision.reasoning AS reasoning, BrainDecision.created_at AS created_at, "
                "BrainDecision.updated_at AS updated_at, BrainDecision.cognition AS cognition;" if decision else None,
                f'GO FROM "{vid}" OVER {RELATION_EDGE} '
                'YIELD edgeSrc(edge) AS src, edgeDst(edge) AS dst, EDGE AS edge;'
            ]:
                if not nql:
                    continue
                try:
                    resp = client.query(sess, self.space, nql)
                    rows = g._rows_to_dicts(resp)
                    for row in rows:
                        if "edge" in row:
                            edge_val = dict(row.get("edge") or {})
                            row.setdefault("kind", "edge")
                            edge_val.setdefault("src", row.get("src"))
                            edge_val.setdefault("dst", row.get("dst"))
                            edge_val.setdefault("edge", RELATION_EDGE)
                            edge_val["edge_type"] = RELATION_EDGE
                            row["edge"] = edge_val
                            edges.append(row)
                        else:
                            row.setdefault("kind", "vertex")
                            vertices.append(row)
                except Exception as exc:
                    logging.getLogger("brain.semantic").debug("brain_semantic_lookup_failed: %s", exc)
            return {"vertices": _dedupe(vertices)[:limit], "edges": _dedupe(edges)[:limit]}

    def _remember_sync(self, signal_vid: str, decision_vid: str, signal: Dict[str, Any], cognition: Dict[str, Any], outcome: str) -> Dict[str, Any]:
        client = self._client_obj()
        module = _infer_module(signal)
        now = _iso()
        with client.session() as sess:
            self._ensure_schema_sync(sess)
            signal_props = {
                "signal_type": str(signal.get("type") or ""),
                "module": module,
                "source": str(signal.get("source") or ""),
                "urgency": int(signal.get("urgency") or 0),
                "keyword": _keyword(signal),
                "confidence": float(cognition.get("confidence") or 0.0),
                "created_at": signal.get("created_at") or now,
                "updated_at": now,
                "payload": json.dumps(signal.get("payload") or {}, ensure_ascii=False)[:8192],
            }
            decision_props = {
                "decision": str(cognition.get("decision") or "no_action"),
                "reasoning_level": int(cognition.get("reasoning_level") or 1),
                "confidence": float(cognition.get("confidence") or 0.0),
                "outcome": outcome,
                "reasoning": str(cognition.get("reasoning") or "")[:1024],
                "created_at": now,
                "updated_at": now,
                "cognition": json.dumps(cognition, ensure_ascii=False)[:8192],
            }
            edge_props = {
                "relation_type": "signal_decision",
                "signal_id": str(signal.get("id") or ""),
                "confidence": float(cognition.get("confidence") or 0.0),
                "created_at": now,
                "updated_at": now,
                "summary": f"{module}:{cognition.get('decision') or 'no_action'}:{outcome}",
            }
            upsert_vertex(client, sess, self.space, SIGNAL_TAG, signal_vid, signal_props)
            upsert_vertex(client, sess, self.space, DECISION_TAG, decision_vid, decision_props)
            upsert_edge(client, sess, self.space, RELATION_EDGE, signal_vid, decision_vid, edge_props)
        return {"signal_vid": signal_vid, "decision_vid": decision_vid, "outcome": outcome}

    # ── 结构外化同步实现（2026-12-16，睡眠记忆整理）──

    def _remember_struct_sync(self, struct: Dict[str, Any]) -> Dict[str, Any]:
        """把结构快照写成 BrainStruct 图节点（同步）。"""
        client = self._client_obj()
        now = _iso()
        vid = f"struct_{struct.get('structure_hash') or signature_hash(struct.get('signature', ''))}"[:63]
        with client.session() as sess:
            self._ensure_schema_sync(sess)
            props = {
                "structure_hash": str(struct.get("structure_hash") or ""),
                "signature": str(struct.get("signature") or "")[:2048],
                "signature_version": int(struct.get("signature_version") or 1),
                "consolidated_at": str(struct.get("consolidated_at") or now),
                "edge_count": int(struct.get("edge_count") or 0),
                "weight_sum": float(struct.get("weight_sum") or 0.0),
                "concepts": json.dumps(struct.get("concepts") or [], ensure_ascii=False),
                "source_episode": str(struct.get("source_episode") or "")[:256],
                "stability": float(struct.get("stability") or 0.0),
                "region": str(struct.get("region") or "")[:64],
            }
            upsert_vertex(client, sess, self.space, STRUCT_TAG, vid, props)
            # 多树 + 跨树边（2026-12-17，缺口 4）：
            # 新结构与已有结构按共享神经元数建树边（≥阈值）或跨树联想边（>0）。
            self._build_struct_tree_edges(client, sess, vid, struct)
        return {"vid": vid, "structure_hash": str(struct.get("structure_hash") or "")}

    def _build_struct_tree_edges(self, client, sess, vid: str, struct: Dict[str, Any]) -> None:
        """新结构 → 已有结构建树边/跨树边（缺口 4 多树 + 同域优化）。

        按共享神经元数 + 概念同域判定：
        - 同域（概念集合有交集）且共享 ≥ STRUCT_TREE_SHARE_MIN → STRUCT_TREE 树边
        - 其他（共享 >0）→ STRUCT_LINK 跨树联想边
        异域共享神经元是“联想”而非“同一棵树”，避免不同语义概念被误建为父子。
        """
        try:
            from services.brain.struct_externalize import signature_source_neurons

            # 新结构神经元集合
            new_edges = signature_source_neurons(str(struct.get("signature") or ""))
            if not new_edges:
                return
            new_ns = set()
            for src, tgt, _w in new_edges:
                new_ns.add(src)
                new_ns.add(tgt)
            new_concepts = set(_parse_concepts(struct.get("concepts")))

            # 召回已有 BrainStruct（Nebula LOOKUP 不支持 ORDER BY/LIMIT pipeline，
            # 全量召回后 Python 侧按 consolidated_at 取最近 50）
            now = _iso()
            from services import graph as g
            nql = (
                f'LOOKUP ON {STRUCT_TAG} YIELD id(vertex) AS vid, '
                f'{STRUCT_TAG}.signature AS signature, '
                f'{STRUCT_TAG}.concepts AS concepts, '
                f'{STRUCT_TAG}.consolidated_at AS consolidated_at;'
            )
            try:
                resp = client.query(sess, self.space, nql)
                rows = g._rows_to_dicts(resp)
            except Exception:
                rows = []
            try:
                rows.sort(key=lambda r: str(r.get("consolidated_at") or ""), reverse=True)
                rows = rows[:50]
            except (TypeError, ValueError):
                rows = rows[:50]

            for row in rows:
                old_vid = str(row.get("vid") or "")
                old_sig = str(row.get("signature") or "")
                if not old_vid or old_vid == vid or not old_sig:
                    continue
                old_edges = signature_source_neurons(old_sig)
                if not old_edges:
                    continue
                old_ns = set()
                for src, tgt, _w in old_edges:
                    old_ns.add(src)
                    old_ns.add(tgt)
                share = len(new_ns & old_ns)
                if share <= 0:
                    continue
                # 概念同域判定：概念集合有交集才是同一棵树。
                # 异域共享神经元 = 跨树联想（不同语义概念的关联）。
                old_concepts = set(_parse_concepts(row.get("concepts")))
                same_domain = bool(new_concepts & old_concepts) if (new_concepts and old_concepts) else False
                etype, conf = classify_struct_edge(share, same_domain,
                                                     len(new_ns | old_ns))
                if etype is None:
                    continue
                edge_props = {
                    "relation_type": etype,
                    "confidence": conf,
                    "created_at": now,
                }
                try:
                    upsert_edge(client, sess, self.space, etype, old_vid, vid, edge_props)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("struct_tree_edges_failed: %s", exc)

    def _retrieve_struct_sync(self, structure_hash: str, limit: int) -> Dict[str, Any]:
        """按签名哈希召回结构图节点（同步）。

        Nebula LOOKUP 不支持 pipeline LIMIT，召回后 Python 侧截断。
        """
        client = self._client_obj()
        from services import graph as g

        with client.session() as sess:
            self._ensure_schema_sync(sess)
            nql = (
                f'LOOKUP ON {STRUCT_TAG} WHERE {STRUCT_TAG}.structure_hash == "{structure_hash}" '
                f"YIELD id(vertex) AS vid, "
                f"{STRUCT_TAG}.structure_hash AS structure_hash, "
                f"{STRUCT_TAG}.signature AS signature, "
                f"{STRUCT_TAG}.consolidated_at AS consolidated_at, "
                f"{STRUCT_TAG}.edge_count AS edge_count, "
                f"{STRUCT_TAG}.weight_sum AS weight_sum, "
                f"{STRUCT_TAG}.concepts AS concepts, "
                f"{STRUCT_TAG}.source_episode AS source_episode, "
                f"{STRUCT_TAG}.stability AS stability, "
                f"{STRUCT_TAG}.region AS region;"
            )
            resp = client.query(sess, self.space, nql)
            rows = g._rows_to_dicts(resp)
        return {"vertices": _dedupe(rows or [])[:limit], "edges": []}

    def _recall_struct_by_concept_sync(self, concept_nid: int, limit: int) -> Dict[str, Any]:
        """按概念节点召回相关结构（联想入口，同步）。

        两段式检索的第一步：图做结构候选召回（树检索）。
        概念以 JSON 数组存于 concepts 列；Nebula LOOKUP 的 WHERE
        对 JSON 字符串不支持 LIKE，改用 GO/FIND PATH 或全量扫描。
        这里用 LOOKUP 全量召回 + Python 侧概念过滤。
        """
        client = self._client_obj()
        from services import graph as g

        with client.session() as sess:
            self._ensure_schema_sync(sess)
            nql = (
                f"LOOKUP ON {STRUCT_TAG} "
                f"YIELD id(vertex) AS vid, "
                f"{STRUCT_TAG}.structure_hash AS structure_hash, "
                f"{STRUCT_TAG}.signature AS signature, "
                f"{STRUCT_TAG}.consolidated_at AS consolidated_at, "
                f"{STRUCT_TAG}.stability AS stability, "
                f"{STRUCT_TAG}.concepts AS concepts;"
            )
            resp = client.query(sess, self.space, nql)
            rows = g._rows_to_dicts(resp)
        # Python 侧概念过滤：概念 nid 在 concepts JSON 数组里。
        # 不用子串匹配（"22" 会误命中 "1220"），改 JSON 解析精确比对。
        rows = rows or []
        nid = int(concept_nid)
        matched = []
        for row in rows:
            try:
                cval = json.loads(row.get("concepts") or "[]")
            except (ValueError, TypeError):
                cval = []
            if nid in cval:
                matched.append(row)
        return {"vertices": _dedupe(matched)[:limit], "edges": []}

    def _recall_structs_tree_sync(self, concept_nids: List[int], limit: int,
                                   tree_depth: int) -> Dict[str, Any]:
        """多树 + 跨树边召回（同步）。

        BFS：概念命中根结构 → 沿 STRUCT_TREE（下探）+ STRUCT_LINK（联想）
        扩展，返回去重结构候选（按 stability 降序）。
        """
        client = self._client_obj()
        from services import graph as g

        # 1. 先按概念召回根结构（复用已有逻辑）
        root_rows: List[dict] = []
        for cnid in concept_nids:
            try:
                r = self._recall_struct_by_concept_sync(int(cnid), limit)
                for v in r.get("vertices") or []:
                    root_rows.append(v)
            except Exception:
                continue
        root_vids = [str(v.get("vid") or "") for v in root_rows if v.get("vid")]

        # 2. BFS：沿树边 + 跨树边下探
        all_vids = {v: root_rows[i] for i, v in enumerate(root_vids) if v}
        frontier = list(root_vids)
        seen_vids = set(root_vids)
        edges_out: List[dict] = []
        for _depth in range(max(1, tree_depth)):
            if not frontier:
                break
            next_frontier: List[str] = []
            for start_vid in frontier:
                for etype in (STRUCT_TREE_EDGE, STRUCT_LINK_EDGE):
                    for direction in ("out", "reverse"):
                        try:
                            reverse_kw = " REVERSELY" if direction == "reverse" else ""
                            nql = (
                                f'GO FROM "{start_vid}" OVER {etype}{reverse_kw} '
                                f"YIELD edgeSrc(edge) AS src, edgeDst(edge) AS dst, "
                                f"EDGE AS edge;"
                            )
                            with client.session() as sess:
                                resp = client.query(sess, self.space, nql)
                                rows = g._rows_to_dicts(resp)
                        except Exception:
                            continue
                        for row in rows:
                            src = str(row.get("src") or "")
                            dst = str(row.get("dst") or "")
                            # 出边：起点 start，下一跳 dst；入边：终点 start，下一跳 src
                            nxt = dst if direction == "out" else src
                            if not nxt or nxt == start_vid or nxt in seen_vids:
                                continue
                            seen_vids.add(nxt)
                            next_frontier.append(nxt)
                            edge_val = dict(row.get("edge") or {})
                            edges_out.append({
                                "vid": nxt, "kind": "edge",
                                "edge_type": etype, "src": src, "dst": dst,
                                "confidence": edge_val.get("confidence"),
                            })
            frontier = next_frontier

        # 3. 展开新 vid 的顶点信息
        for vid in sorted(seen_vids):
            if vid in all_vids:
                continue
            try:
                with client.session() as sess:
                    rows = g.fetch_vertex(client, sess, self.space, vid)
                for row in rows or []:
                    all_vids[vid] = row
            except Exception:
                continue

        vertices = _dedupe([v for v in all_vids.values() if v])
        # 按 stability 降序（候选生成质量排序）
        try:
            vertices.sort(key=lambda v: float(v.get("stability") or 0), reverse=True)
        except (TypeError, ValueError):
            pass
        return {"vertices": vertices[:limit], "edges": edges_out, "root_vids": root_vids}


def upsert_vertex(client, sess, space: str, tag: str, vid: str, props: Dict[str, Any]) -> None:
    from modules.nebula_client import NebulaClient

    cols = ", ".join(f"`{k}`" for k in props)
    vals = ", ".join(NebulaClient._format_value(v) for v in props.values())
    insert_stmt = f'USE `{space}`; INSERT VERTEX IF NOT EXISTS {tag}({cols}) VALUES "{vid}":({vals});'
    client._run(sess, insert_stmt)
    sets = ", ".join(f"`{k}`={NebulaClient._format_value(v)}" for k, v in props.items())
    update_stmt = f'USE `{space}`; UPDATE VERTEX ON {tag} "{vid}" SET {sets};'
    try:
        client._run(sess, update_stmt)
    except Exception as exc:
        # Tag 不存在或历史 schema 缺字段时，插入已落盘即可；更新失败不阻断写入。
        logger.debug("semantic_update_vertex_failed: %s", exc)


def upsert_edge(client, sess, space: str, edge: str, src: str, dst: str, props: Dict[str, Any]) -> None:
    from modules.nebula_client import NebulaClient

    cols = ", ".join(f"`{k}`" for k in props)
    vals = ", ".join(NebulaClient._format_value(v) for v in props.values())
    insert_stmt = f'USE `{space}`; INSERT EDGE IF NOT EXISTS {edge}({cols}) VALUES "{src}"->"{dst}":({vals});'
    client._run(sess, insert_stmt)
    sets = ", ".join(f"`{k}`={NebulaClient._format_value(v)}" for k, v in props.items())
    update_stmt = f'USE `{space}`; UPDATE EDGE ON {edge} "{src}"->"{dst}" SET {sets};'
    try:
        client._run(sess, update_stmt)
    except Exception as exc:
        logger.debug("semantic_update_edge_failed: %s", exc)


def _dedupe(rows: List[dict]) -> List[dict]:
    seen = set()
    out = []
    for row in rows:
        raw = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        if raw not in seen:
            seen.add(raw)
            out.append(row)
    return out


semantic_memory = SemanticMemory()
