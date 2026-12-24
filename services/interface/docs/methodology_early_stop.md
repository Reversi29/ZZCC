# 方法论：为什么之前的 A/B 实验不可信

## 结论：抑制放电为 0 的**方法论根因**

之前的 A/B 实验用 `step_with_learning` 注入，但它有三个机制会**丢弃传播事件**，
导致"加抑制边"的效果无法被测量：

### 1. 早停机制（决定性）

```python
# snn.py:2370 附近
if fired_outputs and step >= 3:
    break
```

`fired_outputs` = 输出层（7500+）放电。**输出层一旦放电且 step≥3，立即 break**。

**后果**：抑制的出边权重是 -0.3，抑制要放电需要收到 ≥1.0 的输入（阈值）。
而 EXC→INH 的传播事件 `arrive_time = t+1`。若 EXC 在 step 2 放电、抑制在 step 3 收到输入，
step 3 若输出层也放电 → **早停触发 → break → step 4 的事件全丢弃**。

更关键：注入后第一次 `step()` 调用 `reset_learning_state()`，清 `_pending_events`。
所以**第 N 次注入的残留事件在第 N+1 次注入时被清掉**。

### 2. reset_learning_state 每次调用

```python
# step_with_learning 第 2269 行
self.reset_learning_state()
```

```python
# snn.py:1849
def reset_learning_state(self):
    for n in self.neurons: n.reset_state()
    self._pending_events.clear()          # ← 清残留传播事件
    self._inhibitory_inputs.clear()
    self._fire_history.clear()
    self._recent_fire.clear()
```

**`_pending_events` 被清**——跨注入累积的传播事件丢失。

### 3. 早停导致抑制永远不放电

时序（450 个 EXC 放电 + 450 条 EXC→INH 边）：
- step 0：注入，EXC 膜电位 1.5，输出层部分放电
- step 1-2：传播，EXC 继续放电
- step 3：输出层放电（7500+ 区） → **早停 break**
- step 4-9：**根本没跑** → 抑制在 step 4+ 收到的输入永远不发生

**抑制的放电被早停截断**。这就是"加 450 条边但 INH=0" 的方法论根因。

---

## 可信测量的正确姿势

需要同时：
1. **禁用早停**（让 10 步全部跑完）
2. **禁用探索机制**（`_explore` 会动态注册槽，阈值 99999 不放电，污染测量）
3. **单次推理**（不累积，避免 reset 清事件）
4. **固定时间步长**（`n_steps=10` 硬上限）

方法：**monkey-patch** 而非改源码。

## 修复方向

1. 探针里加 `BRAIN_NO_EARLY_STOP=1` 环境变量开关
2. 或给 `step_with_learning` 加 `allow_early_stop=False` 参数
3. 或探针里 patch `outputs` 字典为空（禁用早停）

---

## 关键代码位置

| 机制 | 文件 | 行号 |
|---|---|---|
| 早停 | snn.py | 2370 |
| reset_learning_state | snn.py | 1849 |
| step_with_learning 注入 | snn.py | 2279-2283 |
| 传播事件堆 | snn.py | `_pending_events` |
| step() 处理到达事件 | snn.py / snn_vectorized.py | step 第 1 阶段 |