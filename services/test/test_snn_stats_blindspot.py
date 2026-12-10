"""SNN 统计盲区修复测试（2026-12-10）。

验证两个统计字段不再误报：
1. ewc_protected_edges：此前硬编码 0，实际 EWC 边已由
   consolidate_lexeme_connections 固化（数千条）。status() 应动态填充真实值。
2. reasoning_stats.snn_hits：此前只初始化从不递增，snn_region_fn 做出
   有效决策（result.result 非 None）时应递增命中计数。
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest


@pytest.fixture
def isolated_env(tmp_path):
    os.environ["BRAIN_CONFIG_DIR"] = str(tmp_path)
    yield tmp_path
    os.environ.pop("BRAIN_CONFIG_DIR", None)


@pytest.fixture
def region(isolated_env):
    from services.brain.snn_region import SNNRegion
    r = SNNRegion(save_path=os.path.join(isolated_env, "snn_network.json"))
    return r


class TestEwcProtectedEdgesStat:
    def test_status_reflects_real_ewc_edges(self, region):
        """status() 的 ewc_protected_edges 应反映真实 EWC 边数（非硬编码 0）。"""
        st = region.status()
        assert "stats" in st
        assert "ewc_protected_edges" in st["stats"]
        # 真实 EWC 边数来自 _ewc_importance
        n_ewc = len(getattr(region.snn, "_ewc_importance", {}))
        assert st["stats"]["ewc_protected_edges"] == n_ewc
        # 即使网络刚创建，也应等于当前 EWC 边数（可能为 0 或已固化）

    def test_status_updates_dynamically(self, region):
        """重复调用 status() 应保持与真实 EWC 数一致（动态同步）。"""
        s1 = region.status()["stats"]["ewc_protected_edges"]
        s2 = region.status()["stats"]["ewc_protected_edges"]
        n_ewc = len(getattr(region.snn, "_ewc_importance", {}))
        assert s1 == n_ewc
        assert s2 == n_ewc


class TestReasoningSnnHitsStat:
    def test_snn_hits_increments_on_decision(self, monkeypatch):
        """reasoning engine 的 snn_region_fn 在 SNN 做出决策时递增 snn_hits。

        确定性验证：mock snn_mod.snn_region.reason 返回一个有效 RegionResult
        （result 非 None），调用 coordinator 的 SNN 脑区函数后 snn_hits 应 +1。
        此前 snn_hits 只初始化从不递增，永远显示 0。
        """
        import asyncio
        from services.brain import snn_region as snn_mod
        from services.brain.coordinator import RegionResult
        from services.brain.reasoning import ReasoningEngine
        from models.brain import CognitionResult, NeuralSignal

        # 构造一个有效的 CognitionResult（SNN 做出决策）
        cr = CognitionResult(
            decision="chat", confidence=0.9, reasoning_level=1,
            reasoning="[snn] 你好", actions=[],
        )

        async def fake_reason(signal, context, budget=None):
            return RegionResult(region="snn", ok=True, result=cr)

        # mock 掉全局 snn_region.reason，使 coordinator 的 SNN 脑区返回有效决策
        monkeypatch.setattr(snn_mod.snn_region, "reason", fake_reason)

        engine = ReasoningEngine()
        before = engine.stats()["snn_hits"]
        before_calls = engine.stats()["snn_calls"]

        signal = NeuralSignal(
            type="user_request", modality="text",
            payload={"text": "你好", "question": "你好"},
            source="test", urgency=30,
        )

        async def run():
            try:
                await engine.reason(signal, [], None)
            except Exception:
                pass

        asyncio.run(run())

        after = engine.stats()["snn_hits"]
        after_calls = engine.stats()["snn_calls"]
        assert after_calls > before_calls, "snn_calls 应递增"
        assert after > before, f"snn_hits 应递增: before={before}, after={after}"
