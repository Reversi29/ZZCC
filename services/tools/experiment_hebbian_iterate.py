"""实验: 在 snn_iterate 中启用 Hebbian 后, 网络状态是否退化

用 snn_health 静态判据（权重饱和比/死亡比/出度）而非业务 eval。

结论决定第三组(hebbian_readiness_annealing)的实现范围。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "interface")))
os.environ["BRAIN_CONFIG_DIR"] = tempfile.mkdtemp()

import importlib.util

spec = importlib.util.spec_from_file_location("snn_health", "tools/snn_health.py")
ec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ec)

from services.brain.snn_region import SNNRegion

PROD = "/tmp/prod_eval_adaptive.json"


def _edge_count(net):
    return sum(len(v) for v in net.out_edges.values())


def health_of(region):
    h = ec.static_health(region.snn.to_dict())
    return h


def make_region():
    r = SNNRegion(save_path=os.path.join(tempfile.mkdtemp(), "t.json"))
    r.snn.concept_freeze_start = 220
    return r


def run_experiments():
    from services.brain.snn import SNN

    cases = [
        ("基线(无迭代,hebbian=False)", 0, False),
        ("迭代20次 hebbian=False", 20, False),
        ("迭代20次 hebbian=True", 20, True),
        ("迭代50次 hebbian=True", 50, True),
        ("迭代100次 hebbian=True", 100, True),
        ("迭代200次 hebbian=True", 200, True),
    ]

    print(f"{'实验':<34}{'死亡比':>8}{'出度':>10}{'总放电':>10}")
    print("-" * 62)
    for name, n_iter, hebbian in cases:
        r = make_region()
        r.snn = SNN.load(PROD)
        base_edges = _edge_count(r.snn)
        # 直接调用底层: 模拟 snn_iterate 的放电, 但可控 hebbian
        import random

        random.seed(42)
        for _ in range(n_iter):
            r.snn.enable_hebbian = hebbian
            r.snn.enable_structural_plasticity = False
            outs, _, _ = r.snn.step_with_learning(
                [202], 1.5
            )  # 内源弱脉冲(同 snn_iterate)
        post_edges = _edge_count(r.snn)
        h = health_of(r)
        fires = r.snn.stats()["total_fires"]
        healthy = ec.is_static_healthy(h)
        flag = "" if healthy else "  ← 状态退化"
        print(
            f"{name:<34}"
            f"{h.get('dead_ratio', 0):>8}"
            f"{h.get('edge_density', 0):>10}{fires:>10}"
            f"  (边{base_edges}→{post_edges}){flag}"
        )


if __name__ == "__main__":
    run_experiments()