"""personality_probe.py — 行为倾向统计实验（性格涌现前提验证）v2

v1 发现两个信号设计缺陷：
1. exploration_rate 恒 0.1（3632 条全一样）——死字段，不反映探索行为
2. assertiveness 与 approach_tendency 相关 -0.911——强共线，同一东西的两面

v2 改用真实行为变异信号：
- novelty_seeking: 未见过 signal_type 的探索（新类型占比 * 新输入神经元占比）
- reactivity: 置信度 std + urgency 响应斜率（高紧急→escalate 的倾向）
- consistency: 同情境决策一致性（规律性）
- caution: 高紧急时仍 auto_approve/chat 的比例（谨慎回避）—— 与 reactivity 互补但非共线
- output_activation: 输出神经元激活率（行动倾向，非空决策的力度）
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from typing import Dict, List

SIGNALS = ["novelty_seeking", "reactivity", "consistency",
           "caution", "output_activation"]

DECISION_SET = {"auto_approve", "reject", "escalate", "flag",
                "no_action", "chat", "need_info", "batch_approve"}


def load_decisions(path: str) -> List[Dict]:
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        print(f"[warn] 日志不存在: {path}", file=sys.stderr)
    return out


def _safe_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def compute_traits(decisions: List[Dict], window: int = 200) -> List[Dict]:
    if not decisions:
        return []
    decisions = sorted(decisions, key=lambda d: str(d.get("timestamp", "")))

    # 全局见过的 signal_type 集合（用于新颖性：前窗未见过的算新颖）
    all_types = set()
    for d in decisions:
        all_types.add(str(d.get("signal_type", "unknown")))

    traits: List[Dict] = []
    n = len(decisions)
    seen_types_global: set = set()

    for start in range(0, n, window):
        chunk = decisions[start:start + window]
        if not chunk:
            continue

        # ── 新颖性探索：本窗新类型占比（相对全局）+ 新输入神经元占比 ──
        # 一个类型只在首次出现时算"新颖"；后续算"熟悉"
        novel_cnt = 0
        seen_in_window = set()
        for d in chunk:
            t = str(d.get("signal_type", "unknown"))
            if t not in seen_types_global:
                novel_cnt += 1
            seen_in_window.add(t)
        novelty_type = novel_cnt / len(chunk) if chunk else 0.0

        # 新输入神经元（相对该窗之前已见过的）
        seen_inp_global = set()
        for d in decisions[:start]:
            for nid in (d.get("input_neurons") or []):
                seen_inp_global.add(nid)
        new_inp = 0
        total_inp = 0
        for d in chunk:
            inps = d.get("input_neurons") or []
            total_inp += len(inps)
            for nid in inps:
                if nid not in seen_inp_global:
                    new_inp += 1
        novelty_input = (new_inp / total_inp) if total_inp else 0.0
        novelty_seeking = 0.6 * novelty_type + 0.4 * novelty_input

        # 更新全局已见（含本窗）
        for d in chunk:
            seen_types_global.add(str(d.get("signal_type", "unknown")))

        # ── 反应强度：置信度波动 + urgency 响应斜率 ──
        confs = [_safe_float(d.get("confidence"), 0.0) for d in chunk]
        conf_mean = sum(confs) / len(confs) if confs else 0.0
        conf_std = math.sqrt(sum((c - conf_mean) ** 2 for c in confs) / len(confs)) if confs else 0.0
        hi = [d for d in chunk if _safe_float(d.get("urgency"), 50) > 60]
        lo = [d for d in chunk if _safe_float(d.get("urgency"), 50) < 40]
        hi_esc = sum(1 for d in hi if d.get("decision") == "escalate") / len(hi) if hi else 0.0
        lo_esc = sum(1 for d in lo if d.get("decision") == "escalate") / len(lo) if lo else 0.0
        slope = hi_esc - lo_esc
        reactivity = 0.5 * conf_std + 0.5 * slope

        # ── 一致性：同情境决策一致性 ──
        buckets = defaultdict(list)
        for d in chunk:
            ub = "hi" if _safe_float(d.get("urgency"), 50) > 60 else (
                "lo" if _safe_float(d.get("urgency"), 50) < 40 else "mid")
            key = (str(d.get("signal_type", "unknown")), ub)
            buckets[key].append(d.get("decision"))
        if buckets:
            consist = 0.0
            cnt_buckets = 0
            for key, ds in buckets.items():
                if len(ds) < 2:
                    continue
                cnt = defaultdict(int)
                for dd in ds:
                    cnt[dd] += 1
                majority = max(cnt.values())
                consist += majority / len(ds)
                cnt_buckets += 1
            consistency = consist / cnt_buckets if cnt_buckets else 0.0
        else:
            consistency = 0.0

        # ── 谨慎：高紧急时仍温和决策（auto_approve/chat）占比 ──
        # 与 reactivity 互补但独立：reactivity 看 escalate 斜率，caution 看高紧急时温和占比
        hi_mild = [d for d in hi if d.get("decision") in ("auto_approve", "chat")]
        caution = (len(hi_mild) / len(hi)) if hi else 0.5  # 无高紧急默认中性

        # ── 输出激活：非空决策占比 * 平均置信度（行动力度） ──
        valid = [d for d in chunk if d.get("decision")]
        assert_ratio = (len(valid) / len(chunk)) if chunk else 0.0
        avg_conf = conf_mean if confs else 0.0
        output_activation = assert_ratio * (0.5 + 0.5 * avg_conf)

        traits.append({
            "window": start // window,
            "novelty_seeking": round(novelty_seeking, 4),
            "reactivity": round(reactivity, 4),
            "consistency": round(consistency, 4),
            "caution": round(caution, 4),
            "output_activation": round(output_activation, 4),
            "n": len(chunk),
        })
    return traits


def correlation_matrix(traits: List[Dict]) -> Dict[str, Dict[str, float]]:
    cols = {s: [t[s] for t in traits] for s in SIGNALS}
    mat = {}
    for a in SIGNALS:
        mat[a] = {}
        for b in SIGNALS:
            if a == b:
                mat[a][b] = 1.0
                continue
            xs, ys = cols[a], cols[b]
            n = len(xs)
            if n < 2:
                mat[a][b] = 0.0
                continue
            mx, my = sum(xs) / n, sum(ys) / n
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (n - 1)
            sx = math.sqrt(sum((x - mx) ** 2 for x in xs) / (n - 1)) or 1e-9
            sy = math.sqrt(sum((y - my) ** 2 for y in ys) / (n - 1)) or 1e-9
            mat[a][b] = round(cov / (sx * sy), 4)
    return mat


def eigenvalue_analysis(mat: Dict[str, Dict[str, float]]) -> List[float]:
    n = len(SIGNALS)
    a = [[mat[x][y] for y in SIGNALS] for x in SIGNALS]
    max_iter = 100
    for _ in range(max_iter):
        p, q = 0, 1
        max_off = 0.0
        for i in range(n):
            for j in range(i + 1, n):
                if abs(a[i][j]) > max_off:
                    max_off = abs(a[i][j])
                    p, q = i, j
        if max_off < 1e-9:
            break
        if a[p][p] == a[q][q]:
            theta = math.pi / 4
        else:
            theta = 0.5 * math.atan2(2 * a[p][q], a[q][q] - a[p][p])
        c, s = math.cos(theta), math.sin(theta)
        for k in range(n):
            if k != p and k != q:
                akp, akq = a[k][p], a[k][q]
                a[k][p] = a[p][k] = c * akp - s * akq
                a[k][q] = a[q][k] = s * akp + c * akq
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        a[p][p] = c * c * app - 2 * s * c * apq + s * s * aqq
        a[q][q] = s * s * app + 2 * s * c * apq + c * c * aqq
        a[p][q] = a[q][p] = 0.0
    return sorted([round(a[i][i], 4) for i in range(n)], reverse=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="/app/config_data/snn_network_decision_log.jsonl")
    ap.add_argument("--window", type=int, default=200)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    decisions = load_decisions(args.path)
    if not decisions:
        print("无决策数据")
        return

    print(f"决策总数: {len(decisions)}")
    traits = compute_traits(decisions, window=args.window)
    print(f"时间窗数 (window={args.window}): {len(traits)}")
    print()

    print("=== 全局行为倾向均值 ===")
    for s in SIGNALS:
        vals = [t[s] for t in traits]
        mean = sum(vals) / len(vals) if vals else 0.0
        std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals)) if vals else 0.0
        print(f"  {s:20s} mean={mean:.4f} std={std:.4f}")
    print()

    mat = correlation_matrix(traits)
    print("=== 相关矩阵 ===")
    print("  " + "".join(f"{s[:9]:>11s}" for s in SIGNALS))
    for a in SIGNALS:
        row = "  " + "".join(f"{mat[a][b]:>11.3f}" for b in SIGNALS)
        print(f"{a[:9]:>11s}{row[2:]}")
    print()

    eig = eigenvalue_analysis(mat)
    print("=== 特征值（判断可解释因子数）===")
    for i, e in enumerate(eig):
        print(f"  λ{i+1} = {e:.4f}  (解释 {e/len(SIGNALS)*100:.1f}%)")
    print()

    if args.debug:
        print("=== 时间序列（前 12 窗）===")
        for t in traits[:12]:
            print(f"  win{t['window']:3d}: " +
                  " ".join(f"{s}={t[s]:.3f}" for s in SIGNALS))


if __name__ == "__main__":
    main()
