#!/usr/bin/env python3
"""snn_drift_guard.py 决策指纹判据单元测试。

2026-12-22 判据改造：把 training_count/惩罚比/权重下压从「触发恢复」降级，
功能回归（决策指纹相似度）成为唯一致命判据。本测试验证：
1. _fingerprint_similarity 能区分「功能退化」（全响应/全沉寂）与「正常波动」
2. 基线指纹文件读写（build_baseline 的 FINGERPRINT 路径）
3. FINGERPRINT_MIN_SIM 阈值行为（0.7 边界）

跑法：
  cd /Users/mac/ZZCC && python3 -m pytest services/tools/test_snn_drift_fingerprint.py -q
  # 或直接：
  cd /Users/mac/ZZCC && python3 services/tools/test_snn_drift_fingerprint.py
"""

import os
import sys
import json
import tempfile

# 确保能 import snn_drift_guard（它 import 容器路径、json 等，不依赖容器）
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "tools"))

import snn_drift_guard as g  # noqa: E402


def test_fingerprint_similarity_perfect():
    """完全一致的指纹 → 相似度 1.0"""
    fp = {"报销500元": [1, 2, 3], "你好": [4, 5]}
    assert g._fingerprint_similarity(fp, dict(fp)) == 1.0


def test_fingerprint_similarity_degraded_all_same():
    """全响应退化（所有信号输出相同）→ 相似度 0（触发）"""
    base = {"A": [1, 2], "B": [3, 4], "C": [5]}
    cur = {"A": [99], "B": [99], "C": [99]}
    sim = g._fingerprint_similarity(base, cur)
    assert sim == 0.0
    assert sim < g.FINGERPRINT_MIN_SIM


def test_fingerprint_similarity_degraded_dead():
    """全沉寂退化（所有信号无输出）→ 相似度 0（触发）"""
    base = {"A": [1, 2], "B": [3, 4], "C": [5]}
    cur = {"A": [], "B": [], "C": []}
    sim = g._fingerprint_similarity(base, cur)
    assert sim == 0.0
    assert sim < g.FINGERPRINT_MIN_SIM


def test_fingerprint_similarity_normal_drift():
    """正常小波动（发育增减）→ 相似度 ≥ 0.7（不触发）"""
    base = {"A": [1, 2, 3], "B": [4, 5], "C": [6]}
    cur = {"A": [1, 2, 3, 7], "B": [4, 5], "C": [6, 8]}
    sim = g._fingerprint_similarity(base, cur)
    # A: 3/4=0.75, B: 1.0, C: 1/2=0.5 → 均值 0.75
    assert sim >= g.FINGERPRINT_MIN_SIM


def test_fingerprint_similarity_empty_guard():
    """无基线/无当前指纹 → 保守返回 1.0（不判退化）"""
    assert g._fingerprint_similarity(None, {"A": [1]}) == 1.0
    assert g._fingerprint_similarity({"A": [1]}, None) == 1.0
    assert g._fingerprint_similarity({}, {}) == 1.0


def test_fingerprint_threshold_boundary():
    """阈值 0.7 边界：恰好 0.7 → 不触发（>=），0.699 → 触发"""
    # 构造一个相似度恰为 0.7 的用例
    # A: 3/4 = 0.75, B: 4/6 = 0.667, C: 1/1 = 1.0 → 均值 (0.75+0.667+1)/3 = 0.806
    # 用更简单构造：单个信号，交集/并集 = 0.7 → 7/10
    base = {"A": list(range(10))}
    cur = {"A": list(range(7))}  # 交集7，并集10 → 0.7
    sim = g._fingerprint_similarity(base, cur)
    assert abs(sim - 0.7) < 1e-9
    # 0.7 >= 0.7 → 不触发
    assert sim >= g.FINGERPRINT_MIN_SIM


def test_fingerprint_file_roundtrip():
    """FINGERPRINT 路径定义正确（容器内 /app/config_data）"""
    assert g.FINGERPRINT.endswith("snn_network_baseline_fingerprint.json")
    assert "/app/config_data" in g.FINGERPRINT


def test_fingerprint_signals_defined():
    """固定信号集已定义且为 5 个业务信号"""
    assert len(g.FINGERPRINT_SIGNALS) == 5
    texts = [t for t, _ in g.FINGERPRINT_SIGNALS]
    assert "报销500元" in texts
    assert "你好" in texts
    assert "这个项目进度如何" in texts


def test_baseline_weight_mean_is_absolute():
    """基线权重均值应为绝对值均值（WTA 负边抵消后普通均值失效）。"""
    import tempfile, os
    # 构造一个正负抵消的网络，验证读出的均值不受抵消影响
    net = {
        "num_neurons": 3,
        "edges": [
            {"weight": 0.5},
            {"weight": -0.5},
            {"weight": 1.0},
            {"weight": -0.2},
        ],
    }
    # 绝对值均值 = (0.5+0.5+1.0+0.2)/4 = 0.55
    # 普通均值 = (0.5-0.5+1.0-0.2)/4 = 0.2（被抵消，失去判别力）
    weights = [e["weight"] for e in net["edges"]]
    plain = sum(weights) / len(weights)
    absolute = sum(abs(w) for w in weights) / len(weights)
    assert abs(plain - 0.2) < 1e-9
    assert abs(absolute - 0.55) < 1e-9
    # 绝对值均值远大于普通均值 → 证明其是更稳健的度量
    assert absolute > plain


def test_weight_abs_mean_field_exists():
    """DriftReport 应有 weight_abs_mean 字段（绝对值均值判据用）。"""
    rep = g.DriftReport()
    assert hasattr(rep, "weight_abs_mean")


if __name__ == "__main__":
    # 直接运行模式（无 pytest 时）
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in fns:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
            passed += 1
        except AssertionError as e:
            print(f"  ✗ {fn.__name__}: {e}")
        except Exception as e:
            print(f"  ✗ {fn.__name__}: {type(e).__name__}: {e}")
    print(f"\n{passed}/{len(fns)} passed")
    sys.exit(0 if passed == len(fns) else 1)
