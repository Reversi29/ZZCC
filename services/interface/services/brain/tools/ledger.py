# -*- coding: utf-8 -*-
"""ledger.py — 问题账本（阶段②）：SNN 向 LLM 老师提问的账本。

为什么要有账本：
1. **去重**：同一个困惑状态（同一个字 + 同一组结构事实 + 同一个猜测）不重复问；
2. **预算**：老师不是免费的（cost=1），一次会话/一天能问几次有上限；
3. **复习**：老师答过的问题要按间隔回炉（记忆衰减 → 到点重问/重训）；
4. **冲突隔离**：老师答案与字典结构事实矛盾时，记为冲突样本，**不进训练**
   （隔离起来留给人工/后续裁决，不能把矛盾的东西蒸馏进网络）。

条目结构（dict）：
    key          去重键（make_key）
    question     问题文本（SNN 的困惑状态描述）
    char         问的字
    features     当时的结构事实特征（list）
    guess        SNN 当时的猜测（语块文本）
    u            当时的不确定度
    status       open | answered | failed | conflict | conflict_resolved | distilled
    asks         问过几次
    answer       最近一次老师答案（结构化）
    raw          老师原文
    conflicts    冲突样本列表（dict 答案 + 字典观察 + 判定）
    distill      蒸馏记录 {target, epochs, ok}
    created_ts / last_ts / next_review_ts / review_stage

冲突复审（resolve_conflict）：
    accept="teacher" → 状态 conflict_resolved（复审裁定老师对：重新给提问配额，
                       可重新问 / 重新蒸馏；仍受 max_asks / cooldown / budget 约束）
    accept="dict"    → 状态保持 conflict（继续隔离，不再问）
    被裁定的样本从 entries[key]["conflicts"] 与 conflict_samples 里移出，
    归档到 resolved_conflicts（每个样本带 resolve: {accept, note, ts}）。

落盘：
    save(path) 原子写（<path>.tmp → os.replace）；load(path) 坏文件/缺失 → 空账本。

环境变量：
    BRAIN_TEACHER_BUDGET       账本总提问预算（默认 20）
    BRAIN_TEACHER_MAX_PER_KEY  同一个问题最多问几次（默认 2）
    BRAIN_TEACHER_COOLDOWN_S   同一问题两次提问的最小间隔秒数（默认 60）
    BRAIN_TEACHER_LEDGER_FILE  账本落盘路径（优先于 BRAIN_CONFIG_DIR）
    BRAIN_CONFIG_DIR           配置目录（默认 /app/config_data），账本默认放
                               <dir>/teacher_ledger.json
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

_DEFAULT_BUDGET = 20
_DEFAULT_MAX_PER_KEY = 2
_DEFAULT_COOLDOWN_S = 60.0
_DEFAULT_CONFIG_DIR = "/app/config_data"
_DEFAULT_LEDGER_NAME = "teacher_ledger.json"
_RESOLVE_ACCEPT = ("teacher", "dict")
# 复习间隔（单位：review_unit_s，默认 1 天）：答过之后 1 / 3 / 7 / 15 天回炉
_REVIEW_STEPS = (1, 3, 7, 15)


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, default))
        return v if v > 0 else default
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, default))
        return v if v >= 0 else default
    except Exception:
        return default


class QuestionLedger:
    """SNN 提问账本（内存；to_dict/from_dict 可落盘）。"""

    def __init__(self, budget: Optional[int] = None,
                 max_per_key: Optional[int] = None,
                 cooldown_s: Optional[float] = None,
                 review_unit_s: float = 86400.0,
                 min_u: Optional[float] = None) -> None:
        self.budget = int(budget) if budget is not None else _env_int(
            "BRAIN_TEACHER_BUDGET", _DEFAULT_BUDGET)
        self.max_per_key = int(max_per_key) if max_per_key is not None else _env_int(
            "BRAIN_TEACHER_MAX_PER_KEY", _DEFAULT_MAX_PER_KEY)
        self.cooldown_s = float(cooldown_s) if cooldown_s is not None else _env_float(
            "BRAIN_TEACHER_COOLDOWN_S", _DEFAULT_COOLDOWN_S)
        self.review_unit_s = float(review_unit_s)
        self.min_u = min_u          # None → 用 uncertainty.threshold()
        self.entries: Dict[str, Dict[str, Any]] = {}
        self.asked = 0              # 实际发出的提问次数（预算计数）
        self.conflict_samples: List[Dict[str, Any]] = []
        self.resolved_conflicts: List[Dict[str, Any]] = []   # 复审归档（带 resolve）

    # ── 去重键 ─────────────────────────────────────────────
    @staticmethod
    def make_key(char: str, features: Any = None,
                 guess: Optional[str] = None) -> str:
        """同一字 + 同一组结构事实 + 同一个猜测 → 同一个键。"""
        if isinstance(features, dict):
            feats = sorted(features)
        else:
            feats = sorted(features or [])
        raw = "|".join([str(char or ""), ",".join(str(f) for f in feats),
                        str(guess or "")])
        return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]

    # ── 能不能问 ───────────────────────────────────────────
    def should_ask(self, key: str, u: Optional[float] = None,
                   now: Optional[float] = None) -> Tuple[bool, str]:
        """(能不能问, 原因)。原因：ok / confident / budget / max_asks / cooldown / answered。"""
        now = time.time() if now is None else float(now)
        if u is not None:
            th = self.min_u
            if th is None:
                try:
                    from services.brain import uncertainty
                    th = uncertainty.threshold()
                except Exception:
                    th = 0.5
            if float(u) < float(th):
                return False, "confident"
        if self.asked >= self.budget:
            return False, "budget"
        e = self.entries.get(key)
        if e is not None:
            st = e.get("status")
            if st == "conflict":
                # 冲突隔离中：复审裁定字典对之前不问
                return False, "conflict"
            # 注意：st == "conflict_resolved" 走下面的正常规则（max_asks / cooldown / budget）
            if st in ("answered", "distilled"):
                # 到点复习：不再重复计 max_asks，但冷却与预算仍生效
                if float(e.get("next_review_ts") or 0.0) > now:
                    return False, "answered"
                if now - float(e.get("last_ts", 0)) < self.cooldown_s:
                    return False, "cooldown"
                return True, "ok"
            if int(e.get("asks", 0)) >= self.max_per_key:
                return False, "max_asks"
            if now - float(e.get("last_ts", 0)) < self.cooldown_s:
                return False, "cooldown"
        return True, "ok"

    # ── 记账 ───────────────────────────────────────────────
    def open(self, key: str, question: str = "", char: str = "",
             features: Any = None, guess: Optional[str] = None,
             u: Optional[float] = None, now: Optional[float] = None) -> Dict[str, Any]:
        """登记一次提问（status=open，asks+1，预算 +1）。"""
        now = time.time() if now is None else float(now)
        if isinstance(features, dict):
            feats = sorted(features)
        else:
            feats = sorted(features or [])
        e = self.entries.get(key)
        if e is None:
            e = {"key": key, "question": question, "char": char,
                 "features": feats, "guess": guess, "u": u,
                 "status": "open", "asks": 0, "answer": None, "raw": "",
                 "conflicts": [], "distill": None,
                 "created_ts": now, "last_ts": now,
                 "next_review_ts": 0.0, "review_stage": 0}
            self.entries[key] = e
        e["question"] = question or e.get("question", "")
        e["status"] = "open"
        e["asks"] = int(e.get("asks", 0)) + 1
        e["last_ts"] = now
        self.asked += 1
        return e

    def record_answer(self, key: str, answer: Optional[Dict[str, Any]],
                      raw: str = "", ok: bool = True,
                      now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """记老师回答：成功 → answered + 排复习；失败 → failed。"""
        e = self.entries.get(key)
        if e is None:
            return None
        now = time.time() if now is None else float(now)
        if not ok or not isinstance(answer, dict):
            e["status"] = "failed"
            e["raw"] = raw or ""
            return e
        e["status"] = "answered"
        e["answer"] = answer
        e["raw"] = raw or ""
        e["review_stage"] = 0
        e["next_review_ts"] = now + _REVIEW_STEPS[0] * self.review_unit_s
        return e

    def record_conflict(self, key: str, sample: Dict[str, Any],
                        now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """老师答案与字典矛盾 → 隔离为冲突样本（不进训练）。"""
        e = self.entries.get(key)
        if e is None:
            return None
        now = time.time() if now is None else float(now)
        sample = dict(sample or {})
        sample.setdefault("ts", now)
        sample.setdefault("key", key)
        e["status"] = "conflict"
        e.setdefault("conflicts", []).append(sample)
        e["next_review_ts"] = 0.0
        self.conflict_samples.append(sample)
        return e

    def resolve_conflict(self, key: str, accept: str, note: str = "",
                         now: Optional[float] = None) -> Optional[List[Dict[str, Any]]]:
        """冲突复审：裁定老师对（accept="teacher"）或字典对（accept="dict"）。

        - 把 entries[key]["conflicts"] 里的样本移出，归档到 self.resolved_conflicts，
          每个样本加 resolve={accept, note, ts}；
        - 同步从 self.conflict_samples 里移除该 key 的样本；
        - accept=="teacher" → status="conflict_resolved"，asks 归零（重新给提问配额，
          可重新问 / 重新蒸馏，仍受 max_asks / cooldown / budget 约束）；
        - accept=="dict"    → status 保持 "conflict"（继续隔离，不再问）。
        返回被处理的样本列表；该 key 没有冲突样本时返回 None。
        """
        if accept not in _RESOLVE_ACCEPT:
            raise ValueError(
                f"accept must be one of {_RESOLVE_ACCEPT}, got {accept!r}")
        now = time.time() if now is None else float(now)
        e = self.entries.get(key)
        if not isinstance(e, dict):
            return None
        samples = list(e.get("conflicts") or [])
        if not samples:
            return None
        moved: List[Dict[str, Any]] = []
        for s in samples:
            d = dict(s) if isinstance(s, dict) else {"sample": s}
            d.setdefault("key", key)
            d["resolve"] = {"accept": accept, "note": str(note or ""), "ts": now}
            moved.append(d)
        e["conflicts"] = []
        self.resolved_conflicts.extend(moved)
        # 从全局隔离池里移除该 key 的样本（同一对象 / 同 key 都清掉）
        popped = {id(s) for s in samples}
        self.conflict_samples = [
            s for s in self.conflict_samples
            if id(s) not in popped
            and not (isinstance(s, dict) and s.get("key") == key)
        ]
        if accept == "teacher":
            e["status"] = "conflict_resolved"
            e["asks"] = 0          # 复审裁定老师对：重新给提问配额
            e["next_review_ts"] = 0.0
        else:
            e["status"] = "conflict"
        return moved

    def mark_distilled(self, key: str, target: str, epochs: int,
                       ok: bool = True) -> Optional[Dict[str, Any]]:
        e = self.entries.get(key)
        if e is None:
            return None
        e["distill"] = {"target": target, "epochs": int(epochs), "ok": bool(ok)}
        if ok:
            e["status"] = "distilled"
        return e

    # ── 复习（记忆衰减）────────────────────────────────────
    def due_reviews(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """到点该回炉的条目（answered / distilled 且 next_review_ts 已到）。"""
        now = time.time() if now is None else float(now)
        out = []
        for e in self.entries.values():
            if e.get("status") in ("answered", "distilled"):
                t = float(e.get("next_review_ts") or 0.0)
                if t and t <= now:
                    out.append(e)
        return out

    def mark_reviewed(self, key: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """复习过一次：间隔拉长到下一档（1 → 3 → 7 → 15 天）。"""
        e = self.entries.get(key)
        if e is None:
            return None
        now = time.time() if now is None else float(now)
        st = int(e.get("review_stage", 0)) + 1
        e["review_stage"] = st
        step = _REVIEW_STEPS[min(st, len(_REVIEW_STEPS) - 1)]
        e["next_review_ts"] = now + step * self.review_unit_s
        return e

    # ── 状态 / 持久化 ──────────────────────────────────────
    def status(self) -> Dict[str, Any]:
        by_status: Dict[str, int] = {}
        for e in self.entries.values():
            s = str(e.get("status") or "?")
            by_status[s] = by_status.get(s, 0) + 1
        return {"n_entries": len(self.entries), "asked": self.asked,
                "budget": self.budget, "by_status": by_status,
                "conflict_samples": len(self.conflict_samples),
                "resolved_conflicts": len(self.resolved_conflicts)}

    def to_dict(self) -> Dict[str, Any]:
        return {"budget": self.budget, "max_per_key": self.max_per_key,
                "cooldown_s": self.cooldown_s, "asked": self.asked,
                "entries": self.entries,
                "conflict_samples": self.conflict_samples,
                "resolved_conflicts": self.resolved_conflicts}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QuestionLedger":
        data = data if isinstance(data, dict) else {}
        lg = cls(budget=data.get("budget"), max_per_key=data.get("max_per_key"),
                 cooldown_s=data.get("cooldown_s"))
        lg.asked = int(data.get("asked", 0) or 0)
        raw_entries = data.get("entries")
        lg.entries = {str(k): v for k, v in (raw_entries or {}).items()
                      if isinstance(v, dict)} if isinstance(raw_entries, dict) else {}
        lg.conflict_samples = [s for s in (data.get("conflict_samples") or [])
                               if isinstance(s, dict)]
        lg.resolved_conflicts = [s for s in (data.get("resolved_conflicts") or [])
                                 if isinstance(s, dict)]
        return lg

    # ── 落盘 ───────────────────────────────────────────────
    @staticmethod
    def default_path() -> str:
        """账本默认落盘路径：BRAIN_TEACHER_LEDGER_FILE 优先，否则 <BRAIN_CONFIG_DIR>/teacher_ledger.json。"""
        p = os.environ.get("BRAIN_TEACHER_LEDGER_FILE")
        if p:
            return p
        return os.path.join(os.environ.get("BRAIN_CONFIG_DIR", _DEFAULT_CONFIG_DIR),
                            _DEFAULT_LEDGER_NAME)

    def save(self, path: Optional[str] = None) -> str:
        """原子写落盘：<path>.tmp 写完后 os.replace 覆盖；父目录不存在则创建。"""
        path = path or self.default_path()
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=1, default=str)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
        return path

    @classmethod
    def load(cls, path: Optional[str] = None) -> "QuestionLedger":
        """读回落盘账本；文件不存在 / JSON 损坏 → 空账本（不抛异常）。"""
        path = path or cls.default_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return cls()
        if not isinstance(data, dict):
            return cls()
        try:
            return cls.from_dict(data)
        except Exception:
            return cls()
