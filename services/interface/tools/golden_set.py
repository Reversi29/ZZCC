"""ZZCC golden set：人工标注「输入 → 正确决策」的验收基准。

为什么需要它
------------
在此之前，所有「准确率」的分母都取自网络自己的输出日志
（``snn_network_decision_log.jsonl`` 的 ``decision`` 字段），
即用模型输出当标准答案 —— 循环论证，判别力结论因此被撤回。
本模块提供一套与网络输出**解耦**的最小基准设施：

- ``golden_set.json``：人工按语义 + 业务常识标注的种子集（唯一真值来源）；
- ``validate``：格式与语义自检（值域、唯一性、条数下限）；
- ``sample_from_log``：从真实日志抽取**待标注草稿**，网络决策只作参考；
- ``evaluate``：accuracy / balanced_accuracy / 每类 P-R-F1 / 混淆矩阵 /
  多数类基线（类别不平衡下 accuracy 会骗人，必须同时看 balanced）；
- ``report``：文本报告。

真值语义（业务侧已确认，标注时的判据）
--------------------------------------
- OA 报销金额分桶：12 = low(≤1000) → ``auto_approve``；
  13 = medium(1000, 100000] / 14 = high(>100000) → ``escalate``
  （见 ``services/interface/services/brain/snn_region.py:264-265`` 与
  ``_payload_features`` 的 12/13/14 分桶）；
- ``threshold_breach`` 信号 → ``escalate``；
- ``query`` 信号（纯信息获取，无副作用） → ``no_action``。

边界（诚实声明）
----------------
1. 29 条种子集只够做**回归门槛**，不足以支撑「判别力提升 x%」的统计结论；
2. 标注者是人（本文件作者），不是业务方，``confidence=low`` 的条目需人工复核；
3. 单标签、单轮、纯文本；不含图像/音频信号，不含多轮上下文依赖；
4. 只能测「给定文本该做什么决策」，测不了「决策执行后的业务正确性」。

用法（CLI）
-----------
    python3 tools/golden_set.py validate
    python3 tools/golden_set.py sample --log data/snn_network_decision_log.jsonl \
        --sidecar data/snn_shadow_network_shadow_compare.jsonl --n 40 --out /tmp/drafts.json
    python3 tools/golden_set.py evaluate --preds /tmp/preds.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_PATH",
    "DECISION_SLOTS",
    "MIN_ITEMS",
    "CONFIDENCE_LEVELS",
    "load",
    "validate",
    "class_counts",
    "sample_from_log",
    "evaluate",
    "report",
]

# ── 常量 ──────────────────────────────────────────────────────────────

#: 种子集默认位置：<interface>/data/golden_set.json
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "golden_set.json"

#: 决策槽真值域，与 services/brain/snn_region.py 的 _OUTPUT_DECISION 对齐
#: （32..37）。此处是**标注侧**的独立副本：golden set 不应该 import
#: 网络模块，否则网络改动会顺手改掉验收标准。
DECISION_SLOTS: Dict[str, str] = {
    "32": "auto_approve",
    "33": "reject",
    "34": "escalate",
    "35": "flag",
    "36": "no_action",
    "37": "chat",
}

#: 验收集条数下限（低于此值 balanced_accuracy 的方差过大）
MIN_ITEMS = 25

CONFIDENCE_LEVELS = ("high", "medium", "low")

_REQUIRED_ITEM_KEYS = (
    "id",
    "text",
    "signal_type",
    "expected",
    "rationale",
    "annotator",
    "confidence",
)


# ── 读盘 ──────────────────────────────────────────────────────────────


def load(path: Optional[str | os.PathLike] = None) -> dict:
    """读取 golden set。``path=None`` 时读默认种子集。"""
    p = Path(path) if path is not None else DEFAULT_PATH
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"golden set 顶层必须是 dict，实际 {type(data).__name__}: {p}")
    return data


# ── 校验 ──────────────────────────────────────────────────────────────


def _is_blank(v: Any) -> bool:
    return not isinstance(v, str) or not v.strip()


def validate(gs: Any) -> List[str]:
    """检查 golden set 的结构与语义，返回错误列表（空列表 = 通过）。

    检查项：
    - 顶层必备字段 ``version`` / ``created_at`` / ``label_source`` / ``slots`` / ``items``；
    - ``slots`` 值域自洽（值非空、不重复）；
    - 每个 item 必备键齐全，``id`` 唯一，``text`` 非空；
    - ``expected`` 必须是 ``slots`` 的某个值（``null`` = 未标注，不允许进验收集）；
    - ``confidence`` ∈ {high, medium, low}；
    - 条目数 ≥ ``MIN_ITEMS``。
    """
    errors: List[str] = []

    if not isinstance(gs, dict):
        return [f"golden set 顶层必须是 dict，实际 {type(gs).__name__}"]

    # 顶层字段
    if not isinstance(gs.get("version"), int):
        errors.append("缺少 version 或类型不是 int")
    for key in ("created_at", "label_source"):
        if _is_blank(gs.get(key)):
            errors.append(f"缺少 {key} 或为空")

    # slots
    slots = gs.get("slots")
    if not isinstance(slots, dict) or not slots:
        errors.append("slots 必须是非空 dict（槽位号 → 决策名）")
        slots = {}
    else:
        seen_vals: Dict[str, str] = {}
        for k, v in slots.items():
            if _is_blank(str(k)):
                errors.append("slots 存在空槽位号")
            if _is_blank(v):
                errors.append(f"slots[{k!r}] 的决策名为空")
                continue
            if v in seen_vals:
                errors.append(
                    f"slots 决策名重复：{v!r} 同时映射 {seen_vals[v]!r} 与 {k!r}"
                )
            seen_vals[v] = str(k)

    valid_labels = set(v for v in slots.values() if isinstance(v, str) and v.strip())

    # items
    items = gs.get("items")
    if not isinstance(items, list):
        errors.append("items 必须是 list")
        return errors

    if len(items) < MIN_ITEMS:
        errors.append(f"items 至少 {MIN_ITEMS} 条，当前 {len(items)} 条")

    seen_ids: Dict[str, int] = {}
    for idx, item in enumerate(items):
        where = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{where} 必须是 dict，实际 {type(item).__name__}")
            continue

        item_id = item.get("id")
        if _is_blank(item_id):
            errors.append(f"{where} 缺少 id 或为空")
        else:
            where = f"items[{idx}](id={item_id})"
            if item_id in seen_ids:
                errors.append(f"id 重复：{item_id!r}（首次出现于 items[{seen_ids[item_id]}]）")
            else:
                seen_ids[item_id] = idx

        for key in _REQUIRED_ITEM_KEYS:
            if key not in item:
                errors.append(f"{where} 缺少字段 {key!r}")

        if _is_blank(item.get("text")):
            errors.append(f"{where} 的 text 为空")

        if _is_blank(item.get("signal_type")):
            errors.append(f"{where} 的 signal_type 为空")

        expected = item.get("expected")
        if expected is None:
            errors.append(f"{where} 的 expected 为 null（草稿不能进验收集）")
        elif not isinstance(expected, str) or expected not in valid_labels:
            errors.append(
                f"{where} 的 expected={expected!r} 不在 slots 值域内 "
                f"{sorted(valid_labels)}"
            )

        conf = item.get("confidence")
        if conf not in CONFIDENCE_LEVELS:
            errors.append(
                f"{where} 的 confidence={conf!r} 非法，应为 {list(CONFIDENCE_LEVELS)}"
            )

        if _is_blank(item.get("rationale")):
            errors.append(f"{where} 缺少 rationale（为什么这么标）")

        if _is_blank(item.get("annotator")):
            errors.append(f"{where} 缺少 annotator")

    return errors


def class_counts(gs: dict) -> "OrderedDict[str, int]":
    """按 slots 顺序统计各类别条目数（含 0 的类别，便于看均衡性）。"""
    slots = gs.get("slots") or DECISION_SLOTS
    counts: "OrderedDict[str, int]" = OrderedDict(
        (v, 0) for v in slots.values() if isinstance(v, str)
    )
    for item in gs.get("items") or []:
        exp = item.get("expected")
        if isinstance(exp, str):
            counts[exp] = counts.get(exp, 0) + 1
    return counts


# ── 从日志抽草稿 ──────────────────────────────────────────────────────


def _norm_text(t: str) -> str:
    return " ".join(str(t).split()).strip()


def _extract_text(entry: dict, sidecar: Dict[str, dict]) -> str:
    """从日志条目取输入文本。

    真实日志的文本来源按优先级：
    1. 条目自带 ``input`` / ``text`` / ``payload.text`` / ``payload.question``；
    2. sidecar 文件里同 ``signal_id`` 的 ``payload.text`` / ``payload.question``。

    注：``snn_network_decision_log.jsonl`` 只记 ``input_neurons``，不含文本，
    必须靠 sidecar（如 ``snn_shadow_network_shadow_compare.jsonl``）联表补齐。
    """
    for key in ("input", "text"):
        v = entry.get(key)
        if isinstance(v, str) and v.strip():
            return _norm_text(v)
    payload = entry.get("payload")
    if isinstance(payload, dict):
        for key in ("text", "question"):
            v = payload.get(key)
            if isinstance(v, str) and v.strip():
                return _norm_text(v)
    sid = entry.get("signal_id")
    if sid and sid in sidecar:
        payload = sidecar[sid].get("payload")
        if isinstance(payload, dict):
            for key in ("text", "question"):
                v = payload.get(key)
                if isinstance(v, str) and v.strip():
                    return _norm_text(v)
    return ""


def _read_jsonl(path: str | os.PathLike, *, tolerant: bool = True) -> List[dict]:
    out: List[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                if tolerant:
                    continue
                raise
            if isinstance(obj, dict):
                out.append(obj)
    return out


def sample_from_log(
    log_path: str | os.PathLike,
    n: int = 40,
    recent: bool = True,
    *,
    sidecar: Optional[str | os.PathLike] = None,
    max_scan: Optional[int] = None,
) -> List[dict]:
    """从决策日志抽 ``n`` 条**去重**的输入，生成待标注草稿。

    参数
    ----
    log_path : 决策日志（JSONL）
    n        : 需要的草稿条数
    recent   : True = 从尾部（最近）开始扫；False = 从头（最早）
    sidecar  : 可选，第二个 JSONL，按 ``signal_id`` 补 ``payload.text``
    max_scan : 最多扫多少条日志（None = 全扫）

    返回
    ----
    list[dict]，每条形如::

        {"id": "draft-001", "text": "...", "signal_type": "expense",
         "expected": null,                      # 人工待填
         "network_decision": "auto_approve",    # 仅参考，不是真值
         "network_decision_is_reference": True,
         "network_confidence": 0.8, "timestamp": "...", "signal_id": "...",
         "rationale": "", "annotator": "pending", "confidence": "low"}

    去重键：规范化后的文本（折叠空白）。同一文本重复出现只保留一条
    （保留扫描方向上最先遇到的那条，即最近的那次）。
    """
    if n <= 0:
        return []

    entries = _read_jsonl(log_path)

    sidecar_map: Dict[str, dict] = {}
    if sidecar:
        for row in _read_jsonl(sidecar):
            sid = row.get("signal_id")
            if sid:
                sidecar_map[str(sid)] = row

    if recent:
        entries = list(reversed(entries))

    if max_scan is not None and max_scan > 0:
        entries = entries[:max_scan]

    drafts: List[dict] = []
    seen: set = set()
    for entry in entries:
        text = _extract_text(entry, sidecar_map)
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        drafts.append(
            {
                "id": f"draft-{len(drafts) + 1:03d}",
                "text": text,
                "signal_type": entry.get("signal_type") or "",
                "expected": None,
                "network_decision": entry.get("decision"),
                "network_decision_is_reference": True,
                "network_confidence": entry.get("confidence"),
                "timestamp": entry.get("timestamp"),
                "signal_id": entry.get("signal_id"),
                "rationale": "",
                "annotator": "pending",
                "confidence": "low",
            }
        )
        if len(drafts) >= n:
            break

    return drafts


# ── 评估 ──────────────────────────────────────────────────────────────


def _pred_pairs(preds: Sequence[Any]) -> Tuple[Dict[str, str], List[str], List[str]]:
    """把 preds 规整成 {id: label}，并返回 (重复 id, 结构非法的条目描述)。"""
    mapping: Dict[str, str] = {}
    dup: List[str] = []
    bad: List[str] = []
    for i, p in enumerate(preds):
        if isinstance(p, dict):
            pid = p.get("id") or p.get("item_id")
            label = p.get("pred") or p.get("prediction") or p.get("expected")
        elif isinstance(p, (tuple, list)) and len(p) == 2:
            pid, label = p[0], p[1]
        else:
            bad.append(f"preds[{i}] 不是 (id, label) 或 dict")
            continue
        if pid is None or label is None:
            bad.append(f"preds[{i}] 缺少 id 或 label")
            continue
        pid = str(pid)
        if pid in mapping:
            dup.append(pid)
        mapping[pid] = str(label)
    return mapping, dup, bad


def _div(a: float, b: float) -> float:
    return float(a) / float(b) if b else 0.0


def evaluate(preds: Sequence[Any], gs: dict) -> dict:
    """计算判别力指标。

    ``preds``: ``[(item_id, pred_label), ...]``（也接受 ``{"id","pred"}`` dict）。

    返回::

        {"n": 已评估条数, "n_gold": 种子集条数, "coverage": n/n_gold,
         "accuracy": float, "balanced_accuracy": float,
         "majority_baseline": float, "majority_class": str,
         "per_class": {cls: {precision, recall, f1, support, predicted}},
         "confusion": {true_cls: {pred_cls: count}},
         "errors": [{"id","text","expected","pred"}],   # 错分样本，便于看错在哪
         "unmatched_ids": [...], "duplicate_ids": [...],
         "invalid_preds": [...], "invalid_labels": [...]}

    ``balanced_accuracy`` = 各类 recall 的宏平均（只对有 support 的类），
    与类别分布无关 —— 类别不平衡时它才反映真实判别力。
    ``majority_baseline`` = 恒定预测多数类的 accuracy，是 accuracy 的对照下限。
    """
    slots = gs.get("slots") or DECISION_SLOTS
    label_order: List[str] = [v for v in slots.values() if isinstance(v, str)]
    valid_labels = set(label_order)

    items = [it for it in (gs.get("items") or []) if isinstance(it, dict)]
    gold: Dict[str, dict] = {}
    for it in items:
        if it.get("expected") is not None and it.get("id") is not None:
            gold[str(it["id"])] = it

    mapping, dup, bad = _pred_pairs(preds)

    unmatched = sorted(set(mapping) - set(gold))
    invalid_labels = sorted({v for v in mapping.values() if v not in valid_labels})

    # 按 golden set 的条目顺序评估（确定性输出）
    pairs: List[Tuple[str, str, str]] = []  # (id, expected, pred)
    for item_id, item in gold.items():
        if item_id in mapping:
            pairs.append((item_id, str(item["expected"]), mapping[item_id]))

    n = len(pairs)
    correct = sum(1 for _, t, p in pairs if t == p)

    labels: List[str] = []
    for lbl in label_order:
        if any(t == lbl or p == lbl for _, t, p in pairs):
            labels.append(lbl)
    for lbl in sorted({t for _, t, _ in pairs} | {p for _, _, p in pairs}):
        if lbl not in labels:
            labels.append(lbl)

    confusion: Dict[str, Dict[str, int]] = {t: {p: 0 for p in labels} for t in labels}
    for _, t, p in pairs:
        confusion[t][p] = confusion[t].get(p, 0) + 1

    per_class: Dict[str, Dict[str, Any]] = {}
    recalls: List[float] = []
    for lbl in labels:
        tp = sum(1 for _, t, p in pairs if t == lbl and p == lbl)
        fp = sum(1 for _, t, p in pairs if t != lbl and p == lbl)
        fn = sum(1 for _, t, p in pairs if t == lbl and p != lbl)
        support = tp + fn
        predicted = tp + fp
        precision = _div(tp, tp + fp)
        recall = _div(tp, tp + fn)
        f1 = _div(2 * precision * recall, precision + recall)
        if support:
            recalls.append(recall)
        per_class[lbl] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
            "predicted": predicted,
        }

    support_total = sum(1 for _ in pairs)
    majority_class, majority_n = "", 0
    gold_counts = Counter(t for _, t, _ in pairs)
    if gold_counts:
        majority_class, majority_n = gold_counts.most_common(1)[0]

    errors = [
        {
            "id": item_id,
            "text": gold[item_id].get("text", ""),
            "expected": t,
            "pred": p,
        }
        for item_id, t, p in pairs
        if t != p
    ]

    return {
        "n": n,
        "n_gold": len(gold),
        "coverage": _div(n, len(gold)),
        "accuracy": _div(correct, n),
        "balanced_accuracy": (_div(sum(recalls), len(recalls)) if recalls else 0.0),
        "majority_baseline": _div(majority_n, support_total),
        "majority_class": majority_class,
        "per_class": per_class,
        "confusion": confusion,
        "errors": errors,
        "unmatched_ids": unmatched,
        "duplicate_ids": sorted(set(dup)),
        "invalid_preds": bad,
        "invalid_labels": invalid_labels,
    }


# ── 报告 ──────────────────────────────────────────────────────────────


def report(result: dict) -> str:
    """把 ``evaluate`` 的返回值格式化成可读文本。"""
    n = result.get("n", 0)
    n_gold = result.get("n_gold", 0)
    acc = result.get("accuracy", 0.0)
    bal = result.get("balanced_accuracy", 0.0)
    base = result.get("majority_baseline", 0.0)

    lines: List[str] = []
    lines.append("=" * 62)
    lines.append("ZZCC golden set 判别力报告")
    lines.append("=" * 62)
    lines.append(f"样本: {n}/{n_gold} 条已评估（覆盖 {result.get('coverage', 0.0):.1%}）")

    def _verdict(v: float, ref: float) -> str:
        """与多数类基线比较的结论；v/ref 越接近越没信息量。"""
        if not n:
            return ""
        if v > ref + 1e-9:
            return "  ← 优于多数类基线"
        if abs(v - ref) <= 1e-9:
            return "  ← 与多数类基线持平（等于没学到东西）"
        return "  ← 差于多数类基线（比瞎猜还差）"

    lines.append(f"accuracy          = {acc:.4f}{_verdict(acc, base)}")
    lines.append(
        f"balanced_accuracy = {bal:.4f}  ← 类别不平衡下以此为准"
        f"{_verdict(bal, base)}"
    )
    lines.append(
        f"majority_baseline = {base:.4f}（恒定预测 {result.get('majority_class') or '-'}）"
    )

    per_class = result.get("per_class") or {}
    if per_class:
        lines.append("")
        lines.append(f"{'类别':<14}{'precision':>10}{'recall':>9}{'f1':>8}{'support':>9}")
        lines.append("-" * 62)
        for lbl, m in per_class.items():
            lines.append(
                f"{lbl:<14}{m.get('precision', 0):>10.3f}{m.get('recall', 0):>9.3f}"
                f"{m.get('f1', 0):>8.3f}{m.get('support', 0):>9d}"
            )

    confusion = result.get("confusion") or {}
    if confusion:
        labels = list(confusion.keys())
        lines.append("")
        lines.append("混淆矩阵（行 = 真值，列 = 预测）")
        width = max([len(l) for l in labels] + [6]) + 1
        lines.append(" " * width + "".join(f"{l:>{width}}" for l in labels))
        for t in labels:
            row = confusion.get(t, {})
            lines.append(
                f"{t:<{width}}" + "".join(f"{row.get(p, 0):>{width}d}" for p in labels)
            )

    errors = result.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"错分样本 {len(errors)} 条：")
        for e in errors[:20]:
            lines.append(
                f"  [{e['id']}] 期望 {e['expected']} / 预测 {e['pred']}  «{e['text']}»"
            )
        if len(errors) > 20:
            lines.append(f"  ... 其余 {len(errors) - 20} 条省略")

    for key, title in (
        ("unmatched_ids", "preds 中不在 golden set 的 id"),
        ("duplicate_ids", "preds 中重复的 id"),
        ("invalid_labels", "preds 中不在 slots 值域内的标签"),
    ):
        vals = result.get(key) or []
        if vals:
            lines.append(f"{title}: {vals}")
    bad = result.get("invalid_preds") or []
    if bad:
        lines.append(f"preds 结构非法: {bad}")

    lines.append("=" * 62)
    return "\n".join(lines)


# ── CLI ───────────────────────────────────────────────────────────────


def _cmd_validate(args: argparse.Namespace) -> int:
    gs = load(args.path)
    errs = validate(gs)
    counts = class_counts(gs)
    print(f"path: {args.path or DEFAULT_PATH}")
    print(f"items: {len(gs.get('items') or [])}")
    print("类别分布: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    if errs:
        print(f"FAIL（{len(errs)} 项）:")
        for e in errs:
            print("  - " + e)
        return 1
    print("OK")
    return 0


def _cmd_sample(args: argparse.Namespace) -> int:
    drafts = sample_from_log(
        args.log, n=args.n, recent=not args.oldest, sidecar=args.sidecar
    )
    payload = {
        "version": 1,
        "created_at": args.created_at,
        "label_source": "human",
        "slots": dict(DECISION_SLOTS),
        "items": drafts,
    }
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"写出 {len(drafts)} 条草稿 → {args.out}")
        print("提示：草稿 expected=null，必须人工填写后才能进验收集；")
        print("      network_decision 只是参考，直接抄它就回到循环论证。")
    else:
        print(json.dumps(drafts, ensure_ascii=False, indent=2))
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    gs = load(args.path)
    with open(args.preds, "r", encoding="utf-8") as f:
        preds = json.load(f)
    if isinstance(preds, dict):
        preds = preds.get("preds") or preds.get("items") or []
    print(report(evaluate(preds, gs)))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="golden_set", description="ZZCC golden set：校验 / 抽草稿 / 评估"
    )
    ap.add_argument("--path", default=None, help="golden_set.json 路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("validate", help="校验 golden set")
    sp.set_defaults(func=_cmd_validate)

    sp = sub.add_parser("sample", help="从决策日志抽待标注草稿")
    sp.add_argument("--log", required=True, help="决策日志 JSONL")
    sp.add_argument("--sidecar", default=None, help="按 signal_id 补文本的 JSONL")
    sp.add_argument("--n", type=int, default=40)
    sp.add_argument("--oldest", action="store_true", help="从头（最早）开始扫")
    sp.add_argument("--out", default=None, help="输出 JSON 路径（默认打印）")
    sp.add_argument("--created-at", default="2026-12-26")
    sp.set_defaults(func=_cmd_sample)

    sp = sub.add_parser("evaluate", help="用 golden set 评估预测结果")
    sp.add_argument("--preds", required=True, help="[[id, label], ...] 或 [{id,pred}]")
    sp.set_defaults(func=_cmd_evaluate)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
