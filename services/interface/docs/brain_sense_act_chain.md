# Brain 感知-动作链路：感受器 → 流输入 → 神经元机制 → 流输出 → 作用器

> 生成时间：2026-11-30 22:07 GMT+8
> 说明：SNN 认知系统完整端到端链路，从原始输入到动作执行。五环全通，生产已实证。

---

## 一、链路总览（Mermaid）

```mermaid
graph TD
    A[原始输入<br/>文本/图像/音频/事件] --> B{模态分派<br/>_STREAM_MODALITIES}
    B -->|text_stream| C1[文本通道<br/>TextPerceptionChannel]
    B -->|video_stream| C2[视觉特征<br/>MultimodalExtractor.image]
    B -->|audio_stream| C3[音频特征<br/>MultimodalExtractor.audio]
    B -->|structured_event| C4[结构化注入<br/>金额/风险/紧急度]

    C1 --> D[感知层 perceive<br/>PerceptionResult]
    C2 --> D
    C3 --> D
    C4 --> D

    D -->|features| E[认知编码层 encode<br/>CognitiveCoder]
    E -->|visual_*/audio_* 前缀还原| F[多模态 SNN 编码<br/>ModalSNNEncoder ×3]
    F --> G[对齐层融合<br/>跨模态一致 + 时序绑定]

    G --> H[主 SNN 推理<br/>step_with_learning]
    H --> I[神经元机制<br/>增殖/探索/分化/预测编码/移植]
    I --> J[决策解码 _decode_output<br/>CognitionResult]

    J --> K[coordinator 合并<br/>各脑区加权 + actions 去重]
    K --> L[ActionExecutor<br/>execute_all]
    L --> M[作用器执行<br/>flag/need_info/notify/trigger_flow]

    H -.->|流输出| N[activity_stream<br/>逐帧放电 + 共享神经元]
    N --> O[SSE /snn/stream<br/>观测层]
```

---

## 二、五环逐环节说明

### ① 感受器（感知层）— `perception.py`
- 提取原始文本 + 结构化字段注入（金额/风险/紧急度）
- 输出 `PerceptionResult`（多通道特征向量）
- 生产实测：`modality=text_stream, timestep=0.5, frames=1.0`

### ② 流输入 — `perception.py::_split_frames`
- `_STREAM_MODALITIES = {text_stream, audio_stream, video_stream}`
- 按模态拆帧：text 按标点分块、audio/video 用 frames/segments
- **静态 = 流的单帧切片**走抽帧分支
- 各模态时间步：视频 0.1s / 音频 0.03s / 文本 0.5s / 事件 1.0s

### ③ 神经元机制 — `snn_region.py` / `development.py` / `cognitive_coder.py`
| 机制 | 文件 | 作用 |
|---|---|---|
| 增殖 | `development.py::proliferate` | 压力感知自主扩建（`_proliferation_pressure`，>0.5 视为不够用，扩展区 240+） |
| 突触探索 | `development.py::explore_synapses` | 分功能区配额 + 功能链打通 |
| 分化 | `development.py::differentiate` | 自发分簇 + `som_organize`（Kohonen 事前组织拓扑） |
| 预测编码 | `cognitive_coder.py::_predictive_error` | 误差驱动注意力（新奇强/可预测弱） |
| 移植 | `cognitive_coder.py::_port_nearest_centroid` | 算法翻译成神经回路（质心=突触权重，Hopfield 联想） |
| 推理 | `snn.py::step_with_learning` | 事件驱动 + 学习 + 丰度调控 |

### ④ 流输出 — `snn.py` / `snn_region.py`
- `activity_stream`：逐时间步放电轨迹（`step_with_learning` 返回 4 元组）
- `get_shared_neurons()`：SNN 主动标记高价值神经元（share_priority）
- SSE 端点：`/snn/stream`（活动流+共享神经元+readiness+health）、`/snn/stream/activity`（帧级）
- **观测层**：展示神经活动，不直接驱动执行器（正确设计，避免每脉冲执行一次）

### ⑤ 作用器 — `action_executor.py`
- `ActionExecutor.execute_all(cognition, db)`：遍历 `cognition.actions` 执行
- 内置执行器：`flag / need_info / no_action / chat_reply / reply / send_notification / trigger_flow`
- 插件可扩展：`sdk.brain_action` 装饰器
- **生产实证**：`escalate` 返回 `{"ok": true, "escalated": true, "notified": true, "executed_at": "2026-11-30T13:43:06Z"}`（报销>5万升级审批已执行）

---

## 三、决策→作用器链路（v1/v2 双路径）

```mermaid
graph TD
    S[SNN 放电] --> D[_decode_output<br/>CognitionResult + Action]
    D --> C[coordinator 合并<br/>各脑区加权 + actions 去重]
    C --> E[execute_all]
    E --> A[ActionExecutor 执行]
```

- **v1 引擎**：`coordinator.run()` 合并各脑区 `result.actions`（含 SNN 的 `Action(type=decision)`）
- **v2 引擎**：`reasoning_v2.reason()` 调 `base.coordinator.run()`，复用 v1 合并逻辑；v2 前置感知+感受+认知编码，产出 `result.actions` 走同一 `execute_all`
- `/brain/ask` 端点：`execute_actions=true` 时调 `ae.executor.execute_all(cognition, db)`，结果写回 `brain_decision_log.action_results`

---

## 四、commit 溯源

| commit | 内容 |
|---|---|
| `078da7c` | 主动感知 Phase 1 视觉注意力扫描（SaccadePerceiver） |
| `5398acd` | 三流帧级感知器——video/audio 帧按模态提取特征 |
| `849ee34` | Phase 2 多感官并行接收——感知层→认知编码层打通 |
| `3923a25` | Phase 3 跨感官串行绑定——通感概念激活时序 |
| `21664f5` | Phase 4 并串混合——多感官并行+注意力串行聚焦 |
| `042d37f` | 预测编码回路 + bool("0") 误启根因修复 |
| `c3de5c6` | SOM 自组织映射——发育期事前组织拓扑 |
| `1ecd50f` | 移植参考质心训练接入——有监督训练同步更新参考 |
| `aaf0963` | 移植最近质心回路——膜电位读出+证据互补集成 |
| `8a65f5b` | 活动流——SNN 逐时间步放电轨迹（流输出底座） |
| `ad456e8` | 反刍回放升级——优先回放真实活动模式 |
| `a5a702e` | SNN 主动向外分享——share_priority 标记 |
| `914b8e9` | 流式 API——SSE 实时推送神经活动 |
| `cee90eb` | SNN 看板接入 SSE 实时神经活动流 |
| `17b3d23` | 压力感知增殖——SNN 神经元容量不足时自主扩建 |

---

## 五、已知边界

1. **扩展区 240+ 增殖未完全接入探索/分化**：`explore_synapses`/`differentiate` 仍硬编码 40-199，若压力触发到 240+ 需补覆盖（当前低压力未触发）。
2. **SSE 是观测层**：`activity_stream` 不直接驱动执行器（经 `_decode_output` 解码成决策才执行），这是正确设计。
3. **真实业务流量仍未接入**：观察期 28h 零流量（仅验证批次），SNN 靠内源迭代（30s）+发育（300s）保持活性。
