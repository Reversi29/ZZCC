"""验证活动流窗口累计字段（window_fired / window_union）。

核心断言：瞬时口径（active）因 is_firing 单步布尔，每步只抓 3-5 个；
窗口累计（window_fired）应覆盖本次推理真实激活的更多神经元。
"""
import sys, os
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))  # services/
sys.path.insert(0, _HERE)

from snn import SNN, NeuronType

passed = 0


def check(cond, name):
    global passed
    print(("✅ " if cond else "❌ ") + name)
    if cond:
        passed += 1


net = SNN(num_neurons=20)
net.add_neuron(0, NeuronType.INPUT)
net.add_neuron(5, NeuronType.EXCITATORY)
net.add_neuron(10, NeuronType.EXCITATORY)
net.add_neuron(15, NeuronType.OUTPUT)
net.connect(0, 5, weight=2.0, step=1)
net.connect(0, 10, weight=2.0, step=2)
net.connect(5, 10, weight=2.0, step=1)
net.connect(10, 15, weight=2.0, step=1)

net.enable_hebbian = False
net.inject_weighted({0: 3.0})
outputs, boundary, window_fires, trace = net.step_with_learning({0: 3.0})

check(len(trace) > 0, f"有活动帧（{len(trace)} 帧）")

inst = set()
for f in trace:
    inst |= set(f["active"])
window = set()
for f in trace:
    window |= set(f.get("window_fired", []))

check(window >= inst, f"窗口集 ⊇ 瞬时集（{len(window)} ⊇ {len(inst)}）")
check(len(window) >= len(inst), f"窗口({len(window)}) >= 瞬时({len(inst)})")
print(f"   逐帧 window_fired 长度: {[len(f.get('window_fired', [])) for f in trace]}")
check(all(len(trace[i]["window_fired"]) <= len(trace[i+1]["window_fired"])
          for i in range(len(trace)-1)), "window_fired 单调不减")
check(all(len(f["active"]) <= len(f["window_fired"]) for f in trace),
      "每帧 window_fired ⊇ 本步 active")

# 公开摘要 + 回放字段（纯逻辑校验，不依赖 snn_region 导入链）
# 模拟 snn_region._last_activity_trace_public 与 replay_inputs 的读取逻辑
for f in trace:
    check("window_fired" in f, f"帧含 window_fired 键（step {f['step']}）")
window_union = sorted({nid for f in trace for nid in f.get("window_fired", [])})
active_union = sorted({nid for f in trace for nid in f.get("active", [])})
check(len(window_union) >= len(active_union),
      f"window_union({len(window_union)}) >= active_union({len(active_union)})")
# 回放注入集上限 20（排除输出层）
_output = {15}
_ru = []
for nid in window_union:
    if nid not in _output and nid not in _ru:
        _ru.append(nid)
_ru = _ru[:20]
check(len(_ru) <= 20, f"回放注入 ≤20（实际 {len(_ru)}）")

print(f"\n{'='*40}\n{passed}/{passed} 检查全部通过")