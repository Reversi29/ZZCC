# 方法论：A/B 实验为什么不可信（根因定位）

## 结论：注入路径选错，不是抑制不工作

之前四轮 A/B 实验全用 `step_with_learning(input_neurons=nids, strength=1.5)` 注入。
**这个注入路径在向量化下失效**，导致"加边无效"的假象。

## 铁证（实测）

```
注入前 _needs_sync: False   ← 上次 step 后置 False
注入后对象膜电位: [1.5, 1.5, 1.5, 1.5, 1.5]   ← 注入成功
注入后数组 _mem:   [0.0,  0.0,  0.0,  0.0,  0.0]   ← 但数组没同步
注入后 _needs_sync: False   ← 关键：未置 True
```

`SNNVectorized.step()` 开头：
```python
if getattr(self, "_needs_sync", False):
    self._sync_all()          # 对象→数组
    self._needs_sync = False
```

`_needs_sync=False` → **不同步** → `step()` 读 `_mem` 数组全 0 → **注入丢失**。

## 机制

| 注入方式 | 是否置 `_needs_sync` | 向量化下 |
|---|---|---|
| `inject_weighted` | ✓（覆写置 True） | ✓ 有效 |
| `inject_input` | ✓ | ✓ 有效 |
| `inject_pattern` | ✓ | ✓ 有效 |
| **`input_neurons` 直写** | **✗** | **✗ 失效** |

`step_with_learning` 的 `input_neurons` 路径：
```python
for nid in input_neurons:
    self.neurons[nid].membrane += strength   # 只写对象
    self.neurons[nid].gain = 1.0
# 未置 _needs_sync = True
```

## 为什么 707 恒定

**首次**注入：`_needs_sync=True`（初始），同步，707 放电。
**后续**注入：`_needs_sync=False`（step 末置 False），不同步，**0 新增**。
A/B 实验测的是第一次的 707，第二次注入全是空转。

## 生产不受影响

生产 `reason()`（snn_region.py:3983）用：
```python
self.snn.step_with_learning(
    input_neurons,          # 传入但向量化下失效
    strength,
    weights=cont_weights,          # ← 主路径，inject_weighted，有效
    sustain_weights=sustain_weights,  # ← 有效
    temporal_weights=self._merged_temporal()  # ← 有效
)
```

生产实际靠 `weights`/`sustain_weights`/`temporal_weights`（全走 `inject_weighted`，有效）。
**生产推理正常，超临界读数是真实的**。

## A/B 实验的正确注入方式

应改用 `inject_weighted`：
```python
weights = {nid: 1.5 for nid in nids}
r.snn.step_with_learning(input_neurons=[], weights=weights)
```

## 修复方向（生产代码 bug）

`step_with_learning` 的 `input_neurons` 注入后应置 `_needs_sync=True`（向量化时）。
虽然生产不走此路径，但它是真 bug——任何用 `input_neurons` 的调用方都会受影响。

```python
# snn.py:2279 附近，注入后加
if hasattr(self, "_needs_sync"):
    self._needs_sync = True
```

## 关键代码位置

| 机制 | 文件 | 行号 |
|---|---|---|
| input_neurons 注入 | snn.py | 2279-2283 |
| _needs_sync 判定 | snn_vectorized.py | step() 开头 |
| _sync_all | snn_vectorized.py | 111-114 |
| inject_weighted 覆写 | snn_vectorized.py | 124-126 |
| 生产 reason 调用 | snn_region.py | 3983 |