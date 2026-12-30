# -*- coding: utf-8 -*-
"""snn_tool_baseline.py — SNN 工具层阶段①基线：查字典 + 不确定度探针 + 关工具保持率。

跑三件事（全部离线，不需要 LLM、不联网）：

1. 字典工具覆盖：抽样语块字，统计结构事实（部首/声符/六书/字族）的覆盖率与
   编码特征数——回答「查字典能拿到多少可用的结构事实」。
2. 探针标定：真实 SNNRegion 跑推理，打印不确定度探针的 u / margin / gate。
3. 关工具保持率（关键判据）：任务「结构观察 → 语块字」。
   - 工具开：只用字典工具给出的结构特征（rad:/sheng:/shu:/fam:）作输入，训练 10 次/字；
   - 工具关：同一批字，输入只有原文本（没有字典观察），看还能不能说对。
   查表型学习 = 工具开时全对、关工具掉回 0；内化型学习 = 关工具后仍保留。
   阶段① 的基线预期就是「查表型」——阶段②蒸馏后要看到保持率上升。

用法：
    cd services && BRAIN_CONFIG_DIR=/tmp/brain_cfg_test PYTHONPATH=interface \
        python3 tools/snn_tool_baseline.py [--n 6] [--epochs 10] [--out /tmp/base.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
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
from services.brain.tools import DictionaryTool, default_registry  # noqa: E402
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=6, help="参与保持率测试的字数")
    ap.add_argument("--epochs", type=int, default=10, help="每字反馈训练次数")
    ap.add_argument("--out", default="", help="把结果写成 JSON 的路径（可选）")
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
    for ch, feats in pairs:
        for _ in range(args.epochs):
            region.train_from_lexeme_feedback(_make_signal(None, feats), f"lexeme:{ch}")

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

    report["elapsed_s"] = round(time.time() - t_all, 1)
    print("[done]", json.dumps({"elapsed_s": report["elapsed_s"]}, ensure_ascii=False))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("[out]", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
