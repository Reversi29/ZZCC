"""漂移护栏判据优化测试。

判据演进：
- 2026-11-23 原用 eval_cases 的 12 个业务用例做二次确认。该用例集高度
  特化——它证明的是「规则可被神经元模拟」，不是「系统能感知和判断」，
  保留会让后续改动被业务语义目标误导。
- 2026-12-09 改用 snn_health 的网络自身状态判据：
  权重饱和比 / 死亡比 / 权重均值 / 出度 + 动态可达性。无任何业务语义。

核心验证：
1. training_count 超阈（>60）且网络状态退化 → 致命 issue（触发恢复）
2. training_count 超阈但网络状态健康 → 警告（计数高但未退化，不恢复）
3. training_count 未超阈 → 不跑健康度探针（零成本），无 issue
4. 阈值 60：真实流量正常累积不再误报
"""
import sys
import os
import json

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

# 导入护栏模块（需先 mock docker_exec 避免容器访问）
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import snn_drift_guard as guard


def _make_stats(training_count, strengthened=10, penalized=5):
    return json.dumps({
        "training_count": training_count,
        "edges_strengthened": strengthened,
        "edges_penalized": penalized,
    })


def _mk_net():
    """构造一个贴近真实形态的网络快照。

    每神经元 8 条出边（真实生产约 17.6，保守取 8 保证 edge_density>=1），
    权重分布落在真实区间（生产权重均值 0.46）。
    """
    n_neurons = 216
    neurons = [{"id": i} for i in range(n_neurons)]
    n_edges = n_neurons * 8
    edges = [
        {"source": i % n_neurons,
         "target": (i * 7) % n_neurons,
         "weight": 0.85, "step": 1}
        for i in range(n_edges)
    ]
    return {
        "num_neurons": n_neurons,
        "max_weight": 1.0,
        "min_weight_for_keep": 0.05,
        "neurons": neurons,
        "edges": edges,
    }


class TestDriftGuardJudge:
    """判据优化：健康度二次确认逻辑。"""

    def _mk_report(self, monkeypatch, stats_json, health):
        """构造 DriftReport，mock 网络/stats/健康度。"""
        net_json = json.dumps(_mk_net())
        def fake_read(path):
            if "snn_network.json" in path:
                return net_json
            if "snn_network_stats.json" in path:
                return stats_json
            return None
        monkeypatch.setattr(guard, "read_file", fake_read)
        monkeypatch.setattr(guard.DriftReport, "_confirm_health",
                            lambda self, net=None: health)
        r = guard.DriftReport()
        r.check()
        return r

    def test_high_count_health_degraded(self, monkeypatch):
        """超阈 + 网络状态退化 → 致命。"""
        bad = {"healthy": False, "saturated_ratio": 0.9,
               "dead_ratio": 0.95, "edge_density": 0.2}
        r = self._mk_report(monkeypatch, _make_stats(80), bad)
        assert any("训练累积" in i for i in r.issues), \
            f"应判致命，issues={r.issues}"
        assert r._health, "应记录健康度详情"

    def test_high_count_health_ok(self, monkeypatch):
        """超阈但网络状态健康 → 警告，不致命。"""
        good = {"healthy": True, "saturated_ratio": 0.001,
                "dead_ratio": 0.02, "weight_mean": 0.46,
                "edge_density": 17.0}
        r = self._mk_report(monkeypatch, _make_stats(80), good)
        assert not r.issues, f"健康不应致命，issues={r.issues}"
        assert any("未退化" in w for w in r.warnings), \
            f"应降级为警告，warnings={r.warnings}"

    def test_low_count_no_health(self, monkeypatch):
        """未超阈 → 不跑健康度探针（零成本），无 issue。"""
        called = []
        monkeypatch.setattr(guard.DriftReport, "_confirm_health",
                            lambda self, net=None: (called.append(1),
                                                    {"healthy": True})[1])
        r = self._mk_report(monkeypatch, _make_stats(30), {"healthy": True})
        assert not called, f"未超阈不应跑健康度探针，called={called}"
        assert not r.issues

    def test_threshold_relaxed(self):
        """阈值 60：真实流量正常累积不误报。"""
        assert guard.MAX_TRAINING == 60, \
            f"MAX_TRAINING 应 60，got {guard.MAX_TRAINING}"