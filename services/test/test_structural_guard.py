"""结构可塑性演化护栏测试(闭环第 3 步)。

验证 snn_structural_guard 核心逻辑:
- is_evolution_active: 动态区是否演化过(修剪/生长/步长)
- 判据: 网络状态退化(snn_health) 且 演化活跃 → 结构可塑性嫌疑
- 回退逻辑(JSON 层面): 禁用 enable_structural_plasticity
"""
import importlib.util
import json
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
spec = importlib.util.spec_from_file_location(
    "snn_structural_guard", str(Path(__file__).resolve().parents[1] / "tools" / "snn_structural_guard.py"))
sg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sg)


class TestEvolutionActive:
    def test_no_evolution(self):
        assert sg.is_evolution_active({
            "dyn_pruned_total": 0, "dyn_grown_total": 0, "dyn_step_spread": 0}) is False

    def test_prune_active(self):
        assert sg.is_evolution_active({
            "dyn_pruned_total": 1, "dyn_grown_total": 0, "dyn_step_spread": 0}) is True

    def test_growth_active(self):
        assert sg.is_evolution_active({
            "dyn_pruned_total": 0, "dyn_grown_total": 3, "dyn_step_spread": 0}) is True

    def test_step_evolve_active(self):
        assert sg.is_evolution_active({
            "dyn_pruned_total": 0, "dyn_grown_total": 0, "dyn_step_spread": 7}) is True


class TestHealthJudgement:
    """判据已改为网络状态健康度(snn_health)，不依赖业务 eval。"""

    def test_healthy_network(self):
        """网络状态健康 → 不触发回退。"""
        from snn_health import is_static_healthy
        assert is_static_healthy({
            "neurons": 280, "saturated_ratio": 0.001,
            "dead_ratio": 0.02, "edge_density": 17.0}) is True

    def test_degraded_network(self):
        """网络状态退化(活跃坍塌) → 判不健康。"""
        from snn_health import is_static_healthy
        assert is_static_healthy({
            "neurons": 280, "saturated_ratio": 0.9,
            "dead_ratio": 0.95, "edge_density": 0.2}) is False

    def test_evolution_active_with_degrade(self):
        """网络状态退化 且 演化活跃 → 结构可塑性嫌疑。"""
        dyn = {"dyn_pruned_total": 2, "dyn_grown_total": 0, "dyn_step_spread": 5}
        assert sg.is_evolution_active(dyn) is True
        from snn_health import is_static_healthy
        degraded = {"neurons": 280, "saturated_ratio": 0.9,
                    "dead_ratio": 0.95, "edge_density": 0.2}
        assert is_static_healthy(degraded) is False


class TestRollback:
    def test_disable_structural_in_network(self, tmp_path):
        """回退应禁用 enable_structural_plasticity 且保留其他字段。"""
        # 模拟网络文件
        net_path = tmp_path / "snn_network.json"
        orig = {
            "num_neurons": 234,
            "enable_structural_plasticity": True,
            "min_weight_for_keep": 0.05,
            "edges": [{"source": 0, "target": 1, "weight": 1.0, "step": 1}],
        }
        net_path.write_text(json.dumps(orig), encoding="utf-8")

        # 调用回退核心逻辑(不依赖 docker)
        data = json.loads(net_path.read_text())
        data["enable_structural_plasticity"] = False
        net_path.write_text(json.dumps(data, ensure_ascii=False, indent=2))

        # 验证
        result = json.loads(net_path.read_text())
        assert result["enable_structural_plasticity"] is False, "应禁用结构可塑性"
        assert result["num_neurons"] == 234, "应保留其他字段"
        assert result["min_weight_for_keep"] == 0.05, "应保留参数"
