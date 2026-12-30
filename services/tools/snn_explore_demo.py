# -*- coding: utf-8 -*-
"""snn_explore_demo.py — 阶段③ 自主探索循环的最小实跑：真 SNNRegion + 离线 oracle 假老师。

流程（n 个字，默认 3）：
  1. 建 SNNRegion（临时目录，不落仓库）；取前 n 个有结构事实的字；
  2. 阶段① 训练（工具开：只用字典结构特征作输入）——让网络「见过」这些字；
  3. 关工具先测一遍（只有原文本）→ 语块回复；
  4. ExploreLoop.run(chars, rounds=1)：每个字 读 → 探针 → （不确定时）查字典
     → 问 oracle 假老师 → 交叉验证 → 蒸馏 → 账本；最后到点复习；
  5. 关工具再测一遍 → 对比前后回复；打印汇总（actions / asked / distilled / ledger）。

假老师用字典结构事实拼答案，只为验证闭环，不调网络。

用法：
    cd services && BRAIN_CONFIG_DIR=/tmp/brain_cfg_test_a4 PYTHONPATH=interface \
        python3 tools/snn_explore_demo.py [--n 3] [--epochs 10] [--out /tmp/explore.json]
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
os.environ.setdefault("BRAIN_CONFIG_DIR", tempfile.mkdtemp(prefix="snn_explore_cfg_"))

from services.brain.etymology import EtymologyKB          # noqa: E402
from services.brain.lexeme import LexemeKB               # noqa: E402
from services.brain.reasoning import NeuralSignal        # noqa: E402
from services.brain.snn_region import SNNRegion          # noqa: E402
from services.brain.tools import (DictionaryTool, ExploreLoop, QuestionLedger,  # noqa: E402
                                  TeacherTool)
from services.brain import uncertainty as U              # noqa: E402


def _signal(text, feats=None):
    payload = {}
    if text:
        payload["text"] = text
    if feats:
        payload["_concept_vector"] = dict(feats)
    return NeuralSignal(type="chat", payload=payload, urgency=10)


async def _ask(region: SNNRegion, text: str) -> dict:
    rr = await region.reason(_signal(text), {})
    acts = getattr(rr.result, "actions", None) or []
    texts = [a.reason for a in acts if getattr(a, "type", "") == "chat_reply"]
    p = U.probe(region)
    return {"reply": texts[0] if texts else None, "u": p["u"],
            "need_tool": p["need_tool"], "reason": p["reason"]}


def _oracle_teacher(dict_tool: DictionaryTool):
    """离线 oracle 假老师：按问题里的字，用字典结构事实拼答案。"""
    def _llm(prompt: str) -> str:
        m = re.search(r"「(.)」", prompt or "")
        ch = m.group(1) if m else ""
        c = (dict_tool.query(ch).get("chars") or [{}])[0]
        st = {"radical": c.get("radical") or "",
              "phonetic": c.get("phonetic") or "",
              "type": c.get("structure") if c.get("structure") != "unknown" else ""}
        return json.dumps({"char": ch, "pinyin": c.get("pinyin") or "",
                           "gloss": "（离线 oracle 假老师）", "structure": st,
                           "confidence": 0.9}, ensure_ascii=False)
    return _llm


async def _run(args) -> dict:
    t_all = time.time()
    ety = EtymologyKB()
    lk = LexemeKB(etymology=ety)
    lk.derive_from_etymology()
    lk.seed_intent_lexemes()
    pool = [t for t in (lk.text_of(x) for x in lk.all_lexemes())
            if t and len(t) == 1]
    dict_tool = DictionaryTool(kb=ety)

    pairs = []
    for ch in pool:
        feats = dict_tool.encode(dict_tool.query(ch))
        if feats:
            pairs.append((ch, feats))
        if len(pairs) >= args.n:
            break
    chars = [c for c, _ in pairs]

    tmp = tempfile.mkdtemp(prefix="snn_explore_net_")
    region = SNNRegion(save_path=os.path.join(tmp, "net.json"))
    for ch, feats in pairs:                       # 阶段①：工具开训练
        for _ in range(max(1, args.epochs)):
            region.train_from_lexeme_feedback(_signal(None, feats), f"lexeme:{ch}")

    before = {ch: await _ask(region, ch) for ch in chars}

    lg = QuestionLedger(budget=args.budget, cooldown_s=0.0, max_per_key=2)
    teacher = TeacherTool(llm=_oracle_teacher(dict_tool), ledger=lg,
                          dict_tool=dict_tool, model="oracle-fake(offline)")
    loop = ExploreLoop(region, dict_tool, teacher=teacher, ledger=lg,
                       epochs=args.distill_epochs)
    out = await loop.run(chars, rounds=1)
    after = {ch: await _ask(region, ch) for ch in chars}

    rows = []
    for ch, r in zip(chars, out["results"]):
        rows.append({"char": ch, "before": before[ch], "step": r, "after": after[ch]})
    rep = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "task": "阶段③ 自主探索循环（真 SNNRegion + oracle 假老师）",
        "n": len(chars), "chars": chars, "epochs": args.epochs,
        "distill_epochs": args.distill_epochs,
        "summary": {k: out[k] for k in ("steps", "actions", "asked", "distilled",
                                        "reviewed", "ledger")},
        "status": loop.status(),
        "registry_log": loop.registry.log,
        "off_ok_before": sum(1 for c in chars if before[c]["reply"] == c),
        "off_ok_after": sum(1 for c in chars if after[c]["reply"] == c),
        "rows": rows,
        "elapsed_s": round(time.time() - t_all, 1),
    }
    return rep


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--distill-epochs", type=int, default=3)
    ap.add_argument("--budget", type=int, default=6)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    rep = asyncio.run(_run(args))
    s = rep["summary"]
    print(f"[explore] chars={rep['chars']} actions={s['actions']} asked={s['asked']} "
          f"distilled={s['distilled']} reviewed={s['reviewed']} "
          f"off_ok {rep['off_ok_before']}/{rep['n']} → {rep['off_ok_after']}/{rep['n']} "
          f"({rep['elapsed_s']}s)")
    for r in rep["rows"]:
        st = r["step"]
        print(f"  {r['char']}: u={st['u']} action={st['action']} reason={st['reason']} "
              f"verdict={st['verdict']} distilled={st['distilled']} "
              f"reply {r['before']['reply']} → {r['after']['reply']}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print(f"[explore] wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
