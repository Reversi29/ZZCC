# -*- coding: utf-8 -*-
"""teacher.py — LLM 老师通道（阶段②，cost=1）。

定位：字典（cost=0）查不到 / 查完仍不确定时，SNN 可以「举手」问 LLM 老师。
和字典工具一样，老师给的是**观察**，不是直接改 SNN 的输出：
  1. 问题由 SNN 当次的困惑状态生成（`formulate`）：不确定度 u、语块竞争
     候选与概率、字典已查到的结构事实、它原本的猜测——不是固定模板；
  2. 老师的回答解析成结构化观察（`parse_answer`）：字 / 拼音 / 字义 /
     结构（部首·声符·六书）/ 把握 confidence；
  3. 与字典交叉验证（`cross_validate`）：一致 → agree；矛盾 → conflict
     （记冲突样本、**不蒸馏**）；字典查不到 → unverified；
  4. 蒸馏（`distill`）：把老师答案当**标签**走 `train_from_lexeme_feedback`，
     观察编码（`encode`）只输出结构/关系事实（tea:conf:* / tea:agree），
     字义文本（gloss）不进输入通道（用户 2026-12-09 裁定：语义标签不喂输入）。

账本（`QuestionLedger`）：去重 / 预算 / 复习 / 冲突隔离。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_FENCE = re.compile(r"```[a-zA-Z]*\s*(.*?)```", re.S)


def _env_timeout(default: float = 90.0) -> float:
    """老师单次调用超时秒（环境变量 BRAIN_TOOL_TEACHER_TIMEOUT 可调）。

    2026-12-30 实测真实 LLM 单次 26–31s（sensenova-6.8-flash-lite），
    原默认 30s 几乎没有余量（偶发超时会让这次提问白费）。默认提到 90s
    （约 3× 最慢观测），仍可在 env 里改小/改大。
    """
    try:
        v = float(os.environ.get("BRAIN_TOOL_TEACHER_TIMEOUT", "") or default)
        return v if v > 0 else default
    except Exception:
        return default


_DEFAULT_TIMEOUT = 90.0
_DEFAULT_EPOCHS = 3

# ── 老师提示词 ───────────────────────────────────────────
_PROMPT_HEAD = (
    "你是 SNN 的语文老师。SNN 正在自主识字：它先从自己的网络读出里感到不确定，"
    "然后查了字典，还是拿不准，于是自己举手向你提问。请只回答它问的这个字。\n"
)


def _describe(q: Dict[str, Any]) -> str:
    """把困惑状态写成一句「问题」（内容全部来自当次真实状态）。"""
    parts: List[str] = []
    ch = q.get("char") or ""
    parts.append(f"「{ch}」")
    parts.append(f"我的不确定度 u={float(q.get('u') or 0):.2f}")
    det = []
    if q.get("margin") is not None:
        det.append(f"margin={float(q.get('margin') or 0):.2f}")
    if q.get("gate") is not None:
        det.append(f"竞争闸门={'开' if q.get('gate') else '关'}")
    if q.get("reason"):
        det.append(f"原因={q.get('reason')}")
    if det:
        parts.append("（" + "，".join(det) + "）")
    cands = q.get("candidates") or []
    if cands:
        cs = "、".join(f"{c.get('text') or c.get('lexeme')}({float(c.get('p') or 0):.2f})"
                       for c in cands)
        parts.append(f"；我想到的候选是 {cs}")
    else:
        parts.append("；我没有任何候选（语块槽没放电）")
    feats = q.get("features") or {}
    if feats:
        parts.append(f"；字典给的结构事实：{ '、'.join(sorted(feats)) }")
    guess = q.get("guess")
    if guess:
        parts.append(f"；我原本想说的是「{guess}」")
    return "".join(parts) + "。"


def formulate(region: Any, char: str, features: Any = None,
              dict_tool: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """从 SNN 当次的困惑状态生成一个问题（带真实候选/概率/结构事实）。"""
    from services.brain import uncertainty
    from services.brain.tools.ledger import QuestionLedger

    p = uncertainty.probe(region)
    comp = getattr(region, "_last_lexeme_comp", None) or {}
    lex = getattr(region, "lexeme", None)
    cands: List[Dict[str, Any]] = []
    for lid, pr in (comp.get("probs") or []):
        txt = None
        try:
            if lex is not None:
                txt = lex.text_of(lid)
        except Exception:
            txt = None
        if not txt and isinstance(lid, str) and lid.startswith("lexeme:"):
            txt = lid.split(":", 1)[1]
        cands.append({"lexeme": lid, "text": txt, "p": round(float(pr), 4)})
    guess = cands[0].get("text") if cands else None
    guess_p = cands[0].get("p") if cands else 0.0

    if isinstance(features, dict) and features:
        feats = dict(features)
    else:
        feats = {}
        if dict_tool is not None:
            try:
                feats = dict(dict_tool.encode(dict_tool.query(char)))
            except Exception:
                feats = {}
    q: Dict[str, Any] = {
        "key": QuestionLedger.make_key(char, feats, guess),
        "char": char,
        "u": p["u"], "margin": p["margin"], "gate": p["gate"],
        "reason": p["reason"], "prediction_error": p.get("prediction_error"),
        "candidates": cands, "guess": guess, "guess_id": (cands[0]["lexeme"] if cands else None),
        "guess_p": guess_p,
        "features": feats,
    }
    q["text"] = _describe(q)
    q["ts"] = time.time() if now is None else float(now)
    return q


def build_prompt(q: Dict[str, Any]) -> str:
    """把问题（困惑状态）拼成给 LLM 的 prompt。"""
    body = q.get("text") if isinstance(q, dict) and q.get("text") else str(q)
    return (
        _PROMPT_HEAD
        + "\n# SNN 的困惑状态（它自己报上来的）\n"
        + f"{body}\n\n"
        + "# 请回答\n"
        + "1. char：这个字是什么（只给一个汉字本身，不要组词）；\n"
        + "2. pinyin：读音（拼音，可带声调）；\n"
        + "3. gloss：一句话字义；\n"
        + "4. structure：这个字的结构 —— radical（部首/形旁）、phonetic（声符/声旁，没有就留空）、"
        + "type（六书类型：形声/会意/象形/指事/其他）；\n"
        + "5. confidence：你有多大把握（0~1）。\n"
        + "不确定的字段宁可留空也不要编。\n"
        + "严格返回 JSON（不要 markdown 代码块、不要解释）：\n"
        + '{"char": "…", "pinyin": "…", "gloss": "…", '
        + '"structure": {"radical": "…", "phonetic": "…", "type": "…"}, "confidence": 0.0}'
    )


def _extract_json(raw: str) -> Optional[Dict[str, Any]]:
    """从 LLM 原文里抠出第一个 JSON 对象（容忍 ``` 包裹和前后废话）。"""
    if not raw:
        return None
    text = raw.strip()
    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        v = json.loads(text)
        if isinstance(v, dict):
            return v
    except Exception:
        pass
    i = text.find("{")
    j = text.rfind("}")
    if i >= 0 and j > i:
        try:
            v = json.loads(text[i:j + 1])
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    return None


def parse_answer(raw: str) -> Optional[Dict[str, Any]]:
    """解析老师回答 → {char, pinyin, gloss, structure{radical,phonetic,type}, confidence}。

    解析失败（没有合法 JSON / 没有汉字）→ None。
    """
    data = _extract_json(raw)
    if not data:
        return None
    ch_raw = str(data.get("char") or "")
    m = _CJK.search(ch_raw)
    if not m:
        return None
    st = data.get("structure")
    st = st if isinstance(st, dict) else {}
    try:
        conf = float(data.get("confidence") if data.get("confidence") is not None else 0.5)
    except Exception:
        conf = 0.5
    return {
        "char": m.group(0),
        "pinyin": str(data.get("pinyin") or "").strip(),
        "gloss": str(data.get("gloss") or "").strip(),
        "structure": {
            "radical": str(st.get("radical") or "").strip(),
            "phonetic": str(st.get("phonetic") or "").strip(),
            "type": str(st.get("type") or "").strip(),
        },
        "confidence": max(0.0, min(1.0, conf)),
    }


class TeacherTool:
    """LLM 老师工具：query 返回观察（结构化答案），encode 只编码结构/关系事实。"""

    KIND = "teacher"

    def __init__(self, llm: Optional[Callable[[str], Any]] = None,
                 ledger: Any = None, dict_tool: Any = None,
                 model: str = "", timeout: float = _DEFAULT_TIMEOUT,
                 epochs: int = _DEFAULT_EPOCHS, retries: int = 1) -> None:
        self.llm = llm
        self.ledger = ledger
        self.dict_tool = dict_tool
        self.model = model
        self.timeout = float(timeout)
        self.epochs = int(epochs)
        self.retries = int(retries)

    # ── 提问（async：LLM 调用）─────────────────────────────
    def build_prompt(self, q: Any) -> str:
        return build_prompt(q)

    async def query(self, question: Any) -> Dict[str, Any]:
        """问老师。question 可以是 formulate() 的问题 dict 或纯文本。

        网络抖动（异常）重试 retries 次；解析失败不重试（老师答非所问再问也一样）。
        """
        if isinstance(question, str):
            question = {"text": question, "char": (question or "")[:1]}
        if self.llm is None:
            return {"ok": False, "error": "no llm", "question": question, "ms": 0.0}
        prompt = build_prompt(question)
        t0 = time.time()
        last_err = ""
        raw = None
        for _attempt in range(max(0, int(self.retries)) + 1):
            try:
                raw = self.llm(prompt)
                if inspect.isawaitable(raw):
                    # 老师单次调用超时：超时按异常处理（计入重试），不拖死后台 worker
                    raw = await asyncio.wait_for(raw, timeout=self.timeout)
                raw = raw if isinstance(raw, str) else str(raw or "")
                last_err = ""
                break
            except Exception as e:      # 老师挂了不能打断 SNN 主流程
                last_err = f"llm: {type(e).__name__}: {e}"
                logger.warning("teacher llm failed: %s", last_err)
                # 协程可能已被 wait_for 取消/仍未 await：关掉并清空，避免把
                # coroutine 对象当回答交给 parse_answer（2026-12-30 实测触发）
                try:
                    if inspect.iscoroutine(raw):
                        raw.close()
                except Exception:
                    pass
                raw = None
        ms = round((time.time() - t0) * 1000, 1)
        if raw is None:
            return {"ok": False, "error": last_err or "llm: unknown", "question": question,
                    "ms": ms}
        ans = parse_answer(raw)
        if ans is None:
            return {"ok": False, "error": "unparsable", "raw": raw[:500],
                    "question": question, "ms": ms}
        return {"ok": True, "question": question, "answer": ans,
                "raw": raw[:1000], "model": self.model, "ms": ms}

    # ── 观察编码：只结构/关系事实 ───────────────────────────
    def encode(self, obs: Dict[str, Any]) -> Dict[str, float]:
        """观察 → 特征。只输出结构与关系事实，不输出字义/拼音等语义标签。

          tea:conf:hi|mid|lo   老师把握分桶（>=0.8 / >=0.5 / 其余）
          tea:agree            老师答案落在 SNN 原本的猜测里（猜对/猜中一部分）
        """
        feats: Dict[str, float] = {}
        if not isinstance(obs, dict) or not obs.get("ok"):
            return feats
        a = obs.get("answer") or {}
        try:
            conf = float(a.get("confidence") or 0.0)
        except Exception:
            conf = 0.0
        b = "hi" if conf >= 0.8 else ("mid" if conf >= 0.5 else "lo")
        feats[f"tea:conf:{b}"] = 1.0
        q = obs.get("question") or {}
        guess = str(q.get("guess") or "")
        ch = str(a.get("char") or "")
        if ch and guess and ch in guess:
            feats["tea:agree"] = 1.0
        return feats

    # ── 与字典交叉验证 ─────────────────────────────────────
    def cross_validate(self, question: Dict[str, Any],
                       obs: Dict[str, Any]) -> Dict[str, Any]:
        """老师答案 vs 字典结构事实 → verdict: agree | conflict | unverified。"""
        char = (obs.get("answer") or {}).get("char") or (question or {}).get("char") or ""
        out: Dict[str, Any] = {"char": char, "verdict": "unverified",
                               "checks": [], "dict": None}
        if self.dict_tool is None:
            return out
        try:
            d = self.dict_tool.query(char)
        except Exception as e:
            out["error"] = str(e)
            return out
        c = (d.get("chars") or [{}])[0] or {}
        out["dict"] = {k: c.get(k) for k in
                       ("found", "radical", "phonetic", "structure")}
        if not c.get("found"):
            return out          # 字典查不到 → 无法验证
        st = (obs.get("answer") or {}).get("structure") or {}
        checks: List[Dict[str, Any]] = []
        for field, dkey in (("radical", "radical"), ("phonetic", "phonetic"),
                            ("type", "structure")):
            tv = str(st.get(field) or "").strip()
            dv = str(c.get(dkey) or "").strip()
            if not tv or not dv or dv == "unknown":
                continue
            ok = (tv == dv) or (tv in dv) or (dv in tv)
            checks.append({"field": field, "teacher": tv, "dict": dv, "ok": ok})
        out["checks"] = checks
        if any(not x["ok"] for x in checks):
            out["verdict"] = "conflict"
        elif checks:
            out["verdict"] = "agree"
        return out

    # ── 蒸馏：老师答案当标签，走反馈训练落权重 ──────────────
    def distill(self, region: Any, question: Dict[str, Any],
                obs: Dict[str, Any], epochs: Optional[int] = None,
                ledger: Any = None, contrastive: bool = True) -> Dict[str, Any]:
        """把老师答案蒸馏进 SNN。冲突样本隔离（不训练）。

        输入信号带「SNN 当时看到的字」+「结构事实（字典 + 老师关系特征）」，
        标签是老师答案的字（lexeme:<字>）。这样关掉工具后，SNN 只看字也能答。

        contrastive=True 且 SNN 刚才猜错了：走 `train_from_feedback(was_correct=False,
        wrong_decision=<猜的语块>)` —— 既惩罚错误猜测（5%），又照样学正确答案
        （「你刚才说成 X，不对，应该是 Y」）。没有错误猜测时走常规正反馈。
        """
        from services.brain.tools.ledger import QuestionLedger

        q = question or obs.get("question") or {}
        n_ep = self.epochs if epochs is None else int(epochs)
        lg = ledger if ledger is not None else self.ledger
        char = str(q.get("char") or "")
        feats = q.get("features") if isinstance(q.get("features"), dict) else {}
        key = q.get("key") or QuestionLedger.make_key(char, feats, q.get("guess"))
        cv = self.cross_validate(q, obs)

        if cv["verdict"] == "conflict":
            sample = {"question": q.get("text"), "char": char,
                      "teacher": obs.get("answer"), "dict": cv.get("dict"),
                      "checks": cv.get("checks"), "reason": "conflict"}
            if lg is not None:
                lg.record_conflict(key, sample)
            return {"ok": False, "reason": "conflict", "verdict": "conflict",
                    "checks": cv.get("checks", [])}

        ans = obs.get("answer") or {}
        target = str(ans.get("char") or "")
        if not target:
            return {"ok": False, "reason": "no_target", "verdict": cv["verdict"]}
        if char and target != char:
            # 老师说的字和 SNN 看到的字不是同一个 → 无法验证，隔离不训练
            sample = {"question": q.get("text"), "char": char,
                      "teacher": ans, "dict": cv.get("dict"), "checks": cv.get("checks"),
                      "reason": "target_mismatch"}
            if lg is not None:
                lg.record_conflict(key, sample)
            return {"ok": False, "reason": "target_mismatch",
                    "verdict": cv["verdict"], "target": target}

        lex = getattr(region, "lexeme", None)
        if lex is not None:
            try:
                txt = lex.text_of(f"lexeme:{target}")
            except Exception:
                txt = None
            if not txt:
                if lg is not None:
                    lg.mark_distilled(key, target, 0, ok=False)
                return {"ok": False, "reason": "not_in_lexeme_kb", "target": target}

        vec: Dict[str, float] = {str(k): 1.0 for k in feats}
        try:
            vec.update(self.encode(obs))
        except Exception:
            pass
        try:
            from services.brain.reasoning import NeuralSignal
            sig = NeuralSignal(type="chat",
                               payload={"text": char or target,
                                        "_concept_vector": dict(vec)})
        except Exception as e:
            return {"ok": False, "reason": f"signal: {e}"}
        res = None
        target_id = f"lexeme:{target}"
        guess_id = str(q.get("guess_id") or "")
        wrong = bool(contrastive and guess_id and guess_id != target_id)
        for _ in range(max(1, n_ep)):
            try:
                if wrong and hasattr(region, "train_from_feedback"):
                    res = region.train_from_feedback(
                        signal=sig, correct_decision=target_id,
                        was_correct=False, wrong_decision=guess_id, eta=0.02)
                else:
                    res = region.train_from_lexeme_feedback(sig, target_id)
            except Exception as e:
                logger.warning("teacher distill train failed: %s", e)
                res = {"ok": False, "reason": str(e)}
                break
        ok = not (isinstance(res, dict) and res.get("ok") is False)
        if lg is not None:
            lg.mark_distilled(key, target, n_ep, ok=ok)
        return {"ok": ok, "target": target, "epochs": n_ep,
                "verdict": cv["verdict"], "features": sorted(vec),
                "contrastive": wrong}

    # ── 注册到 ToolRegistry 用的 spec ──────────────────────
    @classmethod
    def spec(cls, llm: Callable[[str], Any], ledger: Any = None,
             dict_tool: Any = None, model: str = "",
             epochs: int = _DEFAULT_EPOCHS) -> Any:
        from services.brain.tools.registry import ToolSpec
        t = cls(llm=llm, ledger=ledger, dict_tool=dict_tool,
                model=model, epochs=epochs)
        return ToolSpec(
            name="teacher",
            description="LLM 老师：SNN 查完字典仍不确定时，带着困惑状态向老师提问（cost=1）",
            kind=cls.KIND,
            cost=1.0,
            fn=t.query,
            encode=t.encode,
        )

    def status(self) -> Dict[str, Any]:
        return {"kind": self.KIND, "model": self.model, "timeout": self.timeout,
                "epochs": self.epochs,
                "ledger": self.ledger.status() if self.ledger is not None else None}


# ── 真实 LLM 调用器（复用 ReasoningEngine 的三种协议实现）──
def load_llm_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """读 LLM 配置：BRAIN_CONFIG_FILE → BRAIN_CONFIG_DIR/brain_config.json → 仓库 data。"""
    cands: List[str] = []
    if config_path:
        cands.append(config_path)
    if os.environ.get("BRAIN_CONFIG_FILE"):
        cands.append(os.environ["BRAIN_CONFIG_FILE"])
    if os.environ.get("BRAIN_CONFIG_DIR"):
        cands.append(os.path.join(os.environ["BRAIN_CONFIG_DIR"], "brain_config.json"))
    here = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.join(here, "..", "..", "..", "data", "brain_config.json"))
    cfg: Dict[str, Any] = {}
    for p in cands:
        try:
            if p and os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("api_key"):
                    cfg = dict(d)
                    break
        except Exception:
            continue
    return cfg


class _LLMClient:
    """最小 LLM 调用器：只复用 ReasoningEngine 的协议实现（不建整个推理引擎）。"""

    def __init__(self, cfg: Dict[str, Any], timeout: Optional[float] = None) -> None:
        from services.brain.reasoning import ReasoningEngine
        self._call_llm = ReasoningEngine._call_llm.__get__(self)
        self._call_openai = ReasoningEngine._call_openai.__get__(self)
        self._call_anthropic = ReasoningEngine._call_anthropic.__get__(self)
        self._call_gemini = ReasoningEngine._call_gemini.__get__(self)
        self.llm_api_key = str(cfg.get("api_key") or "")
        self.llm_model = str(cfg.get("model") or "qwen/qwen3.8-flash")
        self.llm_api_base = str(cfg.get("api_base") or "https://api.openai.com/v1").rstrip("/")
        proto = str(cfg.get("protocol") or "openai").lower().strip()
        self.llm_protocol = proto if proto in ("openai", "anthropic", "gemini") else "openai"
        try:
            self.llm_temperature = float(cfg.get("temperature", 0.3))
        except Exception:
            self.llm_temperature = 0.3
        # HTTP 请求超时与 TeacherTool.timeout 同源（BRAIN_TOOL_TEACHER_TIMEOUT）
        self.timeout = float(timeout) if timeout is not None else _env_timeout()

    async def call(self, prompt: str) -> str:
        return await self._call_llm(prompt, timeout=self.timeout)


def make_llm_callable(config_path: Optional[str] = None,
                      timeout: Optional[float] = None):
    """按配置建一个 (prompt→str) 的 async 调用器。没配置返回 (None, {})。

    timeout 缺省读 BRAIN_TOOL_TEACHER_TIMEOUT（默认 90s）；传入则覆盖。
    """
    cfg = load_llm_config(config_path)
    if not cfg.get("api_key"):
        return None, {}
    cli = _LLMClient(cfg, timeout=timeout)
    info = {"model": cli.llm_model, "api_base": cli.llm_api_base,
            "protocol": cli.llm_protocol, "timeout": cli.timeout}
    return cli.call, info
