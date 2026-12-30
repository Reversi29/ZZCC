# -*- coding: utf-8 -*-
"""snn_tool_baseline.py — SNN 工具层基线：阶段① 查字典 + 阶段② 问老师/蒸馏/保持率。

跑这几件事：

1. 字典工具覆盖：抽样语块字，统计结构事实（部首/声符/六书/字族）的覆盖率与
   编码特征数——回答「查字典能拿到多少可用的结构事实」。
2. 探针标定：真实 SNNRegion 跑推理，打印不确定度探针的 u / margin / gate。
3. 关工具保持率（关键判据）：任务「结构观察 → 语块字」。
   - 工具开：只用字典工具给出的结构特征（rad:/sheng:/shu:/fam:）作输入，训练 10 次/字；
   - 工具关：同一批字，输入只有原文本（没有字典观察），看还能不能说对。
   查表型学习 = 工具开时全对、关工具掉回 0；内化型学习 = 关工具后仍保留。
   阶段① 的基线预期就是「查表型」——阶段②蒸馏后要看到保持率上升。
4. 阶段②（--stage2，默认开）：对每个字走一遍完整闭环——
   关工具推理（困惑）→ 探针 → formulate（带真实候选/概率/结构事实的问题）
   → 账本 should_ask（去重/预算）→ 异步调 LLM 老师 → 解析 → 与字典交叉验证
   → 蒸馏（老师答案当标签走 train_from_lexeme_feedback）→ 再测关工具。
   老师默认 `--teacher auto`：有 LLM 配置用真老师，否则用离线 oracle 假老师
   （用字典结构事实拼出「正确答案」，只为验证闭环，不调网络）。
5. 对照组（--no-control 可关）：新建一个网络，做同样的阶段①训练 + 同样次数的
   关工具推理，但**不问老师、不蒸馏**——用来把「蒸馏的贡献」和「单纯多推理
   几次的暴露效应」分开。

用法：
    cd services && BRAIN_CONFIG_DIR=/tmp/brain_cfg_test PYTHONPATH=interface \
        python3 tools/snn_tool_baseline.py [--n 6] [--epochs 10] \
        [--teacher auto|fake|llm] [--no-stage2] [--out /tmp/base.json]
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
os.environ.setdefault("BRAIN_CONFIG_DIR", tempfile.mkdtemp(prefix="snn_tool_cfg_"))

from services.brain.etymology import EtymologyKB          # noqa: E402
from services.brain.lexeme import LexemeKB               # noqa: E402
from services.brain.reasoning import NeuralSignal        # noqa: E402
from services.brain.snn_region import SNNRegion          # noqa: E402
from services.brain.tools import (DictionaryTool, QuestionLedger, TeacherTool,  # noqa: E402
                                  ToolRegistry, default_registry, formulate)
from services.brain.tools.teacher import make_llm_callable  # noqa: E402
from services.brain import uncertainty as U              # noqa: E402


def _make_signal(text: str | None, feats: dict | None):
    payload: dict = {}
    if text:
        payload["text"] = text
    if feats:
        payload["_concept_vector"] = dict(feats)
    return NeuralSignal(type="chat", payload=payload, urgency=10)


def _ask(region: SNNRegion, sig) -> dict:
    rr = asyncio.run(region.reason(sig, {}))
    return _ask_result(region, rr)


async def _aask(region: SNNRegion, sig) -> dict:
    rr = await region.reason(sig, {})
    return _ask_result(region, rr)


def _ask_result(region: SNNRegion, rr) -> dict:
    acts = getattr(rr.result, "actions", None) or []
    texts = [a.reason for a in acts if getattr(a, "type", "") == "chat_reply"]
    p = U.probe(region)
    return {"reply": texts[0] if texts else None, "u": p["u"], "margin": p["margin"],
            "gate": p["gate"], "reason": p["reason"], "need_tool": p["need_tool"]}


def part_coverage(dict_tool: DictionaryTool, chars: list[str]) -> dict:
    """1. 字典工具覆盖：这些字里有多少拿得到结构事实。"""
    found = rad = sheng = shu = fam = 0
    nfeat = []
    for ch in chars:
        obs = dict_tool.query(ch)
        c = (obs.get("chars") or [{}])[0]
        if not c.get("found"):
            continue
        found += 1
        rad += bool(c.get("radical"))
        sheng += bool(c.get("phonetic"))
        shu += bool(c.get("structure") and c["structure"] != "unknown")
        fam += int(c.get("family_size") or 0) > 0
        nfeat.append(len(dict_tool.encode(obs)))
    n = max(1, len(chars))
    return {"n_chars": len(chars), "found": found,
            "radical": rad, "phonetic": sheng, "structure": shu, "family": fam,
            "avg_features": round(sum(nfeat) / max(1, len(nfeat)), 2) if nfeat else 0.0,
            "found_rate": round(found / n, 3)}


def _stage1_train(region: SNNRegion, pairs, epochs: int) -> None:
    """阶段①训练：工具开（只用结构特征作输入）。"""
    for ch, feats in pairs:
        for _ in range(epochs):
            region.train_from_lexeme_feedback(_make_signal(None, feats), f"lexeme:{ch}")


def _control_run(pairs, epochs: int, exposures: int) -> dict:
    """对照组：同样的阶段①训练 + 同样次数的「关工具」文本推理，但**不问老师、不蒸馏**。

    用来把「蒸馏的贡献」和「单纯多推理几次的暴露效应」分开。
    """
    tmp = tempfile.mkdtemp(prefix="snn_tool_ctl_")
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    _stage1_train(region, pairs, epochs)
    for _ in range(max(0, exposures)):
        for ch, _f in pairs:
            _ask(region, _make_signal(ch, None))
    ok = 0
    for ch, _f in pairs:
        if _ask(region, _make_signal(ch, None))["reply"] == ch:
            ok += 1
    n = max(1, len(pairs))
    return {"exposures": exposures, "off_ok": ok, "n": len(pairs),
            "off_acc": round(ok / n, 3)}


def _oracle_teacher(dict_tool: DictionaryTool):
    """离线假老师（oracle）：用字典结构事实拼出「正确答案」——只验证闭环，不调网络。"""
    def _llm(prompt: str) -> str:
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


async def _stage2(region: SNNRegion, dict_tool: DictionaryTool, pairs, teacher: TeacherTool,
                  ledger: QuestionLedger, epochs: int, teacher_info: dict) -> dict:
    """阶段②闭环：困惑 → 问题 → 账本 → 老师 → 交叉验证 → 蒸馏 → 再测关工具。"""
    reg = ToolRegistry()
    reg.register(DictionaryTool.spec(kb=dict_tool._kb))
    tspec = reg.register(teacher.spec(llm=teacher.llm, ledger=ledger,
                                      dict_tool=dict_tool, model=teacher.model))
    rows = []
    for ch, _feats in pairs:
        before = await _aask(region, _make_signal(ch, None))   # 关工具：只有原文本
        q = formulate(region, ch, dict_tool=dict_tool)         # 带真实候选/概率/结构事实
        ask_ok, why = ledger.should_ask(q["key"], u=q["u"])
        row = {"char": ch, "reply_before": before["reply"], "u_before": before["u"],
               "off_ok_before": before["reply"] == ch,
               "ask_ok": ask_ok, "ask_reason": why, "key": q["key"],
               "question": q["text"], "guess": q["guess"], "features": q["features"]}
        if ask_ok:
            ledger.open(q["key"], q["text"], ch, q["features"], q["guess"], q["u"])
            out = await reg.invoke_async(tspec, q, reason=f"u={q['u']}")
            obs = out["observation"]
            row["teacher_ok"] = bool(obs.get("ok"))
            row["teacher_ms"] = obs.get("ms")
            if obs.get("ok"):
                ledger.record_answer(q["key"], obs["answer"], obs.get("raw", ""), ok=True)
                cv = teacher.cross_validate(q, obs)
                row["verdict"] = cv["verdict"]
                row["checks"] = cv.get("checks")
                dis = teacher.distill(region, q, obs, epochs=epochs, ledger=ledger)
                row["distill"] = {k: dis.get(k) for k in
                                  ("ok", "reason", "target", "epochs", "verdict",
                                   "contrastive")}
            else:
                ledger.record_answer(q["key"], None, obs.get("raw", ""), ok=False)
                row["teacher_error"] = obs.get("error")
        after = await _aask(region, _make_signal(ch, None))    # 蒸馏后再测关工具
        row["reply_after"] = after["reply"]
        row["u_after"] = after["u"]
        row["off_ok_after"] = after["reply"] == ch
        rows.append(row)
        print(f"[4] {ch}  关工具前={before['reply']}({before['u']}) → 问老师"
              f"({row.get('verdict', row.get('teacher_error'))}) → 蒸馏"
              f"({(row.get('distill') or {}).get('ok')}) → 关工具后={after['reply']}({after['u']})")
    n = max(1, len(rows))
    before_ok = sum(r["off_ok_before"] for r in rows)
    after_ok = sum(r["off_ok_after"] for r in rows)
    return {
        "teacher": teacher_info,
        "epochs": epochs,
        "n": len(rows),
        "off_ok_before": before_ok,
        "off_ok_after": after_ok,
        "off_acc_before": round(before_ok / n, 3),
        "off_acc_after": round(after_ok / n, 3),
        "verdicts": {v: sum(1 for r in rows if r.get("verdict") == v)
                     for v in ("agree", "conflict", "unverified")},
        "distilled": sum(1 for r in rows if (r.get("distill") or {}).get("ok")),
        "asked": sum(1 for r in rows if r.get("ask_ok")),
        "ledger": ledger.status(),
        "registry_log": reg.log,
        "rows": rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=6, help="参与保持率测试的字数")
    ap.add_argument("--epochs", type=int, default=10, help="每字反馈训练次数")
    ap.add_argument("--out", default="", help="把结果写成 JSON 的路径（可选）")
    ap.add_argument("--no-stage2", action="store_true", help="跳过阶段②（问老师/蒸馏/保持率）")
    ap.add_argument("--teacher", choices=("auto", "fake", "llm"), default="auto",
                    help="阶段②用哪个老师：auto=有配置用真老师否则 oracle 假老师")
    ap.add_argument("--stage2-epochs", type=int, default=3, help="每个字蒸馏的训练次数")
    ap.add_argument("--no-control", action="store_true", help="跳过对照组（重复推理不蒸馏）")
    args = ap.parse_args()

    t_all = time.time()
    report: dict = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "task": "结构观察 -> 语块字"}

    # ── 0. 语块字池（用现成语块库，不新造词表） ────────────
    ety = EtymologyKB()
    lk = LexemeKB(etymology=ety)
    lk.derive_from_etymology()
    lk.seed_intent_lexemes()
    lex_texts = [lk.text_of(x) for x in lk.all_lexemes()]
    pool = [t for t in lex_texts if t and len(t) == 1]

    dict_tool = DictionaryTool(kb=ety)
    reg = default_registry()

    # ── 1. 字典覆盖 ───────────────────────────────────────
    report["coverage"] = part_coverage(dict_tool, pool)
    print("[1] 字典覆盖:", json.dumps(report["coverage"], ensure_ascii=False))

    # ── 2+3. 建 region、训练、测试 ────────────────────────
    tmp = tempfile.mkdtemp(prefix="snn_tool_net_")
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))

    # 取前 n 个有结构事实的字（没有结构事实的字字典帮不上忙，不算）
    pairs = []
    for ch in pool:
        feats = dict_tool.encode(dict_tool.query(ch))
        if feats:
            pairs.append((ch, feats))
        if len(pairs) >= args.n:
            break
    report["pairs"] = [{"char": c, "features": sorted(f)} for c, f in pairs]

    # 训练：工具开（只用结构特征作输入）
    _stage1_train(region, pairs, args.epochs)

    # 测试
    rows = []
    for ch, feats in pairs:
        on = _ask(region, _make_signal(None, feats))       # 工具开：字典观察在
        off = _ask(region, _make_signal(ch, None))         # 工具关：只有原文本
        rows.append({"char": ch, "tool_on": on, "tool_off": off,
                     "on_ok": on["reply"] == ch, "off_ok": off["reply"] == ch})
        print(f"[3] {ch}  工具开={on['reply']}({on['u']})  关工具={off['reply']}({off['u']})")

    n = max(1, len(rows))
    on_ok = sum(r["on_ok"] for r in rows)
    off_ok = sum(r["off_ok"] for r in rows)
    report["retention"] = {
        "n": len(rows),
        "tool_on_acc": round(on_ok / n, 3),
        "tool_off_acc": round(off_ok / n, 3),
        "retention_rate": round(off_ok / on_ok, 3) if on_ok else 0.0,
        "tool_on_need_tool": sum(1 for r in rows if r["tool_on"]["need_tool"]),
        "tool_off_need_tool": sum(1 for r in rows if r["tool_off"]["need_tool"]),
        "rows": rows,
    }
    print("[3] 关工具保持率:", json.dumps(
        {k: v for k, v in report["retention"].items() if k != "rows"}, ensure_ascii=False))

    # ── 探针→选工具 的一轮演示（u 高 → 选本地字典 → 拿特征） ──
    demo = []
    for ch, feats in pairs[:2]:
        off = _ask(region, _make_signal(ch, None))
        chosen = reg.choose(off["u"])
        if chosen:
            out = reg.invoke(chosen, ch, reason=f"u={off['u']}")
            demo.append({"char": ch, "u": off["u"], "tool": chosen.name,
                         "n_features": len(out["features"]),
                         "features": sorted(out["features"])})
    report["probe_choose_demo"] = demo
    print("[2] 探针→选工具:", json.dumps(demo, ensure_ascii=False))
    print("[2] 注册表状态:", json.dumps(reg.status(), ensure_ascii=False))

    # ── 4. 阶段②：问老师 → 交叉验证 → 蒸馏 → 再测关工具 ────
    if not args.no_stage2:
        llm, info = (None, {})
        if args.teacher in ("auto", "llm"):
            llm, info = make_llm_callable()
        if args.teacher == "llm" and llm is None:
            print("[4] 没有可用的 LLM 配置，阶段②改用离线 oracle 假老师")
        if llm is None:
            llm, info = _oracle_teacher(dict_tool), {"model": "oracle-fake(offline)"}
        ledger = QuestionLedger()
        teacher = TeacherTool(llm=llm, ledger=ledger, dict_tool=dict_tool,
                              model=str(info.get("model") or ""))
        report["stage2"] = asyncio.run(_stage2(region, dict_tool, pairs, teacher,
                                               ledger, args.stage2_epochs, info))
        s2 = report["stage2"]
        print("[4] 阶段②汇总:", json.dumps(
            {k: v for k, v in s2.items() if k not in ("rows", "registry_log")},
            ensure_ascii=False))
        if not args.no_control:
            # 对照组：同样 10 次/字训练 + 同样 2 次关工具推理，但不问老师、不蒸馏
            report["control"] = _control_run(pairs, args.epochs, exposures=2)
            print("[5] 对照组（无蒸馏，只有重复推理）:", json.dumps(
                report["control"], ensure_ascii=False))

    report["elapsed_s"] = round(time.time() - t_all, 1)
    print("[done]", json.dumps({"elapsed_s": report["elapsed_s"]}, ensure_ascii=False))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("[out]", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
