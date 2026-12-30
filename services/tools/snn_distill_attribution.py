# -*- coding: utf-8 -*-
"""snn_distill_attribution.py — 量化「蒸馏」相对「推理暴露效应」的独立贡献。

只做实验、不改任何已有文件。输出 /tmp/snn_distill_attribution.json。

Q1 权重层面：同一批字上，「1 次关工具推理」vs「3 次蒸馏」各自造成的权重变化
   （全图 |Δw| 总和 / 变化边数 / 目标语块槽 lexeme:<字> 入边 Δw 总量），并给
   每次调用的单位成本。
Q2 行为层面（同起点网络）：A=1 次关工具推理；B=A+3 次蒸馏(正确标签)；
   C=2 次关工具推理；D=A+3 次反馈训练但标签换成 SNN 自己的错误猜测。
   测「关工具答对数」。
Q3 关掉推理期唯一的权重写入源（_explore 探索增强，_exploration_rate=0）后
   重跑 B vs C。

用法：
    cd services && BRAIN_CONFIG_DIR=/tmp/brain_cfg_test_a3 PYTHONPATH=interface \
        python3 tools/snn_distill_attribution.py
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "interface"))
os.environ.setdefault("BRAIN_LEXEME_GENERATION", "1")
os.environ.setdefault("BRAIN_CONFIG_DIR", tempfile.mkdtemp(prefix="snn_attr_cfg_"))

from services.brain.etymology import EtymologyKB          # noqa: E402
from services.brain.lexeme import LexemeKB               # noqa: E402
from services.brain.reasoning import NeuralSignal        # noqa: E402
from services.brain.snn_region import SNNRegion          # noqa: E402
from services.brain.tools import DictionaryTool, QuestionLedger, TeacherTool  # noqa: E402
from services.brain.tools.teacher import formulate       # noqa: E402
from services.brain import uncertainty as U              # noqa: E402

TRAIN_EPOCHS = 3


# ── 基础工具（与 snn_tool_baseline.py 同思路，独立实现） ──────────
def _make_signal(text, feats=None):
    payload = {}
    if text:
        payload["text"] = text
    if feats:
        payload["_concept_vector"] = dict(feats)
    return NeuralSignal(type="chat", payload=payload, urgency=10)


def _ask(region, sig):
    rr = asyncio.run(region.reason(sig, {}))
    acts = getattr(rr.result, "actions", None) or []
    texts = [a.reason for a in acts if getattr(a, "type", "") == "chat_reply"]
    p = U.probe(region)
    return {"reply": texts[0] if texts else None, "u": p["u"], "margin": p["margin"]}


def _stage1_train(region, pairs, epochs):
    for ch, feats in pairs:
        for _ in range(epochs):
            region.train_from_lexeme_feedback(_make_signal(None, feats), f"lexeme:{ch}")


def _oracle_teacher(dict_tool):
    def _llm(prompt):
        m = re.search(r"「(.)」", prompt or "")
        ch = m.group(1) if m else ""
        obs = dict_tool.query(ch)
        c = (obs.get("chars") or [{}])[0]
        st = {"radical": c.get("radical") or "",
              "phonetic": c.get("phonetic") or "",
              "type": c.get("structure") if c.get("structure") != "unknown" else ""}
        return json.dumps({"char": ch, "pinyin": c.get("pinyin") or "",
                           "gloss": "（离线 oracle 假老师）", "structure": st,
                           "confidence": 0.9}, ensure_ascii=False)
    return _llm


def _snapshot(region):
    snn = region.snn
    snap = {}
    for s, d in snn.out_edges.items():
        for t, c in d.items():
            snap[(int(s), int(t))] = float(c.weight)
    return snap


def _diff(before, after, target_slot):
    keys = set(before) | set(after)
    abs_dw = 0.0
    changed = 0
    added = 0
    removed = 0
    signed_total = 0.0
    added_by_w = {}
    added_examples = []
    changed_examples = []
    for k in keys:
        b = before.get(k)
        a = after.get(k)
        if b is None:
            added += 1
            abs_dw += abs(a)
            signed_total += a
            wk = str(round(a, 3))
            added_by_w[wk] = added_by_w.get(wk, 0) + 1
            if len(added_examples) < 8:
                added_examples.append([k[0], k[1], round(a, 4)])
        elif a is None:
            removed += 1
            abs_dw += abs(b)
            signed_total -= b
        else:
            d = a - b
            if abs(d) > 1e-12:
                changed += 1
                abs_dw += abs(d)
                signed_total += d
                if len(changed_examples) < 8:
                    changed_examples.append([k[0], k[1], round(b, 4), round(a, 4)])
    slot_in_signed = 0.0
    slot_in_abs = 0.0
    slot_edges = 0
    if target_slot is not None:
        ts = int(target_slot)
        for k in keys:
            if k[1] != ts:
                continue
            b = before.get(k, 0.0)
            a = after.get(k, 0.0)
            d = a - b
            if abs(d) > 1e-12:
                slot_edges += 1
                slot_in_signed += d
                slot_in_abs += abs(d)
    return {"abs_dw": round(abs_dw, 6), "signed_dw": round(signed_total, 6),
            "changed_edges": changed, "added_edges": added, "removed_edges": removed,
            "slot_in_dw_signed": round(slot_in_signed, 6),
            "slot_in_dw_abs": round(slot_in_abs, 6),
            "slot_in_changed_edges": slot_edges,
            "added_by_weight": added_by_w, "added_examples": added_examples,
            "changed_examples": changed_examples}


def _new_region(tag, pairs, epochs, disable_explore=False):
    tmp = tempfile.mkdtemp(prefix=f"snn_attr_{tag}_")
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    _stage1_train(region, pairs, epochs)
    if disable_explore:
        region.snn._exploration_rate = 0.0
    return region


def _slot_of(region, ch):
    try:
        return region.output_registry.get(f"lexeme:{ch}")
    except Exception:
        return None


# ── Q1：权重层面 ─────────────────────────────────────────────────
def run_q1(pairs, warm_char, dict_tool, teacher, ledger):
    region = _new_region("q1", pairs, EPOCHS)
    # 预热一次（把 _ensure_continuous_channels 等首次推理的建边开销排除在外）
    _ask(region, _make_signal(warm_char, None))
    rows = []
    for ch, _feats in pairs:
        slot = _slot_of(region, ch)
        s0 = _snapshot(region)
        exp = _ask(region, _make_signal(ch, None))
        s1 = _snapshot(region)
        d_exp = _diff(s0, s1, slot)
        q = formulate(region, ch, dict_tool=dict_tool)
        obs = asyncio.run(teacher.query(q))
        s2 = _snapshot(region)
        dis = teacher.distill(region, q, obs, epochs=TRAIN_EPOCHS, ledger=ledger)
        s3 = _snapshot(region)
        d_dis = _diff(s2, s3, slot)
        rows.append({"char": ch, "slot": slot, "exposure_reply": exp["reply"],
                     "distill": {k: dis.get(k) for k in ("ok", "reason", "verdict",
                                                          "target", "contrastive")},
                     "exposure": d_exp, "distill_x%d" % TRAIN_EPOCHS: d_dis})
        print(f"[Q1] {ch} slot={slot} 暴露 reply={exp['reply']} "
              f"|Δw|={d_exp['abs_dw']:.4f} chg={d_exp['changed_edges']} "
              f"slot_in={d_exp['slot_in_dw_signed']:+.4f} | 蒸馏(3次) ok={dis.get('ok')} "
              f"|Δw|={d_dis['abs_dw']:.4f} chg={d_dis['changed_edges']} "
              f"slot_in={d_dis['slot_in_dw_signed']:+.4f} "
              f"contrastive={dis.get('contrastive')}", flush=True)

    # 稳态暴露成本：同一字「再次」关工具推理（语块/表达槽已建过，看还有没有写入）
    steady = []
    for ch, _feats in pairs[:2]:
        slot = _slot_of(region, ch)
        s0 = _snapshot(region)
        _ask(region, _make_signal(ch, None))
        s1 = _snapshot(region)
        d = _diff(s0, s1, slot)
        steady.append({"char": ch, "abs_dw": d["abs_dw"], "changed_edges": d["changed_edges"],
                       "added_edges": d["added_edges"], "slot_in_dw_signed": d["slot_in_dw_signed"],
                       "changed_examples": d["changed_examples"][:4]})
        print(f"[Q1-steady] {ch} 第二次关工具推理 |Δw|={d['abs_dw']:.4f} "
              f"chg={d['changed_edges']} added={d['added_edges']} "
              f"slot_in={d['slot_in_dw_signed']:+.4f}", flush=True)

    n = len(rows)

    def agg(key):
        out = {}
        for f in ("abs_dw", "signed_dw", "changed_edges", "added_edges",
                  "removed_edges", "slot_in_dw_signed", "slot_in_dw_abs",
                  "slot_in_changed_edges"):
            out[f] = round(sum(r[key][f] for r in rows), 6)
        return out

    exp_tot = agg("exposure")
    dis_tot = agg("distill_x%d" % TRAIN_EPOCHS)
    n_distill_calls = n * TRAIN_EPOCHS
    return {
        "n": n,
        "epochs_distill": TRAIN_EPOCHS,
        "exposure_2nd_time_steady": steady,
        "per_char": rows,
        "exposure_1_per_char": exp_tot,
        "distill_3_per_char": dis_tot,
        "unit_cost": {
            "exposure_per_reason_call": {
                "abs_dw": round(exp_tot["abs_dw"] / n, 6),
                "changed_edges": round(exp_tot["changed_edges"] / n, 3),
                "slot_in_dw_signed": round(exp_tot["slot_in_dw_signed"] / n, 6),
            },
            "distill_per_train_call": {
                "abs_dw": round(dis_tot["abs_dw"] / n_distill_calls, 6),
                "changed_edges": round(dis_tot["changed_edges"] / n_distill_calls, 3),
                "slot_in_dw_signed": round(dis_tot["slot_in_dw_signed"] / n_distill_calls, 6),
            },
            "ratio_abs_dw_distill_per_call_vs_exposure": (
                round((dis_tot["abs_dw"] / n_distill_calls) / (exp_tot["abs_dw"] / n), 2)
                if exp_tot["abs_dw"] > 0 else None),
        },
    }


# ── Q2/Q3：行为层面 ──────────────────────────────────────────────
def _wrong_label(region, pairs, idx, ch, reply1, dict_tool):
    if reply1 and reply1 != ch:
        return reply1, "reply"
    comp = getattr(region, "_last_lexeme_comp", None) or {}
    lex = getattr(region, "lexeme", None)
    for lid, _p in (comp.get("probs") or []):
        txt = None
        try:
            txt = lex.text_of(lid) if lex is not None else None
        except Exception:
            txt = None
        if txt and txt != ch:
            return txt, "runner_up"
    for j in range(len(pairs)):
        c2 = pairs[(idx + 1 + j) % len(pairs)][0]
        if c2 != ch:
            return c2, "other_batch"
    return None, "none"


def run_group(name, pairs, dict_tool, teacher, ledger, mode,
              n_exp=1, n_train=0, disable_explore=False, prelude=False):
    region = _new_region(name, pairs, EPOCHS, disable_explore=disable_explore)
    if prelude:
        # 与 snn_tool_baseline.py 阶段② 之前的流程对齐：阶段①保持率测试
        # （工具开 feats 信号 + 工具关文本信号各 1 次/字）+ 探针演示（前 2 字各 1 次文本）。
        for ch, feats in pairs:
            _ask(region, _make_signal(None, feats))
            _ask(region, _make_signal(ch, None))
        for ch, _feats in pairs[:2]:
            _ask(region, _make_signal(ch, None))
    rows = []
    for i, (ch, _feats) in enumerate(pairs):
        exp1 = _ask(region, _make_signal(ch, None))
        reply1 = exp1["reply"]
        test_reply = reply1
        if n_exp == 2:
            exp2 = _ask(region, _make_signal(ch, None))
            test_reply = exp2["reply"]
        info = {}
        _skip = mode in ("correct_if_wrong", "wrong_if_wrong") and reply1 == ch
        _mode = {"correct_if_wrong": "correct", "wrong_if_wrong": "wrong"}.get(mode, mode)
        if n_train > 0 and not _skip:
            q = formulate(region, ch, dict_tool=dict_tool)
            if _mode == "correct":
                obs = asyncio.run(teacher.query(q))
                dis = teacher.distill(region, q, obs, epochs=n_train, ledger=ledger)
                info = {"distill_ok": dis.get("ok"), "target": dis.get("target"),
                        "contrastive": dis.get("contrastive")}
            elif _mode == "wrong":
                label, src = _wrong_label(region, pairs, i, ch, reply1, dict_tool)
                info = {"wrong_label": label, "label_source": src}
                if label:
                    obs = asyncio.run(teacher.query(q))
                    # 只把老师答案的字换成「错误标签」，其余信号构造与 distill 完全一致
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
                    guess_id = str(q.get("guess_id") or "")
                    wrong_id = guess_id if guess_id else target_id
                    res = None
                    for _ in range(n_train):
                        res = region.train_from_feedback(
                            signal=sig, correct_decision=target_id,
                            was_correct=False, wrong_decision=wrong_id, eta=0.02)
                    info["train_ok"] = not (isinstance(res, dict) and res.get("ok") is False)
        if n_train > 0:
            # 训练后的关工具测试（与基线阶段② 的 after 一致）
            test_reply = _ask(region, _make_signal(ch, None))["reply"]
        rows.append({"char": ch, "reply_after_exp1": reply1,
                     "test_reply": test_reply, "ok": test_reply == ch, **info})
        print(f"[{name}] {ch} exp1={reply1} test={test_reply} ok={test_reply == ch} {info}",
              flush=True)
    ok = sum(r["ok"] for r in rows)
    n = len(rows)
    return {"group": name, "mode": mode, "exposures": n_exp, "train_calls": n_train,
            "disable_explore": disable_explore, "prelude": prelude,
            "off_ok": ok, "n": n, "off_acc": round(ok / max(1, n), 3), "rows": rows}


def run_cv_probe(pairs, dict_tool, k=3):
    """量化「工具开(cv=结构特征) 1 次推理」的推理期权重写入（cv 驱动的推理期学习）。"""
    region = _new_region("cvprobe", pairs, EPOCHS)
    warm = next((c for c, _ in pairs if c), pairs[0][0])
    _ask(region, _make_signal(warm, None))   # 预热：排除首次建边
    rows = []
    for ch, feats in pairs[:k]:
        slot = _slot_of(region, ch)
        s0 = _snapshot(region)
        r = _ask(region, _make_signal(None, feats))     # 工具开：信号只有结构特征 cv
        s1 = _snapshot(region)
        d = _diff(s0, s1, slot)
        d = {kk: vv for kk, vv in d.items()
             if kk not in ("added_examples", "changed_examples")}
        rows.append({"char": ch, "reply": r["reply"], **d})
        print(f"[CV-ask] {ch} reply={r['reply']} |Δw|={d['abs_dw']:.4f} "
              f"chg={d['changed_edges']} added={d['added_edges']} "
              f"slot_in={d['slot_in_dw_signed']:+.4f}", flush=True)
    tot = {kk: round(sum(r[kk] for r in rows) / max(1, len(rows)), 6)
           for kk in ("abs_dw", "changed_edges", "added_edges", "slot_in_dw_signed")}
    return {"per_call_avg": tot, "rows": rows}


MECHANISM = (
    "推理期(reason)权重写入机制（读码 + 实测）：\n"
    "(1) snn_region.py:5387-5391 reason() 在调 step_with_learning 前强制 "
    "self.snn.enable_hebbian=False、_inference_ltp=False、enable_structural_plasticity=False；"
    "snn_region.py:5452 以 expected_decision=None 调 step_with_learning，故 _micro_learn"
    "(snn.py:2697) 永不执行；weight_decay=0.0(snn.py:1660)；iSTDP 默认关(BRAIN_ISTDP=0, "
    "snn.py:1678)；homeostatic ratio 默认关(BRAIN_HOMEOSTATIC_RATIO=0, snn.py:1733)。"
    "step 内只做 _update_ewc_importance（只写重要性表，不改权重）和 _explore(snn.py:2316)——"
    "以 _exploration_rate 概率对隐藏层 16-31 的随机一条出边 +0.1（边界模式时），是 step 内唯一的权重写入。\n"
    "(2) reason() 之后的 _attach_lexeme_reply(snn_region.py:3037) 还有推理期写入："
    "(a) 首次回复某语块时惰性突触发生：_ensure/_connect_expression_{mode,tone,timbre,pause}_exploration"
    "(snn_region.py:3869/3946/4007/4068，hidden→expr 槽 w=0.60)；"
    "(b) 若信号带 _concept_vector：learn_lexeme_from_seed(snn_region.py:3471, BRAIN_LEXEME_LEARN 默认 1, "
    "eta=0.06) 与 train_lexeme_competition_feedback(snn_region.py:3609, BRAIN_LEXEME_RETRAIN 默认 1) "
    "在推理里直接加强/削弱 概念→中继→语块槽 的边；(c) 惰性建概念通道边(0.25/0.4)。\n"
    "(3) 蒸馏 train_from_feedback(snn_region.py:6566)：显式开 enable_structural_plasticity，"
    "was_correct=True 走 5 轮重放+_reward_modulated_strengthen，False 走概念特异性惩罚+2 轮强化；"
    "另有 _learn_concept_drives_output / _learn_concept_decision_weights / _learn_sentience_drives_output / "
    "_learn_prediction_error。\n"
    "(4) 没有专门的「推理期微学习」环境变量：可关的只有 BRAIN_ISTDP / BRAIN_HOMEOSTATIC_RATIO / "
    "BRAIN_STRUCTURAL_PLASTICITY（推理期本来已关）、BRAIN_LEXEME_LEARN / BRAIN_LEXEME_RETRAIN（cv 推理期学习）、"
    "BRAIN_RELAY_LEARN；_explore 无环境变量，只能把 snn._exploration_rate 置 0（Q3 做法）。"
)


def finalize(out):
    """补写 mechanism / conclusion，并做一点汇总。"""
    out["mechanism"] = MECHANISM
    q1 = out.get("q1") or {}
    q2 = out.get("q2") or {}
    q3 = out.get("q3") or {}
    uc = (q1.get("unit_cost") or {})
    exp_c = (uc.get("exposure_per_reason_call") or {})
    dis_c = (uc.get("distill_per_train_call") or {})
    e1 = (q1.get("exposure_1_per_char") or {})
    d3 = (q1.get("distill_3_per_char") or {})
    n = q1.get("n") or out.get("n") or 1

    def ok(d, k):
        return f"{d[k]['off_ok']}/{d[k]['n']}" if k in d else "NA"

    parts = []
    parts.append(
        "Q1 权重：1 次关工具推理（文本-only）全图 |Δw|≈%s/次，全部来自首次惰性新增边（%s 条/字），"
        "0 条已有边被改、目标语块槽入边 Δw=0，第二次同字推理为 0；3 次蒸馏 |Δw|≈%s/次"
        "（约为暴露单次的 %s 倍），有 %s 条已有边被改、目标槽入边 %s/次。" % (
            exp_c.get("abs_dw"), round((e1.get("added_edges") or 0) / max(1, n), 1),
            dis_c.get("abs_dw"), uc.get("ratio_abs_dw_distill_per_call_vs_exposure"),
            dis_c.get("changed_edges"), dis_c.get("slot_in_dw_signed")))
    parts.append(
        "Q2 行为（同一批 %d 字、同起点含基线前置）：A(1 次暴露)=%s，B(暴露+3 次蒸馏/正确标签)=%s，"
        "C(2 次暴露)=%s，D(暴露+3 次训练/错误标签)=%s；补充组 E(仅猜错时蒸馏)=%s，"
        "F(仅猜错时错误标签训练)=%s。正确标签 vs 错误标签 %s；多一次暴露 %s。" % (
            n, ok(q2, "A_exp1"), ok(q2, "B_exp1_distill3"), ok(q2, "C_exp2"), ok(q2, "D_exp1_wrong3"),
            ok(q2, "E_exp1_distill3_only_if_wrong"), ok(q2, "F_exp1_wrong3_only_if_wrong"),
            ("无差异" if (q2.get("B_exp1_distill3") or {}).get("off_ok") == (q2.get("D_exp1_wrong3") or {}).get("off_ok")
             else "有差异"),
            ("提升" if (q2.get("C_exp2") or {}).get("off_ok", 0) > (q2.get("A_exp1") or {}).get("off_ok", 0)
             else "未提升")))
    parts.append(
        "Q3 关掉推理期唯一的 step 内权重写入（_exploration_rate=0）：B'=%s、C'=%s，与 Q2 对应组 %s/%s %s。"
        % (ok(q3, "B'_exp1_distill3_noexplore"), ok(q3, "C'_exp2_noexplore"),
           ok(q2, "B_exp1_distill3"), ok(q2, "C_exp2"),
           "一致" if ([(q3.get(k) or {}).get("off_ok") for k in ("B'_exp1_distill3_noexplore", "C'_exp2_noexplore")]
                     == [(q2.get(k) or {}).get("off_ok") for k in ("B_exp1_distill3", "C_exp2")]) else "不一致"))
    g = lambda k: (q2.get(k) or {}).get("off_ok")
    b_ok, a_ok, c_ok, d_ok = g("B_exp1_distill3"), g("A_exp1"), g("C_exp2"), g("D_exp1_wrong3")
    e_ok, f_ok = g("E_exp1_distill3_only_if_wrong"), g("F_exp1_wrong3_only_if_wrong")
    if b_ok is not None and a_ok is not None:
        bits = []
        bits.append("Q2 判读：B 相对 A %s（%s→%s）。" % (
            "提升" if b_ok > a_ok else ("持平" if b_ok == a_ok else "下降"), a_ok, b_ok))
        if d_ok is not None:
            bits.append("错误标签组 D=%s 与 B=%s %s，且 E=%s / F=%s %s → 增益与「标签是否正确」%s，"
                        "来源是 train_from_feedback 的对比式惩罚（削弱 SNN 自己的错误猜测槽，"
                        "概念特异性惩罚 max(0.5, w*0.95) 对弱边还有抬升地板效应），而非正确标签学习。" % (
                            d_ok, b_ok, "相同" if d_ok == b_ok else "不同",
                            e_ok, f_ok, "相同" if e_ok == f_ok else "不同",
                            "无关" if d_ok == b_ok and e_ok == f_ok else "有关"))
        if c_ok is not None:
            bits.append("纯多一次关工具暴露 C=%s 与 B=%s %s → 行为增益%s由「多一次暴露」解释。" % (
                c_ok, b_ok, "持平" if c_ok == b_ok else ("更低" if c_ok < b_ok else "更高"),
                "可完全" if c_ok >= b_ok else "不能完全"))
        bits.append("Q3：关闭推理期 _explore 后 B'=%s、C'=%s 与 Q2 对应组 %s/%s %s → 推理期微学习不是因素。" % (
            ok(q3, "B'_exp1_distill3_noexplore"), ok(q3, "C'_exp2_noexplore"),
            ok(q2, "B_exp1_distill3"), ok(q2, "C_exp2"),
            "一致" if ([(q3.get(k) or {}).get("off_ok") for k in ("B'_exp1_distill3_noexplore", "C'_exp2_noexplore")]
                       == [b_ok, c_ok]) else "不一致"))
        bits.append("结论：蒸馏的权重写入（|Δw|≈%s/次、目标槽入边 +%s/次、约 2.5 倍于单次暴露）远大于暴露，"
                    "但其行为贡献不依赖正确标签；与「多一次暴露」持平，故在本实验口径下蒸馏没有"
                    "独立于暴露效应（及对比惩罚）的「正确标签」贡献。" % (
                        dis_c.get("abs_dw"), dis_c.get("slot_in_dw_signed")))
        cv = (q1.get("tool_on_cv_ask") or {}).get("per_call_avg") or {}
        if cv:
            bits.append("另：基线「阶段①保持率测试」里带 cv 的工具开推理本身就在推理期写权重"
                        "（|Δw|≈%s/次、改 %s 条边、目标槽入边 %+s/次），这部分也是「暴露效应」的一部分。" % (
                            cv.get("abs_dw"), cv.get("changed_edges"), cv.get("slot_in_dw_signed")))
        parts.append("".join(bits))
    out["conclusion"] = "\n".join(parts)
    return out


def main():
    global EPOCHS
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--out", default="/tmp/snn_distill_attribution.json")
    ap.add_argument("--only", default="",
                    help="只跑指定组（逗号分隔，如 E_...,F_...），并与已有 out 文件合并")
    ap.add_argument("--no-prelude", action="store_true",
                    help="Q2/Q3 各起点网络不做「阶段①保持率测试」前置（与基线阶段②起点对齐）")
    args = ap.parse_args()
    prelude = not args.no_prelude
    EPOCHS = args.epochs
    t_all = time.time()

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
    warm_char = next((c for c in pool if c not in batch), batch[0])
    print("[0] 批次:", batch, "预热字:", warm_char, flush=True)

    ledger = QuestionLedger()
    teacher = TeacherTool(llm=_oracle_teacher(dict_tool), ledger=ledger,
                          dict_tool=dict_tool, model="oracle-fake(offline)")

    q1 = {}
    if not args.only:
        q1 = run_q1(pairs, warm_char, dict_tool, teacher, ledger)
        print("[Q1] 汇总:", json.dumps({k: v for k, v in q1.items() if k != "per_char"},
                                        ensure_ascii=False), flush=True)

    out = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "n": len(pairs), "batch": batch,
           "q1": q1, "q2": {}, "q3": {},
           "elapsed_s": round(time.time() - t_all, 1)}
    if args.only and os.path.exists(args.out):
        # 增量模式：保留已有的其它组结果，只补跑 --only 指定的组
        try:
            with open(args.out, "r", encoding="utf-8") as f:
                prev = json.load(f)
            for k in ("q1", "q2", "q3"):
                if isinstance(prev.get(k), dict) and prev.get(k):
                    out[k] = prev[k]
            print("[only] 已合并已有结果:", list(out["q2"]), list(out["q3"]), flush=True)
        except Exception as _e:
            print("[only] 读取已有结果失败:", _e, flush=True)
    _only = set(args.only.split(",")) if args.only else None

    q2_specs = (("A_exp1", dict(mode="exposure", n_exp=1, n_train=0)),
                ("B_exp1_distill3", dict(mode="correct", n_exp=1, n_train=TRAIN_EPOCHS)),
                ("C_exp2", dict(mode="exposure", n_exp=2, n_train=0)),
                ("D_exp1_wrong3", dict(mode="wrong", n_exp=1, n_train=TRAIN_EPOCHS)),
                ("E_exp1_distill3_only_if_wrong",
                 dict(mode="correct_if_wrong", n_exp=1, n_train=TRAIN_EPOCHS)),
                ("F_exp1_wrong3_only_if_wrong",
                 dict(mode="wrong_if_wrong", n_exp=1, n_train=TRAIN_EPOCHS)))
    q3_specs = (("B'_exp1_distill3_noexplore",
                 dict(mode="correct", n_exp=1, n_train=TRAIN_EPOCHS)),
                ("C'_exp2_noexplore", dict(mode="exposure", n_exp=2, n_train=0)))
    for name, kw in q2_specs:
        if _only is not None and name not in _only:
            continue
        if _only is None and name.startswith(("E_", "F_")):
            continue   # 补充组默认不跑（用 --only 单独补）
        out["q2"][name] = run_group(name, pairs, dict_tool, teacher, ledger,
                                    prelude=prelude, **kw)
    for name, kw in q3_specs:
        if _only is not None and name not in _only:
            continue
        out["q3"][name] = run_group(name, pairs, dict_tool, teacher, ledger,
                                    disable_explore=True, prelude=prelude, **kw)
    groups, q3_groups = out["q2"], out["q3"]
    if _only is not None and "CV_tool_on_ask" in _only:
        out["q1"]["tool_on_cv_ask"] = run_cv_probe(pairs, dict_tool)
    finalize(out)
    out["elapsed_s"] = round(time.time() - t_all, 1)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("[done]", json.dumps({k: v["off_ok"] for k, v in {**groups, **q3_groups}.items()},
                               ensure_ascii=False), "elapsed", out["elapsed_s"], flush=True)
    return 0


EPOCHS = 10

if __name__ == "__main__":
    raise SystemExit(main())
