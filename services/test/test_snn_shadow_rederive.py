"""ShadowSNNRegion.rederive_from_main 回归测试（2026-12-30）。

背景（readiness 0.4273 排查）：
  shadow 只在派生/回放训练时落盘，平时几乎不长边（edges_added=0）；主网络经
  relay 学习从 7k 边涨到 20 万条，shadow 停在 2.1 万条。12-26 chat 路由改动后
  稀疏的 shadow 驱动不了输出层 → 每次对比都是 shadow=None vs main=决策 →
  disagreement 累计 1061（865 次 null_shadow）→ teacher_aligned 塌到 0.0381。
  rederive_from_main 用当前主拓扑重建 shadow（+ 重新异质化 + 统计归零）。

覆盖：
1. 重新派生后 shadow 边数 = 主网络边数（+ 异质化最多 4 条新边）
2. 重新派生后边的 ewc / theta_ref / fire_rate_ema 归零（学生从零学）
3. 对比统计（agreement/disagreement/null_shadow_calls/null_main_calls）归零
4. 主网络存档不被改写（rederive 只读主网络）
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

from services.brain.snn import SNN
from services.brain.snn_region import ShadowSNNRegion


def _main_edges(net) -> int:
    return sum(len(c) for c in net.out_edges.values())


def test_rederive_from_main_rebuilds_shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BRAIN_SNN_BIN", raising=False)

    # 主网络：默认拓扑 + 若干条 shadow 没有的边（制造「漂移」）
    main_net = SNN.create_default()
    for i in range(8):
        main_net.connect(16 + (i % 8), 32 + (i % 4), weight=0.5 + 0.1 * i, step=1)
    main_path = tmp_path / "snn_network.json"
    main_net.save(str(main_path))
    main_edge_count = _main_edges(main_net)
    main_before = json.loads(main_path.read_text())

    shadow = ShadowSNNRegion(save_path=str(tmp_path / "snn_shadow_network.json"))
    # 人为设置旧对比统计（模拟历史累计）
    shadow._stats["agreement"] = 9
    shadow._stats["disagreement"] = 11
    shadow._stats["null_shadow_calls"] = 5
    shadow._stats["null_main_calls"] = 3

    res = shadow.rederive_from_main()

    assert res["ok"] is True
    assert main_edge_count <= res["edges"] <= main_edge_count + 4
    assert _main_edges(shadow.snn) == res["edges"]
    # 学生从零学：ewc / theta_ref / fire_rate_ema 全部归零
    assert all(_c.ewc == 0 for _conns in shadow.snn.out_edges.values() for _c in _conns.values())
    assert all(_c.theta_ref == 0 for _conns in shadow.snn.out_edges.values() for _c in _conns.values())
    assert all(_c.fire_rate_ema == 0 for _conns in shadow.snn.out_edges.values() for _c in _conns.values())
    # 对比统计归零
    for k in ("agreement", "disagreement", "null_shadow_calls", "null_main_calls"):
        assert shadow._stats[k] == 0
    # 主网络存档未被改写
    main_after = json.loads(main_path.read_text())
    assert len(main_after["edges"]) == len(main_before["edges"])
    assert main_after["edges"] == main_before["edges"]


def test_rederive_from_main_missing_main(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BRAIN_SNN_BIN", raising=False)
    shadow = ShadowSNNRegion(save_path=str(tmp_path / "snn_shadow_network.json"))
    res = shadow.rederive_from_main()
    assert res["ok"] is False
    assert "error" in res
