"""测试 coordinator 脑区预算超时降级机制。

验证：budget.time_ms 限时后，慢脑区被 asyncio.wait_for 取消，
返回 ok=False + timeout=True，不阻断其它脑区，也不贡献融合结果。
"""
import asyncio
import time

from services.brain.coordinator import RegionCoordinator, RegionResult
from services.brain.compute_budget import RegionBudget
from models.brain import NeuralSignal, CognitionResult


def _make_signal() -> NeuralSignal:
    return NeuralSignal(type="user_request", modality="text",
                        payload={"text": "测试"}, source="test", urgency=50)


def test_slow_region_times_out_and_degrades():
    """慢脑区超时后降级，不影响快脑区。"""
    coord = RegionCoordinator()

    async def slow_fn(signal, context, budget):
        await asyncio.sleep(5.0)  # 远大于预算
        return CognitionResult(reasoning_level=3, confidence=0.5,
                              decision="no_action", reasoning="late")

    async def fast_fn(signal, context, budget):
        await asyncio.sleep(0.01)
        return CognitionResult(reasoning_level=1, confidence=0.8,
                              decision="auto_approve", reasoning="quick")

    coord.register("slow", slow_fn)
    coord.register("fast", fast_fn)

    plan = {
        "slow": RegionBudget(time_ms=200, tokens=0, allowed=True),
        "fast": RegionBudget(time_ms=1000, tokens=0, allowed=True),
    }

    async def run():
        start = time.time()
        result = await coord.run(_make_signal(), {}, plan=plan)
        return result, time.time() - start

    result, elapsed = asyncio.run(run())
    results = {r["region"]: r for r in result.memory_updates.get("coordinator", {}).get("results", [])}
    # 慢脑区被超时取消
    assert results["slow"]["ok"] is False
    assert results["slow"]["timeout"] is True
    assert "timeout" in results["slow"]["error"]
    # 快脑区正常完成
    assert results["fast"]["ok"] is True
    assert results["fast"]["decision"] == "auto_approve"
    # 整体远快于慢脑区 sleep（5s），证明 wait_for 生效
    assert elapsed < 2.0


def test_fast_region_within_budget_succeeds():
    """预算内的脑区正常完成，不误判超时。"""
    coord = RegionCoordinator()

    async def quick_fn(signal, context, budget):
        await asyncio.sleep(0.05)
        return CognitionResult(reasoning_level=1, confidence=0.8,
                              decision="auto_approve", reasoning="done")

    coord.register("q", quick_fn)
    plan = {"q": RegionBudget(time_ms=2000, tokens=0, allowed=True)}

    async def run():
        return await coord.run(_make_signal(), {}, plan=plan)

    result = asyncio.run(run())
    results = {r["region"]: r for r in result.memory_updates.get("coordinator", {}).get("results", [])}
    assert results["q"]["ok"] is True
    assert results["q"]["timeout"] is False
    assert results["q"]["decision"] == "auto_approve"


def test_zero_budget_means_no_individual_limit():
    """time_ms=0 表示不设独立限时（走 coordinator 总超时）。"""
    coord = RegionCoordinator()

    async def mid_fn(signal, context, budget):
        await asyncio.sleep(0.05)
        return CognitionResult(reasoning_level=1, confidence=0.8,
                              decision="no_action", reasoning="ok")

    coord.register("m", mid_fn)
    plan = {"m": RegionBudget(time_ms=0, tokens=0, allowed=True)}

    async def run():
        return await coord.run(_make_signal(), {}, plan=plan)

    result = asyncio.run(run())
    results = {r["region"]: r for r in result.memory_updates.get("coordinator", {}).get("results", [])}
    assert results["m"]["ok"] is True
    assert results["m"]["timeout"] is False


def test_shadow_region_not_limited_by_budget():
    """shadow 后置串行观察，不受小预算限时废掉。"""
    coord = RegionCoordinator()

    async def main_fn(signal, context, budget):
        await asyncio.sleep(0.01)
        return CognitionResult(reasoning_level=1, confidence=0.8,
                              decision="auto_approve", reasoning="main")

    async def shadow_fn(signal, context, budget):
        # shadow 用远超预算的耗时（模拟观察逻辑重），不应被限时打断
        await asyncio.sleep(0.3)
        return CognitionResult(reasoning_level=2, confidence=0.6,
                              decision="no_action", reasoning="shadow")

    coord.register("main", main_fn)
    coord.register("shadow:aux", shadow_fn)
    coord._shadow_regions = {"shadow:aux"}
    plan = {
        "main": RegionBudget(time_ms=1000, tokens=0, allowed=True),
        "shadow:aux": RegionBudget(time_ms=50, tokens=0, allowed=True),  # 极小预算
    }

    async def run():
        return await coord.run(_make_signal(), {}, plan=plan)

    result = asyncio.run(run())
    results = {r["region"]: r for r in result.memory_updates.get("coordinator", {}).get("results", [])}
    assert results["shadow:aux"]["ok"] is True
    assert results["shadow:aux"]["timeout"] is False
    assert results["shadow:aux"]["decision"] == "no_action"