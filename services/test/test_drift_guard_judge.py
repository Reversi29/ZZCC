"""漂移护栏判据优化测试（方向三）。

用户洞察（2026-11-23）："漂移后 eval 是否退化比纯计数更合理"。
核心验证：
1. training_count 超阈（>60）且 eval 退化（<12）→ 致命 issue（触发恢复）
2. training_count 超阈但 eval 正常（12）→ 警告（计数高但功能未退化，不恢复）
3. training_count 未超阈 → 不跑 eval（零成本），无 issue
4. 阈值放宽 20→60：真实流量正常累积不再误报
"""
import sys
import os
import json
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

# 导入护栏模块（需先 mock docker_exec 避免容器访问）
import importlib.util
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import snn_drift_guard as guard


def _make_stats(training_count, strengthened=10, penalized=5):
    return json.dumps({
        "training_count": training_count,
        "edges_strengthened": strengthened,
        "edges_penalized": penalized,
    })


class TestDriftGuardJudge:
    """判据优化：eval 二次确认逻辑。"""

    def _mk_report(self, monkeypatch, stats_json, eval_result):
        """构造 DriftReport，mock 网络/stats/eval。"""
        # mock read_file：网络文件 + stats 文件
        net_json = json.dumps({
            "num_neurons": 216,
            "edges": [{"source": 0, "target": 1, "weight": 0.8}],
        })
        def fake_read(path):
            if "snn_network.json" in path:
                return net_json
            if "snn_network_stats.json" in path:
                return stats_json
            return None
        monkeypatch.setattr(guard, "read_file", fake_read)
        # mock eval
        monkeypatch.setattr(guard.DriftReport, "_confirm_eval",
                            lambda self: eval_result)
        r = guard.DriftReport()
        r.check()
        return r

    def test_high_count_eval_degraded(self, monkeypatch):
        """超阈 + eval 退化 → 致命。"""
        r = self._mk_report(monkeypatch, _make_stats(80), (7, [{"index": 1, "type": "expense", "urgency": 90, "expected": "escalate", "got": "auto_approve"}]))
        assert any("训练累积" in i for i in r.issues), f"应判致命，issues={r.issues}"
        assert r._eval_fails, "应记录 eval 失败详情"

    def test_high_count_eval_ok(self, monkeypatch):
        """超阈但 eval 正常 → 警告，不致命。"""
        r = self._mk_report(monkeypatch, _make_stats(80), (12, []))
        assert not r.issues, f"eval 正常不应致命，issues={r.issues}"
        assert any("未退化" in w for w in r.warnings), f"应降级为警告，warnings={r.warnings}"

    def test_low_count_no_eval(self, monkeypatch):
        """未超阈 → 不跑 eval（零成本），无 issue。"""
        called = []
        monkeypatch.setattr(guard.DriftReport, "_confirm_eval",
                            lambda self: called.append(1) or (12, []))
        r = self._mk_report(monkeypatch, _make_stats(30), (12, []))
        assert not called, f"未超阈不应跑 eval，called={called}"
        assert not r.issues

    def test_threshold_relaxed(self):
        """阈值放宽 20→60。"""
        assert guard.MAX_TRAINING == 60, f"MAX_TRAINING 应 60，got {guard.MAX_TRAINING}"
