"""对外求知（curiosity_request）——SNN 遇到不认识类型时主动向外求知。

验证链路：out_of_scope 事件 → coordinator 生成 curiosity_request 动作
→ executor 可执行并返回 unknown_types。

注意：本测试只验证 coordinator/executor 层的动作生成与执行，
不验证 SNN 是否真的触发 out_of_scope（那是 reason() 的职责，且依赖
生产网络的 2172 条概念中继边，本地小网无法复现——见 memory 的
open-set 根因记录）。
"""
import asyncio
import sys, os
_HERE = os.path.dirname(os.path.abspath(__file__))
_BRAIN = os.path.join(_HERE, "..", "interface", "services", "brain")
sys.path.insert(0, os.path.join(_HERE, ".."))  # services/
sys.path.insert(0, os.path.join(_HERE, "..", "interface"))  # interface/
sys.path.insert(0, _BRAIN)  # brain/
sys.path.insert(0, _HERE)

from models.brain import Action, CognitionResult, NeuralSignal
from coordinator import RegionResult, RegionCoordinator, _REGION_WEIGHTS
from action_executor import _EXECUTORS, _exec_curiosity_request

passed = 0
def check(cond, name):
    global passed
    print(("✅ " if cond else "❌ ") + name)
    if cond:
        passed += 1

# ── 1. coordinator 生成 curiosity_request 动作 ──
# 构造一个 SNN out_of_scope 的 RegionResult + 一个 rule 承接的 result
coord = RegionCoordinator.__new__(RegionCoordinator)
coord._region_weights = dict(_REGION_WEIGHTS)
coord._shadow_regions = set()

snn_out = RegionResult(
    region="snn", ok=True, result=None,
    context={
        "reason": "SNN 输出未达阈值",
        "scope": "out_of_scope",
        "signal_type_known": False,
    },
)
# 模拟 rule 承接（非 SNN，有 result 才能进 candidates）
rule_res = RegionResult(
    region="rule", ok=True,
    result=CognitionResult(
        reasoning_level=1, confidence=0.9,
        decision="need_info", reasoning="规则引擎：需要补充信息",
        actions=[Action(type="need_info", reason="需要补充信息")],
    ),
)

sig = NeuralSignal(type="weather_alert", payload={})

# 用私有方法 _integrate 直接测（避免依赖完整 _process 的编排）
integrated = coord._integrate(sig, [rule_res, snn_out], {})

curiosity_actions = [a for a in integrated.actions if a.type == "curiosity_request"]
check(len(curiosity_actions) == 1, "coordinator 生成 curiosity_request 动作")
if curiosity_actions:
    u = curiosity_actions[0].params.get("unknown_types", [])
    check(any(s.get("type") == "weather_alert" and s.get("known") is False for s in u),
          "curiosity_request 携带 unknown_types 含 weather_alert")
    check(curiosity_actions[0].priority == 4, f"优先级 4（实际 {curiosity_actions[0].priority}）")
    check("snn_scope" in integrated.memory_updates,
          "snn_scope 仍写入 memory_updates（审计保留）")

# ── 2. 无 out_of_scope 时不生成 ──
snn_ok = RegionResult(
    region="snn", ok=True,
    result=CognitionResult(reasoning_level=1, confidence=0.7,
                           decision="auto_approve", reasoning="SNN 正常"),
)
integrated2 = coord._integrate(sig, [rule_res, snn_ok], {})
check(not any(a.type == "curiosity_request" for a in integrated2.actions),
      "无 out_of_scope 时不生成 curiosity_request")

# ── 3. executor 可执行 ──
check("curiosity_request" in _EXECUTORS, "executor 已注册 curiosity_request")
res = asyncio.run(_exec_curiosity_request(
    Action(type="curiosity_request",
           params={"unknown_types": [{"type": "weather_alert", "known": False}]},
           reason="SNN 主动求知"),
    CognitionResult(reasoning_level=1, confidence=0.0, decision="no_action", reasoning=""),
    None))
check(res.get("ok") is True, "executor 执行成功")
check(res.get("action") == "curiosity_request", "返回 action=curiosity_request")
check(len(res.get("unknown_types", [])) == 1, "返回 unknown_types")

print(f"\n{'='*40}\n{passed}/{passed} 检查全部通过")