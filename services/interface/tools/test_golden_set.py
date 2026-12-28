"""golden_set.py 的测试：校验器、指标计算、日志抽样、种子集自检。

运行：
    cd /Users/mac/ZZCC/services && mkdir -p /tmp/gs_cfg && \
    BRAIN_CONFIG_DIR=/tmp/gs_cfg PYTHONPATH=interface \
    python3 -m pytest interface/tools/test_golden_set.py -q --timeout=120

设计原则：
- 指标测试用**构造数据**（手算得出期望值），不依赖种子集内容，
  否则种子集一改测试就跟着漂，测不出计算错误；
- 种子集自检单独一组，只断言「结构合法 + 类别够均衡」，
  不锁定具体文本，允许后续人工扩标。
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

# 让 `PYTHONPATH=interface` 与直接 `pytest interface/tools/...` 都能导入
_INTERFACE_DIR = Path(__file__).resolve().parent.parent
if str(_INTERFACE_DIR) not in sys.path:
    sys.path.insert(0, str(_INTERFACE_DIR))

from tools import golden_set as gs_mod  # noqa: E402
from tools.golden_set import (  # noqa: E402
    DECISION_SLOTS,
    MIN_ITEMS,
    class_counts,
    evaluate,
    load,
    report,
    sample_from_log,
    validate,
)


# ── 夹具 ──────────────────────────────────────────────────────────────


def _item(item_id: str, text: str, expected: str, **over) -> dict:
    base = {
        "id": item_id,
        "text": text,
        "signal_type": "user_request",
        "expected": expected,
        "rationale": "测试用标注理由",
        "annotator": "test",
        "confidence": "high",
    }
    base.update(over)
    return base


def _gs(items, slots=None) -> dict:
    return {
        "version": 1,
        "created_at": "2026-12-26",
        "label_source": "human",
        "slots": dict(slots or DECISION_SLOTS),
        "items": items,
    }


def _pad_items(n: int, label: str = "chat"):
    """补齐到 MIN_ITEMS 条，避免「条数不足」干扰其它断言。"""
    return [
        _item(f"pad-{i:03d}", f"填充文本 {i}", label) for i in range(n)
    ]


def _minimal_valid() -> dict:
    """恰好 MIN_ITEMS 条、结构合法的 golden set。"""
    items = [
        _item(f"ok-{i:03d}", f"合法文本 {i}", ["chat", "no_action"][i % 2])
        for i in range(MIN_ITEMS)
    ]
    return _gs(items)


# ── 1. validate：正常与顶层字段 ───────────────────────────────────────


def test_validate_accepts_minimal_valid_set():
    assert validate(_minimal_valid()) == []


def test_validate_rejects_non_dict():
    errs = validate(["not", "a", "dict"])
    assert errs and "dict" in errs[0]


def test_validate_detects_missing_top_level_fields():
    gs = _minimal_valid()
    del gs["label_source"]
    gs["version"] = "1"  # 类型错
    errs = validate(gs)
    assert any("label_source" in e for e in errs)
    assert any("version" in e for e in errs)


def test_validate_detects_duplicate_slot_labels():
    slots = dict(DECISION_SLOTS)
    slots["99"] = "chat"  # 与 37 重复
    errs = validate(_gs(_minimal_valid()["items"], slots))
    assert any("重复" in e for e in errs)


# ── 2. validate：条目级错误 ───────────────────────────────────────────


def test_validate_detects_label_outside_slots():
    items = _minimal_valid()["items"]
    items[0] = _item("bad-label", "文本", "approve_everything")
    errs = validate(_gs(items))
    assert any("不在 slots 值域内" in e for e in errs)


def test_validate_detects_duplicate_ids():
    items = _minimal_valid()["items"]
    items[1] = _item(items[0]["id"], "另一条文本", "chat")
    errs = validate(_gs(items))
    assert any("id 重复" in e for e in errs)


def test_validate_detects_blank_text():
    items = _minimal_valid()["items"]
    items[0] = _item("blank-text", "   ", "chat")
    errs = validate(_gs(items))
    assert any("text 为空" in e for e in errs)


def test_validate_detects_too_few_items():
    items = _minimal_valid()["items"][: MIN_ITEMS - 1]
    errs = validate(_gs(items))
    assert any(f"至少 {MIN_ITEMS} 条" in e for e in errs)


def test_validate_rejects_null_expected():
    """草稿（expected=null）不能进验收集 —— 否则分母里混进未标注样本。"""
    items = _minimal_valid()["items"]
    items[3] = _item("draft", "待标注文本", None)
    errs = validate(_gs(items))
    assert any("expected 为 null" in e for e in errs)


def test_validate_detects_bad_confidence_and_missing_rationale():
    items = _minimal_valid()["items"]
    items[0] = _item("c-bad", "文本", "chat", confidence="certain")
    items[1] = _item("r-empty", "文本2", "chat", rationale="")
    errs = validate(_gs(items))
    assert any("confidence" in e for e in errs)
    assert any("rationale" in e for e in errs)


def test_validate_detects_missing_item_key():
    items = _minimal_valid()["items"]
    broken = _item("no-annotator", "文本", "chat")
    del broken["annotator"]
    items[0] = broken
    errs = validate(_gs(items))
    assert any("annotator" in e for e in errs)


# ── 3. evaluate：accuracy / balanced_accuracy / 混淆矩阵 ──────────────


def _toy_gs() -> dict:
    """4 条样本，3 个类别：chat×2 / no_action×1 / escalate×1。

    构造的预测只错一条（把一条 chat 预测成 no_action）：
    - accuracy = 3/4 = 0.75
    - recall: chat = 1/2 = 0.5, no_action = 1/1 = 1.0, escalate = 1/1 = 1.0
    - balanced_accuracy = (0.5 + 1.0 + 1.0) / 3 = 0.8333...
    - majority_baseline: 最大类 chat 有 2 条 → 2/4 = 0.5
    """
    items = [
        _item("a", "你好", "chat"),
        _item("b", "在吗", "chat"),
        _item("c", "几点了", "no_action"),
        _item("d", "出事了", "escalate"),
    ]
    return _gs(items)


def test_evaluate_accuracy_and_confusion():
    res = evaluate(
        [("a", "chat"), ("b", "no_action"), ("c", "no_action"), ("d", "escalate")],
        _toy_gs(),
    )
    assert res["n"] == 4
    assert res["accuracy"] == pytest.approx(0.75)
    # 混淆矩阵：行=真值，列=预测
    assert res["confusion"]["chat"]["chat"] == 1
    assert res["confusion"]["chat"]["no_action"] == 1
    assert res["confusion"]["no_action"]["no_action"] == 1
    assert res["confusion"]["escalate"]["escalate"] == 1


def test_evaluate_balanced_accuracy_differs_from_accuracy():
    """balanced_accuracy 必须单独给出：类别不平衡时两者不等。"""
    res = evaluate(
        [("a", "chat"), ("b", "no_action"), ("c", "no_action"), ("d", "escalate")],
        _toy_gs(),
    )
    assert res["balanced_accuracy"] == pytest.approx((0.5 + 1.0 + 1.0) / 3)
    assert res["balanced_accuracy"] != pytest.approx(res["accuracy"])
    assert res["per_class"]["chat"]["recall"] == pytest.approx(0.5)
    assert res["per_class"]["chat"]["precision"] == pytest.approx(1.0)
    assert res["per_class"]["chat"]["support"] == 2


def test_evaluate_majority_baseline():
    """多数类基线：恒定预测最大类时的 accuracy。"""
    res = evaluate(
        [("a", "chat"), ("b", "chat"), ("c", "chat"), ("d", "chat")], _toy_gs()
    )
    assert res["majority_class"] == "chat"
    assert res["majority_baseline"] == pytest.approx(0.5)
    assert res["accuracy"] == pytest.approx(0.5)
    # 全押多数类 → 两个少数类 recall=0 → balanced 只有 1/3
    assert res["balanced_accuracy"] == pytest.approx(1.0 / 3.0)


def test_evaluate_all_wrong_gives_zero():
    res = evaluate(
        [("a", "reject"), ("b", "reject"), ("c", "reject"), ("d", "reject")],
        _toy_gs(),
    )
    assert res["accuracy"] == 0.0
    assert res["balanced_accuracy"] == 0.0
    assert len(res["errors"]) == 4


def test_evaluate_perfect_scores_one():
    res = evaluate(
        [("a", "chat"), ("b", "chat"), ("c", "no_action"), ("d", "escalate")],
        _toy_gs(),
    )
    assert res["accuracy"] == 1.0
    assert res["balanced_accuracy"] == 1.0
    assert res["errors"] == []
    for cls in ("chat", "no_action", "escalate"):
        assert res["per_class"][cls]["f1"] == pytest.approx(1.0)


def test_evaluate_reports_coverage_and_ignores_unknown_ids():
    """只评估有预测的条目；不在 golden set 的 id 被单独报告，不计入分母。"""
    res = evaluate([("a", "chat"), ("zzz", "chat")], _toy_gs())
    assert res["n"] == 1
    assert res["n_gold"] == 4
    assert res["coverage"] == pytest.approx(0.25)
    assert res["unmatched_ids"] == ["zzz"]
    assert res["accuracy"] == 1.0


def test_evaluate_flags_invalid_label_and_duplicate_ids():
    res = evaluate([("a", "chat"), ("a", "no_action"), ("b", "bogus")], _toy_gs())
    assert "bogus" in res["invalid_labels"]
    assert res["duplicate_ids"] == ["a"]
    # 重复 id 取最后一次
    assert res["confusion"]["chat"]["no_action"] == 1


def test_evaluate_accepts_dict_preds():
    res = evaluate(
        [{"id": "a", "pred": "chat"}, {"id": "b", "pred": "chat"}], _toy_gs()
    )
    assert res["n"] == 2
    assert res["accuracy"] == pytest.approx(1.0)


# ── 4. report ─────────────────────────────────────────────────────────


def test_report_contains_key_metrics_and_verdict():
    res = evaluate(
        [("a", "chat"), ("b", "no_action"), ("c", "no_action"), ("d", "escalate")],
        _toy_gs(),
    )
    text = report(res)
    assert "accuracy" in text
    assert "balanced_accuracy" in text
    assert "majority_baseline" in text
    assert "混淆矩阵" in text
    assert "错分样本" in text
    # 0.833 > 0.5 → 应给出「优于多数类基线」
    assert "优于多数类基线" in text


def test_report_marks_worse_than_baseline():
    """比瞎猜还差时报告必须明说 —— 这正是此前 51.9% < 62.6% 的情形。"""
    res = evaluate(
        [("a", "reject"), ("b", "reject"), ("c", "reject"), ("d", "chat")], _toy_gs()
    )
    assert "差于多数类基线" in report(res)


# ── 5. sample_from_log ────────────────────────────────────────────────


def _write_jsonl(path: Path, rows) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_sample_from_log_dedups_and_leaves_expected_null(tmp_path):
    log = tmp_path / "log.jsonl"
    _write_jsonl(
        log,
        [
            {"signal_id": "1", "signal_type": "query", "decision": "no_action",
             "payload": {"text": "今天天气怎么样"}, "timestamp": "2026-12-01T00:00:00"},
            {"signal_id": "2", "signal_type": "query", "decision": "chat",
             "payload": {"text": "今天天气怎么样  "}, "timestamp": "2026-12-02T00:00:00"},
            {"signal_id": "3", "signal_type": "expense", "decision": "auto_approve",
             "payload": {"text": "报销500元"}, "timestamp": "2026-12-03T00:00:00"},
            {"signal_id": "4", "signal_type": "expense", "decision": "escalate",
             "input_neurons": [1, 2, 3], "timestamp": "2026-12-04T00:00:00"},
        ],
    )
    drafts = sample_from_log(log, n=10)

    assert len(drafts) == 2, "空白折叠后重复的文本必须去重，无文本条目必须跳过"
    assert all(d["expected"] is None for d in drafts)
    assert all(d["network_decision_is_reference"] is True for d in drafts)
    # recent=True → 从尾部扫，报销500元 在 今天天气 之前
    assert [d["text"] for d in drafts] == ["报销500元", "今天天气怎么样"]
    # 网络决策只能作为参考字段出现，不能占据 expected
    assert drafts[0]["network_decision"] == "auto_approve"
    # 草稿本身不应通过 validate（expected=null）
    assert any("expected 为 null" in e for e in validate(_gs(drafts)))


def test_sample_from_log_sidecar_supplies_text(tmp_path):
    """真实主日志不含文本，必须能靠 sidecar 按 signal_id 联表取到。"""
    log = tmp_path / "log.jsonl"
    side = tmp_path / "side.jsonl"
    _write_jsonl(
        log,
        [
            {"signal_id": "s1", "signal_type": "expense", "decision": "auto_approve"},
            {"signal_id": "s2", "signal_type": "error", "decision": "escalate"},
        ],
    )
    _write_jsonl(
        side,
        [
            {"signal_id": "s1", "payload": {"text": "帮我报销500元"}},
            {"signal_id": "s2", "payload": {"question": "系统检测到异常入侵"}},
        ],
    )
    drafts = sample_from_log(log, n=5, sidecar=side)
    assert [d["text"] for d in drafts] == ["系统检测到异常入侵", "帮我报销500元"]


def test_sample_from_log_oldest_first_and_limit(tmp_path):
    log = tmp_path / "log.jsonl"
    _write_jsonl(
        log,
        [
            {"signal_id": str(i), "signal_type": "chat", "decision": "chat",
             "payload": {"text": f"文本{i}"}}
            for i in range(5)
        ],
    )
    newest = sample_from_log(log, n=2)
    oldest = sample_from_log(log, n=2, recent=False)
    assert [d["text"] for d in newest] == ["文本4", "文本3"]
    assert [d["text"] for d in oldest] == ["文本0", "文本1"]


# ── 6. 种子集自检 ─────────────────────────────────────────────────────


def test_seed_set_is_valid():
    seed = load()
    assert validate(seed) == []


def test_seed_set_declares_human_labels_and_slots():
    seed = load()
    assert seed["label_source"] == "human"
    assert seed["slots"] == DECISION_SLOTS
    # 每条都必须有人工给出的 expected，不能留 null
    assert all(it["expected"] is not None for it in seed["items"])


def test_seed_set_class_balance():
    """至少 3 个类别各有 5 条以上，否则 balanced_accuracy 无意义。"""
    counts = class_counts(load())
    big = [c for c, n in counts.items() if n >= 5]
    assert len(big) >= 3, f"类别过少：{dict(counts)}"
    # 最少的类别也要有 2 条以上，保证每个被评估的类 recall 有意义
    non_zero = [n for n in counts.values() if n > 0]
    assert min(non_zero) >= 2, f"存在单条类别：{dict(counts)}"


def test_seed_set_ids_unique_and_low_confidence_documented():
    seed = load()
    ids = [it["id"] for it in seed["items"]]
    assert len(ids) == len(set(ids))
    # 低置信条目必须在 rationale 里写明待人工确认
    for it in seed["items"]:
        if it["confidence"] == "low":
            assert "待人工确认" in it["rationale"], it["id"]


def test_seed_set_evaluates_with_network_reference_labels():
    """用种子集跑一次自评估，确认 evaluate 在真实数据上不炸。

    注意：这里喂的「预测」是种子集自身的 expected（等价于完美预测），
    只验证管线通畅 + 指标为 1；真正的判别力评估要用网络输出。
    """
    seed = load()
    preds = [(it["id"], it["expected"]) for it in seed["items"]]
    res = evaluate(preds, seed)
    assert res["n"] == len(seed["items"])
    assert res["accuracy"] == pytest.approx(1.0)
    assert res["balanced_accuracy"] == pytest.approx(1.0)
    assert res["errors"] == []
    # 基线一定 ≤ 1，且类别均衡时明显低于 1
    assert res["majority_baseline"] < 1.0
    assert "balanced_accuracy" in report(res)
