# -*- coding: utf-8 -*-
"""snn_tool_criterion.py — 工具层判据 v2（去暴露效应）：等暴露对照 + 错误猜测槽削弱量。

背景
----
阶段① 的验收判据「关工具保持率」在阶段② 基线上被发现与「暴露效应」混淆：
`reason()` 走 `step_with_learning`，推理本身就会改权重；attrib 实验
（`snn_distill_attribution.py`）显示「1 次暴露 + 3 轮蒸馏」与「2 次暴露」
行为持平，且与标签是否正确无关。所以「蒸馏后关工具答对率上升」不能证明
蒸馏本身有效——必须把暴露次数对齐，并补一个只有「正确标签」才会出现的信号。

判据 v2（两条都要满足才 pass）
------------------------------
A. 等暴露净增益（行为层）：
     T  = 1 次困惑暴露 + 3 轮「正确标签」蒸馏   → 关工具测试
     C1 = 1 次暴露（同暴露次数，不蒸馏）          → 关工具测试
     C2 = 2 次暴露（多一次暴露，不蒸馏）          → 关工具测试（参照）
     D  = 1 次困惑暴露 + 3 轮「错误标签」蒸馏     → 关工具测试（标签依赖对照）
   net_gain_eq_exposure = off_ok(T) - off_ok(C1)      主判据（同暴露次数比较）
   vs_extra_exposure    = off_ok(T) - off_ok(C2)      蒸馏是否强于「再多暴露一次」
   label_dependence     = off_ok(T) - off_ok(D)       增益是否依赖标签正确性
B. 错误猜测槽削弱量（权重层，只有对比式蒸馏才写）：
   对「SNN 猜错」的字，蒸馏前后「错误猜测语块槽」入边总权重 Δw（负 = 削弱）、
   被削弱的边数、被抬升地板（`max(0.5, w*0.95)` 对弱边）的边数；
   同时记目标槽入边增强量。暴露效应不会去削弱「错误猜测槽」，
   所以这条是标签依赖的独立证据。
   离线新网里 SNN 的自然回复往往不是语块槽（comp.n=0），自然错误槽样本可能为 0；
   因此另跑「受控错误槽」两臂：把 guess_id 指定为另一个语块槽，对比
   contrastive=True（走 train_from_feedback 惩罚）与 contrastive=False（纯正反馈）。

判定
----
   pass ⇔ net_gain_eq_exposure > 0 且 label_dependence > 0
   fail 时若 vs_extra_exposure ≈ 0 → 标注「与多一次暴露持平」。

实测（2026-12-30，n=12 好/我/它/了/呀/是/人/在/有/说/大/小，epochs=10，oracle 假老师）
--------------------------------------------------------------------------------
   行为层：T 5/12(0.417)  C1 0/12(0.0)  C2 4/12(0.333)  D 5/12(0.417)
           net_gain_eq_exposure = +0.4167   vs_extra_exposure = +0.0833
           label_dependence     = 0.0     → verdict = fail
   权重层（受控错误槽，12 字）：contrastive 臂 mean_wrong_slot_in_dw = -0.0092
           （2/12 字削弱、0 字增强，目标槽 +1.512）；plain 臂 0.0（不削弱）。
   结论：蒸馏相对「同暴露」有 +0.42 的行为增益，且对比式蒸馏在权重层确实
   单向削弱错误槽（plain 不削弱），但错误标签与正确标签在行为层持平
   （地板 max(0.5, w*0.95) 抹平差异），本口径下「正确标签」的独立贡献为 0；
   判据维持 fail，不把「蒸馏后答对率上升」当成功。

用法
----
    cd services && BRAIN_CONFIG_DIR=/tmp/snn_crit_cfg PYTHONPATH=interface \
        python3 tools/snn_tool_criterion.py [--n 12] [--epochs 10] \
        [--out /tmp/snn_tool_criterion.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")

# 与归因脚本共用同一套离线工具（oracle 假老师 / 快照 / 差异统计 / 错误标签选择）
from snn_distill_attribution import (  # noqa: E402
    EPOCHS,
    TRAIN_EPOCHS,
    _ask,
    _diff,
    _make_signal,
    _new_region,
    _oracle_teacher,
    _snapshot,
    _wrong_label,
)

from services.brain.etymology import EtymologyKB          # noqa: E402
from services.brain.lexeme import LexemeKB               # noqa: E402
from services.brain.reasoning import NeuralSignal        # noqa: E402
from services.brain.tools import DictionaryTool, QuestionLedger, TeacherTool  # noqa: E402
from services.brain.tools.teacher import formulate       # noqa: E402


def _slot_node(region, lexeme_id):
    try:
        return region.output_registry.get(lexeme_id)
    except Exception:
        return None


def _slot_of(region, ch):
    return _slot_node(region, f"lexeme:{ch}")


def _prelude(region, pairs):
    """与基线阶段② 起点对齐：阶段①保持率测试 + 探针演示（各臂相同）。"""
    for ch, feats in pairs:
        _ask(region, _make_signal(None, feats))
        _ask(region, _make_signal(ch, None))
    for ch, _feats in pairs[:2]:
        _ask(region, _make_signal(ch, None))


def _arm_exposure(pairs, n_exp, tag):
    """对照组：只暴露 n_exp 次（不蒸馏），再测关工具。"""
    region = _new_region(tag, pairs, EPOCHS)
    _prelude(region, pairs)
    rows = []
    for ch, _f in pairs:
        for _ in range(n_exp):
            r = _ask(region, _make_signal(ch, None))
        rows.append({"char": ch, "test_reply": r["reply"], "ok": r["reply"] == ch})
    return {"off_ok": sum(r["ok"] for r in rows), "n": len(rows),
            "off_acc": round(sum(r["ok"] for r in rows) / max(1, len(rows)), 3),
            "rows": rows}


def _arm_distill(pairs, dict_tool, teacher, ledger, tag, wrong_label=False):
    """实验组：1 次暴露 → 3 轮蒸馏（正确/错误标签）→ 关工具测试 + 槽入边 Δw。"""
    region = _new_region(tag, pairs, EPOCHS)
    _prelude(region, pairs)
    rows = []
    for i, (ch, _f) in enumerate(pairs):
        exp1 = _ask(region, _make_signal(ch, None))
        reply1 = exp1["reply"]
        q = formulate(region, ch, dict_tool=dict_tool)
        target_node = _slot_of(region, ch)
        guess_id = str(q.get("guess_id") or "")
        guess_node = _slot_node(region, guess_id) if guess_id else None
        s0 = _snapshot(region)
        info = {}
        if wrong_label:
            label, src = _wrong_label(region, pairs, i, ch, reply1, dict_tool)
            info = {"wrong_label": label, "label_source": src}
            if label:
                obs = asyncio.run(teacher.query(q))
                obs = dict(obs)
                ans = dict(obs.get("answer") or {})
                ans["char"] = label
                obs["answer"] = ans
                vec = {str(k): 1.0 for k in (q.get("features") or {})}
                try:
                    vec.update(teacher.encode(obs))
                except Exception:
                    pass
                sig = NeuralSignal(type="chat",
                                   payload={"text": ch, "_concept_vector": vec})
                target_id = f"lexeme:{label}"
                wrong_id = guess_id if guess_id else target_id
                res = None
                for _ in range(TRAIN_EPOCHS):
                    res = region.train_from_feedback(
                        signal=sig, correct_decision=target_id,
                        was_correct=False, wrong_decision=wrong_id, eta=0.02)
                info["train_ok"] = not (isinstance(res, dict) and res.get("ok") is False)
        else:
            obs = asyncio.run(teacher.query(q))
            dis = teacher.distill(region, q, obs, epochs=TRAIN_EPOCHS, ledger=ledger)
            info = {"distill_ok": dis.get("ok"), "target": dis.get("target"),
                    "contrastive": dis.get("contrastive"),
                    "verdict": dis.get("verdict")}
        s1 = _snapshot(region)
        dt = _diff(s0, s1, target_node)
        dg = _diff(s0, s1, guess_node) if (guess_node is not None
                                           and guess_id != f"lexeme:{ch}") else None
        test = _ask(region, _make_signal(ch, None))
        rows.append({
            "char": ch, "reply_exp1": reply1, "guessed_wrong": reply1 != ch,
            "guess_id": guess_id or None, "test_reply": test["reply"],
            "ok": test["reply"] == ch, **info,
            "target_slot_in_dw": dt["slot_in_dw_signed"],
            "target_slot_in_edges": dt["slot_in_changed_edges"],
            "guess_slot_in_dw": (dg["slot_in_dw_signed"] if dg else None),
            "guess_slot_in_edges": (dg["slot_in_changed_edges"] if dg else None),
        })
        print(f"[{tag}] {ch} exp1={reply1} test={test['reply']} ok={test['reply'] == ch} "
              f"guess_in_dw={rows[-1]['guess_slot_in_dw']} "
              f"target_in_dw={dt['slot_in_dw_signed']:+.4f} {info}", flush=True)
    ok = sum(r["ok"] for r in rows)
    return {"off_ok": ok, "n": len(rows),
            "off_acc": round(ok / max(1, len(rows)), 3), "rows": rows}


def _lexeme_slots(region):
    try:
        acts = region.output_registry.all_actions()
    except Exception:
        return []
    return sorted(a for a in acts if str(a).startswith("lexeme:"))


def _arm_wrong_slot(pairs, dict_tool, teacher, ledger, contrastive=True):
    """受控错误槽（权重层）：指定 guess_id 为另一个语块槽，蒸馏后量它的入边 Δw。

    离线新网的语块竞争不放电（comp.n=0），自然回复不是语块槽 → 「自然错误猜测槽」
    没有样本。这里把「SNN 刚才说成了 X（X≠目标）」受控地构造出来：
      contrastive=True  → 走 train_from_feedback(was_correct=False, wrong_decision=X)
      contrastive=False → 走纯正反馈 train_from_lexeme_feedback（不碰 X 槽）
    两条臂各 1 次暴露 + 3 轮蒸馏，量 X 槽入边总权重变化（负 = 削弱）与目标槽入边。
    """
    region = _new_region("W_ctr" if contrastive else "W_plain", pairs, EPOCHS)
    _prelude(region, pairs)
    rows = []
    for ch, _f in pairs:
        _ask(region, _make_signal(ch, None))          # 1 次困惑暴露（与 T 臂一致）
        q = formulate(region, ch, dict_tool=dict_tool)
        wrong_id = None
        for s in _lexeme_slots(region):
            if s == f"lexeme:{ch}":
                continue
            txt = None
            try:
                txt = region.lexeme.text_of(s)
            except Exception:
                pass
            if txt and len(txt) == 1 and txt != ch:
                wrong_id = s
                break
        if wrong_id is None:
            continue
        wrong_node = _slot_node(region, wrong_id)
        target_node = _slot_of(region, ch)
        s0 = _snapshot(region)
        obs = asyncio.run(teacher.query(q))
        q2 = dict(q)
        q2["guess_id"] = wrong_id
        try:
            q2["guess"] = region.lexeme.text_of(wrong_id)
        except Exception:
            q2["guess"] = None
        dis = teacher.distill(region, q2, obs, epochs=TRAIN_EPOCHS, ledger=ledger,
                              contrastive=contrastive)
        s1 = _snapshot(region)
        dw_w = _diff(s0, s1, wrong_node)
        dw_t = _diff(s0, s1, target_node)
        rows.append({"char": ch, "wrong_slot": wrong_id,
                     "contrastive": bool(dis.get("contrastive")),
                     "distill_ok": dis.get("ok"),
                     "wrong_slot_in_dw": dw_w["slot_in_dw_signed"],
                     "wrong_slot_in_edges": dw_w["slot_in_changed_edges"],
                     "target_slot_in_dw": dw_t["slot_in_dw_signed"]})
        print(f"[W{'ctr' if contrastive else 'plain'}] {ch} wrong={wrong_id} "
              f"contrastive={dis.get('contrastive')} "
              f"wrong_in_dw={dw_w['slot_in_dw_signed']:+.4f} "
              f"target_in_dw={dw_t['slot_in_dw_signed']:+.4f}", flush=True)
    if not rows:
        return {"n": 0}
    n = len(rows)
    return {
        "n": n,
        "mean_wrong_slot_in_dw": round(
            sum(r["wrong_slot_in_dw"] for r in rows) / n, 6),
        "weakened_chars": sum(1 for r in rows if r["wrong_slot_in_dw"] < 0),
        "strengthened_chars": sum(1 for r in rows if r["wrong_slot_in_dw"] > 0),
        "mean_target_slot_in_dw": round(
            sum(r["target_slot_in_dw"] for r in rows) / n, 6),
        "rows": rows,
    }


def _guess_slot_stats(rows):
    """错误猜测槽削弱量：只统计「猜错且有猜测槽」的字。"""
    sel = [r for r in rows if r["guessed_wrong"] and r["guess_slot_in_dw"] is not None]
    if not sel:
        return {"n": 0, "mean_guess_in_dw": None, "weakened_edges": 0,
                "strengthened_edges": 0}
    dws = [float(r["guess_slot_in_dw"]) for r in sel]
    return {
        "n": len(sel),
        "mean_guess_in_dw": round(sum(dws) / len(dws), 6),
        "min_guess_in_dw": round(min(dws), 6),
        "max_guess_in_dw": round(max(dws), 6),
        "weakened_chars": sum(1 for d in dws if d < 0),
        "strengthened_chars": sum(1 for d in dws if d > 0),
        "target_slot_mean_dw": round(
            sum(float(r["target_slot_in_dw"]) for r in rows) / max(1, len(rows)), 6),
    }


def main():
    global EPOCHS
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=12)
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--out", default="/tmp/snn_tool_criterion.json")
    args = ap.parse_args()
    EPOCHS = args.epochs
    t0 = time.time()

    ety = EtymologyKB()
    lk = LexemeKB(etymology=ety)
    lk.derive_from_etymology()
    lk.seed_intent_lexemes()
    pool = [lk.text_of(x) for x in lk.all_lexemes()]
    pool = [t for t in pool if t and len(t) == 1]
    dict_tool = DictionaryTool(kb=ety)
    pairs = []
    for ch in pool:
        feats = dict_tool.encode(dict_tool.query(ch))
        if feats:
            pairs.append((ch, feats))
        if len(pairs) >= args.n:
            break
    batch = [c for c, _ in pairs]
    print("[0] 批次:", batch, flush=True)

    ledger = QuestionLedger()
    teacher = TeacherTool(llm=_oracle_teacher(dict_tool), ledger=ledger,
                          dict_tool=dict_tool, model="oracle-fake(offline)")

    T = _arm_distill(pairs, dict_tool, teacher, ledger, "T_exp1_distill3")
    D = _arm_distill(pairs, dict_tool, teacher, ledger, "D_exp1_wrong3",
                     wrong_label=True)
    C1 = _arm_exposure(pairs, 1, "C1_exp1")
    C2 = _arm_exposure(pairs, 2, "C2_exp2")
    W = _arm_wrong_slot(pairs, dict_tool, teacher, ledger, contrastive=True)
    W0 = _arm_wrong_slot(pairs, dict_tool, teacher, ledger, contrastive=False)

    n = max(1, len(pairs))
    net = round((T["off_ok"] - C1["off_ok"]) / n, 4)
    vs_c2 = round((T["off_ok"] - C2["off_ok"]) / n, 4)
    label_dep = round((T["off_ok"] - D["off_ok"]) / n, 4)
    passed = net > 0 and label_dep > 0
    reasons = []
    if net <= 0:
        reasons.append(f"等暴露净增益 {net:+.3f} ≤ 0（蒸馏相对同暴露无行为增益）")
    if label_dep <= 0:
        reasons.append(f"标签依赖 {label_dep:+.3f} ≤ 0（错误标签与正确标签持平/更好）")
    if abs(vs_c2) <= 1.0 / n:
        reasons.append(f"与「多一次暴露」持平（T−C2 = {vs_c2:+.3f}）")

    out = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "criterion": "v2-equal-exposure+wrong-slot-weaken",
        "n": len(pairs), "batch": batch, "epochs_stage1": EPOCHS,
        "distill_epochs": TRAIN_EPOCHS,
        "arms": {
            "T_exp1_distill3": {"off_ok": T["off_ok"], "n": T["n"], "off_acc": T["off_acc"]},
            "C1_exp1": {"off_ok": C1["off_ok"], "n": C1["n"], "off_acc": C1["off_acc"]},
            "C2_exp2": {"off_ok": C2["off_ok"], "n": C2["n"], "off_acc": C2["off_acc"]},
            "D_exp1_wrong3": {"off_ok": D["off_ok"], "n": D["n"], "off_acc": D["off_acc"]},
        },
        "metrics": {
            "net_gain_eq_exposure": net,
            "vs_extra_exposure": vs_c2,
            "label_dependence": label_dep,
            "wrong_slot_weaken": _guess_slot_stats(T["rows"]),
            # 受控错误槽（自然错误槽在离线新网里 n=0，见 _arm_wrong_slot 注释）
            "wrong_slot_controlled_contrastive": {k: v for k, v in W.items() if k != "rows"},
            "wrong_slot_controlled_plain": {k: v for k, v in W0.items() if k != "rows"},
        },
        "verdict": "pass" if passed else "fail",
        "reasons": reasons,
        "rows": {"T": T["rows"], "D": D["rows"], "C1": C1["rows"], "C2": C2["rows"],
                 "W_ctr": W.get("rows", []), "W_plain": W0.get("rows", [])},
        "elapsed_s": round(time.time() - t0, 1),
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("[done]",
          json.dumps({k: v for k, v in out["arms"].items()}, ensure_ascii=False),
          json.dumps(out["metrics"], ensure_ascii=False),
          out["verdict"], out["reasons"], "elapsed", out["elapsed_s"], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
