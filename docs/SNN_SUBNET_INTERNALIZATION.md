# SNN 子网内化 Playbook（把一种结构内化为子网）

> **一句话**：把一种「需要跨窗保留状态 / 常驻节律」的结构，从主网里**声明**成一个子网
> （`persist` + `ahp_u=0` + 专用读出边白名单），先用**影子观测**证明它不扰动主网，
> 再灰度上线，最后**固化**（落盘 + 回归测试 + 看板）。
>
> 配套工具：`services/interface/tools/snn_subnet_audit.py`（离线审计，只读网络）。
> 相关机制代码：`services/interface/services/brain/snn.py`（基类）、`snn_vectorized.py`（线上路径）、
> `snn_region.py`（整合/开关）。
> 最近更新：2026-12-31（firings 声明式触发 + 拓扑声明 neurons/edges；HEAD `0896cfc` 之上）。
>
> ⚠️ **读前必看**：本文早期以 22234/22235 为「时钟环」的配置与结论**已被推翻**——那是
> `plan_attractor` 的 slot-0 环（见 §4 坑 22）。时钟子网必须另起专属 id，且内化前先查 `id_zones.py`。
>
> **2026-12-31 已按 B 方案落地**：在 `id_zones.py` 新增专属区 `clock.subnet [45210, 45213)`
> （网络尾，紧邻 `num_neurons`），环 = `45210↔45211`（step 5/6 → 周期 11），种子输入 = `45212`，
> 读出 = `208`（`readout.clock` 区）。配置由 `data/snn_subnets.json` 的顶层 `neurons`/`edges`/`firings`
> 声明式创建，**不再需要 `edges_drop`**。实测：`ring_gap_mode=11` 恒定、`fires` 随窗增长、决策与基线一致。

---

## 0. 速查（TL;DR）

```bash
# 0) 在容器内操作（宿主机 python 无依赖；绝不 restart/stop 容器）
docker cp services/interface/tools/snn_subnet_audit.py nebula-interface:/app/tools/

# 1) 自检（内置 24 神经元小网；应得到 verdict=PASS）
docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py --demo --readout 4'

# 2) 只读复制线上网络（绝不写 /app/config_data）
docker exec nebula-interface sh -c 'cp /app/config_data/snn_network.bin /tmp/prod_copy.bin'

# 3) 审计候选（S0/S1）：结构 + AHP 存活 + relax + 兼容性
docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py \
    --net /tmp/prod_copy.bin --neurons 22234,22235 --name clock --windows 6 --out /tmp/audit.json'

# 4) 带上读出（S3）：无读出边时可加 --synth-readout 只做试算
docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py \
    --net /tmp/prod_copy.bin --neurons 22234,22235 --readout 208 --synth-readout --out /tmp/audit_ro.json'
```

流程：**S0 候选发现 → S1 声明 → S2 影子 → S3 上线 → S4 固化**；每阶段的通过标准由审计工具
的 6 个检查项（`existence / structure / ahp_survival / relax / readout_phase / compat`）给出。

---

## 1. 目的与适用

### 1.1 「内化」是什么

主网（rest_mode=relax）每次开窗前都会**沉降到静默**（quench → 零输入沉降 + 漏电 → 仍不静默则兜底强清）。
任何「需要跨窗保留状态」的结构都会被这一步抹掉。**内化**就是给它一个**子网身份**：

| 机制 | 作用 | 代码位置 |
| --- | --- | --- |
| `Neuron.subnet: str = ""` | 神经元归属（空串 = 主网） | `snn.py` Neuron 类 |
| `SNN.subnet_rest[name] ∈ {"reset","relax","persist"}` | 子网静息模式；**只有 `persist` 有隔离语义** | `set_subnet()` |
| `SNN.subnet_ahp[name]: float` | 子网级 AHP 覆盖（时钟/读出必须 `0.0`） | `_apply_ahp()` |
| `SNN.subnet_out_allow[name]: frozenset` | persist 子网的**专用读出边**落点白名单 | `set_subnet(allow_out_to=...)` |
| `set_subnet(nids, name, rest_mode=None, ahp_u=None, allow_out_to=None)` | 原子校验后落状态；返回 `{name,n,rest_mode,ahp_u,allow_out_to,persist_neurons}` | `snn.py:2191` |
| `_prepare_rest()` | 每窗开头：quench（膜电位一次乘 `rest_quench`）→ `settle_to_rest()`（零输入沉降 + `rest_leak`，到 `is_quiescent` 或 `max_rest_ticks`，超时兜底强清 + `logger.warning`） | `snn.py:2439` |
| `_suppress_clock_out` | 沉降期丢弃「源在 P、靶不在 P」的**到达**事件（读出边静音）；窗口内照常传递 | `snn.py:727` / `snn_vectorized.py:569` |
| `reset_stp()` | STP 瞬态重置；**只豁免「源和靶都在 P」的内部边** | `snn.py:2061` |
| `to_dict/from_dict` | 已持久化 `subnet_rest / subnet_ahp / subnet_out_allow` 与 `neuron.subnet` | `snn.py:3340/3511` |

**P（persist 子网）= 满足 `subnet_rest[neuron.subnet] == "persist"` 的全部神经元**。对 P 的保证：

- 沉降 / `rest_leak` / `rest_quench` / 兜底强清 **都不触碰 P**；`is_quiescent` 不计 P 的膜电位/不应期/在途脉冲；
- `reset_learning_state()` 保留 P（不 reset_state、在途事件只留源在 P 的、放电历史只清非 P 键）；
- **`reset()` 是全量清（含 P），不受子网豁免**——这是有意为之（"重启级"操作）。

### 1.2 适合内化的结构

- **常驻振荡器 / 时钟**：小环（SCC），内部边权重 ≥ 目标阈值，能自持；跨窗连续走拍。
- **需要跨窗保留状态的模块**：工作记忆类、计数器类（由时钟 + 读出边驱动）。
- **对主网是"只读"的**：它只通过**专用读出边**影响主网（落点必须列进 `allow_out_to`）。

### 1.3 不适合内化的（反例）

- **依赖外部强制清**的结构：它要的就是每窗从零开始（用主网 `relax` 即可）。
- **依赖实时时钟 / 墙钟**：SNN 只有 tick 时间（`net.time` 跨窗连续），没有真实时间。
- **出边落点说不清**的结构：persist 子网有指向「非本子网且不在 `allow_out_to`」的出边 →
  `set_subnet` 直接 `ValueError`（**原子**，不留半成品）。要么列白名单，要么先裁掉。
- **权重余量不足的环**：`ahp_u>0` 会抬阈；`w≈阈值` 的环在 `u=0.05` 就会自熄（见 §4）。
- **期望"时钟直接调制主网时序"**：真实网 SCC 上主网 relax 后对时钟**相位本身不可见**
  （差异只来自投递步）。要产生计数/时序效应，必须「时钟 → 专用读出边」+ 同拍重合的相位解码读出
  （`decay≈0.2`、`refractory=0` 调参）。这是已实测的机制边界，不要指望"时钟连着主网就自动产生节律"。

---

## 2. 五个阶段

> 每个阶段都给出：**目的 / 输入 / 操作 / 通过标准 / 失败处置**。
> 审计工具在 S0–S3 都能用：`--net` 走真实网副本，`--demo` 走内置小网。

### S0 候选发现（找结构）

- **目的**：在真实网上找出「值得内化」的小 SCC / 环，并量出它的周期与存活。
- **输入**：线上网络存档（只读副本 `/tmp/prod_copy.bin`）。
- **操作**：

  1. **找 SCC**。仓库**没有**通用的 SCC 工具函数在 `snn.py` 里；现成的在
     `services/interface/tools/snn_subnet_experiment.py`：迭代 Tarjan `tarjan_sccs(adj, n)` +
     `analyze_graph(data)`（返回 SCC 概览 + 2–8 节点「自持度」候选：内部边 `w ≥ 目标阈值` 的比例）。

     ```bash
     docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python - <<EOF
     import sys; sys.path.insert(0, "/app"); sys.path.insert(0, "/app/tools")
     from services.brain import netbin
     import snn_subnet_experiment as se
     data = netbin.read_bin("/tmp/prod_copy.bin", verify=True)
     ov, cands = se.analyze_graph(data)
     print("SCC", ov["scc_total"], "非平凡", ov["scc_nontrivial"], "大小", ov["nontrivial_sizes"][:30])
     for c in cands[:10]: print(c["nodes"], "ratio", c["ratio"], c["internal"])
     EOF'
     # 2026-12-31 实测：45138 神经元 / 202668 边；SCC 37471 个，非平凡 12 个
     # （2×8、4、5、8 节点 + 一个 7646 节点巨分量）；8 对 2 节点环 22234/22235 … 22248/22249
     # （w=1.0, step=5，ratio=1.0），22234/22235 即当前线上时钟候选。
     ```

  2. **量周期**：`周期 = 环长 × 内部步长`（同一节点两次放电的间隔）；**相邻两次 P 放电的间隔 = 步长**。
     例：22234↔22235（step=5）→ 同一节点每 10 拍放一次，事件间隔 5 拍。
  3. **AHP 存活扫描 + 结构 + 出边清单**：交给审计工具（一次跑完）：

     ```bash
     docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py \
         --net /tmp/prod_copy.bin --neurons 22234,22235 --out /tmp/audit_s0.json'
     ```

     工具在**内存副本**上做 `ahp_u ∈ {0, 0.05, 0.10, 0.20}` 四档扫描（裁掉外→P 入边，播种 1 个 P 节点，
     跑 `--scan-ticks` 拍），报告每档「首拍 / 末拍 / 是否自熄 / 轮转是否保持 / 间隔」。
- **通过标准**（S0 出口）：
  - `structure` = PASS：候选是**强连通环**（每个节点子图内有出边且互相可达）；给出环序与期望周期；
    `P→外` 出边落点清单已列出（= `allow_out_to` 或裁剪集）；
  - `ahp_survival` = PASS：`ahp_u=0` 下**活过 30+ 拍**、**轮转保持**、**事件间隔恒定且等于步长**；
  - 期望周期、每窗预算（10 tick）与周期可比（周期 ≫ 窗长 → 每窗只看到 1–2 拍，读出会稀疏）。
- **失败处置**：
  - 不是 SCC（`structure` FAIL）→ 换候选（回到 1，看 `analyze_graph` 的其它候选）；或先补边把它闭合成环（要另开 PR）。
  - `ahp_u=0` 也自熄 → 权重余量不足（`w ≈ 阈值`）或内部步长过大；先补权重/调阈值再谈内化。
  - `ahp_u>0` 就自熄 → **正常**，说明必须 `ahp_u=0.0`（§4 坑 2）；不是失败。
  - 真实网跑不动 → 先只跑结构（见 §7 限制）；实测 45k 神经元整轮 16–18s、峰值 ~950MB，跑得动。

### S1 声明（写配置 + 隔离约束 + 原子校验）

- **目的**：把候选写成**配置**（schema 见 §5.1，由 `services/brain/snn_subnet_config.py` 实现），并满足隔离约束。
- **输入**：S0 的 `allow_out_to` 清单、`ahp_u=0.0`、`rest_mode="persist"`。
- **操作**：
  1. 写配置（字段语义见 §5.1）；`allow_out_to` 必须**覆盖全部 P→外 出边落点**，否则 `set_subnet` 抛
     `ValueError`（原子：不改任何状态）。不想列白名单的边 → 先裁掉。
  2. 外部入边（外→P）：`set_subnet` 不强制裁，但主网活动会扰动时钟相位；
     审计 `compat` 会对「非 INPUT 源的外部入边」报 WARN。建议在副本上裁掉（配置里如需裁剪，由
     `snn_subnet_config` 的加载器/调用方负责；本 playbook 的审计与实验脚本都在副本上 `disconnect`）。
  3. **校验配置（不落盘、不改网）**：`from services.brain import snn_subnet_config as sc;
     errs = sc.validate_subnet_config(net, cfg)`，返回错误消息列表（`[]` = 可应用），不抛异常、不改 `net`。
     实测审计工具产出的 `suggested_config` 在真实网副本上 `validate_subnet_config` 返回 `[]`。
  4. **应用**：`res = sc.apply_subnet_config(net, cfg, strict=True)`，返回
     `{applied, errors, skipped, mode, stp_off_edges, warnings, neurons_created, edges_created,
     edges_existing, firings}`；`strict=True` 时任一错误**一个神经元/一条边/一个子网都不动**
     （`snn` 零改动）。落盘/加载：`sc.save_subnet_config(path, cfg)`（原子写）、`sc.load_subnet_config(path)`
     （不存在 → `None`；非法 → `ValueError`）；从活网导出：`sc.dump_subnet_config(net)`（只导 subnets）。
     **拓扑声明**（可选顶层 `neurons` / `edges`）：`ensure` 语义（不存在才建；已存在则 type/threshold/
     decay/weight/step 必须与声明一致，否则报错——不静默改）；**声明式触发**（可选顶层 `firings`）：
     见 §5.1 的 firings 表。
  5. **原子校验**：用审计工具的结构项 + 一条 `pytest.raises(ValueError)` 断言（§5.3 模板）。
- **通过标准**：`structure` = PASS（含 `allow_out_to` 清单非空/显式为空）；`set_subnet` 在
  「不带白名单 / 白名单不全 / 白名单含非法 id」三种情况下都 `ValueError` 且状态不变；
  `validate_subnet_config(net, cfg) == []` 且 `apply_subnet_config(strict=True)` 的 `errors == []`。
- **失败处置**：`ValueError: persist 子网有 N 条指向非本子网的出边` → 按报错例举的 `(src,tgt)` 补齐
  `allow_out_to` 或断开该边；白名单含非法 id → 修正配置。`apply_subnet_config` 返回 `errors` 非空 →
  按消息修配置后重跑 `validate_subnet_config`，不要用 `strict=False` 掩盖（它只跳过有错的子网）。

### S2 影子（`mode: "shadow"`，只观测不影响决策）

- **目的**：证明子网**不扰动主网**：沉降正常、读出只在窗口内、主网决策与「没有读出边」逐位一致。
- **输入**：S1 的配置（`mode: "shadow"`）。
- **操作**：
  1. 影子 = 读出边全程静音（只观测），由主控/region 在整合时接开关（`snn_region` 侧，由并行子任务
     `shadow-observe` 负责）；配置里 `mode: "shadow"` 起步。
  2. 跑审计的 `relax` + `readout_phase` 两项（`--readout <落点> --windows N`，建议 N=6）。
  3. 与「无读出边」基线逐窗比对决策（`window_fires` / `outputs`）——真实网用 §5.2 的脚本或
     `tools/snn_subnet_experiment.py` 的 `compare` 行（`same_window_fired`）。
- **通过标准**：
  - `relax` = PASS：全部窗 `fallback_reset=False` 且 `settle_ticks>0`（首窗允许 0）；`quiescent=True`；
  - 时钟周期恒定、逐拍轮转（`ahp_survival` 的 u=0 行 + `readout_phase` 的 P 放电计数）；
  - `readout_phase` = PASS：**相位签名单值**（读出只在固定相位放电）、**沉降期 0 次放电**；
  - 决策与无读出边**逐位一致**（影子语义）；
  - 看板：`settle_ticks`、`fallback_reset`、读出事件数、相位直方图有数。
- **失败处置**：
  - `fallback_reset=True` → 沉降超过 `max_rest_ticks=60`：查主网残余（漏电/不应期），或加大
    `max_rest_ticks`；检查 P 是否被误算进静默判据（P 必须 `persist`）。
  - 沉降期读出放电 → 读出边静音没生效（`allow_out_to` 漏了该落点 → 它就不是"专用读出边"），或
    读出有残余膜电位（`quench=0.2` 后仍 ≥ 阈值）。
  - 相位不单值 → 读出被多相位触发：`decay≈0.2 / refractory=0` 重调（§4 坑 3）。
  - 决策不一致 → 影子开关没接上（读出边仍在传播），回到"读出边静音"。
- **实测读数样例（2026-12-31 线上，`clock` 子网 `[22234,22235]` + 种子 `22270` + 读出 `208`）**：
  - `status()["subnet_config"]`：`applied=["clock","readout"]`、`errors=[]`、`neurons_created=[22270]`、
    `edges_created=[[22234,208],[22270,22234]]`、`edges_dropped=[[22250,22234],…,[22262,22234]]`（6 条）、
    `edges_drop_missing=[]`（重启重放后为 6）、`firings=[{neurons:[22270],strength:2.0,if_quiet:true,quiet_ticks:20}]`；
    `firing_state=[{window:11,fired:1,last_fire_window:3,last_skip:"not_quiet"}]`（时钟停/重启时补踢一次，之后自持）。
  - `status()["subnet_shadow"]`：`readout_fires=0`（影子静音生效）、`fallback_windows=0`、`phase_hist={"1":N}`
    单值、`by_target={"208":N}`；清完遗留入边后 **`clock_period=11` 逐窗一致**（9 窗里 8 窗 `period_ok`，
    首窗为刚启动无跨窗样本）、`clock_cadence=5–6`（环边 step 6+5，交替）、`readout_ticks` 间隔 11 拍。
  - **两条实测教训**（都写进 §4 坑 18）：① 旧实验遗留在候选区上的入边（`22250/22251/22252/22254/22262`）会把
    周期众数拉成 5–6，用 `edges_drop` 删干净才稳定——`structure` 审计只看出边，**入边也要查**；
    ② 发育器 `_evolve_steps` 会改概念区（220+）边的 step，环边 step 被从 6 改成 3（周期 11→8）→ 已冻结
    「任一端点在 P」的边（环边 / 种子入边 / 读出边）。
  - 离线副本（主网静默、6 窗）：`readout_fires=0`、`fallback_windows=0`、`phase_hist={"1":N}` 单值、
    `period_ok_windows` 逐窗累计。

### S3 上线（`mode: "live"` + 消费者 + 灰度与回滚）

- **目的**：让读出真正影响决策。
- **输入**：S2 全部通过；消费者参数（读出落点、阈值、decay、refractory、权重余量）。
- **操作**：
  1. 配置改 `mode: "live"`；读出边落点加入 `allow_out_to`；读出神经元划入 `ahp_u=0` 子网（如 `readout`）。
  2. 权重余量：`w × STP 第 3 次传播因子 > 阈值`（审计 `readout_phase` 会给「因子 / 有效权重 / 余量」）；
     或配置 `stp: "off"`（把读出边 `conn._stp_u_dep = conn._stp_u_fac = 0`）。
  3. 灰度：先小流量/单入口，观察 `settle_ticks`、`fallback_reset`、读出事件数、决策分布；
     **消费者先只做记账型**（`memory_updates["clock_readout"]` / `status()["clock_readout"]`，见坑 20），
     确认 `fires` 逐窗增长、`ring_gap_mode == clock_period`（时钟健康；`gap_mode` 是 208 的读出节奏，
     在 live + relax 沉降下会 > 周期，见坑 21）后再谈调制型（用相位影响 confidence 等，须带 env 默认 0 的闸）。
     切 live 的操作：`data/snn_subnets.json` 里两个子网的 `mode` 改 `"live"` → `docker compose up -d nebula-interface`
     （`data/` 是挂载卷，配置即时生效，不需要 build）；反方向改回 `"shadow"` 即回滚。
     线上切 live 实测（2026-12-31）：`applied=['clock','readout']`、`shadow=False`、`edges_dropped` 6 条、
     `edges_drop_missing=[]`、`fallback_reset=false`、`ring_gap_mode=11`；7 问决策不变
     （星/你好/天气/谢谢/在吗=chat，报销=need_info），confidence 0.6~0.935 在基线波动区间内。
  4. **回滚**：把配置删掉（或把 `mode` 改回 `shadow`）→ 读出边静音，主网回到无子网行为。
- **通过标准**：审计 `readout_phase` = PASS；`compat` 无 WARN（或 WARN 已逐条确认）；线上冒烟
  （一次真实推理）后 `settle_ticks`/`fallback_reset` 正常、`ring_gap_mode == clock_period`、决策符合预期、无异常日志。
- **失败处置**：读出静默 → 先查 STP 抑制（`stp:"off"`）、AHP 抬阈（读出 `ahp_u=0`）、权重 < 阈值；
  主网被扰动 → 回滚到 `shadow`，检查 `allow_out_to` 是否漏边 / 是否有别的出边。

### S4 固化（落盘 + 回归测试 + 看板 + 文档）

- **目的**：让配置与机制**可重现、可回归、可观测**。
- **操作**：
  1. **落盘**：`to_dict/from_dict` 已持久化 `subnet_rest / subnet_ahp / subnet_out_allow` 与
     `neuron.subnet`；旧存档缺键 → 空 dict（安全，读出边按 P 静音）。
  2. **回归测试**：新增 `services/interface/services/brain/test_snn_*.py`（模板见 §5.3），
     跑 `pytest -q services/brain/test_snn_*.py`（SNN 与 SNNVectorized 各跑一遍）。
  3. **看板**：`settle_ticks`、`fallback_reset`、`quiescent`、时钟放电序列/周期、读出事件数、相位直方图。
  4. **文档**：更新本 playbook 的「已知坑」与 §5 模板（新坑来自实测，不要写猜测）。
- **通过标准**：回归测试全绿；`to_dict→from_dict→load_snn` 往返后隔离语义仍在；看板有数；
  配置 schema 与本 playbook 一致。
- **失败处置**：往返后语义丢失 → 检查 `from_dict` 是否被 `set_ahp(全局值)` 覆盖（应尊重 `subnet_ahp`，
  `_apply_ahp` 已处理）；旧存档加载后 `subnet_out_allow=={}` 且行为安全。

---

## 3. 检查清单（逐项勾）

| # | 检查项 | 判定方式 | 通过 |
| --- | --- | --- | --- |
| 1 | □ 候选是 SCC 且周期稳定 | 审计 `structure` + `ahp_survival`（u=0） | PASS |
| 2 | □ `ahp_u=0` 下 30+ 拍不自熄、逐拍轮转 | `ahp_survival` | PASS |
| 3 | □ 出边全部有落点（`allow_out_to` 或已裁） | `structure` 的 `allow_out_to` 清单 | PASS |
| 4 | □ strict 校验通过（缺白名单/不全/非法 id 都 `ValueError` 且原子） | §5.3 模板 | 断言通过 |
| 5 | □ 影子 N 窗 `fallback_reset=0` | `relax` | PASS |
| 6 | □ 相位直方图单峰（相位签名单值） | `readout_phase` | PASS |
| 7 | □ STP 余量 / 关闭（`stp:"off"`） | `readout_phase` 的因子 + `compat` | PASS 或无 WARN |
| 8 | □ 回归测试通过 | `pytest -q services/brain/test_snn_*.py` | 全绿 |
| 9 | □ 线上冒烟通过（一次真实推理后 settle/fallback 正常） | 线上日志/看板 | 正常 |
| 10 | □ 看板有数（settle_ticks / fallback / 读出事件 / 相位直方图） | 看板 | 有 |
| 11 | □ 时钟有种子（否则 persist 子网从不动）；种子用 `if_quiet` 只在静默时踢 | `status()["subnet_config"]["firing_state"]` | `fired>0` 且后续 `last_skip="not_quiet"` |
| 12 | □ 候选区入边干净（旧实验遗留入边已用 `edges_drop` 删掉）；周期逐窗稳定 | `status()["subnet_config"]["edges_dropped"]` + `subnet_shadow.clock_period` | `edges_drop_missing` 数 = 声明数；`clock_period` 逐窗一致 |
| 13 | □ live 后子网边权重不被学习改写（STDP/衰减/iSTDP 冻结）；消费者 `fires` 增长、`ring_gap_mode` = 周期 | 离线 live 副本跑 8 窗 + 回归 `test_hebbian_update_freezes_subnet_edges` | `ring_gap_mode == clock_period`；`fired_windows > 0` |

---

## 4. 已知坑（全部来自实测，务必写全）

1. **STP 豁免边界（最容易踩）**：`reset_stp()` **只豁免「源和靶都在 P」的内部边**；P 的**读出边**
   （靶在 `allow_out_to`）按普通边**每窗重置**，但**窗内**仍会累积 dep。默认 STP 参数
   （`u_dep=0.25, u_fac=0.12, tau_dep=12, tau_fac=90`）下，单窗内第 3 次传播的因子约 **0.69–0.80**
   （间隔 1 拍 ≈0.69、2 拍 ≈0.75、3 拍 ≈0.80；**经验值取 0.71**）：`w=0.68 → 0.48 < 阈值 1.0`，
   读出直接掉到阈值下。**对策**：读出边留权重余量（`w × 因子 > 阈值`，审计会算），或配置
   `stp: "off"`（把该边 `conn._stp_u_dep = conn._stp_u_fac = 0`，`connect()` 新建边会重新下推全局值，
   要在建边之后设）。线上当前 `stp_u_dep=0.02 / stp_u_fac=0.05`（fac 为主），第 3 次因子 ≈1.02（余量变大），
   但**不要依赖线上的 env 值**——测试/实验一律显式设参数。
   **`stp:"off"` 只在对象传播路径生效**：边级参数是 `Connection._stp_u_dep/_stp_u_fac`，对象路径
   （`SNN` 与 `SNNVectorized` 的 objects 运行时）读它；`BRAIN_SNN_RUNTIME=view` 时用 `EdgeView` 的
   **表级全局** `u_dep/u_fac`（取自 `snn.stp_u_dep/stp_u_fac`），**不支持按边关闭**——`apply_subnet_config`
   仍会把边级参数置 0（落盘 / 切回对象路径后生效，`warnings` 会提示），但 view 传播本身不变。
   `_sync_stp_params_to_edges()` 是全局覆盖，会把这里的 0 冲掉——apply 之后**不要**再调它。
2. **全局 AHP 0.15 抬阈熄读出**：`update_firing` 判 `membrane ≥ threshold + adapt`，放电后
   `adapt += ahp_u`（上限 `ahp_max=0.9`）。主网 `ahp_u=0.15` 下读出阈值 1.0 会被抬到 1.15→1.9；
   读出必须放进 `ahp_u=0` 的**独立子网**（`subnet_ahp` 覆盖）。**时钟环更甚**：`ahp_u>0` 下环会自熄——
   实测 22234/22235（w=1.0, step=5）：`u=0.05/0.10/0.20` 都在第 6 拍自熄（每节点只放 1 次）；
   内置 3 节点环（w=1.2, step=1）：`u=0.05` 约 39 拍后衰减、`u=0.10` 第 9 拍熄、`u=0.20` 第 6 拍熄。
   早期实测：权重余量更小的 3 节点环在 `u≈0.05–0.10` 约 **18 拍**自熄。→ **时钟子网必须 `ahp_u=0`**。
3. **相位读出需 `decay≈0.2 / refractory=0`**：默认 `decay=0.95, refractory=3` 下，同拍重合的相位解码读出
   （两条 P→读出边，不同 step）会累出**假放电**（残值跨拍累积）或**丢边**（不应期挡掉到达）。
   `refractory=0` + `decay=0.2` 才能做到"只有同拍重合才放电"（单边对照应完全静默）。
   单边读出（case A）用默认值即可。
4. **静音在「到达阶段」**：`_suppress_clock_out` 只在 `settle_to_rest` 的循环内为真，丢弃的是
   **到达时刻**落在沉降期的事件。沉降结束时**仍在途**的事件会在**窗口首拍送达**——这是相位连续性的
   来源，**不是泄漏**（不要把它当 bug 修掉）。
5. **旧存档缺 `subnet_out_allow` 键** → `from_dict` 得到空 dict（仍安全：读出边按 P 静音）。
   **重划子网必须显式带白名单**（`set_subnet(..., allow_out_to=[...])`），否则 `ValueError` 且原子。
6. **`reset()` 全量清（含 P），不受子网豁免**：`reset_learning_state()` 才保留 P（不 reset_state、在途事件只留源在 P 的、
   放电历史只清非 P 键）。线上重启级操作会清掉时钟相位。
7. **EdgeView 重建丢 STP**：`BRAIN_SNN_RUNTIME=view` 时 STP 瞬态只在边视图数组里；边视图在**拓扑变化**
   （`connect/disconnect/set_step`、`invalidate_cache(rebuild=True)` 之后首次 `_edge_view_ready`）会
   **重建为 0** → P 内部边的 STP 跨窗态丢一次（回到"首次放电因子 1.0"）。读出边本来就每窗重置，不受影响。
8. **`persist` 子网跨窗靠 SNN 时间连续**：`net.time` 不因开窗归零，时钟相位是**绝对 tick** 的函数；
   任何"把时间重置"的操作都会打断相位（`reset()`、重建网络、重载存档）。
9. **`subnet_ahp` 被 `set_ahp` 覆盖时尊重子网**：`_apply_ahp` 用 `subnet_ahp.get(neu.subnet, u)`，
   所以 `load_snn`/`from_dict` 末尾的 `set_ahp(全局值)` 不会把子网值盖回全局。
10. **实验/测试显式设参数，不依赖 env**：容器 env 与宿主机不同（`BRAIN_SNN_AHP_U=0.15`、`BRAIN_SNN_REST_*`、
    `BRAIN_SNN_RUNTIME=view`、`BRAIN_SNN_BIN=write`）。一律显式设 `rest_mode/rest_eps/rest_leak/rest_quench/
    max_rest_ticks/stp_u_dep/stp_u_fac/ahp_u`，并关学习开关（`enable_hebbian=False`、`enable_istdp=False`、
    `enable_structural_plasticity=False`、`enable_homeostatic_ratio=False`、`_exploration_rate=0.0`、
    `early_stop_stable_n=0`）。
11. **读出边的落点必须列白名单**：persist 子网有指向「非 P 且不在 `allow_out_to`」的出边 → `set_subnet`
    `ValueError`。指向 P 内部的边永远允许。真实网 22234/22235 当前**没有出边**（`allow_out_to=[]`），
    要用就得先补一条 P→readout 边（审计 `--synth-readout` 只做试算，不改存档）。
12. **窗口预算**：每窗 10 tick（`early_stop_stable_n=0`）；`settle_ticks` 也占 tick（`net.time` 会推进）。
    真实网 relax 实测 `settle_ticks=16`（首窗 0，因加载后已静默）。周期 ≫ 窗长时每窗只看到 1–2 拍。
13. **`mode: "shadow"` 的开关在 region 侧**：`apply_subnet_config` 只把 `mode` 写进返回值；真正
    「读出边静音」由 `SNNRegion._apply_subnet_config_on_load()` 在检测到任一子网 `mode=="shadow"` 时调
    `snn.set_shadow_mode(True)`（env `BRAIN_SNN_SUBNET_SHADOW=1` 也可全局开）。**直接调
    `apply_subnet_config(net, cfg)` 不会开影子**——验证影子语义要经 region 或手动 `set_shadow_mode(True)`。
14. **同一批里两个 persist 子网互相有边**：`set_subnet` 的越权检查按「调用时刻」的 P 集合算，逐个调用会误报。
    `apply_subnet_config` 已处理（先把指向尚未应用的 persist 子网的落点临时并入白名单，全部应用完再按真实
    白名单重放）；**自己手写 `set_subnet` 循环时**要按同样顺序（先划靶、或先把互相的落点写进白名单）。
15. **persist 子网不会自己放电（没有种子 = 静默）**：真实网 22234/22235 `fire_count=0`、无入边激励 →
    影子统计 `subnets` 为空。**种子只能「首窗 / 静默时踢一次」**：clock-seed 实测每窗踢一次会破坏节拍
    （窗长 26 tick 不是周期 10 的整数倍 → 相位逐窗漂移 6，叠成 gap=1 双放）；首窗踢一次后时钟跨窗自由
    连续（周期 10、事件间隔 5、读出每窗 1 次、相位恒 1）。→ 配置里用 `firings` 的 `if_quiet: true`
    （时钟在响就不踢），`max_total` 只是保险丝。
16. **`firings` 的注入必须在静默沉降之后**：`SNNRegion._collect_firings()` 在 `step_with_learning`
    之前算好 `{nid: strength}`，由 `step_with_learning(..., triggers=...)` 在 `_prepare_rest()` **之后**
    注入（与 `input_neurons` 同语义：膜电位 += 强度、gain=1.0、向量化同步）。若自己调 `inject_input`
    在开窗前注入，relax 沉降会把注入漏电吃掉。`firings` 的计数（`max_total` / `every_n`）是**每进程**
    内存计数（进程重启 / `reload_subnet_config()` 清零）；`status()["subnet_config"]["firing_state"]`
    看运行态，`_stats["subnet_trigger"]` 是累计值。
17. **bin 存档丢神经元级字段**：v1 定长记录（72B）不含 `subnet/ahp_u/ahp_tau/ahp_max/adapt` →
    `SNN._meta_dict()` 旁表 `neuron_meta` 兜底（只写偏离派生值的条目，45k 神经元默认零条目）；旧存档
    无此键 → 默认值。`load_snn` / `SNN.load` 末尾的 `set_ahp(全局值)` 会把逐神经元 AHP 覆盖重派生
    （子网级 `subnet_ahp` 仍被尊重）；线上字段全是派生值，不受影响。
18. **发育器会改写非核心边的 step（含概念区 220+），时钟环被它改周期**：`development._evolve_steps()`
    的候选区是「全部非核心边（≥40 且 ≥220）」——线上 `22234→22235` 的 step 被从 6 改成 3
    （`22235→22234` 仍是 5），时钟周期从 11 变成 8；而它还会来回改，节律不可复现。
    修法（2026-12-31）：`_evolve_steps` 的候选排除「任一端点在 P」的边（环内边 + 种子入边 +
    专用读出边一起冻结，相位才不漂）；`_prune_weakest` / `prune_weak_synapses` 只动发育区
    （40–199）与 `ported:` 边，不会碰子网。**注意**：冻结只停在「当时」的 step 上——周期取决于
    冻结那一刻环边的 step；要完全可复现需在配置里显式钉住环边（待做：`edges` 的显式覆盖语义）。
    另：旧实验遗留在候选区上的入边（`22250/22251/22252/22254/22262`）会把周期众数拉成 5–6，
    用 `edges_drop` 删干净后线上 `clock_period` 稳定在 11（8/9 窗 period_ok）。
19. **live 后 STDP 把时钟环边削到阈值以下 → 环停振（2026-12-31 离线实测）**：`snn._hebbian_update`
    原先对边没有子网检查——首窗就把 `22235→22234` 用 LTD 从 1.0 削到 **0.95**（< 阈值 1.0，膜电位只到
    0.902），`22234→22235` 被 LTP 抬到 1.133、读出边 `234→208` 从 1.2 抬到 1.32；**第 2 窗起环不再放电**，
    周期消失。修法：`_hebbian_update`（LTP/LTD）、全局权重衰减、`_istdp_update` 一律跳过「任一端点
    `neurons[].subnet != ""`」的边 → 子网边权重恒为声明值。离线 live 复测（冻结后）：8 窗里 208 每
    11 tick 放一次，`clock_readout.gap_mode=11`、`fired_windows=8/8`。
    配套：`development._pick_inh_targets` 跳过子网成员（否则抑制重连把 208 / 环当高活动靶点连抑制边）；
    `reason()` 把 208 排除出 `_actual_firing_exc`（`_pick_inh_targets` 给它 +100000 权重）与语义域观察。
20. **消费者分两档，先记账后调制**：记账型 = `_decode_output` 每窗调 `_record_clock_readout(active,
    window_fires)`，把 `{nid, window, fired, fires_in_window, last_fire_tick, ticks_since_last, gap,
    ring_gap, ring_last_tick, ring_gap_mode}` 写进 `memory_updates["clock_readout"]` 与
    `_stats["clock_readout_*"]`，**不改 decision / confidence**；同时暴露在
    `status()["clock_readout"]`（windows / fired_windows / fires / last_tick / gap_mode /
    ring_last_tick / ring_gap_mode / last）。
    影子模式下 208 不放电 → `fired_windows`、`fires` 恒 0（只证明链路通）；live 后 `fires` 逐窗增长。
    **两个间隔别混**：`gap_mode` 是 208 的读出节奏（窗口期 10 tick 内能收到几次环脉冲），
    `ring_gap_mode` 才是时钟周期（persist 环神经元 22234 的逐拍间隔众数，应恒 = `clock_period`）。
    调制型（用相位调 confidence 等）未做，要带 env 默认 0 的灰度闸。
21. **`gap_mode` 不是周期：沉降期把 208 的入边静音 + 窗口采样假象（2026-12-31 live 实测）**：
    切 live 后线上 `clock_readout.gap_mode` 读到 33 / 44 / 78，而 `clock_period` 是 11。逐拍追踪
    （离线 live 副本 6 窗，`_sustained_fire_log` 过滤 234/235/208）看清是两件事叠在一起：
    - **环本身一直是 11 tick**（234 相邻放电间隔全 11，沉降期照放，persist 豁免漏电/quench）；
    - **208 只在「窗口期」收到事件**：`settle_to_rest` 期间 `_suppress_clock_out=True` 把
      「源在 P 且目标不在 P」的在途事件全丢（这是为了让主网真能静下来，必须保留），208 不是 P
      成员 → 沉降拍全被丢；窗口只有 10 tick < 周期 11 → 一个窗最多收到 1 拍，还可能一拍都收不到
      （该窗窗口期恰好落在环两次放电之间）→ 相邻两次读出间隔 = 窗口 10 + 沉降 11~26 ≈ 22~44；
    - **窗口采样假象**：旧账本只记 `last_fire_time`（每窗只看到最后一次），即使 208 一窗内放了
      多次（沉降拍）也只看得到最后一次 → 间隔被记成 22 甚至 44。
    修法（2026-12-31）：① 账本改成**逐拍补齐**——从 `SNN._fire_history[208]` 取「上次记账 tick
    之后」的全部放电 tick，逐条记 fires 与相邻间隔；② 新增**环周期读数** `ring_gap_mode`
    （persist 子网里排除 208 后的首个神经元 22234 的逐拍间隔众数），与 208 的读出节奏解耦。
    线上验证：`ring_gap_mode = 11`（时钟健康），`gap_mode` 是读出节奏（22~78，随沉降时长浮动）。
    **要不要让 208 在沉降期也读出**（要 `gap_mode==11`）有两个方案，都别顺手做：把 readout 子网
    设 `rest_mode:"persist"`（208 进 P → 沉降拍不再被丢、也不计入静默判据；实测主网沉降拍数不变，
    但 208 一旦有出边到主网，其事件就不受抑制 → 沉降可能永不收敛，是隐患）；或改 `_suppress_clock_out`
    的豁免规则（给 readout 区开洞 + 静默判据豁免）。当前取「窗口期读出」语义：主网睡着时时钟不喂它。
22. **【重大】22234/22235 不是无主环，是 plan_attractor 的 slot-0 环（2026-12-31 live 实测）**：
    `plan_attractor.py` 的 `_PLAN_BASE = 22234`，槽 0 的 A/B 就是 22234/22235（`_PLAN_SLOTS=8` →
    22234–22249 环对，`_SHIFT_NEURON=22250`、`_COMMIT_NEURON=22251`、`_RESET_NEURON=22252`、
    `_CHECKPOINT_BASE=22254`、`_WRITE_GATE_BASE=22262`，`_PLAN_END=22270`）。本 playbook 前面
    「把 22234/22235 当时钟环、用 edges_drop 删 6 条入边」的做法，**删的正是 plan 吸引子的驱动边**
    （shift 抑制 -2.0 / commit 维持 0.8 / reset 抑制 -2.0 / checkpoint 0.6 / 写入 gate 1.0），
    且 `PlanAttractor.__init__` 每次启动都会用 `_ensure_ring`（step=2）与 `_connect_drivers` 重连它们
    —— 这就是「live 后旧入边复活、环周期 11→5–6」的真因（不是发育器，也不是回放）。
    同时 clock 子网把 plan 槽 0 划成 persist/ahp0/stp-reset，也改了 plan 工作记忆的动力学。
    **修法**：① 时钟子网必须用**自己的专属 id**（`id_zones.py` 里新登记一个区，config 的 `neurons`/`edges`
    声明可 ensure 建环），绝不能落在 `plan.attractor (22234, 22270)` 区内；② 配置 `edges_drop`
    现在会在 `snn._subnet_forbidden_edges` 上钉死——任何路径再 `connect()` 同一对都会被拒绝并打
    warning（带调用栈），防止「声明删了又被别人连回来」；③ 已回滚：清空 `data/snn_subnets.json`
    的 subnets/edges/edges_drop/firings，离线把 22234/22235/208 的 subnet 清空、ahp_u 还原 0.15、
    删掉 22270→22234 与 22234→208 两条实验边，`PlanAttractor` 启动时自行重建驱动边。
    **教训**：内化任何子网前先查 `id_zones.py`，确认候选 id 不属于别的模块（本坑前 3 轮都在用别人的环）。

23. **影子网络是独立存档，回滚/改子网时别漏它**：`ShadowSNNRegion`（`snn_region.py` 模块级
    `shadow_snn_region`，存档 `config_data/snn_shadow_network.json` + `.bin`）有**自己的一份 SNN**。
    之前那次 22234/22235 的 live 实验同样把影子里的 plan 槽 0 划成了 persist `clock`；主网回滚后
    影子没清 → 之后每次启动 `_apply_subnet_config_on_load` 都会因「22234/22235 当前归属 clock
    但未列入本次 neurons」被 strict 拒绝（日志打 `NOT applied`），影子就一直拿不到新配置。
    **修法**：停容器 → 离线脚本同时清主网与影子（清 `subnet`/还原 `ahp_u`、清空
    `subnet_rest`/`subnet_ahp`/`subnet_out_allow`、断开残留实验边、`BRAIN_SNN_BIN=write` 落盘）
    → 启动；确认影子也建出 `clock.subnet` 的新神经元且 `subnet_rest={'clock':'persist'}`。
    **附带教训**：`clock.subnet` 与 `concept.relay`/`output.region` 的区间重叠已在
    `_ALLOWED_OVERLAP` 里声明（尾部动态区从 `num_neurons` 起分配，建出神经元后 `num_neurons`
    抬到 45213，动态槽从 45213 起长）；**专属区只能开实际用到的槽数**（3 个）——多开的部分
    会被运行期的尾部动态分配占掉（实测 1 分钟内 45213+ 长出 57 个新神经元）。
    `ZONES` 数量断言在 `test_id_alloc.py`（24 → 25）。

---

## 5. 模板

### 5.1 配置样例（schema 由 `services/brain/snn_subnet_config.py` 实现）

```json
{
  "version": 1,
  "subnets": [
    {
      "name": "clock",
      "neurons": [22234, 22235],
      "rest_mode": "persist",
      "ahp_u": 0.0,
      "allow_out_to": [208],
      "stp": "off",
      "mode": "shadow"
    },
    {
      "name": "readout",
      "neurons": [208],
      "rest_mode": "relax",
      "ahp_u": 0.0,
      "allow_out_to": [],
      "stp": "off",
      "mode": "shadow"
    }
  ]
}
```

| 字段 | 取值 | 语义 |
| --- | --- | --- |
| `name` | 字符串 | 子网名；`rest_mode`/`ahp_u`/`allow_out_to`/`stp` 按名字索引 |
| `neurons` | int 列表 | 子网神经元 id |
| `rest_mode` | `"reset" \| "relax" \| "persist"` | 只有 `persist` 有隔离语义（不被沉降/漏电/quench/兜底触碰） |
| `ahp_u` | ≥0 或 `null` | 子网级 AHP；**时钟/读出必须 `0.0`** |
| `allow_out_to` | int 列表 | 专用读出边落点（persist 子网的全部 P→外 出边都必须在此） |
| `clear_on` | int 列表（可省） | 采样即清零的**触发者**：其中任一神经元在 t 拍放电 → 本子网全部神经元在 **t+1 拍末**清零（`SNN.subnet_clear_on`，2026-12-31）。未声明 → 空 dict → 零行为变化 |
| `stp` | `"reset" \| "off"` | `off` = 把读出边 STP 参数置 0（无 STP 抑制） |
| `mode` | `"live" \| "shadow"` | `shadow` = 读出边全程静音、只观测不影响决策；**一律先 shadow** |

**live 样例**（S3 起用，仅 `mode` 不同）：

```json
{"version": 1, "subnets": [
  {"name": "clock", "neurons": [22234, 22235], "rest_mode": "persist", "ahp_u": 0.0,
   "allow_out_to": [208], "stp": "off", "mode": "live"},
  {"name": "readout", "neurons": [208], "rest_mode": "relax", "ahp_u": 0.0,
   "allow_out_to": [], "stp": "off", "mode": "live"}
]}
```

审计工具会直接打印「建议配置 JSON」（`mode` 起步 `shadow`，`stp` 在全局 STP 开启时建议 `off`）。

**带种子 / 读出的完整样例**（2026-12-31 线上配置，`data/snn_subnets.json`；幂等，重启后由 region 重放）：

```json
{
  "version": 1,
  "neurons": [{"id": 45210, "type": "exc", "threshold": 1.0},
              {"id": 45211, "type": "exc", "threshold": 1.0},
              {"id": 45212, "type": "input"},
              {"id": 208, "type": "exc", "threshold": 1.0}],
  "edges": [
    {"src": 45210, "tgt": 45211, "weight": 1.2, "step": 5},
    {"src": 45211, "tgt": 45210, "weight": 1.2, "step": 6},
    {"src": 45212, "tgt": 45210, "weight": 1.2, "step": 1},
    {"src": 45210, "tgt": 208, "weight": 1.2, "step": 1}
  ],
  "firings": [
    {"neurons": [45212], "strength": 2.0, "if_quiet": true, "quiet_ticks": 20,
     "max_total": 0, "every_n": 0}
  ],
  "subnets": [
    {"name": "clock", "neurons": [45210, 45211], "rest_mode": "persist", "ahp_u": 0.0,
     "allow_out_to": [208], "stp": "reset", "mode": "live"},
    {"name": "readout", "neurons": [208], "rest_mode": null, "ahp_u": 0.0,
     "allow_out_to": [], "stp": "reset", "mode": "live"}
  ]
}
```

> 注：`45210/45211`（环）与 `45212`（种子）是 `clock.subnet [45210,45213)` 专属区里的新神经元，
> 由顶层 `neurons` 声明创建；`208` 是已登记 EXC（直接引用，`readout.clock` 区）。
> 环边 `step 5 / 6` → 周期 11；**不再需要 `edges_drop`**（专属区没有外来入边）。
> 切 `mode` 时两个子网一起改：先 `shadow` 验证（`fires` 不增长、`ring_gap_mode==11`），再 `live`。

顶层可选键（都可省；省了规范化结果就不含该键，与扩展前逐位一致）：

| 键 | 语义 |
| --- | --- |
| `neurons` | 拓扑声明：`[{id, type, threshold?, decay?}]`；`type` 短名 `exc/inh/input/output/mod`；**ensure**（不存在才 `add_neuron`，已存在须 type/threshold/decay 一致，否则报错） |
| `edges` | 拓扑声明：`[{src, tgt, weight, step}]`（step 1..6）；**ensure**（不存在才 `connect`，已存在须 weight/step 一致，否则报错）；端点须在「现网 ∪ 声明 neurons」 |
| `edges_drop` | 声明式删边：`[{src, tgt}]`；按 `(src,tgt)` `disconnect`；**幂等**（边已不存在 → 记入 `edges_drop_missing`，不算错）；端点须在「现网 ∪ 声明 neurons」；同一对不能既在 `edges` 又在 `edges_drop`；落地在 edges 之后、子网之前（删掉越权出边后 `set_subnet` 才通过） |
| `firings` | 声明式触发：`[{neurons, strength?, every_n?, max_total?, if_quiet?, quiet_ticks?}]`（见下表） |

| `firings` 字段 | 默认 | 语义 |
| --- | --- | --- |
| `neurons` | 必填 | 非空非负整数列表（须在「现网 ∪ 声明 neurons」）；触发时全部注入 |
| `strength` | `2.0` | 注入强度（>0）；膜电位 += 强度、gain=1.0（与 `input_neurons` 同语义） |
| `if_quiet` | `false` | true = 仅当「子网时钟静默」才触发（有 P 时看 P 神经元最近 `quiet_ticks` 拍内有无放电；无 P 时看全网 `is_quiescent()`） |
| `quiet_ticks` | `20` | 静默判据窗口（拍） |
| `every_n` | `0` | 节流：距上次触发至少间隔 N 个窗口（0=不限） |
| `max_total` | `0` | 触发次数上限（**每进程**内存计数，0=不限） |

`firings` 只做校验 + 回传：`SNNRegion._collect_firings()` 在 `reason()` / `snn_iterate()` 开窗前按
`max_total → every_n → if_quiet` 顺序判定，返回 `{nid: strength}` 交给
`SNN.step_with_learning(..., triggers=...)`（注入发生在 `_prepare_rest()` 沉降之后）。
`firings` 有错按拓扑错误处理（strict 下什么都不落地）；`dump_subnet_config` 不导出拓扑与 firings。

**加载/校验/应用**（`services/brain/snn_subnet_config.py`，已定稿）：
`load_subnet_config(path)`（不存在 → `None`，非法 → `ValueError`）/ `validate_subnet_config(snn, cfg)`
（返回错误列表，不改网）/ `apply_subnet_config(snn, cfg, strict=True)`（返回
`{applied, errors, skipped, mode, stp_off_edges, warnings, neurons_created, edges_created,
edges_existing, edges_dropped, edges_drop_missing, firings}`）/ `dump_subnet_config(snn)` / `save_subnet_config(path, cfg)`（原子写）/
`config_to_json(cfg)`。缺省字段：`rest_mode=null`、`ahp_u=null`、`allow_out_to=[]`、
`stp="reset"`、`mode="live"`；未知字段（含顶层未知键）算错误。
**`SNNRegion` 加载后自动应用**（`__init__` 里 `_apply_subnet_config_on_load()`，路径 env
`BRAIN_SNN_SUBNET_CONFIG` 或 `<config_dir>/snn_subnets.json`；失败不阻断、errors 进
`status()["subnet_config"]`）；`mode=="shadow"` 的子网 → 打开 `SNN.shadow_mode`（读出边全程静音只记账）；
`reload_subnet_config()` 运行期重读；`status()["subnet_config"]` 给出 `applied/mode/errors/firings/
firing_state/neurons_created/edges_created/edges_dropped/edges_drop_missing`。

### 5.2 审计命令

```bash
# 自检（内置小网，verdict 应 PASS；相位项用 --readout 4）
docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py --demo --readout 4'

# 真实网（先只读复制；--neurons 逗号分隔；--readout 可选；--windows 默认 6）
docker exec nebula-interface sh -c 'cp /app/config_data/snn_network.bin /tmp/prod_copy.bin'
docker exec nebula-interface sh -c 'cd /app && PYTHONPATH=/app python tools/snn_subnet_audit.py \
    --net /tmp/prod_copy.bin --neurons 22234,22235 --name clock --readout 208 --synth-readout \
    --windows 6 --out /tmp/audit.json'

# 常用开关：--runtime view（线上同路径）| objects（默认）  --inputs 16,17  --seed <id>
#           --scan-ticks 60  --synth-readout-weight 1.5
# 退出码：verdict=PASS/WARN → 0；FAIL → 1（可用于 CI）
```

**输出**：终端表格（项 | 状态 | 说明）+ 末尾「建议配置 JSON」；`--out` 写
`{"net":..., "neurons":[...], "checks":[...], "suggested_config": {...}, "verdict": "PASS|WARN|FAIL"}`。

审计项与判定：

| id | 判定（PASS 条件） | 不满足 |
| --- | --- | --- |
| `existence` | 候选 id 都在 `net.neurons` | FAIL（并 SKIP 后续） |
| `structure` | 强连通环 + 每点有内部出边；列出环序/周期/出边落点 | 非 SCC → FAIL；一般 SCC（非单环）→ WARN |
| `ahp_survival` | `ahp_u=0` 活过 30+ 拍、轮转保持、间隔恒定=步长 | FAIL；`u>0` 自熄只提示 |
| `relax` | 全部 `fallback_reset=False` 且 `settle_ticks>0`（首窗允许 0） | FAIL；只跑 1 窗 → WARN |
| `readout_phase` | 相位签名单值 + 沉降期 0 次放电 + 读出有放电 | 无读出边 → WARN；多相位 → WARN；沉降期放电/不放电 → FAIL |
| `compat` | 无 WARN | STP 开 / 全局 AHP 抬阈 / 多入边读出 decay 默认 / 非 INPUT 外部入边 → WARN |

**实测**（容器内，2026-12-31）：
- `--demo --readout 4`：6 项全 PASS，verdict **PASS**（约 12s，其中 import 占 ~7s；峰值 RSS ~847MB）。
- 真实网 22234/22235（无读出）：`structure/ahp_survival/relax` PASS，`readout_phase` SKIP，
  `compat` WARN（外部入边 6 条、STP 开、全局 AHP），verdict **WARN**（16–18s，峰值 ~950MB）。
- 真实网 + `--readout 208 --synth-readout`：`readout_phase` PASS（相位签名 `[[1]]`，STP 因子 1.016，
  有效权重 1.22 > 1.0），verdict 仍 WARN（compat）。

### 5.3 最小 pytest 骨架（已验证 2 passed）

```python
# -*- coding: utf-8 -*-
"""最小回归模板：建网 → set_subnet → 跑 3 窗 → 断言 settle/fallback/相位。"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, _HERE)

from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_vectorized import SNNVectorized  # noqa: E402

RING = (0, 1, 2)
SEED, READOUT = 3, 4
INP, MID, SINK, OUTP = 16, 17, 19, 20


def _build():
    net = SNNVectorized(24)
    net.enable_hebbian = False
    net.enable_istdp = False
    net.enable_structural_plasticity = False
    net.enable_homeostatic_ratio = False
    net.early_stop_stable_n = 0
    net._exploration_rate = 0.0
    net.rest_mode = "relax"
    net.rest_eps = 0.01
    net.rest_leak = 0.8
    net.rest_quench = 0.2
    net.max_rest_ticks = 60
    net.stp_u_dep = 0.0
    net.stp_u_fac = 0.0
    net.add_neuron(INP, NeuronType.INPUT)
    net.add_neuron(MID, NeuronType.EXCITATORY)
    net.add_neuron(SINK, NeuronType.EXCITATORY, threshold=10.0)   # 只收不放，留残余迫使沉降
    net.add_neuron(OUTP, NeuronType.OUTPUT)
    net.connect(INP, MID, weight=2.0, step=1)
    net.connect(MID, SINK, weight=2.0, step=1)
    net.connect(MID, OUTP, weight=2.0, step=2)
    for i in RING:
        net.add_neuron(i, NeuronType.EXCITATORY)
    net.add_neuron(SEED, NeuronType.INPUT)
    net.add_neuron(READOUT, NeuronType.EXCITATORY)
    net.connect(SEED, 0, weight=1.2, step=1)
    net.connect(0, 1, weight=1.2, step=1)
    net.connect(1, 2, weight=1.2, step=1)
    net.connect(2, 0, weight=1.2, step=1)
    net.connect(0, READOUT, weight=1.2, step=1)
    net.set_ahp(0.15, 15)                       # 主网 AHP 0.15（线上默认）
    net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0,
                   allow_out_to=[READOUT])
    net.set_subnet([READOUT], "readout", ahp_u=0.0)
    net._sync_stp_params_to_edges()
    net.invalidate_cache(rebuild=True)
    net.reset_stp()
    return net


def _run_window(net, inputs=()):
    t0 = int(net.time)
    rec = []
    net.post_step_hook = lambda t: rec.append((int(t), [n.id for n in net.neurons if n.is_firing]))
    net.step_with_learning(list(inputs), 2.0)
    fires = {t: ids for t, ids in rec}
    return {"t0": t0, "t1": int(net.time), "fires": fires, "rest": dict(net._last_rest_info)}


def test_clock_subnet_relax_and_phase():
    net = _build()
    wins = [_run_window(net, [INP, SEED])] + [_run_window(net, [INP]) for _ in range(2)]
    # 1) 静息契约：每窗 relax 沉降、无兜底强清；窗 2 起真的沉降了
    for k, w in enumerate(wins):
        assert w["rest"]["fallback_reset"] is False
        if k > 0:
            assert w["rest"]["settle_ticks"] > 0
    # 2) 时钟逐拍轮转、周期 3
    ev = [(t, nid) for w in wins for t in sorted(w["fires"]) for nid in w["fires"][t] if nid in RING]
    assert len(ev) >= 20
    assert all(b[0] - a[0] == 1 and b[1] == (a[1] + 1) % 3 for a, b in zip(ev, ev[1:]))
    # 3) 读出只在「环 0 上一拍放电」的 tick 放电，且沉降期不放电
    ro = [t for w in wins for t in sorted(w["fires"]) if READOUT in w["fires"][t]]
    r0 = {t for t, nid in ev if nid == 0}
    assert ro and all((t - 1) in r0 for t in ro)
    for w in wins:
        settle = range(w["t0"] + 1, w["t0"] + 1 + int(w["rest"]["settle_ticks"]))
        assert not [t for t in settle if READOUT in w["fires"].get(t, ())]


def test_persist_out_edge_requires_allow():
    net = _build()
    # 以「不带 allow_out_to」重划时钟子网 → 0→READOUT 越权 → ValueError，且原子（白名单不变）
    with pytest.raises(ValueError):
        net.set_subnet(list(RING), "clock", rest_mode="persist", ahp_u=0.0)
    assert net.subnet_out_allow == {"clock": frozenset({READOUT})}
    assert net._persist_ids() == frozenset(RING)
```

运行（容器内）：`cd /app && PYTHONPATH=/app python -m pytest -q services/brain/test_snn_*.py`
（现有覆盖：`test_snn_clock_readout.py`、`test_snn_subnet_rest.py`、`test_snn_subnet_persist.py`、
`test_snn_rest_ahp.py`、`test_snn_rest_quench.py`、`test_snn_vectorized.py`）。

---

## 6. 一页速查

| 阶段 | 做什么 | 命令 / 判定 |
| --- | --- | --- |
| S0 | 找 SCC、量周期、AHP 存活、出边清单 | `analyze_graph(data)`；审计 `--neurons <候选>` → `structure` + `ahp_survival` PASS |
| S1 | 写配置（persist / ahp_u=0 / allow_out_to / stp / mode=shadow） | `validate_subnet_config(net,cfg)==[]`；`apply_subnet_config(strict=True)`；`allow_out_to` ⊇ 全部 P→外 |
| S2 | 影子：观测不扰动 | 审计 `--readout <落点> --windows 6` → `relax` + `readout_phase` PASS；决策逐位一致 |
| S3 | 上线：`mode=live` + 消费者 | 读出余量 / `stp:"off"`；灰度；回滚=删配置或回 `shadow` |
| S4 | 固化：落盘 + 回归 + 看板 + 文档 | `pytest -q services/brain/test_snn_*.py` 全绿 |

**三条铁律**：① 时钟/读出子网 `ahp_u=0`（否则自熄/被抬阈）；② 读出边留权重余量或 `stp:"off"`（STP 窗内累积）；
③ 一律先 `mode:"shadow"` 观测 N 窗，决策逐位一致再 `live`。

**必背数字**：`rest_leak=0.8 / rest_quench=0.2 / max_rest_ticks=60 / rest_eps=0.01`；每窗 10 tick；
默认 STP 单窗第 3 次传播因子 ≈0.71；相位解码读出 `decay≈0.2 / refractory=0`；
22234↔22235 周期 10 拍（事件间隔 5 拍）。

---

## 7. 限制与边界（工具的诚实声明）

- **只读**：审计工具只在**内存副本**上建子网/裁边/补边，绝不写存档；真实网请先 `cp` 到 `/tmp`。
- **耗时/内存**：真实网（45138 神经元 / 202668 边）单次审计 16–18s、峰值 RSS ~950MB（其中 import 占 ~7s、
  读 bin 占 ~8–12s、AHP 扫描 ~3.5s、6 窗 ~0.7s）。`--demo` 约 12s（几乎全是 import）。
- **加载**：`.bin` 走 `netbin.read_bin(verify=True)`，`.json` 走 `json.load`；**不调用** `load_snn`
  （它按 `BRAIN_SNN_BIN` 双读，会把 `.bin` 路径拼成 `.bin.bin`）。E4 抑制钳制 / R2 组合门（env 开关）
  **不应用**，审计只看子网机制本身。
- **运行路径**：`--runtime objects`（默认）或 `view`；线上为 `view`，两者在本次实测中结论一致。
  但 `stp:"off"` 的**按边关闭只在 objects 路径生效**；`view` 运行时用 `EdgeView` 表级全局 STP，
  见 §4 坑 1——要"线上无 STP 抑制"需改 `snn.stp_u_dep/stp_u_fac`（全局，影响所有边），或等
  `snn_region` 侧支持。
- **真实网候选**：22234/22235 是 2 节点 SCC（step=5），审计不假设环长=3；没有出边时 `allow_out_to=[]`，
  读出项需先补边（`--synth-readout` 仅试算）。
- **不做**：不验证"时钟相位对主网决策的因果效应"（那属于 `snn_clock_phase_experiment.py` 的 Q1/Q2/Q3
  与 `shadow-observe` 的观测）；不改线上服务；不 restart/stop 容器。
- **`firings` 计数是每进程内存态**：进程重启 / `reload_subnet_config()` 后 `max_total` / `every_n` 从头算
  （`if_quiet: true` 保证时钟在响时不会重复踢，所以重启安全）；`_stats["subnet_trigger"]` 里的累计数
  随 `_stats.json` 落盘，仅供观测。

---

## 8. 附：神经元版逻辑门 + 采样即清零（2026-12-31）

这一节回答「网络能不能自己搭门」的第一步：**门能容忍多大的到达时差**，以及
「流数据停下来寄存」到底要什么配方。探针：`tools/snn_gate_probe.py`（离线只读）。

### 8.1 门的接受窗（实测）

5 神经元：A→G(0.6,step1)、B→G(0.6,step1)（0.6+0.6=1.2 ≥ 阈值 1.0），
时钟环 c0↔c1（step 5/6，周期 11）。扫 delay = A 与 B 的到达间隔：

| 配置 | 接受窗宽（delay 0 起连续命中） |
| --- | --- |
| `decay=0.95` | 8（0–7） |
| `decay=0.95` + persist 子网 | 8（0–7）**← persist 不豁免 decay** |
| `decay=1.0` | ≥21（扫到的上限，实际无限） |
| `decay=1.0` + persist | ≥21 |
| `decay=1.0` + persist + `clear_on` 时钟沿 | 11（偏移 1）/ 8（偏移 4）/ 4（偏移 8） |

**两条结论**：

1. `Neuron.step()` 的 `membrane *= decay` 是**无条件**的；`persist` 只豁免
   沉降 / quench / 漏电，**不豁免 decay**（`decay=0.95` 时 persist 与非 persist
   的膜电位轨迹逐拍相同：0.57, 0.541, 0.514, …）。
2. 所以「等待另一信号」的正确配方是 **`persist`（跨窗不被沉降清）+ `decay: 1.0`
   （跨拍不衰减）**。`decay` 本来就是 `neurons` 声明的合法字段，不需要改代码。

### 8.2 采样即清零（`clear_on`）

`clear_on: [id...]` 是子网级字段：**其中任一神经元在 t 拍放电 → 本子网全部神经元
在 t+1 拍末（衰减之后）膜电位清零**。等价于一条 step=1 的「清零沿」：

- 先让目标在 t+1 拍照常判阈 / 放电（**采样**）→ 已存值被顶过阈值就放电；
- 拍末再清零（**清零**）→ 未读出的残留（含被顶到 0.6 的空值）一起清掉。

⇒ **最大可容忍间隔 = 周期 − 相位偏移**（偏移越大窗越窄），每个周期从 0 开始，
不会跨周期累积（不清零时第二个周期的 0.6+0.6 会假阳性过阈——探针里有对照）。

实现位置：`SNN.step()` / `SNNVectorized.step()` 的**衰减之后**各 4 行；状态在
`SNN.subnet_clear_on`（子网名 → 触发者集合）+ `SNN._clear_due`（tick → 待清 id，
落盘，1 拍寿命）；配置 schema 的 `clear_on` 只在非空时出现在规范化结果里
（旧配置逐位不变）。

### 8.3 8 神经元最小 latch（2-bit 寄存器，**已上线 45270–45275**）

```
45210,45211  时钟环（复用 clock 子网，周期 11）        ← 读出沿 + 清零沿
45270,45271  保持位 H0,H1（persist, decay=1.0）        ← 子网 latch，clear_on=[45210,45274]
45272,45273  置位 S0→H0 / S1→H1（各 0.6，低于阈值）    ← 只给 0.6，不会立刻放
45274        复位 R（只当清零沿触发者，不连边）
45275        读出 O（H0/H1 → O，各 1.2）
```

离线版（探针里）是 0–7 连续编号；线上取号见 §8.6 的专属区 `latch.subnet`。

时间线（`python tools/snn_gate_probe.py --latch`）：t=1 种时钟环 → t=3 置位 S0
→ t=4 起 H0 恒 0.6（保持）→ t=12 时钟沿 → t=13 H0 被 0.6+0.6 顶过阈值放电、拍末清零
→ t=14 O 放电一次 → 之后不再放；给 reset（t=6）则 H0 在 t=7 被清、O 永不放。
`settle_to_rest` 之后 H0 仍是 0.6（persist 豁免沉降）。

⇒ 这就是「寄存」的地基：**置位一次 → 跨窗保持 → 时钟沿读出一次 → 自动归零**。

**线上参数与离线探针的唯一差别**：读出沿边 `C0→H0 / C0→H1` 的权重线上用 **0.8**
（探针/单测用 0.6，STP 关）。原因：线上 STP 是开的（`u_dep=0.02 / u_fac=0.05`，
`reset_stp` 每窗清），时钟环每周期都会走一次这条边，第 2 个周期 STP 因子约 0.97–0.98
→ `0.6×0.97 + 0.6 = 1.18 ≥ 1.0` 虽然够，但阈值 1.0 下 0.8 余量更大
（`0.8×0.97 + 0.6 = 1.376`）；H0 放电后 `membrane` 置 0、`refr=3`，不受影响。

### 8.4 坑 24：`inject_input` 的同步复活（探针踩到）

`SNNVectorized.inject_input()` 置 `_needs_sync=True`，下一步 `_sync_all()` 会把
**所有非 P 节点**的 `_mem` 从对象值重读；而对象值对非 P 节点滞后一拍（衰减后没
写回）→ 正在衰减的门被「复活」到上一拍的值。实测把 `decay=0.95` 的接受窗从 8
拉成 21（假窗）。**探针/单测注入要双写**（`_mem[nid] += s` 且
`neurons[nid].membrane = 新值`，见 `tools/snn_gate_probe._inject`）。
线上注入的是 INPUT 神经元（放完即归零），暂未暴露此问题，但这是个隐患。

### 8.5 边界

- 线上只接入了 **latch 这一套 8 神经元**（6 个新神经元 45270–45275 + 6 条边 + 子网声明 `latch`），
  单独的门（A/B→G）没有上线；`clock.allow_out_to` 因此扩成 `[208, 45270, 45271]`。
- 门神经元「大概率是特定几种」：目前看到的就是 `exc` 阈值门 + `inh` 抑制 + `input`
  种子，参数（权重 0.6 / 阈值 1.0 / decay）比神经元类型更重要。
- 网络→程序的反向编译（行为等价提取）还没做，见 §8.1 的表就是它的第一步读数。

### 8.6 latch 上线（专属 id 区 + 线上 apply）

**专属区**（`services/brain/id_zones.py`）：

```python
"latch.subnet": (45270, 45276, "latch 子网：2 位保持 + 2 路置位 + 复位 + 读出（45270-45275）"),
```

- **只开实际用到的 6 槽**：取号时主网/影子 `num_neurons` 都是 45270（0..45269 无空洞），
  建出 6 个神经元后抬到 45276，尾部动态分配从 45276 起长——开宽了会把未来动态分配的号圈进专属区。
- `_ALLOWED_OVERLAP` 增 `(latch.subnet, concept.relay)`、`(latch.subnet, output.region)`：
  45275（读出）位于 `concept.relay` / `output.region` 区间内，登记为允许重叠。
- 时钟环（45210/45211）与读出沿源（45210）**复用 clock 专属区**，不另开槽。
- `test_id_alloc.py` 子进程探针同步：`ZONES:25 → ZONES:26`、新增 `LATCH:(45270, 45276)` 断言。

**线上配置**（`data/snn_subnets.json`，gitignored）：

| 项 | 内容 |
| --- | --- |
| 新神经元 | 45270/45271（`exc`, thr 1.0, **decay 1.0**）；45272/45273/45274/45275（`exc`, thr 1.0, 默认 decay） |
| 新边 | `45272→45270 (0.6,1)`、`45273→45271 (0.6,1)`、`45210→45270 (0.8,1)`、`45210→45271 (0.8,1)`、`45270→45275 (1.2,1)`、`45271→45275 (1.2,1)` |
| `clock` | `allow_out_to: [208, 45270, 45271]` |
| `latch` 子网 | `neurons:[45270,45271]`、`rest_mode:"persist"`、`ahp_u:0.0`、`allow_out_to:[45275]`、`clear_on:[45210,45274]`、`stp:"reset"`、`mode:"live"` |

**离线 dry-run**（停容器冻结 `num_neurons=45270` 后在内存副本上 apply）：
`errors=[]`、`created [45270..45275]`、`num_neurons→45276`、
`subnet_clear_on={'latch':[45210,45274]}`、`subnet_rest={'clock':'persist','latch':'persist'}`，
60 拍内 latch 节点无自发放电。行为四场景（离线）：

| 场景 | 结果 |
| --- | --- |
| A 只种时钟 | C0 在 t=1/12/23/34 放；H0 恒 0；O 不放 |
| B 置位 bit0（t=3） | t=4 起 H0=0.6；t=13 H0 放（0.8×0.97+0.6 顶过阈值）；t=14 O 放 |
| C 置位 + 复位（t=6） | t=7 H0 被清；O 不放 |
| D 置位 bit1 | 45271 放；O 放 |

**启动后线上实测**：`applied=['clock','readout','latch']`、`errors=[]`、
`neurons_created=[45270..45275]`、`edges_created` 6 条、`num_neurons` 45270→45412、
`ring_gap_mode=11`、`gap_mode=33`。影子同样建出 45270–45275（`subnet_rest` 含 `latch`、
`subnet_clear_on={'latch':[45210,45274]}`），存档里 45270/45271 `decay=1.0`、`subnet='latch'`。
5 问决策：星 chat 0.85 / 你好 0.8 / 天气 0.8 / 谢谢 0.8 / 报销 need_info 0.6——**与基线一致，零行为变化**
（latch 无入边驱动，置位/复位源不被任何上游点亮）。

**坑（离线 dry-run 的时间基准）**：`load_snn` 后 `net.time` 已是线上大数（516048），
而 `last_fire_time` 记的是**绝对 tick**；循环里判断「本拍是否放电」必须用 `t = t0 + i`
（`t0 = int(net.time)` 在 step 之前取），否则会误判「C0 从没放过」。

### 8.7 接上游：概念中继 → 置位（2027-01-01）

**信号形状（先测清楚再接线）**：概念中继 45148（报销）在窗口里**只放一拍**
（`activity_stream.frames[*].active` 里 step=1 出现一次；`window_fired` 是累计集，
会误导成「每拍都放」）。所以置位边必须是**单脉冲就能点亮 S0** 的强度：

| 项 | 线上值 | 理由 |
| --- | --- | --- |
| `45148 → 45272`（置位入边） | **w=1.2, step=1** | 单拍 0.6 只让 S0 累到 0.6 永不放电（首版接 0.6 实测 S0 `fire_count=0`）；1.2 单拍过阈 |
| `45272 → 45270`（S0→H0） | **w=0.3**（原 0.6） | 0.3 + 时钟沿 0.8×0.97≈0.776 = **1.076** 过阈；3 次置位 0.9 < 1.0 不自放；4 次才 1.2（一个时钟周期内到不了） |
| `45210 → 45270/45271`（读出沿） | w=0.8 | 不变（见 §8.3 的 STP 余量理由） |

**线上实测**（`报销` 一问）：step 1 中继放 → step 2 `S0(45272)` 放（0.3 进 H0）→
下一个时钟沿 `H0(45270)` 放 → 下一拍 `O(45275)` 放、同拍末清零。
存档 `fire_count`：`45272=+1 / 45270=+1 / 45275=+1`；
无关问题（`3加5等于几` / `讲个笑话` / `谢谢`）三问 `fire_count` 全不变；`你好` 那一次的 +1
是上一窗置位的「晚到读出」（时钟沿落在沉降期），不是误触发。
`45271(H1)/45273(S1)/45274(R)` 恒 0。决策与基线一致（报销 need_info 0.6–0.7、天气 chat 0.787、
你好 0.8、谢谢 0.8、笑话 0.85、3+5 0.779）——O 仍无出边，**零决策影响**。

**发育器守卫（id_zones.SUBNET_ZONES）**：接线后检查存档发现发育器在乱动专属区——

- 45274（复位 R，设计上「只当 clear_on 触发者、不连边」）被概念区探索连到 9932，删掉后又被连到 12608；
- 45148→45272 的 step 被步长演化从 1 改成 **5**（脉冲 5 拍后才到，S0 只累到 0.6 → latch 静默失效）。

修复：`id_zones.SUBNET_ZONES = ("clock.subnet","latch.subnet")` + `subnet_zone_ids()`，
发育器四处排除（`_dev_zones` 源池 / `_concept_targets` / `_zone_targets` / `_pick_inh_targets`）
并在 `_evolve_steps` 冻结「端点落在专属区」的边。测试 `test_development_subnet_guard.py`（6 条）。
线上配置用 `edges_drop` 清掉 45274→9932 / 45274→12608。

**改已有边权重的坑**：声明式配置「不静默改已存在边」（weight/step 不一致直接报错、strict 下零改动）。
所以调 `45272→45270` 的 0.6→0.3、`45148→45272` 的 0.6/step5→1.2/step1 都必须
**停容器 → 离线脚本改存档 → 配置同步声明 → 起容器**（流程同 §8.6 的 dry-run）。

### 8.8 使能 E：O 只在「计算帧」内放电（2027-01-01）

**为什么必须加**：O 是「一位真值」，但它离开「帧 / 地址」就没有意义——H0 里存的是
「报销的第 0 位」还是「3+5 的进位」，只看 O 放没放分不出来。§8.7 里 H0 由时钟沿
直连驱动（`45210→45270/45271` 0.8），**只要位还置着，每 11 拍就会被读一次**，
问「报销」也会点亮 O → 接通用逻辑读出时必然串扰。

**方案：复用 45274（R）当使能 E**。R 原本「只当 clear_on 触发者、不连边」，
是个闲置节点，不需要新开神经元 / 扩专属区（45276 已被动态分配占掉，扩区来不及）。

| 改动 | 内容 | 理由 |
| --- | --- | --- |
| 删边 | `45210→45270`、`45210→45271` | 时钟沿不再直连保持位（否则每 11 拍读一次） |
| 删边 | `45270→44129` | 发育器越权边（见下） |
| 加边 | `45153→45274` **w=1.2, step=1** | 算术帧（`arithmetic` 中继，只放一拍）→ 使能 |
| 加边 | `45274→45270` / `45274→45271` **w=0.8, step=1** | 使能沿 → 保持位读出（0.3+0.8=1.1 过阈） |
| `clear_on` | `[45210, 45274]` → **`[45274]`** | 只在使能帧清零；时钟沿不再清（否则 0.3 活不过 11 拍） |

**时序**（`3加5等于几` 实测，窗口 10 拍）：step5 `45153(arithmetic)+45154(math_add)` →
step6 `45274(R/E)` 放 → step7 `H0` 被 0.6+0.8 顶过阈（0.3+0.8=1.1）→ step8 `O(45275)` 放；
同拍末 `clear_on` 把保持位清零。**无使能帧**：H0 恒 0.6 保持（`persist` + `decay=1.0`），
O 一次都不放，**位不丢**。

**线上验证（跨帧读出）**：

```
== 报销        step1 45148 → step2 S0(45272)       O 不放（位存进 H0=0.3）
== 3加5等于几   step5 45153+45154 → step6 R/E(45274) → step8 O(45275)   O 放一次
== 报销        step1 45148 → step2 S0(45272)       O 不放
```

即「**先置位、后使能**」也能读出：第 1 问存的位跨窗保持到第 2 问才被读出（读后清零）。
决策与基线一致（报销 need_info 0.7、3+5 chat 0.8），O 仍无出边，零决策影响。

**守卫漏洞（本轮踩到）**：配置 apply 报 `latch: persist 子网有 1 条指向非本子网的越权出边
（例 [(45270, 44129)]）`——发育器 `_pick_seed` 没排除 `SUBNET_ZONES`，45270 因
`fire_count=56` 被选为 `cultivate:chain` 的链种子，从它连出了 45270→44129。
修复：`_pick_seed` 两个候选循环加 `_sub_ids` 排除；`_grow_chain` 加
「head 落在专属区就 `_release_chain`」的防御。`test_development_subnet_guard.py` 仍 6 条全过。

**单测**：`test_snn_latch.py` 新增 `test_latch_enable_gates_readout`（3 条参数化）——
无使能 O 不放且 H0 保持 0.6；使能后 O 放一次、H0 归零。全套 19 passed。

**线上 apply 结果**：`edges_created=[[45153,45274],[45274,45270],[45274,45271]]`、
`edges_dropped=[[45210,45270],[45210,45271],[45270,44129]]`、`edges_existing=9`、`errors=[]`。
**本次只加边/删边、未改任何已有边的权重**，所以不需要停容器改存档（`edges_drop` 幂等）。

### 8.9 第二步：O 接通用逻辑读出（`logic_bit` 概念，2027-01-01）

**目标**：O 是「一位真值」，不该只悬空——接一个通用逻辑概念，让「这一位是 1」
能被系统消费（而不是只能被 activity_stream 观测到）。

**踩到的坑：概念槽 240 不是空的**。`neuro_registry.json` 的 `next_concept_slot=240`
看似空闲，但 `math_trainer.CONCEPT_NID` 硬编码占着 **239–243**（`math_add/math_mul/
math_sqrt/math_div/math_sub`），244–249 也被其它概念槽占用。第一次把 `logic_bit`
挂到 240，等于抢了 `math_mul` 的槽并多连了一条 `240→45444` 边——**已回退**
（删边 + 删注册项 + 恢复 `next_concept_slot/next_concept_relay`）。

**绕法：概念槽走网络尾**。`_ensure_concept_channel` 只要求 `nid < num_neurons`，
所以手动把 `logic_bit` 的槽指到尾部空闲 id：

| 项 | 值 | 说明 |
| --- | --- | --- |
| `concept_slots["logic_bit"]` | **45462** | 尾部空闲（`num_neurons` 当时 = 45462） |
| 概念输入神经元 | 45462 (`input`, thr 0.5) | 启动期 `_ensure_concept_channel` 自动建 |
| 概念中继 | 45463 (`exc`, thr 0.95) | `_alloc_concept_relay` 分配（floor=max(num_neurons,…)） |
| `45462→45463` | 0.4 / step1 | `_CONCEPT_RELAY_IN_WEIGHT` |
| `45463→17/18/20/21/26` | 0.25 / step1 | 中继→隐藏层（亚阈值调制） |
| **`45275→45462`** | **1.2 / step1** | **O → 逻辑读出概念槽**（配置声明新增） |

**为什么中继没放电是正常的**：`45462→45463` 只有 0.4，而中继阈值 0.95
（`_CONCEPT_RELAY_THRESHOLD`）→ 单个概念不驱动中继，需多个概念叠加（亚阈值调制设计）。
所以 `logic_bit` 单独激活**不影响决策**。

**线上验证（3加5）**：

```
step1 arithmetic(45153)+math_add(45154)
step2 R/E(45274)
step4 O(45275)
step5 logic_bit 槽(45462)      ← O 放电点亮了逻辑读出概念
```

「报销」一问仍只有 `45148 → S0`，O 不放、`logic_bit` 不亮 ✓（使能门控生效）。

**配置 apply**：`edges_created=[[45275,45462]]`、`edges_existing=12`、`errors=[]`。
**下一步（第三步）**：把 3+5 的结果编码成位值（`arithmetic` 求值 8 → bit3=1）→
置位 H0 → 使能读出 O，验证「3+5=8 的第 3 位是 1」。

### 8.10 第三步：位值读出验证「3+5=8 的第 3 位是 1」（2027-01-01）

**目标**：验证「置位 → 使能 → 读出」整条链路——给定一个位值（bit3=1），
SNN 在算术帧里读出 O，并点亮 `logic_bit` 概念槽。**本步 SNN 还不自己算 3+5**：
`arithmetic.solve` 仍只在 `routers/chat.py`（1252/1257/1306）做数值求值，SNN 只识别
意图；位值由调试端点注入。

**新增两个调试端点**（`routers/brain.py`，只读/注入，不参与决策）：

| 端点 | 作用 |
| --- | --- |
| `POST /api/v1/brain/snn/inject?nid=&strength=` | `net.inject_input(nid, strength)` 注入脉冲 |
| `GET  /api/v1/brain/snn/neuron?nid=` | 读单个神经元实时状态（`membrane`/`adapt`/`fire_count`…，向量化实例优先读 `_mem` 数组） |

**踩到的坑：注入被 relax 沉降吃掉**。全局静息模式是 `relax`：`_prepare_rest()` 在
开窗前 `is_quiescent` 判否 → 先按 `rest_quench=0.2` 缩全部非 persist 膜电位，
再 `rest_leak=0.8` 零输入沉降（实测 25–28 拍）。S0(45272) 不在 `persist` 子网（P = 时钟
45210/45211 + 保持位 45270/45271，共 4 个），注入 1.2 被缩成 **0.24** 后漏到静息，
S0 一次都没放 → H0 没置位 → O 自然不放（第一次探针 `step1 arithmetic, step2 R/E` 就断了）。
`step_with_learning` 的 `triggers` 参数注释已写明同一件事：「若在开窗前注入，relax 沉降
会把注入漏电吃掉」。

**绕法：注入强度要能穿过 quench**。`0.2 × strength ≥ threshold + adapt(≈0.15)` → 用 **10.0**
（0.2×10=2.0，沉降第一拍 S0 放电）。注入后 `fire_count` 45272 88→89 即 S0 在沉降期放的电。

**线上实测（干净重启后，inject 45272=10 → ask「3加5等于几」）**：

```
step 1 arithmetic(45153) + math_add(45154)
step 2 R/E(45274)
step 4 O(45275)            ← 使能 0.8 + 已存 0.3 = 1.1 过阈
step 5 logic_bit 槽(45462)  ← O 点亮通用逻辑读出
fire_count: 45272 88→89, 45270 70→71, 45275 45→46, 45462 4→5
```

**四组对照（全部通过）**：

| # | 操作 | 期望 | 实测 |
| --- | --- | --- | --- |
| A | 不注入，直接 3+5 | 不读出 O | union = arithmetic, R/E；无 O ✓ |
| B | 注入 bit3=1，问「讲个笑话」 | 无使能不读出 | union = []，O 不放 ✓ |
| C | 再问 3+5 | 位跨帧保持 → 读出 O | step4 O + step5 logic_bit ✓ |
| D | 再问 3+5 | 读后清零 | 只有 arithmetic, R/E ✓ |

即「**注入位值 → 无使能不读、有使能读一次、读后清零、位跨帧保持**」全链路成立。

**单测**：`test_snn_latch.py` 新增 `test_latch_enable_bit3_margin`（3 条参数化，
`_build_latch_enable(bit_w=0.3)` 复现线上 0.3/0.8/1.0 边距）——无位使能只到 0.8 不放、
置位 0.3 保持、使能后 O 放一次且清零。全套 **22 passed**。

**结论 / 下一步**：电路层面「位值 → latch → 使能读出 → 通用逻辑概念」已打通；
还差的是让 SNN **自己**产生位值（`arithmetic.solve` 结果编码成 bit 注入，或在 SNN 内
做位值编码），以及 `logic_bit` 中继阈值/权重调优让多概念叠加能驱动中继。

### 8.11 第四步（A/B/C）：SNN 自产位值 → 中继叠加 → 接主网读出（2027-01-01）

三步串起来回答一个问题：**「3+5=8 的第 3 位是 1」这件事，SNN 能不能自己走完整条
链路，并让主网看见？**

#### A. SNN 自己产生位值（`_bit_triggers`）

`SNNRegion._bit_triggers(signal)`（snn_region.py）：取 `signal.payload["text"]` →
`arithmetic.solve(text)` 精确求值（脉冲网不做数值运算）→ `int` → 取
`(val >> _BIT_INDEX) & 1`（`_BIT_INDEX=3`，8 的位）→ 为 1 返回 `{45272: 10.0}`，
为 0 / 非算术 / 不可解析 / 负数 → `{}`。`reason()` 里与 `_collect_firings()` 合并成
`triggers` 交给 `step_with_learning(triggers=...)`（在 `_prepare_rest` **之后**注入，
强度 10.0 才能穿过 relax quench 0.2，见 §8.10）。

线上实测：

```
3加5等于几 -> chat   step0 S0, step1 arithmetic+math_add, step2 R/E, step4 O, step5 logic_bit 槽
3加4等于几 -> chat   只有 step1 arithmetic+math_add, step2 R/E（bit3=0 → 不置位 → 不读出）
报销       -> need_info  step1 报销, step2 S0（45148→S0 1.2，无使能 → O 不放）
```

单测 `test_bit_triggers.py`（5 条：3+5→`{45272:10.0}`、10+0→同、3+4→`{}`、非算术→`{}`、
payload 缺失→`{}`）。**5 passed**。

#### B. `logic_bit` 中继叠加驱动（+ 发育器冻结声明边）

`logic_bit` 中继 45463 阈值 0.95，槽 45462→中继只有 0.4（§8.9：单概念不驱动）。
新增两条叠加边（配置声明，step1）：

| 边 | 权重 | 作用 |
| --- | --- | --- |
| `45153 → 45463` | 0.45 | 算术意图（arithmetic）叠加 |
| `45154 → 45463` | 0.45 | 数学概念（math_add）叠加 |
| `45462 → 45463` | 0.4 | logic_bit 槽（O 点亮）——补进声明，一起冻结 |

算术帧：0.45+0.45+0.4 = 1.3 > 0.95 → 中继放电；非算术帧无 45153/45154 → 不放电。

**踩到的坑：发育器把声明边的 step 改成 5**。`DevelopmentDriver._evolve_steps`
（development.py:2070）对「没有放电证据的边」按权重全局分位映射 step，新声明的
0.45/0.4 边被改成 **step 5** → 中继永远等不到输入（`fire_count` 恒 0）。修复两处：
1. `development.py` 新增 `_declared_edge_pairs()`：读 `snn_subnets.json` 的 `edges`
   取 `(src,tgt)` 集合，`_evolve_steps` 里命中即 `continue`（手写时序的边不再被
   数据驱动改写；此前只冻结了「子网成员」`_Z`，端点不在子网里的声明边漏网）。
2. 离线把 bin 存档里这 3 条边的 step 由 5 改回 1（同步 json），重启后 apply 校验
   `edges_existing=16`、`errors=[]`。

线上实测：`3加5` → **step6 中继 45463 放电**（fc 0→1）；`3加4`、`报销` → 不放电。
单测 `test_development_subnet_guard.py` 新增
`test_evolve_steps_freezes_declared_config_edges` / `test_declared_edge_pairs_reads_config`
（配置需带 `"subnets":[]`，否则 `load_subnet_config` 报「缺少 subnets 字段」）。
**8 passed**。

#### C. O 接主网决策读出（声明边 `45275 → 37` + 位读出账本）

**接线**：声明边 `45275 → 37(chat)  0.25 / step1`（配置 apply：`edges_created=[[45275,37]]`、
`edges_existing=16`、`errors=[]`）。选 0.25 不选 0.2：发育器剪枝阈值 `keep_weight=0.20`
（`0 < w < 0.20` 才剪），0.2 正压在边界上。O 现在有两条出边：`45462`（逻辑概念槽 1.2）
和 `37`（决策输出 0.25）。

**记账**：`_record_logic_bit_readout`（记账型，与 `clock_readout` 同模式）→
`memory_updates["logic_bit_readout"] = {nid:45275, window, fired, bit:0|1, fires_in_window}`，
写 `_stats["logic_bit_readout_windows|fired_windows|last"]`。**按窗口记**：
`window_fires[O]>=1` 或 `O in active`。不能看 `last_fire_time`——它是历史累积
（推理前不 reset），O 放过一次后永远 `>=0`，会把「这一窗读出的位」记成「曾经放过」。

**为什么一条边改不了决策（量级）**：legacy 竞争分 = 末帧膜电位 + `_legacy_drive`
（`hidden_source_ids` 里**所有曾放过电**的隐藏源 → 输出，Σ w×2.0）。实测 chat(37)
竞争分 **3.5–4.3×10³**（重启前 4.4×10³）。本边贡献 0.25×2 = **0.5**（≈0.01%）；
就算用满突触上限 `max_weight=3.0` 也只有 6.0（≈0.15%）——argmax 不可能被翻转。

**接线前后 12 组问句（decision 12/12 一致）**：

| 问句 | 接线前 decision / conf | 接线后 decision / conf | 账本 bit | 接线后 O 放电 |
| --- | --- | --- | --- | --- |
| 3加5等于几 | chat / 0.8799 | chat / 0.8000 | 1 | ✓ |
| 10减2等于几 | chat / 0.8800 | chat / 0.8000 | 1 | ✓ |
| 2乘4等于几 | chat / 0.8000 | chat / 0.8000 | 1 | ✓ |
| 3加4等于几 | chat / 0.8799 | chat / 0.8000 | 0 | — |
| 1加1等于几 | chat / 0.8799 | chat / 0.8800 | 0 | — |
| 10减3等于几 | chat / 0.8800 | chat / 0.8000 | 0 | — |
| 你好 | chat / 0.8800 | chat / 0.8000 | 0 | — |
| 报销 | need_info / 0.7700 | need_info / 0.7000 | 0 | — |
| 帮我请假 | need_info / 0.7700 | need_info / 0.7000 | 0 | — |
| 今天天气怎么样 | chat / 0.8800 | chat / 0.8000 | 0 | — |
| 审批通过 | chat / 0.8000 | chat / 0.8000 | 0 | — |
| 讲个笑话 | chat / 0.8470 | chat / 0.8430 | 0 | — |

账本 bit 与 O 放电一一对应：**只有 3+5 / 10−2 / 2×4（bit3=1）三组 bit=1**，其余 9 组 0。

**置信度的数值差异不是边造成的**：接线后做了一次重启，`last_fire_time` 归 -1 →
`hidden_source_ids` 变小 → chat 竞争分从 4.4×10³ 掉到 3.5–4.3×10³ → 量化后的
confidence 跟着在 0.70/0.80/0.88 之间跳。接线前 B 轮实测已有同样波动
（你好=0.80、报销=0.70），与接线后同值。

**单测**：`test_logic_bit_readout.py`（8 条：常量与 latch 拓扑一致、无放电 bit=0、
`window_fires` 命中 bit=1、仅 `active` 命中 bit=1、**上一窗放过本窗没放 → bit=0**
（窗口口径，不被历史放电污染）、异常吞掉、`_decode_output` 挂账本且不改输出、
无输出时照记一窗）。合并回归：latch/bit_triggers/guard/logic_bit/clock 共 **58 passed**。

**两个坑（都是实测踩到，留给后来人）**：

1. **启动日志偶发 `NOT applied`**：`snn: subnet config ... NOT applied: ['边 45272→45270
   已存在且 weight=0.6 与声明的 0.3 不一致']`。根因是 10:54 那份旧 bin 存档里该边权重
   还是 0.6（离线改 step 时没动权重），启动期先读到它 → 整份配置校验失败；随后存档被
   重写（11:03 的 bin 已是 0.3），再次 apply 成功（`status()["subnet_config"]` 为
   `errors=[]`、`edges_created=[[45275,37]]`）。现 bin/json 一致（0.3 / 0.25），
   重启不再触发。**注意**：这条失败日志只在 logging 配置前打一次（lastResort，无时间戳），
   看 `docker logs` 时别被它误导——以 `status()["subnet_config"]` 为准。
2. **`/snn/inject` 直接注入 O 会跨帧残留**（§8.4 坑 24 的「同步复活」）：注入 O=10 后
   紧接的「3加4」出现过一次 bit=1 的 O 放电（对象值未清零 → 下一帧 `_sync_all` 又读回）。
   做注入对照时，注入后先跑一帧空窗再测；或只用注入做 S0 置位（§8.10 的用法）。

**结论**：A（SNN 自产位值）→ B（中继叠加）→ C（接主网读出）全线打通，
`logic_bit` 现在是「算术帧里读出的那一位」的可观测读数（`memory_updates` 里
`logic_bit_readout.bit`），且**不扰动决策**（12/12 一致；单边 0.5 分 vs 4×10³ 总量）。
下一步若要它**真正影响**决策，得给位一个专属读出槽（动态 output slot，score 独立计）
或让竞争分改成窗口口径——单条突触在 legacy 读出里永远到不了 0.15% 量级。

### 8.12 位专属读出槽 `logic_bit`（output slot 45570，2027-01-01）

§8.11 的结论是「单条突触 0.5 分淹没在 4×10³ 里，位影响不了决策」。这一步给位
**一个自己的读出槽**（独立竞争分），让「这一位 = 1」在决策读出层可见。

**配置**（`snn_subnets.json` + `neuro_registry.json`，槽 id 取当时网络尾）：

| 项 | 值 | 说明 |
| --- | --- | --- |
| 神经元 | `{"id":45570,"type":"output","threshold":1.0}` | 配置 `neurons` 直接声明 OUTPUT |
| 边 | `45275 → 45570  1.2 / step1` | O 放电 → 槽放电（阈值 1.0） |
| 子网 | `logic_bit: neurons=[45570], rest_mode=null, mode=live` | 端点 `subnet!=""` → STDP 冻结；发育器 `_evolve_steps`/`_pick_inh_targets` 跳过 |
| 注册表 | `output_actions["logic_bit"] = 45570` | `_decision_for_output(45570) → "logic_bit"` |

apply 结果：`neurons_created=[45570]`、`edges_created=[[45275,45570]]`、
`edges_existing=18`、`applied=[clock, readout, latch, logic_bit]`、`errors=[]`。

**读出语义（三条，别混）**：

| 字段（`memory_updates["logic_bit_readout"]`） | 含义 | 口径 |
| --- | --- | --- |
| `bit` / `fired` / `fires_in_window` | O(45275) 本窗放电 → 这一位 = 1 | **窗口**（`window_fires[O]>=1` 或 `O in active`） |
| `slot_fired` | 专属槽(45570) 本窗放电 | 窗口 |
| `slot_score` | 槽的竞争分（≈2.5 = 0.1 + 1.2×2） | legacy（曾放过电的源驱动），**常驻，不能判位** |

**`_decode_output` 的「读出槽不当选」守卫**：`_READOUT_ONLY_DECISIONS = {"logic_bit"}`。

- 槽进 `snn_competition`（可观测、独立计分），但**不进 argmax**、**不计入
  `total_score`**（否则白摊薄 confidence）、`len(_pick)==1` 的 +0.1 也按可选项算；
- 极端情况（整窗只有读出槽放电）退化原行为（返回 `logic_bit`，不返回 None）；
- `_compute_prediction_error` 跳过读出槽（槽没有中继→槽的预测边，predicted 恒 0，
  放进去只会摊薄 recall）。

**线上实测（干净重启后）**：

```
3加5等于几   -> chat       conf=0.782 bit=1 slot_fired=True  slot_score=2.5 dO=1 dSlot=1
3加4等于几   -> chat       conf=0.778 bit=0 slot_fired=False slot_score=2.5 dO=0 dSlot=0
你好         -> chat       conf=0.800 bit=0 slot_fired=False slot_score=2.5 dO=0 dSlot=0
10减2等于几  -> chat       conf=0.800 bit=1 slot_fired=True  slot_score=2.5 dO=1 dSlot=1
报销         -> need_info  conf=0.700 bit=0 slot_fired=False slot_score=2.5 dO=0 dSlot=0
competition: {'output_neuron': 45570, 'decision': 'logic_bit', 'score': 2.5}（常驻）
```

`bit`、`slot_fired`、`dSlot` 三者逐组一致：**只有 bit3=1 的两组槽放电**；decision
与置信度不受扰动（chat 3984 分 vs 槽 2.5 分 = 0.06%）。

**双保险**：就算将来槽分被学上去（槽边被冻结、理论上不会），`_READOUT_ONLY_DECISIONS`
也挡在 argmax 之外——位读出是观测信号，不是业务决策。

**单测**（`test_logic_bit_readout.py` 共 **13 条**，新增 5 条）：
常量（45570 / `{"logic_bit"}`）、配置能创建 `type=output` 槽 + O→槽边 + 子网归属、
**读出槽即使分数更高也不当选**（给槽连 3.0 强边，断言 decision 仍为业务输出且
槽仍在竞争列表、`slot_score` > 业务输出分）、`slot_fired` 窗口口径、线上配置一致性
（data 不存在则 skip）。合并回归（latch/bit_triggers/guard/logic_bit/clock）**63 passed**。

---

## §8.13 启动日志 `NOT applied` 的真凶：ShadowSNNRegion（2027-01-01）

第五步上线后，每次重启容器都会在**第一行**打一条：

```
snn: subnet config /app/config_data/snn_subnets.json NOT applied:
  ['edges: 边 45272→45270 已存在且 weight=0.6 与声明的 0.3 不一致（声明式：不静默改已存在边）']
```

排查结论：**这条警告来自 shadow 网络，与主网无关。**

- 存档里（主网 `snn_network.bin` 及全部 `.bak` 快照）该边一直是 `w=0.3 step=1`；
  把 03:24:17 的 stop 快照拷出来重放 `load_snn` + `apply_subnet_config`，
  结果 `errors=[]`、`neurons_created=[]`（幂等）。
- 真凶是 `services/brain/snn_region.py` 末尾的模块级单例顺序：
  `shadow_snn_region = ShadowSNNRegion(save_path=.../snn_shadow_network.json)`
  在 `snn_region = SNNRegion()` **之前**构造；`ShadowSNNRegion` 继承
  `SNNRegion.__init__` → 也会调用 `_apply_subnet_config_on_load()`，
  用的是**同一份** `snn_subnets.json`。
- shadow 是「异质变体」（`_derive_from_main_if_missing` 后施加权重扰动 + 结构扰动），
  该边在 shadow 里就是 `0.6`（= 0.3 × 2 的扰动），且 shadow 里没有
  `45275→37` / `45275→45570`（神经元数 45570，槽神经元尚不存在）。
  声明式配置钉死精确权重 → 对 shadow **必然**校验失败 → strict=True → shadow 零改动。

**修复**：`ShadowSNNRegion._SUBNET_CONFIG_DISABLED = True`；
`_apply_subnet_config_on_load()` 开头判该标志，命中则直接返回
`info`（`skipped="shadow"`、`errors=[]`、仍记 `path`）。主网 `SNNRegion`
无此标志，行为逐位不变。影响面：`_apply_subnet_config_on_load` 仅两处调用
（`__init__` 与 `reload_subnet_config`），改的是纯短路，风险 LOW。

**验证**（重建镜像 + 重启后）：

```
docker logs nebula-interface | grep "subnet config"     -> 空（警告消失）
GET /api/v1/brain/snn/status  .subnet_config:
    applied=[clock,readout,latch,logic_bit] errors=[] neurons_created=[] edges_created=[] edges_existing=18
GET /api/v1/brain/shadow      .subnet_config:
    found=false applied=[] errors=[] skipped="shadow"
```

重启后功能抽查（bit 读出不受影响）：

```
3加5等于几 -> chat conf=0.771 bit=1 slot_fired=True  slot_score=2.5
3加4等于几 -> chat conf=0.764 bit=0 slot_fired=False slot_score=2.5
你好       -> chat conf=0.800 bit=0 slot_fired=False slot_score=2.5
```

**单测**：新增 `test_shadow_subnet_config_skip.py`（4 条）：标志只在 shadow 类上、
shadow 的 `_apply_subnet_config_on_load` 返回 `skipped="shadow"` 且 errors 为空、
`reload_subnet_config` 同样跳过（且清 `_firings_state`）、主网未设标志仍走正常路径。
合并回归（含 logic_bit 13 条）**17 passed**；子网相关 6 个文件 **197 passed / 1 skipped**。
（`test_netbin_subnet.py` 有 14 条 ahp_u 0.15 vs 0.0 的失败，改动前 HEAD 上同样失败，
属既有环境问题，与本改动无关。）

---

## §8.14 latch 真值表全枚举（线上，2027-01-01）

**目标**：把「内化后的寄存器语义」从「算术路径上测过一次（§8.10 的 4 组对照）」升级为
对 `(S0,S1) ∈ {0,1}²` 的**系统性全枚举**，纯测门本身（绕开 `45153` 算术中继）。

**方法**（线上 API，探针 `/tmp/probe_truth2.py`）：

1. `flush`：问「你好」（不触发中继，只把上一轮冲干净）；
2. 置位：`POST /snn/inject?nid=45272|45273&strength=10.0`（`0.2×10=2.0` 穿过 relax quench，
   在沉降期放电 → H0 累 **0.3** / H1 累 **0.6**，都不放）；
3. 窗 W1 使能读出：问「**3加4等于几**」——`bit3(7)=0` → `_bit_triggers` 不注入 S0，
   纯靠 arithmetic 中继 → `step2 R/E(45274)` → 有位的 H 过阈 → `step4 O` → `step5 slot+out45570`；
4. 窗 W2 复读：再问一次「3加4等于几」→ 读后清零，不应再读出。

**结果（fire_count 增量 + `activity_stream` 帧，四组全部干净起始 `mem_start=[0,0]`）**：

| S0 | S1 | W1 H0 | W1 H1 | W1 O | slot | out45570 | W1 帧（step→神经元） | W2 复读 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 0 | 0 | 0 | 0 | 0 | 0 | `2→R/E` | 全 0 |
| 1 | 0 | **1** | 0 | **1** | 1 | 1 | `2→R/E, 4→O, 5→slot+out45570` | 全 0 |
| 0 | 1 | 0 | **1** | **1** | 1 | 1 | 同上 | 全 0 |
| 1 | 1 | **1** | **1** | **1** | 1 | 1 | 同上 | 全 0 |

**保持控制组**：置位 S0 → 连问两个非算术（讲个笑话 / 今天天气怎么样）→ `dH0=0 dO=0`、
`memH0=0.3`（跨帧保持）；再问「3加4」→ `dH0=1 dO=1`、`mem→0`。

**结论**：

1. **真值表成立**：`O = H0 ∨ H1`；使能读一次、读后清零；跨帧保持；无位时使能只到 0.8 不放。
2. **O 只回答「有没有位」，不区分哪一位**：`(1,0)`、`(0,1)`、`(1,1)` 三组 O 都只放一次、
   槽 `45462` 也都只放一次 —— 单读出把两位压成 OR。要读「第 k 位」得**每个位一条读出**
   （`O0←H0`、`O1←H1`），或把要读的位单独接出。这是多 bit 读出前必须改的点。
3. **两个坑**（探针/运维）：
   - **使能不能靠注入 45274**（v1 踩到）：注入被 quench 打进沉降期，H 在沉降期放电，
     O 拿到的 1.2 在开窗前被漏掉 → `dH0=1` 但 `dO=0`。使能必须在**窗口内**（中继驱动）。
   - **残留**：H 是 `persist + decay=1.0`，只有 `clear_on(45274)` 能清。v2 第一组 `(0,0)`
     就吃到 v1 控制组留下的 `0.3`（`mem_start=[0.3, 0]`）→ 该行是残留位被读出，已重测
     （干净起始：全 0）。生产里 `_bit_triggers` 只在算术帧注入、同帧 E 就来读，正常路径
     不残留；但**调试注入**或**算术帧中断（中继没放）**会留下 0.3，下一次算术帧会多读一位
     —— 运维/探针须知。

**单测**：`test_snn_latch.py` 新增 `test_latch_truth_table`（`CASES` 3 路径 × 4 组 = 12 条），
离线复现线上权重 0.3/0.6/0.8/1.2 的真值表与读后清零；全套 **34 passed**。

---

## §8.15 每 bit 一条读出（bit3 / bit2 各一条，2027-01-01）

**动机**：§8.14 的结论 2 —— 单个 O 把两位压成 OR，只能回答「有没有位」，读不出
「第 k 位是 0 还是 1」。算术路径 `3+5=8` 与 `3+4=7` 都只放一次 O，业务侧无法区分。
本步把读出**按位拆开**：每位一个 `H_k → O_k → 概念槽 → 中继 → 专属读出槽`。

### 8.15.1 位读出表 `_BIT_READOUTS`

`services/brain/snn_region.py` 常量块新增（`_READOUT_ONLY_DECISIONS` 由表派生）：

```python
_BIT_READOUTS = {
  3: {"set_nid": 45272, "hold_nid": 45270, "out_nid": 45275, "concept": "logic_bit",
      "slot_nid": 45462, "relay_nid": 45463, "slot_out_nid": 45570},   # 既有
  2: {"set_nid": 45273, "hold_nid": 45271, "out_nid": 45809, "concept": "logic_bit2",
      "slot_nid": 45810, "relay_nid": 45811, "slot_out_nid": 45812},   # 新增
}
```

| 位 | S（置位） | H（保持） | O（读出） | 概念槽 | 中继 | 专属读出槽（output） |
| --- | --- | --- | --- | --- | --- | --- |
| bit3 | 45272 | 45270 | 45275 | 45462 | 45463 | 45570 `logic_bit` |
| bit2 | 45273 | 45271 | **45809** | **45810** | **45811** | **45812** `logic_bit2` |

边权（与 bit3 同构）：S→H 0.3/0.6、R/E→H 0.8、H→O 1.2、O→概念槽 1.2、
槽→中继 0.4、O→读出槽 1.2。使能帧无位时 H 只到 0.8 < 1.0，不过阈。

**id 分配**：新 4 个节点取主网尾 `num_neurons=45809` 顺序分配（原计划的 45805–45808
已被运行期动态增长占用，停服后确认尾部才改）。`id_zones` 新增 `latch.readout (45809,45813)`，
加进 `_ALLOWED_OVERLAP` 与 `SUBNET_ZONES`（发育器排除）。

### 8.15.2 逐位置位与按位账本

- `_bit_triggers(signal)` 改为逐位：对 `_BIT_READOUTS` 每一项，`(val >> idx) & 1` 为 1
  就注入 `set_nid` 强度 10.0；两位可同帧注入（`6+6` → 两位都置）。
- `_record_logic_bit_readout(active, window_fires)` 按位记录：
  `bits[str(i)] = {nid, fired, bit, fires_in_window, slot_nid, slot_fired, slot_fires_in_window}`，
  `value |= (1 << i)`；顶层保留 bit3 旧字段（nid/fired/bit/fires_in_window/slot_nid/slot_fired）
  以兼容既有消费方，新增 `bits`、`value`。
- `_stats` 新增 `logic_bit_readout_bits`（各位 fired_windows）与
  `logic_bit_readout_values`（值分布 `{"8": n, "4": m, ...}`）。
- `status().logic_bit_readout` 暴露：`windows / fired_windows / bits / values / last / last_nonzero`。
- `_decode_output` 给每位读出槽各补 `slot_score`（此前只有 bit3 一个）。

### 8.15.3 三个线上坑（都已修，均有回归）

1. **旧边 `45271→45275`（H1→O0）残留**：新增 O1 时 H1 仍直连 O0，导致 `S0=0,S1=1`
   时 O0 也被驱动，读出值错。配置 `edges_drop` 加 `{src:45271,tgt:45275}` 并落地
   （`edges_dropped: [[45271,45275]]`）。
2. **一次 `/ask` 开两窗**：使能窗 + 收尾空窗 → `last` 恒落在空窗上（value=0）。
   新增 `logic_bit_readout_last_nonzero`（带 window 号判新旧），探针据此判读。
3. **配置 schema 错误 → 步长冻结失效**：`_declared_edge_pairs()` 原先走
   `load_subnet_config` 做完整校验；同一条边同时出现在 `edges` 与 `edges_drop` 时
   它抛 ValueError → 冻结集变空集 → 发育器把 3 条中继边（45153/45154/45462→45463）
   从 step 1 改回 5 → 下次 apply 校验报「已存在且 step=5 与声明的 1 不一致」，
   `applied=[]` 整批不落地。修法：`_declared_edge_pairs()` 改为**直接读原始 JSON**
   （不做 schema 校验），配置非法只影响「应用」不影响「冻结」；并把线上 3 条边
   离线改回 step 1（备份 `snn_network.json.bak_stepfix_*`，bin 用
   `netbin convert` 重建）。

另有两处配套修复：

- **`apply_subnet_config` 越权检查误报**：同一份配置给已有 persist 子网（latch）
  新增读出边 + 同时更新白名单时，先应用的 clock 按 latch **旧**白名单扫到 latch
  新边 → 误报「persist 子网有越权出边」。修法：把本批要更新的 persist 白名单
  先并集进 `snn.subnet_out_allow` 当校验通行证。
- **shadow 不扩容**：shadow `num_neurons=45570`，若启动期概念补齐按注册表去建
  `logic_bit2`(45810/45811) 会把中间 200+ 个默认神经元垫进来。新增
  `_CONCEPT_BOOTSTRAP_NO_GROW`（只挂 `ShadowSNNRegion`）+ `_concept_bootstrap_skipped()`。

### 8.15.4 线上验证（`/tmp/probe_bitpair.py`）

真值表（注入 S0/S1 后问「3加4等于几」使能读出）：

| S0 | S1 | 期望 value | 实读 value | fired | H 复位 |
| --- | --- | --- | --- | --- | --- |
| 0 | 0 | 0 | **0** | 仅 R/E | [0,0] |
| 1 | 0 | 8 | **8** | H0 S0 O0 slot0 out0 | [0,0] |
| 0 | 1 | 4 | **4** | H1 S1 O1 slot1 out1 | [0,0] |
| 1 | 1 | 12 | **12** | H0 H1 S0 S1 O0 O1 slot0 slot1 out0 out1 | [0,0] |

算术端到端：`3+5→8` ✓、`3+4→4` ✓、`6+6→12` ✓、`1+0→0` ✓（`bits` 各自独立、`slot_fired` 按位）。
W2 复读清零（仅 R/E 使能，不再读出）。启动：`applied=[clock,readout,latch,logic_bit,logic_bit2]`、
`errors=[]`、`edges_dropped=[[45271,45275]]`、`neurons_created=[]`。

**单测**（合并 5 文件 **91 passed**）：
- `test_logic_bit_readout.py`（20）：表结构、逐位账本读值（8/4/12/0 与 values 分布）、
  按位 slot 独立、`_decode_output` 每位 slot_score、`status()` 暴露、`last_nonzero`、
  线上配置声明 bit2 读出。
- `test_bit_triggers.py`（7）：3+5→S0、10+0→S0、3+4→S1、6+6→两位、1+0/非算术→空。
- `test_snn_latch.py`（39）：新增 `test_latch_per_bit_readout`（3 路径 × 4 组）与
  `test_apply_updates_persist_whitelist_with_new_readout_edge`。
- `test_shadow_subnet_config_skip.py`（7）：新增 shadow 跳过主网专属概念 3 条。
- `test_development_subnet_guard.py`（10）：新增「配置 schema 错误仍冻结声明边」「坏 JSON 返回空集」。

**未做**：位值尚未影响决策（只进账本 / status）；`test_netbin_subnet.py` 14 条 ahp_u
失败与 `test_id_alloc` 3 条为既有问题，未处理。

---

## §8.16 位值进业务（2027-01-01）

§8.15 之后位值只在账本 / `status()` 里可见，业务侧无人消费。这一步两件事：
**业务侧读 `logic_bit_readout.value`**（上线）+ **竞争分窗口口径**（开关，默认关）。

### 8.16.1 业务侧消费（`routers/chat.py`，已上线）

新增两个纯函数（可单测）：

```python
_snn_bit_readout(memory_updates) -> {"value", "bits": {"3":0|1,"2":0|1}, "window"} | None
    # 兼容 v2 嵌套 memory_updates["snn"]["logic_bit_readout"] 与 v1 扁平
_snn_bits_match(bits_value, result_text) -> True/False/None
    # value == int(result) & 0b1100（bit3/bit2）；非整数/负数 → None
```

消费点（`snn_reply`）：

| 位置 | 内容 |
| --- | --- |
| JSON 回复体 `snn_output["snn_bits"]` | `{value, bits, window}` —— **线上实际生效**（见下） |
| 算术分支 `_arith_reply` | `_snn_bits_match` 交叉校验；不一致只 `_log.warning` 不改回复（规则引擎是确定性权威） |
| 响应 `data["snn_bits"] / data["bits_match"]` | 供上层/前端观测 |

**线上形态**：`BRAIN_MATH_PERCEPTION=1` 时 `memory_updates["snn"]["math_concepts"]` 实测是
`{}`（空 dict，既非 None 也非真值）→ chat 的 `_arith_reply` 分支不触发，走 JSON 回复体分支
→ `snn_bits` 就在 JSON 卡片里。`/brain/ask` 响应里 `memory_updates["snn"]["logic_bit_readout"]`
同样可读（实测 `3加5等于几 → value=8`）。

**单测** `test_chat_snn_bits.py`（11 条）：v2 嵌套 / v1 扁平 / 缺失或畸形返回 None /
`bits_match` 8 组表（8→"8" T、4→"7" T、12→"12" T、0→"1" T、8→"12" F、0→"8" F、
非整数 None、负数 None）。

### 8.16.2 竞争分窗口口径（`BRAIN_COMPETE_WINDOW`，默认关）

原口径：`hidden_source_ids` = 所有 `last_fire_time >= 0` 的非输入/非输出神经元
（历史累积，跨帧不清）。开关打开后只保留**本窗**（`snn.time - last_fire_time <= 10`，
与 `active` 同一定义）放过电的源。

**线上 A/B（12 问，`/tmp/ab_compete_window.py`，`/tmp/ab_off.json` vs `/tmp/ab_win.json`）**：

| 问句 | 关 decision / conf | 开 decision / conf | snn_bits |
| --- | --- | --- | --- |
| 3加5等于几 | chat / 0.768 | chat / 0.788 | 8 |
| 10减2等于几 | chat / 0.762 | chat / 0.800 | 8 |
| 2乘4等于几 | chat / 0.759 | chat / 0.800 | 8 |
| 3加4等于几 | chat / 0.757 | chat / 0.787 | 4 |
| 1加1等于几 | chat / 0.833 | chat / 0.866 | 0 |
| 10减3等于几 | chat / 0.760 | chat / 0.800 | 4 |
| 你好 | chat / 0.800 | chat / 0.800 | 0 |
| 报销 | need_info / 0.700 | need_info / 0.620 | 0 |
| 帮我请假 | need_info / 0.700 | need_info / 0.700 | 0 |
| 今天天气怎么样 | chat / 0.800 | chat / 0.800 | 0 |
| 审批通过 | chat / 0.800 | chat / 0.800 | 0 |
| 讲个笑话 | chat / 0.839 | chat / 0.828 | 0 |

**结论（诚实版）**：

1. 12/12 决策一致，位读出 12/12 正确；置信度有 ±0.08 内漂移。
2. **量级只降一半**：chat(37) 竞争分 4×10³ → **2162**（窗口里仍有 ~1000 个源在放电，
   大网每窗本来就几百个神经元放电）→ 位读出槽 2.5 分占比从 0.06% 升到 0.12%，
   **仍然到不了「影响决策」的量级**。结论：单靠窗口口径不够；要让位值真的左右 argmax，
   得放开读出槽当选（取消 `_READOUT_ONLY_DECISIONS`）或改「位值直接写决策槽」——
   那是语义变更，不在本步。
3. 故 **`.env` 已还原（开关关，`.env.bak_compete_window` 留档）**，代码与单测保留为可选旋钮。

**单测**：`test_logic_bit_readout.py` 新增 `test_compete_window_flag_filters_historical_sources`
（历史源 1.0×2.0 在开时被剔除、关时保留；开关不改 decision）。合并 6 文件 **103 passed**。

**未做**：读出槽当选 / 位值直接写决策槽；`/snn/reply` 实调验证（会往聊天库插消息，未做，
单测覆盖到纯函数层）。

---

## §8.17 拓扑 diff 审计：声明 ↔ 活网（2027-01-01）

**动机**：§8.15 的两个线上坑（`45271→45275` 旧边残留、3 条中继边 step 被演化成 5）
都是「声明配置说一套、活网是另一套」，而当时只能靠手写离线脚本
（`/tmp/validate_bit2_cfg.py`）去比。这一步把它做成**常驻审计**。

### 8.17.1 `topology_diff(snn, cfg)`（`snn_subnet_config.py`）

只读，不修任何东西；返回：

| 键 | 含义 |
| --- | --- |
| `ok` | 五张表全空 → True |
| `neurons_missing` | 声明的 `neurons` 里、网上不存在的 id |
| `neuron_mismatch` | `{id, field, declared, live}`（type / threshold / decay） |
| `edges_missing` | 声明的 `edges` 里、网上不存在的 `[src,tgt]` |
| `edge_mismatch` | `{src,tgt,field,declared,live}`（weight / step） |
| `edges_undeclared` | 活网里「声明神经元 ∪ 子网神经元」的出边，既不在 `edges` 也不在 `edges_drop` |

异常不抛：记 `error` 且 `ok=False`。`edges_drop` 里声明过的边不算 undeclared。

**`dump_subnet_config(snn, include_topology=True)`**：额外导出活网拓扑快照
`neurons`（子网神经元 → `{id,type,threshold,decay}`）与 `edges`（源在子网里的
全部出边 → `{src,tgt,weight,step}`）。默认 `False` → 返回结构与旧版逐字节一致。

**暴露位置**：启动期应用配置后写 `info["topology_diff"]`，
`/api/v1/brain/snn/status` → `subnet_config.topology_diff`。

### 8.17.2 上线第一次跑出来的东西（真实发现）

对线上网跑 `topology_diff`：`neurons_missing=0`、`neuron_mismatch=0`、
`edges_missing=0`、`edge_mismatch=0`，但 **`edges_undeclared=5`**：

```
[45811→17, 45811→18, 45811→20, 45811→21, 45811→26]   (weight 0.25, step 1, native)
```

来源：`_ensure_concept_channel` 的「中继 → 既有隐藏层（亚阈值调制 0.25）」——
`if len(out_edges.get(relay_nid)) == 0: for hid in relay_hidden_targets: connect(...)`。
`logic_bit2` 的中继 **45811** 刚被配置创建时没有出边 → 被这条通用接线连了 5 条。
（不是 bug 的 bug：0.25 < 1.0 亚阈值，几乎惰性；但它是**声明子网不该有的未声明边**。）

**修法两件**：

1. 守卫 `_in_subnet_zone(nid)`（`id_zones.subnet_zone_ids()`：clock.subnet /
   latch.subnet / latch.readout）→ 声明子网区神经元不接通用「中继→隐藏层」调制边；
2. 配置 `edges_drop` 加这 5 条（备份 `data/snn_subnets.json.bak_drop45811_*`），
   重启后 `edges_dropped=[[45811,17],[45811,18],[45811,20],[45811,21],[45811,26]]`、
   `errors=[]`、**`topology_diff.ok=true`**（五张表全空）。

**单测** `test_subnet_topology_diff.py`（11 条）：匹配→ok、step 漂移、weight 漂移、
缺失边 + 未声明出边、`edges_drop` 声明不算 undeclared、神经元 threshold 不一致 /
缺失、`topology_diff` 不抛（坏 cfg → error）、`dump` 默认无 topology /
`include_topology=True` 结构、`dump` 拓扑自 diff 为 ok、`region` info 暴露
`topology_diff`、`_in_subnet_zone` 真值表。子网相关 9 文件 **279 passed / 1 skipped**。

---

## §8.18 位值进决策：语义级两档（`BRAIN_BIT_DECISION`，2027-01-01）

§8.16 的结论是「窗口口径只把 chat 竞争分从 4×10³ 降到 2162，位读出槽 2.5 分
占 0.12%，到不了影响决策的量级」。本节把当时留下的两条语义级候选落地：
**放开读出槽当选**（`win`）与**位值直写决策槽**（`write`）。

### 8.18.1 开关与语义（默认 `off`，零回归）

`BRAIN_BIT_DECISION` 三档，互斥，非法值按 `off`；**每次重读 env**
（同 `_compete_window()` 风格，可测试/热切换）：

| 档位 | 语义 | 结果 |
| --- | --- | --- |
| `off`（默认） | 现状：读出槽参与竞争但不当选，位值只进 `logic_bit_readout` | decision 不变、`decision_slot=None` |
| `win` | 取消 `_READOUT_ONLY_DECISIONS` 过滤（`_eligible = sorted_outputs`），读出槽与业务输出同台竞争，**计入 total_score / confidence** | 槽分最高时 `decision ∈ {logic_bit, logic_bit2}` |
| `write` | 本窗位读出 `value != 0` 时**不走竞争**，直接把 value 写成 `decision = "bit:{value}"`（`bit:4` / `bit:8` / `bit:12`） | 原竞争胜者留档 `memory_updates["decision_slot"]` |

代码位置（`services/brain/snn_region.py`）：

- 常量区：`_BIT_DECISION_PREFIX="bit:"`、`_BIT_DECISION_MODES`、`_bit_decision_mode()`、
  `_is_bit_decision()`（`logic_bit*` 或 `bit:*`）。
- `_decode_output`：`_eligible` 分支（win）；`decision` 求值后 write 覆盖，并写
  `_stats["bit_decision_overrides"|"bit_decision_last"]` 与 `memory_updates["decision_slot"]`
  （`{mode, source, value, decision, overrode, overrode_neuron}`）。
- **表达层守卫**：`reason()` 里两处「无条件归一为 chat」——语块 `fired` 后
  `result.decision = "chat"`、位编码说字 `bit_char` 后 `result.decision = "chat"`——
  改为 `if ... and not _is_bit_decision(result.decision)`。
  **为什么必须**：第一版只改了 `_decode_output`，write 档线上 A/B **12/12 不变**，
  查因是语块表达层在 `_decode_output` 之后把决策槽盖回 `chat`（`decision_slot`
  留档里能看到 `overrode:"chat"`，但 coordinator / `/ask` 看不到）。加守卫后才穿透。
- **下游护栏**：
  - `_ensure_dynamic_output_slot` 拒绝 `bit:*`（返回 None，不把 `bit:8` 注册成动态
    输出槽 → `neuro_registry` 不被污染/写盘）；
  - `_penalty_target()`：`logic_bit` / `logic_bit2` / `bit:*` 的惩罚目标恒 None
    ——LLM 教师判错时不惩罚读出链（O→槽）的边，也不惩罚不存在的槽。
- 观测：`/api/v1/brain/snn/status` → `bit_decision = {mode, overrides, last}`。

### 8.18.2 线上 A/B（12 问，`/tmp/ab_bit_decision.py` → `/tmp/ab_bit_{off,win,write}.json`）

每档 `docker compose build` + 改 `.env` 重启后实调 `/brain/ask`，记录
`decision / confidence / snn_bits`：

| 问句 | off | win | write |
| --- | --- | --- | --- |
| 3加5等于几 | chat / 0.8 / 8 | chat / 0.785 / 8 | **bit:8** / 0.8 / 8 |
| 10减2等于几 | chat / 0.781 / 8 | chat / 0.79 / 8 | **bit:8** / 0.8 / 8 |
| 2乘4等于几 | chat / 0.776 / 8 | chat / 0.788 / 8 | **bit:8** / 0.8 / 8 |
| 3加4等于几 | chat / 0.8 / 4 | chat / 0.783 / 4 | **bit:4** / 0.8 / 4 |
| 1加1等于几 | chat / 0.879 / 0 | chat / 0.8614 / 0 | chat / 0.88 / 0 |
| 10减3等于几 | chat / 0.778 / 4 | chat / 0.787 / 4 | **bit:4** / 0.8 / 4 |
| 你好 | chat / 0.8 / 0 | chat / 0.8 / 0 | chat / 0.8 / 0 |
| 报销 | need_info / 0.7 / 0 | need_info / 0.7 / 0 | need_info / 0.7 / 0 |
| 帮我请假 | need_info / 0.7 / 0 | need_info / 0.7 / 0 | need_info / 0.7 / 0 |
| 今天天气怎么样 | chat / 0.757 / 0 | chat / 0.747 / 0 | chat / 0.8 / 0 |
| 审批通过 | chat / 0.757 / 0 | chat / 0.755 / 0 | chat / 0.797 / 0 |
| 讲个笑话 | chat / 0.837 / 0 | chat / 0.836 / 0 | chat / 0.834 / 0 |

**结论（诚实版）**：

1. **`win` 12/12 决策不变**：读出槽竞争分恒 2.5（`slot_scores`），业务输出
   `comp_top=chat` 2309–4246 —— 过滤放开后仍到不了 argmax。**机制已通、量级不够**：
   单测里槽分 6.0 > 业务 0.1 时能当选（`test_bit_decision_win_lets_readout_slot_win`），
   线上要它当选得把槽分提 3 个数量级或给读出槽单独的决策权重，属下一层语义。
   （win 的 A/B 在表达层守卫之前跑的；因槽从未登顶，守卫不会触发，结论不变。）
2. **`write` 5/12 决策改变**：位值≠0 的 5 道算术题 `decision` 与 snn 区
   `snn_decision` 都从 `chat` → `bit:8` / `bit:4`；位值=0 的 7 题不变
   （无位可写）。这是位值第一次**真正改写** `/ask` 的 decision 并穿过 coordinator。
3. 默认仍 `off`；A/B 后 `.env` 已还原（与备份 `.env.bak_bit_decision` diff 为空），
   重启后 `status.bit_decision.mode=off`、`/ask` 3加5 → `decision=chat, bits=8`。
   开启方式：`.env` 加 `BRAIN_BIT_DECISION=write`（或 `win`）后
   `docker compose up -d nebula-interface`。

### 8.18.3 `/snn/reply` 实调（默认 off，线上，真实房间「SNN 智能体」）

`POST /api/v1/chat/snn/reply {room_id, question}`（`/tmp/live_snn_reply.py`），
**会往 `chat_message` 插一条 bot 消息**（已核对两行入库，`server_msg_id = event_id`）：

| 问句 | decision | conf | snn_bits.value | bits | bits_match | body | event_id |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3加5等于几 | chat | 0.758 | 8 | 3:1 / 2:0 | null | 你好呀 | `$a6f0b33f-2938-4ff3-9745-be6502cad414` |
| 1加1等于几 | chat | 0.752 | 0 | 3:0 / 2:0 | null | 抱歉 | `$d4324f7b-ffde-4165-ba48-d55695c9af4c` |

**诚实说明**：`bits_match` 为 null 不是没算——是 `_arith_reply` 未触发
（`BRAIN_MATH_PERCEPTION=1` 时 `math_concepts` 实测是 `{}` 假值 → 不进算术分支），
回复文本走了语块分支（「你好呀」/「抱歉」），与 §8.16.1 记录一致；
`snn_bits.value` 仍按 SNN 自己的位读出正确给出（8 / 0）。响应字段
`data.snn_bits` / `data.bits_match` / `data.decision` 均按契约返回。

### 8.18.4 单测与回归

- `test_logic_bit_readout.py` **30 passed**（新增 9 条）：`_bit_decision_mode` 三档 + 非法值、
  off 零回归（`decision_slot=None`）、win 槽分最高当选 / off 同帧不当选、
  write 8 → `bit:8` + `decision_slot` 留档 + `status().bit_decision.overrides`、
  write 位值 0 不写、write 12 → `bit:12`、`bit:*` 不注册动态输出槽、
  `_penalty_target` 跳过读出槽与 `bit:*`、`_is_bit_decision` 真值表。
- 相关回归 **7 文件 143 passed**：`test_decode_sign`(25) + `test_output_slot_fix`(4) +
  `test_snn_clock_consumer`(15) + `test_netbin_subnet`(22) + `test_id_alloc`(36) +
  `test_logic_bit_readout`(30) + `test_chat_snn_bits`(11)。

## §8.19 两个遗留问题：数学概念三态门 + win 档读出槽抬分（2027-01-01）

上一节诚实报告里留了两处未解决项，本节一起收：

1. `/snn/reply` 算术题走错分支（回「你好呀」「抱歉」、`bits_match=null`）；
2. `BRAIN_BIT_DECISION=win` 读出槽当选不了（12/12 决策不变）。

### 8.19.1 算术题走错分支：`_fired_math_concepts` 三态门

**根因**：`_fired_math_concepts()` 原来把两种「没结果」混成同一个 `{}`：

- `sig_type != "text"`（chat / user_request 帧）时 `_encode_signal` 根本不注入数学感知槽 → 没槽；
- 注入了数学槽、但概念没放电 → 真「这不是算式」。

`routers/chat.py` 拿 `{}` 当「SNN 说这不是算式」→ 不进 `_arith_reply` →
`reply_text` 走语块分支（「你好呀」/「抱歉」）→ `bits_match` 只能 null。

**修法**（`snn_region.py::_fired_math_concepts`）：改成三态门，`None` = 「没参与」：

| 情形 | 返回 | 上层行为 |
| --- | --- | --- |
| 本帧没注入数学槽（`_last_math_slots` 空 / `sig_type != "text"`） | `None` | 走规则 `solve` |
| `BRAIN_MATH_PERCEPTION` 未启用 | `None` | 走规则 `solve` |
| 数学槽未训练 / import 失败 | `None` | 走规则 `solve` |
| 注入了数学槽、概念没放电 | `{}` | 不进算术分支（SNN 说不是算式） |
| 注入了数学槽、概念放电 | `{...}` | 进算术分支 |

`_encode_signal` 起始先 `self._last_math_slots = []`，仅 `sig_type == "text"` 且
`_math_perception_enable` 时填充；`chat` 帧因此恒 `None` → `routers/chat.py` 的
三态门（`is None` → 老路径正则 `solve`；`{}` → 不进；非空 → solve）落到 `_arith_reply`。

**单测** `test_math_concept_gate.py`（新建，5 条，`SNNRegion.__new__` + 伪网）：
无槽注入 → `None`；未启用 → `None`；未训练 → `None`；槽注入 + 概念放电 →
`{"math_add": 1.0}`；槽注入无概念 → `{}`。

### 8.19.2 win 档读出槽抬分：`BRAIN_BIT_DECISION_MARGIN`

**根因**：`win` 只是把读出槽放回竞争列表，分数量级没变——读出槽恒 2.5
（`0.1 + 2.4`），业务 `chat` 2309–4246，差 3 个数量级。

**修法**（`_decode_output` 的 `win` 分支）：

- 取业务最高分 `_top_biz`（非读出槽的 `sorted_outputs[0].score`）；
- 只对本窗放电的位（`_bit_rd["bits"][i]["slot_fired"]`）抬分：
  `strengths[_sn] = max(_raw, _top_biz * _margin)`，原分留 `slot_score_raw`；
- `_margin = _bit_decision_margin()`：读 `BRAIN_BIT_DECISION_MARGIN`，默认 **1.05**，
  非法/非正回 1.05；
- 重排 `sorted_outputs`；`_eligible = list(sorted_outputs)`（不滤读出槽）；
- 未放电的位不抬分（保持原 2.5，不会误当选）。

抬后分写进 `slot_scores` 与竞争账本，`comp_top` 即读出槽。

### 8.19.3 `/snn/reply` 实调（默认 off，线上，房间「SNN 智能体」）

`POST /api/v1/chat/snn/reply {room_id, question}`（`/tmp/live_snn_reply.py`），
**会往 `chat_message` 插一条 bot 消息**（三条均已核对入库，`server_msg_id = event_id`）：

| 问句 | decision | conf | snn_bits.value | bits_match | body | event_id |
| --- | --- | --- | --- | --- | --- | --- |
| 3加5等于几 | chat | 0.785 | 8 | **true** | 结果是 8 | `$f113df5b-da55-4da3-a3ad-ce336ed0207e` |
| 3加4等于几 | chat | — | 4 | **true** | 结果是 7 | `$65551735-cf3d-4b48-9f60-3201b04dbe0e` |
| 你好 | chat | — | 0 | null | 你好 | `$14549aa4-efa1-4d75-89af-6002c0ef3a6d` |

对比 §8.18.3（修前）：3加5 → 「你好呀」/`bits_match=null`；修后回「结果是 8」/
`bits_match=true`。非算式（你好）仍 `bits_match=null`、语块分支正常。
`decision` 仍 `chat`（默认 `off`，语义级要 `win`/`write` 才改）。

### 8.19.4 win 档 A/B（抬分后，`/tmp/ab_bit_win2.json`）

12 问 `/api/v1/brain/ask`，与 §8.18.2 同一批：

| 问句 | off（修前） | win（抬分后） | comp_top | conf |
| --- | --- | --- | --- | --- |
| 3加5等于几 | chat / 0.8 / 8 | **logic_bit** / 8 | logic_bit 4024.5 | 0.643 |
| 10减2等于几 | chat / 0.781 / 8 | **logic_bit** / 8 | logic_bit 4181.272 | 0.644 |
| 2乘4等于几 | chat / 0.776 / 8 | **logic_bit** / 8 | logic_bit 4202.601 | 0.642 |
| 3加4等于几 | chat / 0.8 / 4 | **logic_bit2** / 4 | logic_bit2 4217.853 | 0.642 |
| 10减3等于几 | chat / 0.778 / 4 | **logic_bit2** / 4 | logic_bit2 4219.71 | 0.643 |
| 1加1等于几 | chat / 0.879 / 0 | chat / 0 | chat 4027.11 | 0.8695 |
| 你好 | chat / 0.8 / 0 | chat / 0 | chat 4076.408 | 0.8 |
| 报销 | need_info / 0.7 / 0 | need_info / 0 | chat 2792.991 | 0.7 |
| 帮我请假 | need_info / 0.7 / 0 | need_info / 0 | chat 4218.9 | 0.62 |
| 今天天气怎么样 | chat / 0.757 / 0 | chat / 0 | chat 4252.024 | 0.8 |
| 审批通过 | chat / 0.757 / 0 | chat / 0 | chat 4280.336 | 0.8 |
| 讲个笑话 | chat / 0.837 / 0 | chat / 0 | chat 4275.636 | 0.834 |

**结论（诚实版）**：

1. **5/12 改变**：位值≠0 的 5 道算术题 `decision` 与 `snn_decision` 都从 `chat` →
   `logic_bit` / `logic_bit2`，`comp_top` 即放电的读出槽（抬后分 ≈ 业务最高 × 1.05）；
   位值=0 的 7 题不变（未放电的槽不抬分，仍 2.5）。
2. 这是读出槽**第一次在真实竞争里登顶**，语义级「位读出当选」从机制变成事实。
   代价：算术题决策不再落到 `chat`（`decision=logic_bit`），下游要按
   `_is_bit_decision` 识别；默认仍 `off`，A/B 后 `.env` 已还原
   （与 `.env.bak_bit_decision` diff 为空，`status.bit_decision.mode=off`）。
3. 抬分只是「给读出槽一个公平量级」，不是「算术题永远赢」：判据仍是 SNN 自己
   放电（`slot_fired`），`1加1`（位值 0）与 6 道非算术题仍走 `chat`/`need_info`。

### 8.19.5 单测与回归

- `test_logic_bit_readout.py` **33 passed**（新增 3 条）：win 抬分（槽 2.5 → 业务 14.1×1.05、
  `slot_score_raw` 留档）、未放电不抬分、`BRAIN_BIT_DECISION_MARGIN` 默认/非法回 1.05。
- `test_math_concept_gate.py` **5 passed**（新建）。
- 回归 **9 文件 169 passed**：`test_math_logic` + `test_math_concept_gate` +
  `test_logic_bit_readout` + `test_decode_sign` + `test_output_slot_fix` +
  `test_snn_clock_consumer` + `test_netbin_subnet` + `test_id_alloc` + `test_chat_snn_bits`。

## §8.20 网内整合结构 Phase 1+2：4 位读出 + 数字字槽 + `bind.result` 真 AND 门（2027-01-01）

**背景**：§8.18/8.19 之后，逻辑脑区（位读出）与语言脑区（语块）在 SNN 里仍是两条
并行通路——「结果是 8」这句整话是 `routers/chat.py` 外部拼的
（`f"结果是 {_arith_reply}"` + `bits_match` 交叉校验）。本节把**整合**搬进网内：
位读出槽 + 数学概念中继 → 绑定门 → 数字字槽 → 结果语块槽，整句由本窗真正放电的
槽拼出。开关 `BRAIN_BIND_RESULT` 默认 **off**（零回归），灰度验证后再开。

### 8.20.1 节点布局（主网尾 46183 起，31 个静态节点，`id_zones.bind.readout`）

| 区块 | nid | 说明 |
| --- | --- | --- |
| bit1 读出链 | 46183 S2 / 46184 H1(decay1) / 46185 O1 / 46186 槽 / 46187 中继 / 46188 读出槽 | 镜像 bit2，动作名 `logic_bit1` |
| bit0 读出链 | 46189 S3 / 46190 H0(decay1) / 46191 O0 / 46192 槽 / 46193 中继 / 46194 读出槽 | 动作名 `logic_bit0` |
| 数字字槽 | 46195 零 … 46204 九（output） | 网内译码，不查表 |
| 0 位抑制 | 46205 inh_0 … 46208 inh_3（type=inh） | 抑制「该位=0」的数字槽 |
| 整合门 | 46209 bit_valid / 46210 bind_l / 46211 lexeme:结果是(output) / 46212 bind_g / 46213 bind:result(output) | L/R → G 真 AND |

- 读出链边（镜像 bit2）：S→H 0.6/step1、H→O 1.2、O→槽 1.2、槽→中继 0.4、
  O→读出槽 1.2；使能 45274→H1/H0 0.8/step1。
- `_BIT_READOUTS` 扩到 `{3, 2, 1, 0}`；`_bit_triggers` 逐位取 `(val>>i)&1`，
  **0 ≤ val ≤ 15** 时另注入 `bit_valid`（46209）同一强度；>15 / 负数返回 `{}`（4 位读不出）。
- `_READOUT_ONLY_DECISIONS` 由表派生 → `{logic_bit, logic_bit2, logic_bit1, logic_bit0}`。

### 8.20.2 数字字槽（网内译码）与 0 位抑制

数字字槽 `lexeme:零…九`（46195-46204）的阈值 = `2.5 × (popcount(v) − 0.6)`：

| 值 | popcount | 阈值 | 值 | popcount | 阈值 |
| --- | --- | --- | --- | --- | --- |
| 零 | 0 | 0.5（由 bit_valid 1.0/step5 驱动） | 五 | 2 | 3.5 |
| 一 | 1 | 1.0 | 六 | 2 | 3.5 |
| 二 | 1 | 1.0 | 七 | 3 | 6.0 |
| 三 | 2 | 3.5 | 八 | 1 | 1.0 |
| 四 | 1 | 1.0 | 九 | 2 | 3.5 |

- 该位=1 → HOLD_b → 数字槽 **2.5 / step2**（H0 46190 / H1 46184 / H2 45271 / H3 45270）；
- 该位=0 → HOLD_b → inh_b（46205-46208，**1.0/step1**，hold 一放 inh 就亮）→ 数字槽
  **10.0 / step1**，与兴奋同拍到达 → `eff = mem − inh < 0` → 不放电；
- 数字槽 `decay=0.01`：抑制只在同拍有效，不让膜残留补放（实测 9+6 时曾出现
  inh 消失后的下一拍全部数字槽全亮 → 改 decay 0.0/0.01 后消失）；
- 缺任一位不过阈（2 位→5.0 ≥ 3.5；缺一位→2.5 < 3.5；7 三位→7.5 ≥ 6.0，缺一位→5.0 < 6.0）；
- 零没有「该位=1」的位 → 靠 `bit_valid`（0≤值≤15 才触发）**1.0 / step5** 驱动：
  与 inh→零 抑制同拍到达，任一位=1 被压灭、全 0 才放电；值 0 时「无位亮」也能说「零」。

### 8.20.3 绑定门 `bind.result`（L ∧ R 真 AND）

| 路 | 节点 | 输入 |
| --- | --- | --- |
| L 逻辑侧「有结论」 | 46210 bind_l (thr 1.0) | bit_valid 1.2 ∨ 4 位读出槽 0.5 ∨ 10 数字槽 0.5 ∨ 数学中继 45154/45461/45510 0.5（后者单路亚阈，必须有真读出） |
| R 语言侧「要说结果」 | 46211 lexeme:结果是 (output) | 算术中继 45153/45154/45461/45510 各 1.2（任一算术帧即亮） |
| G 真 AND | 46212 bind_g (thr 1.0, **decay 1.0**) | L 0.6 + R 0.6 → 单路 0.6 不过阈，两路同时到 1.2 才放 |
| 读出槽 | 46213 bind:result (output) | G 1.2/step1 |

### 8.20.4 代码改动

- **账本** `_record_bind_readout(active, window_fires)`（窗口口径，只记账）→
  `memory_updates["bind_readout"]`：`gate_fired / l_fired / r_fired / valid_fired /
  digit / digit_nid / digit_value / digits_fired / text`；`_stats["bind_readout_*"]`
  记窗数 / G 亮窗数 / 数字槽亮窗数 / 各字计数 / 值分布 / last；`status()["bind_readout"]`
  同源暴露（含 `enabled / replies / overrides / last_override`）。
- **开关** `_bind_result_enabled()` 读 `BRAIN_BIND_RESULT`（默认 on；2027-01-02 灰度转正，
  显式 `0/false` 关闭；每次重读 env）。
- **`_decode_output`**：on 且 `gate_fired ∧ digit` → `decision = "bind:result"`，
  `decision_slot = {mode:"bind", source:"bind_readout", digit, digit_value, text,
  overrode, overrode_neuron}`，`_stats["bind_result_overrides|last"]` 留档；
  原竞争胜者不动（账本可见）。off 时只记账。
- **`_attach_bind_reply`**：on 且账本就绪 → 追加 `Action(type="chat_reply",
  params={reply_text:"结果是 八", bind:True, bind_digit, bind_digit_value, bind_window})`；
  `_attach_lexeme_reply` 最先尝试它（成功即 return，不进语块竞争）；已有位值决策
  （`bit:8` / `logic_bit`）不被覆盖成 `bind:result`。
- **`_is_bit_decision`** 纳入 `bind:result`（表达层不再把决策归一成 `chat`）；
  **`_penalty_target`** 对 `bind:result` 返回 None（教师判错不惩罚读出链）。
- **`_STRUCTURAL_DECISIONS`** = 位读出槽 ∪ bind ∪ 内部语块：竞争分里**进列表但不当选**、
  不计 total_score、不进预测误差/recall。
- **静态输出槽**：`_STATIC_OUTPUT_SLOTS`（10 数字 + `lexeme:结果是` + `bind:result`）在
  `SNNRegion.__init__` 里 `_register_static_output_slots()` 登记（仅当 `nid < num_neurons`）；
  `OutputRegistry.register_with_nid(action, nid)` 幂等、不动 `_next_slot`、冲突抛 ValueError。
- **内部语块** `LexemeKB.seed_structural_lexemes()`（11 条，`source="structural"`）：
  只登记文本，**不进 `_intent_lexemes`** → 不会被建成动态槽、不进语块竞争
  （`_fired_lexeme_scores` 跳过 `_INTERNAL_LEXEMES`）。
- **发育器守卫**：`_repair_dormant_inhibitory` 跳过 `subnet != ""` 或落在
  `_declared_subnet_ids()` 的抑制（否则 inh_b 被接无关兴奋 → 0 位抑制误触发把数字槽压灭）。
- **id 区**：`id_zones.ZONES["bind.readout"]=(46183,46214)`；`SUBNET_ZONES` 加入
  `bind.readout`；`_ALLOWED_OVERLAP` 加 `(bind.readout, concept.relay)` 与
  `(bind.readout, output.region)`。
- **`_encode_signal`**：数学感知槽注入条件 `sig_type == "text"` → `in ("text","chat")`
  （`/snn/reply` 是 chat 帧，否则 R 路永不亮；非算式文本 encode 为空 → 普通聊天零变化）。
- **`routers/chat.py`**：`_snn_bit_readout` 兼容 4 位（`value == n & 0b1111`）；
  `snn_reply` 识别 `params["bind"]` → 直接用网内整句（`bind_digit_value` 与
  `snn_bits.value` 不一致只告警），否则仍走规则层 `f"结果是 {_arith_reply}"`。

### 8.20.5 线上 data 声明（gitignored，容器挂载）

`data/snn_subnets.json`：+31 neurons / +82 edges（46→103 条）/ +subnet `bind_readout`（29 节点，
两位 hold 46184/46190 归 latch persist）、latch `allow_out_to` 扩到数字槽与 inh；
`data/neuro_registry.json`：`output_actions` +14（logic_bit1/0、10 数字字、`lexeme:结果是`、
`bind:result`），`next_concept_relay` 抬到 46214。备份 `*.bak_bind_20270101_190646`。
本地直调探针：`subnets applied=[clock, readout, latch, logic_bit, logic_bit2, bind_readout]`、
`topology_diff.ok=true`、`errors=[]`。

### 8.20.6 本地探针实测（`/tmp/local_bind_probe2.py`，读线上快照，不改线上）

| 问题 | BRAIN_BIND_RESULT=1 decision | bits | G | 数字槽 | 整句 |
| --- | --- | --- | --- | --- | --- |
| 3加5等于几 | bind:result | 8 | ✔ | 八 | 结果是 八 |
| 1加1等于几 | bind:result | 2 | ✔ | 二 | 结果是 二 |
| 0加0等于几 | bind:result | 0 | ✔ | 零（VALID 驱动） | 结果是 零 |
| 1加0等于几 | bind:result | 1 | ✔ | 一 | 结果是 一 |
| 2乘4等于几 | bind:result | 8 | ✔ | 八 | 结果是 八 |
| 3减1等于几 | bind:result | 2 | ✔ | 二 | 结果是 二 |
| 9加6等于几 | chat（回落） | 15 | ✔ | 无 | —（>9 无数字槽） |
| 6加6等于几 | chat（回落） | 12 | ✔ | 无 | —（>9 无数字槽） |
| 你好 / 报销 | chat / chat | 0 | ✘ | 无 | — |

- 帧序（3+5）：step0 cArith+cAdd+S3+VALID → step1 L → step2 R+EN → step3 G →
  step4 O3+inh3+BOUT → step5 八 + slot3 + slot_out → step6 relay3。
- `BRAIN_BIND_RESULT=0`（默认）：3+5 / 0+0 / 你好 的 decision 仍 `chat`、
  `chat_reply` 仍是语块（「你好」/「你好呀」），账本照记 `gate_fired=True, digit=八` —— 零回归。

**线上灰度实调（2027-01-01 20:58，`.env` 加 `BRAIN_BIND_RESULT=1` 重建容器，
`/snn/reply` 真调，room SNN 智能体，脚本 `/tmp/live_bind_gray.py`，结果 `/tmp/bind_gray_table.json`）**

| 问句 | decision | conf | snn_bits.value | bits_match | body | event_id |
| --- | --- | --- | --- | --- | --- | --- |
| 3加5等于几 | **bind:result** | 0.8 | 8 | true | 结果是 八 | `$17d2d19c-2b44-48a8-a085-4e7b37812966` |
| 1加1等于几 | **bind:result** | 0.8 | 2 | true | 结果是 二 | `$fc6af298-2c50-4e46-94fa-a58b20e4b63b` |
| 0加0等于几 | **bind:result** | 0.8 | 0 | true | 结果是 零 | `$09e37eae-2481-4f58-a90a-55779291dcf1` |
| 1加0等于几 | **bind:result** | 0.8 | 1 | true | 结果是 一 | `$95f4890c-db99-4659-a84d-37495c1a4d36` |
| 2乘4等于几 | **bind:result** | 0.8 | 8 | true | 结果是 八 | `$3990768d-b00e-42ce-a05c-b85a3bcb9076` |
| 3减1等于几 | **bind:result** | 0.8 | 2 | true | 结果是 二 | `$e5e3d765-f01e-4e36-a547-e1954742f9c1` |
| 9加6等于几 | chat（回落） | 0.8 | 15 | true | 结果是 15 | `$82b3cefe-d270-4564-974e-4d50e4d341ea` |
| 6加6等于几 | chat（回落） | 0.8 | 12 | true | 结果是 12 | `$e5f66fb5-8ad5-4f78-a209-3d6642e06c52` |
| 你好 | chat | 0.8 | 0 | null | 你好 | `$ce5dd81f-2f66-4775-bbc7-ac0c7582de68` |
| 报销 | chat | 0.8 | 0 | null | 同意 | `$754365b6-b5f1-4eb1-be9b-9ab7d0987365` |

- 与 8.20.6 本地探针表 **10/10 一致**：0-9 范围 6 题全部 `bind:result` + 网内整句（中文数字），
  10-15 两题回落 `chat` + 规则层阿拉伯数字，非算术两题 `chat` + 语块、`bits_match=null`。
- 账本（`status.bind_readout`）：`enabled=true, replies=6, overrides=6`，`digits={零:3,八:7,一:2,二:2}`，
  `last_override={mode:"bind", source:"bind_readout", digit:"二", digit_value:2, text:"结果是 二",
  decision:"bind:result", overrode:"chat", overrode_neuron:37}`；启动后已 `applied` 6 子网、`errors=[]`、
  `topology_diff.ok=true`（灰度期间无 `chat bind ... 不一致` / 超时告警）。
- 关闭灰度：还原 `.env`（备份 `.env.bak_bind_gray_20270101_2057`）→ 重建容器 →
  `enabled=false`、`topology_diff.ok=true`；复调 `3加5 → chat / 0.8 / 8 / true / 结果是 8`（回到 §8.19 行为）。
  注：`bind_readout` 账本计数（windows/gate/digit/replies/overrides）随存档/统计持久化，重启后不清零。

### 8.20.7 诚实边界

1. **SNN 仍不算数值**：位值由 `arithmetic.solve`（规则层）求值后注入 S_i + bit_valid；
   网内做的是「位 → 字 → 整句」的译码与整合。
2. **数字字槽只覆盖 0-9**：10-15（6+6=12、9+6=15）G 亮但无数字槽 → `digit=None`
   → decision 保持 `chat` → `snn_reply` 回落规则层 `结果是 {arith}`。要覆盖 10-15
   需两位数字组合（Phase 3）。
   **（2027-01-02 已由 §8.21 覆盖）**：Phase 3 加了 6 个两位整词槽 `十…十五`
   （47130-47135），10-15 走 `bind:result` + 网内整句「结果是 十五」。
3. **默认 on（2027-01-02 灰度转正）**：不设 `BRAIN_BIND_RESULT` 即开启（G 亮 ∧ 数字槽 →
   `bind:result` + 网内整句）；显式 `BRAIN_BIND_RESULT=0` 可回到 §8.19 行为（`chat` +
   规则层 `结果是 {arith}`）。只覆盖 0-9；非算术句不触发（扩样本 30/30，见 §8.20.11）。
   **（2027-01-02 已由 §8.21 扩展）**：覆盖 0-15；模板从 1 个泛化到 2 个
   （`bind:result` / `bind:sum`「一共 八」），线上 26/26。

### 8.20.8 单测与回归

- 新建 `test_bind_readout.py` **28 passed**：常量/静态槽表/内部语块、开关 env、
  账本（gate+digit / digit 无 gate / gate 无 digit / 多数字取 popcount 最大 / 窗口口径 /
  active-only / 语块前缀 / 不抛异常）、`_decode_output` off 零回归 + on 写 bind:result +
  on 但缺 G 或缺数字不改、`_attach_bind_reply`（off/on/无数字/位值决策不被覆盖）、
  `_attach_lexeme_reply` 优先整合、`register_with_nid`、静态槽登记（神经元不存在跳过 /
  存在 12 条 / 幂等）、`seed_structural_lexemes`、`_is_bit_decision` / `_penalty_target`、
  id 区、线上 data 声明一致性。
- `test_development_subnet_guard.py` +2（声明式子网抑制不重连 / 专属区双保险）→ **12 passed**。
- 回归 **10 文件 291 passed / 1 skipped**：`test_bind_readout` + `test_logic_bit_readout` +
  `test_bit_triggers` + `test_development_subnet_guard` + `test_snn_latch` +
  `test_snn_subnet_config` + `test_subnet_topology_diff` + `test_math_concept_gate` +
  `test_cultivate_chain` + `test_chat_snn_bits`。提交 `e01925c`。

### 8.20.9 上线回归①：chat 帧带 `_concept_vector` 时不注入数学槽（`bfec286`）

- **现象**：§8.20 上线后线上实调 `3加5等于几` → `decision=chat, bits_match=null,
  body="你好呀"`（修前 §8.19 为 `snn_bits=8 / bits_match=true / 结果是 8`）。
- **原因**：`_encode_signal` 对 `text/chat` 帧无条件注入数学感知槽（`_last_math_slots`
  → `CONCEPT_NID` 那批神经元）。v2 coordinator 路径的 chat 帧带 `_concept_vector`，
  数学概念由向量通道驱动（`cArith233` / `cAdd234`），`_mt.CONCEPT_NID` 不放电 →
  `_fired_math_concepts` 返回 `{}`（三态门的「SNN 说不是算式」）→ `chat.py` 不走算术分支
  → 回落语块「你好呀」。
- **修复**：注入条件加 `not _has_cv`（`_has_cv = bool((signal.payload or {}).get("_concept_vector"))`）
  —— 有概念向量时保持 `None` → 规则 solve；纯文本 chat 帧仍注入。
  单测 `test_chat_math_slots_only_without_concept_vector`（`test_bind_readout.py`）。
- **实调（修后）**：3加5 → `chat / 0.8 / value=8 / bits_match=true / 结果是 8`；
  2乘4 → 8 ✔；1加0 → 1 ✔；你好 → `chat / value=0 / bits_match=null / 你好`。

### 8.20.10 上线回归②：发育器把声明式子网抑制当「死抑制」重连（`8ee9fe2`）

- **现象**：重启后 `topology_diff.ok=false`，`edges_undeclared` 12 条
  （`46205/6/7 → 149/705/6792/613/158/6182/6186/45147/253/252`，`46208 → 6482/7173/7175`，
  权重全是 `-0.3`），且 `edges_missing` 20 条、`neuron_mismatch` 3 条
  （`46205/6/7 threshold=1.0`，声明 0.5）→ **子网配置校验失败整份不应用**
  （`applied=[]`，`errors` 3 条：声明式不静默改已存在神经元）。
- **原因**：`bind_readout` 的 `inh_0..3`（46205-46208）拓扑是手写的，`fire_count==0` 是
  正常状态。发育器四条路径把它当死抑制处理：
  1. `_fill_inhibition_gaps` 步骤 1 `_dead_cands`：先 pop 掉全部出边（含声明边）再
     `_connect_inhibitory_outputs` 随机接活跃兴奋；
  2. `_dead_inh_pool` / `_next_inh_id`：把它当可复用 ID 交给 `_revive_dead_inh`；
  3. `_revive_dead_inh`：阈值重置 `1.0` + 清空入出边 + 重连（阈值 1.0 就此落盘）；
  4. `recycle_zero_neurons` 的 `lowact_inh`：`fire_count<=floor` 的低活性抑制回收。
- **修复**：新增 `_is_declared_subnet_neuron(x)`（`subnet != ""` 或 `id ∈
  id_zones.SUBNET_ZONES`，即 46183-46213 整个 bind.readout 区），四处守卫：
  `_fill_inhibition_gaps._dead_cands`、`_dead_inh_pool`、`recycle_zero_neurons.lowact_inh`、
  `_revive_dead_inh` 入口兜底（拒绝复活并 warn）；`_repair_dormant_inhibitory` 改用同一助手。
- **存档离线修复**（`data/` 为运行数据，不入库；备份 `*.bak_inhfix_*`）：
  - `snn_network.json`：46205-46207 `threshold` 1.0 → 0.5；删掉 12 条越界出边
    （206980 → 206968 条边）。
  - **坑：`.bin` 缓存优先**——容器 env `BRAIN_SNN_BIN=write`，`snn_vectorized` 读存档时
    同目录 `.bin` 存在就优先读 `.bin`（`snn_network.bin`），只改 JSON 会被旧 `.bin`
    覆盖回来。正确做法：停容器 → 移走 `snn_network.bin`（备份）→ 改 JSON → 启容器
    （从 JSON 读，重建 `.bin`）。
  - `snn_subnets.json`：`edges_drop` 补齐两轮观察到的 21 条越界边（12 + 9），
    加载时删除 + `connect` 拒绝重建 + `topology_diff` 不算 undeclared。
- **验证（重启后）**：`applied=['clock','readout','latch','logic_bit','logic_bit2',
  'bind_readout']`、`errors=[]`、`topology_diff.ok=true`（`edges_missing=[] /
  edges_undeclared=[] / neuron_mismatch=[]`）、`bind_readout.enabled=false`（当时默认 off）、
  存档中 46205-46208 阈值 0.5、出边只有数字槽 46195-46204；实调 3加5 / 2乘4 / 1加0 / 你好
  同 §8.20.9 表。注：启动后第一次实调遇 coordinator `snn timeout (2594ms > 2000ms)`
  → 降级 `decision=no_action/conf=0/snn_bits=null/body=结果是 8`（冷启动瞬时，非回归），
  稳定后复调正常。
- **单测**：`test_development_subnet_guard.py` +4（`_fill_inhibition_gaps` 保留声明边 /
  `_dead_inh_pool` 排除 / `_revive_dead_inh` 拒绝 / `recycle_zero_neurons` 跳过）→ **16 passed**；
  `test_bind_readout.py` 29→**30 passed**（+ `test_live_config_drops_spurious_inh_edges`）；
  回归 12 文件 **314 passed / 1 skipped**。

### 8.20.11 灰度转正（2027-01-02）：扩样本 30 条实调 → `BRAIN_BIND_RESULT` 默认 on

- **扩样本灰度实调**（`.env` 加 `BRAIN_BIND_RESULT=1` 重建容器后 `/snn/reply` 真调，脚本
  `/tmp/live_bind_expand.py`，结果 `/tmp/bind_expand_table.json`）：**30/30 符合预期**——
  算术 0-9 共 15 题全部 `bind:result` + 网内中文整句（`bits_match=true`）；算术 10-15 共 4 题回落
  `chat`（阿拉伯数字 `结果是 12/15`）；含数字业务句 6 / 长句 2 / 闲聊 3 共 11 题**无一被
  `bind:result` 覆盖**（`chat` 或 `no_action`，`snn_bits=0/null`）。


| 组 | 问句 | decision | conf | bits | body | event_id |
| --- | --- | --- | --- | --- | --- | --- |
| A | 3加5等于几 | bind:result | 0.8 | 8 | 结果是 八 | `$66e4196a-9dc7-4ff2-a325-89e7b4723cb7` |
| A | 1加1等于几 | bind:result | 0.8 | 2 | 结果是 二 | `$6d696a5e-910c-4fdb-bb96-1edfe9941dd6` |
| A | 0加0等于几 | bind:result | 0.8 | 0 | 结果是 零 | `$e7e47a36-d2e4-420d-ba45-9c610d6f2753` |
| A | 1加0等于几 | bind:result | 0.8 | 1 | 结果是 一 | `$6a0db310-6af7-42bc-8055-386ab2f263ed` |
| A | 2乘4等于几 | bind:result | 0.8 | 8 | 结果是 八 | `$1949f598-a1f2-4ea0-9a21-a8065807aa25` |
| A | 3减1等于几 | bind:result | 0.8 | 2 | 结果是 二 | `$315ee652-cf64-4cf2-9e79-6fc2674e5c24` |
| A | 4加2等于几 | bind:result | 0.8 | 6 | 结果是 六 | `$af3d4ef7-a585-4acf-82a2-9fa7c31e9749` |
| A | 5减5等于几 | bind:result | 0.8 | 0 | 结果是 零 | `$450c74fa-e8e7-4668-84c3-7376fa5e9fd2` |
| A | 2加2等于几 | bind:result | 0.8 | 4 | 结果是 四 | `$69eacf07-9790-4793-993d-ee9c7514edb7` |
| A | 3乘3等于几 | bind:result | 0.8 | 9 | 结果是 九 | `$51ea64e3-1fec-49cb-8799-b46d539d3dda` |
| A | 4加4等于几 | bind:result | 0.8 | 8 | 结果是 八 | `$33e234f3-7821-4749-954b-c400ac950ac3` |
| A | 6减2等于几 | bind:result | 0.8 | 4 | 结果是 四 | `$c545a459-a7c0-4794-80cd-378a3a8243d4` |
| A | 7减3等于几 | bind:result | 0.8 | 4 | 结果是 四 | `$f5e06c29-30d5-4ea0-be8d-07510ccf613d` |
| A | 2乘2等于几 | bind:result | 0.8 | 4 | 结果是 四 | `$4bb5bf09-4199-4e96-a614-af4903164073` |
| A | 5加3等于几 | bind:result | 0.8 | 8 | 结果是 八 | `$5535c5b1-9d8d-43f7-9945-e2854e5adfaf` |
| B | 9加6等于几 | chat | 0.8 | 15 | 结果是 15 | `$d01cb24c-34e9-45fc-b912-d27c585abcda` |
| B | 6加6等于几 | chat | 0.8 | 12 | 结果是 12 | `$20e10966-98c7-42ea-8338-b3acd4b5adbd` |
| B | 8加7等于几 | chat | 0.8 | 15 | 结果是 15 | `$65d4a06f-9e26-42fe-b6ed-9bda2ddc597a` |
| B | 7加8等于几 | chat | 0.8 | 15 | 结果是 15 | `$7edf0f06-0e21-4d37-8b01-f357c6a6d5e4` |
| C | 帮我报销 300 元 | chat | 0.8 | 0 | 同意 | `$a06867c4-5cb1-4c7b-a739-de48415f9a4b` |
| C | 请审批 500 元报销 | chat | 0.8 | 0 | 通过 | `$608d08a7-543e-439e-80fd-0428e7bbaec9` |
| C | 会议室 3 楼 5 号 | chat | 0.8 | 0 | 会议安排如下 | `$6786d4f3-a1b2-4687-9dff-c4c74179d91c` |
| C | 我买了 3 个苹果花了 15 元 | chat | 0.8 | 0 | 今天天气怎么样 | `$d632b0e8-62d2-4060-a686-0ccac4dd9ecc` |
| C | 今天气温 8 度 | chat | 0.8 | 0 | 今天天气怎么样 | `$87921db7-1d36-4cbd-aafc-ca736cd08390` |
| C | 这个项目有 6 个阶段 | chat | 0.8 | 0 | 项目 | `$dc67be5e-8d6c-4a2a-8738-c619de5f45f6` |
| D | 我们团队下周要去上海出差三天，预算大概两千元，请帮我安排一下行程 | no_action | 0.0 | None | （JSON，snn_bits=null） | `$21a6121a-70ef-4494-9b46-a374ef176b3e` |
| D | 请把昨天的会议纪要整理一下发给所有参会同事 | chat | 0.8 | 0 | 会议时间已更新 | `$3c165444-ebc9-4f9e-815a-ffc69c835f6c` |
| E | 你好 | chat | 0.8 | 0 | 你好 | `$12311d57-8379-47d4-b7a2-28298f516537` |
| E | 谢谢 | chat | 0.8 | 0 | 不客气 | `$3cfdb24f-73ef-4c09-bca6-11ba0e05cf29` |
| E | 报销 | chat | 0.8 | 0 | 同意 | `$b7eaf54e-94ef-4e9b-84cd-1a1a09bf49fd` |

- 账本增量：`replies 6→21`、`overrides 6→21`（**+15 恰为组 A 题数**，组 B-E 零 override），
  `digits` +15：`零+2（0加0/5减5）、一+1、二+2、四+4、六+1、八+4、九+1`。

- **长句超时与开关无关（对照实验）**：灰度下第 1 条长句（团队出差行程）遇
  `region snn timeout after 2364ms (budget 2000ms)` → 降级 `no_action / conf 0 / snn_bits null`；
  关灰度后（`.env` 还原重建）同句复跑 5183ms `chat 0.8`，第 2 条长句（会议纪要）耗时 55447ms
  `no_action`（`snn timeout after 54974ms`，coordinator slow 54977ms，snn_aux=3003ms）。
  两种模式下长句均偶发超时 → 属既有 coordinator 慢路径（长句语义/SNN 慢），非 bind 回归；
  灰度期间无 `chat bind ... 不一致` 告警。

- **转正改动**：`_bind_result_enabled()` 默认 `"0"` → `"1"`（显式 `0/false` 仍可关闭，每次重读 env）；
  `test_bind_readout.py`：`test_bind_result_enabled_env` 默认改断言 True、
  `test_decode_output_off_keeps_decision` / `test_attach_bind_reply_off_returns_false` 改显式
  `BRAIN_BIND_RESULT=0`、新增 `test_attach_bind_reply_default_on` → **31 passed**；
  回归 12 文件（bind_readout / logic_bit_readout / bit_triggers / development_subnet_guard /
  snn_latch / snn_subnet_config / subnet_topology_diff / math_concept_gate / cultivate_chain /
  chat_snn_bits / inhibition_fill / inhibitory_balance）**341 passed / 1 skipped**。

- **上线**：`docker compose build nebula-interface && docker compose up -d --no-deps nebula-interface`
  （`.env` 不含 `BRAIN_BIND_RESULT`，容器 env 无该变量）→ `bind_readout.enabled=true`、
  `applied` 6 子网（clock/readout/latch/logic_bit/logic_bit2/bind_readout）、`errors=[]`、
  `topology_diff.ok=true`。

- **转正后复核（不设任何环境变量）**：`3加5→bind:result 结果是 八/8`、`0加0→零/0`、
  `2乘4→八/8`、`4加2→六/6`（conf 0.8，bits_match=true）；`9加6→chat 结果是 15`；
  `帮我报销 300 元→chat 同意`、`会议室 3 楼 5 号→chat 会议安排如下`、`你好→你好`、
  `谢谢→不客气`；账本 `replies/overrides 21→25`（+4 恰为 4 道 bind 题），
  `last_override={mode:"bind", digit:"六", digit_value:6, text:"结果是 六", decision:"bind:result",
  overrode:"chat", overrode_neuron:37}`；期间无 `snn timeout` / `不一致` 告警。

- **回退开关**：`.env` 写 `BRAIN_BIND_RESULT=0` 重建容器即回到 §8.19 行为
  （`chat` + 规则层 `结果是 {arith}`；单测 off 两例覆盖）。

---

## §8.21 Phase 3（两位数字字槽 10-15）+ 泛化 `bind:<X>` 模板（2027-01-02）

**背景**：§8.20 转正后还剩两条（§8.20.7 诚实边界 2/3）：① 数字字槽只覆盖 0-9，
10-15 的算术题 G 亮但无字可读 → 回落规则层阿拉伯数字；② 绑定门只有 `bind:result`
一个模板（引导语只有「结果是」），非算术场景（汇总/合计类结论）用不上。本节两项
一起落地：

- **Phase 3**：新增 6 个两位整词槽 `十…十五`（值 10-15），走与 0-9 完全同一条
  「位模式（hold 兴奋 / inh 抑制）→ 阈值」公式，网内能说出「结果是 十五」；
- **模板泛化**：`_BIND_TEMPLATES` 模板表（表序 = 优先级），新增第二个模板
  `bind:sum`（R = `lexeme:一共`，由文字线索输入槽驱动）→ 输出「一共 八」。

### 8.21.1 节点布局（`id_zones.bind.templates` = (47130, 47140)，10 个静态节点，子网 `bind_templates`）

| 区块 | nid | 说明 |
| --- | --- | --- |
| 两位数字字槽 | 47130 十 / 47131 十一 / 47132 十二 / 47133 十三 / 47134 十四 / 47135 十五（output，decay 0.01） | 动作名 `lexeme:十…十五`，覆盖 10-15 |
| `bind:sum` 链 | 47136 `lexeme:一共`（output，R 槽）/ 47137 `G_sum`（exc，thr 1.0，**decay 0.85**）/ 47138 `bind:sum`（output）/ 47139 线索输入槽（input，thr 0.5） | L 46210 0.6 + R 47136 0.6 → G_sum → 输出槽 |

**两位数字字槽阈值**（与 0-9 同公式 `2.5 × (popcount(v) − 0.6)`，4 位二进制读出的
10-15 不能按十进制「十位/个位」拆回位模式——11=1011 的低三位是 3 而不是 1，没有 4 位
BCD——所以用 6 个整词槽各配自己的位模式）：

| 字 | 值 | 4 位模式 | popcount | 阈值 | 位=1（hold 2.5/step2） | 位=0（inh 10.0/step1） |
| --- | --- | --- | --- | --- | --- | --- |
| 十 | 10 | 1010 | 2 | 3.5 | H1 46184 / H3 45270 | inh0 46205 / inh2 46207 |
| 十一 | 11 | 1011 | 3 | 6.0 | H0 46190 / H1 46184 / H3 45270 | inh2 46207 |
| 十二 | 12 | 1100 | 2 | 3.5 | H2 45271 / H3 45270 | inh0 46205 / inh1 46206 |
| 十三 | 13 | 1101 | 3 | 6.0 | H0 46190 / H2 45271 / H3 45270 | inh1 46206 |
| 十四 | 14 | 1110 | 3 | 6.0 | H1 46184 / H2 45271 / H3 45270 | inh0 46205 |
| 十五 | 15 | 1111 | 4 | 8.5 | H0 46190 / H1 46184 / H2 45271 / H3 45270 | （无） |

- 每个字 4 条入边（popcount 条 hold + (4−popcount) 条 inh，权重/步长与 0-9 相同）
  + 1 条出边 `字 → bind_l 46210 0.5/step1`（让 L 知道「有数字字读出」）。
- `bind:sum` 4 条边：`47139 → 47136 1.2/step1`、`47136 → 47137 0.6/step1`、
  `46210 → 47137 0.6/step1`、`47137 → 47138 1.2/step1`。
- 合计 +10 神经元 / +34 边（两位字 30 条 + sum 4 条）。

### 8.21.2 模板表 `_BIND_TEMPLATES`（表序 = 优先级）与 `G_sum` 的 decay

| 模板 | decision | R 槽（语言侧「要说这句引导语」） | R 输入 | G | 输出槽 | 前缀 |
| --- | --- | --- | --- | --- | --- | --- |
| `sum` | `bind:sum` | 47136 `lexeme:一共` | 47139 线索输入槽 1.2（`_encode_signal` 在 text/chat 帧文本命中线索词时注入） | 47137（thr 1.0，**decay 0.85**） | 47138 | 一共 |
| `result` | `bind:result` | 46211 `lexeme:结果是` | 算术中继 45153/45154/45461/45510 各 1.2 | 46212（thr 1.0，decay 1.0） | 46213 | 结果是 |

- 两模板共享 `bind_l`（46210）与 16 个数字字槽（0-15）；**选哪个看 R 谁亮**
  （「要说哪句引导语」）。L 的输入扩为：`bit_valid 1.2 ∨ 4 位槽_out 0.5 ∨ 16 数字字槽 0.5
  ∨ 数学中继 45154/45461/45510 0.5`（中继/槽单路亚阈，必须有真读出）。
- **`G_sum` decay 0.85（不是 1.0）**：`sum` 模板的 L（46210）在算术帧里先亮、R（47136）
  要等线索输入槽 47139 的下一拍才亮；decay 1.0 时 L 的残膜 0.6 + R 0.6 仍可过阈（方向对，
  但纯算术题里 G_sum 会**在 R 从未亮**的情况下被 L 的二次放电顶起来）。0.85 的取舍：
  L 先亮、R 晚一步时 `0.6 + 0.6×0.85 = 1.11 ≥ 1.0` 仍可过阈；而 L 在 step6 的二次放电
  （位槽 out + 数字字各 0.5 → 1.0）留下的残膜 `0.6×0.85⁵ + 0.6 < 1.0` 不过阈。
  （离线探针上 decay 0.85 已能让纯算术题不再点亮 G_sum；**线上运行时仍会亮**，见 8.21.5
  诚实边界 4 → 由「R 必亮」规则兜底。）
- **`_encode_signal` 线索注入**：`sig_type in ("text","chat")` 且 payload 文本
  `_bind_sum_cue(text)`（含 `一共/总共/合计/加总/求和` 任一）→ 向 input_neurons 追加 47139
  并记 `self._last_bind_cue`；非线索句不注入（零变化）。

### 8.21.3 模板选中规则（`_record_bind_readout`，R 必亮）

- 逐模板账本 `templates[name] = {decision, gate_nid(=out_nid), gate_fired,
  gate_fires_in_window, r_nid, r_fired, l_nid, l_fired, prefix, text}`；
  `text = f"{前缀} {数字字}"` 仅当 **该模板 G 亮 ∧ R 亮 ∧ 有数字字**。
- 选中条件：按表序第一个 **G 亮 ∧ R 亮 ∧ 有数字字** 的模板；无 → `template=None`、
  `decision=None`、`text=None`。
- **R 必亮（2027-01-02 线上实测后加）**：线上纯算术题（无题词）出现
  `sum.gate_fired=True, r_fired=False` → 若只看 G，会被 `bind:sum` 选中输出
  「一共 八」（首轮线上 14/26 题模板名错、整句错）。根因是 G_sum 在 L 二次放电残膜下
  误放（离线探针 + decay 0.85 不复现，运行时差异未定位）。模板身份以 R 槽
  （`lexeme:结果是` / `lexeme:一共`）为准：R 亮才说明「要说这句引导语」。
- 顶层字段：`template / decision / text` 取选中模板；`gate_fired` = 任一模板 G 亮；
  `gate_nid / gate_fires_in_window / l_nid / l_fired / r_nid / r_fired` 取选中模板
  （未选中取 `result`）；`digit / digit_nid / digit_value / digits_fired` 覆盖 0-15。
- `_stats["bind_readout_templates"]` 记各模板选中次数；`status()["bind_readout"]`
  新增 `templates`、`template_overrides`、`last.templates`。

### 8.21.4 代码改动

- **`services/brain/snn_region.py`**：常量区新增 `_BIND_TEEN_TEXTS/_BIND_TEEN_BASE_NID/
  _BIND_TEEN_SLOTS/_BIND_WORD_SLOTS`（nid→(文本,值) 0-15）、`_BIND_SUM_R_NID/
  _BIND_SUM_GATE_NID/_BIND_SUM_SLOT_NID/_BIND_SUM_CUE_NID/_BIND_SUM_CUES`、
  `_BIND_TEMPLATES`（sum 在前、result 在后）、`_BIND_DECISIONS`（派生）、
  `_INTERNAL_LEXEMES`（模板 R 语块 + 16 数字字 = 18 条）、`_STATIC_OUTPUT_SLOTS`
  （16 数字字 + 2 R 语块 + 2 bind 输出 = 20 条）、`_bind_sum_cue()`；
  `_encode_signal` 线索注入（47139）；`_record_bind_readout` 重写（逐模板账本 +
  R 必亮选中）；`_decode_output` bind 块改判 `decision ∧ text`，
  `decision_slot` 增 `template/decision`；`_attach_bind_reply` 读账本
  `decision/template/text`，params 增 `bind_template`；`status()` 增
  `templates/template_overrides`。
- **`services/brain/id_zones.py`**：`ZONES["bind.templates"]=(47130,47140)`；
  `SUBNET_ZONES` 加 `bind.templates`；`_ALLOWED_OVERLAP` 加
  `(bind.templates, concept.relay)`、`(bind.templates, output.region)`；ZONES 28→**29**。
- **`services/brain/lexeme.py`**：`_STRUCTURAL_SEEDS` 扩到 **18** 条（`lexeme:结果是`、
  `lexeme:一共`、`lexeme:零…十五`）→ `seed_structural_lexemes()` 返回 18。
- **`services/brain/arithmetic.py`**：「和字句」算加法——`is_arithmetic` 与
  `solve_compare` 都加规则「数字 + 和/与/跟/同 + 数字 + 加法线索词
  （相加|加起来|的和|之和|一共|总共|合计|求和|加总）」→ 视为加法；
  `solve_compare` 对这类句提前 `return None`（否则「是多少」的「是」被当比较词 →
  「等于不成立」）；`normalize_expr` 原已有线索词替换「和/与」→「+」。
- **`services/brain/cognitive_coder.py`**：`_text_to_concepts` 同口径 `_m_sum_cue`
  → 补 `arithmetic=0.85`、`math_add=0.85`（要求「和」两侧都是数字，不误伤
  「我和同事一共 3 人」；「3和5哪个大」无线索词不算）。
- **`routers/chat.py`**：响应体增 `bind_template`；`chat bind(...)` 不一致告警带模板名。
- **`_bit_triggers` / `_is_bit_decision` / `_penalty_target` 未改**（`_BIND_DECISIONS`
  已是集合，`bind:sum` 自动纳入表达层不归一成 `chat`、教师判错不惩罚读出链）。

### 8.21.5 线上 data 声明（gitignored，容器挂载）

`data/snn_subnets.json`：neurons 46→56、edges 103→137、subnets 7 条（新增
`bind_templates` 10 节点 47130-47139，`47137 decay=0.85`）、latch `allow_out_to`
加 47130-47135（两位字槽走同一 hold 门）；`data/neuro_registry.json`：
`output_actions` 110 条（+`lexeme:十…十五`、`lexeme:一共`、`bind:sum`）。备份
`*.bak_bind_tpl_20270102_124214`；`snn_network.bin` 已移走备份（`.bin` 缓存优先，
改 JSON 需停容器→移 `.bin`→启容器重建）。

**上线**：`docker compose build nebula-interface && docker compose up -d --no-deps
nebula-interface` → `applied=['clock','readout','latch','logic_bit','logic_bit2',
'bind_readout','bind_templates']`、`errors=[]`、`neurons_created=[]`（节点已在存档）、
`topology_diff.ok=true`（`neurons_missing/neuron_mismatch/edges_missing/edge_mismatch/
edges_undeclared` 全空）。

### 8.21.6 本地探针实测（`/tmp/local_bind_tpl_probe.py`，读线上快照，payload 带 `_concept_vector`）

22 题 **22/22**（`ALL_OK True`）：0-9 与 10-15 共 14 题 `bind:result`（含 9加6/6加6/
7加8/8加7/10加0…10加4），`3和5一共是多少 / 3加5一共是多少 / 2和3总共多少 / 4加4合计多少`
4 题 `bind:sum`（一共 八 / 八 / 五 / 八），`9加7`（16>15 溢出）、`你好`、`谢谢`、`报销 300 元`
4 题 `chat` 不触发；账本 `templates {result:14, sum:4}`。

> 探针口径坑：payload 必须带 `"_concept_vector": _text_to_concepts(q)`（模拟 v2 真实
> 路径），否则 `_encode_signal` 注入数学感知槽、数学中继/概念路径与真实不一致，位读出
> 大面积 `bits=0`（§8.20.9 同一原因）。

### 8.21.7 线上实调（`/tmp/live_bind_tpl.py`，26 题，`/snn/reply` 真调，结果 `/tmp/bind_tpl_live_table.json`）

**26/26 符合预期**（`mismatch: 0 / 26`）：

| 组 | 问句 | decision | conf | bits | body | bind_template | event_id |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | 3加5等于几 | bind:result | 0.783 | 8 | 结果是 八 | result | `$4efecc9a-df5c-4158-95e2-d11dbcf49499` |
| A | 1加1等于几 | bind:result | 0.79 | 2 | 结果是 二 | result | `$845bdd60-bfaf-457f-aa2a-063b35726d5a` |
| A | 0加0等于几 | bind:result | 0.792 | 0 | 结果是 零 | result | `$71c733fd-501a-420e-b444-e87571b67820` |
| A | 2乘4等于几 | bind:result | 0.8 | 8 | 结果是 八 | result | `$01b3cca5-f1fd-4686-8348-526b4259e33e` |
| A | 3减1等于几 | bind:result | 0.8 | 2 | 结果是 二 | result | `$a7e17219-1b72-40fa-81e3-12567ebd5177` |
| A | 4加2等于几 | bind:result | 0.783 | 6 | 结果是 六 | result | `$09bbae1c-5d1a-46ce-bcbb-1f1f54365bb5` |
| B | 9加6等于几 | bind:result | 0.782 | 15 | 结果是 十五 | result | `$9b987984-a996-49f0-83a8-46f7ef7c5217` |
| B | 6加6等于几 | bind:result | 0.783 | 12 | 结果是 十二 | result | `$b687e8d1-0c9b-4538-b68d-64e65447dbc1` |
| B | 7加8等于几 | bind:result | 0.783 | 15 | 结果是 十五 | result | `$7dda5e1a-fbd3-4cf3-822c-88d66babd38f` |
| B | 8加7等于几 | bind:result | 0.783 | 15 | 结果是 十五 | result | `$e5e34008-3225-48f6-aef0-b67b0cd74266` |
| B | 10加0等于几 | bind:result | 0.783 | 10 | 结果是 十 | result | `$3b0a9187-5f4b-4292-b348-23376ee34fda` |
| B | 10加1等于几 | bind:result | 0.783 | 11 | 结果是 十一 | result | `$e5ef0a4e-f544-4194-a8bc-27344c72f41b` |
| B | 10加2等于几 | bind:result | 0.783 | 12 | 结果是 十二 | result | `$38a2f2b7-d937-4c13-a53a-278c95e670e5` |
| B | 10加3等于几 | bind:result | 0.783 | 13 | 结果是 十三 | result | `$4e1880bb-cf6f-4a06-8ba4-608d703202e1` |
| B | 10加4等于几 | bind:result | 0.783 | 14 | 结果是 十四 | result | `$f99949ab-ee34-4f5e-b627-42c23a636f03` |
| C | 3和5一共是多少 | bind:sum | 0.78 | 8 | 一共 八 | sum | `$d3873c9d-be5b-4a3b-8edb-b22f044bac4d` |
| C | 3加5一共是多少 | bind:sum | 0.78 | 8 | 一共 八 | sum | `$dade43d1-2b53-4c35-9543-d45a878230c8` |
| C | 2和3总共多少 | bind:sum | 0.783 | 5 | 一共 五 | sum | `$6ccaf72d-49d9-4ed9-9f3c-ed93500eeef7` |
| C | 4加4合计多少 | bind:sum | 0.781 | 8 | 一共 八 | sum | `$8b27e518-56c1-4bc2-9863-bc4662c6e09a` |
| D | 9加7等于几 | chat | 0.777 | 0 | 结果是 16 | null | `$d74da5f9-6935-4506-a95b-70db19092288` |
| D | 我和同事一共 3 人 | chat | 0.8 | 0 | 抱歉 | null | `$f1bec648-c96d-490a-9fd4-9a4209620bcd` |
| D | 这个月一共花了 300 元 | chat | 0.8 | 0 | 我回来了 | null | `$6d7d5699-e58a-4b42-96c5-a31927da0227` |
| D | 会议室 3 楼 5 号 | chat | 0.8 | 0 | 会议安排如下 | null | `$2fb96d13-4e36-4fe8-bb66-5ec60c7f824f` |
| D | 你好 | chat | 0.8 | 0 | 你好 | null | `$1c5aadc5-a1e1-4bc7-883e-12637a0d42cc` |
| D | 谢谢 | chat | 0.8 | 0 | 不客气 | null | `$decba310-e23d-4c52-8a60-be5007b763a9` |
| D | 报销 | chat | 0.8 | 0 | 同意 | null | `$7e46da8f-cfec-4f56-a1dc-b9b103b6c50f` |

- A/B 组 15 题全部 `bind:result` + 网内整句（中文数字 0-15），`bits_match=true`；
  C 组 4 题 `bind:sum`「一共 X」；D 组 7 题无一被 bind 覆盖（`9加7` 溢出回落规则层
  阿拉伯数字「结果是 16」，线索词业务句/闲聊 `chat`）。
- 账本 `status.bind_readout`：`templates/template_overrides` 随实调增长；
  `last.templates` 逐模板 `{decision, gate_nid(=out_nid), gate_fired, gate_fires_in_window,
  r_nid, r_fired, l_nid, l_fired, prefix, text}`；`last.template=null, text=null`
  （最后一题「报销」无线索）。
- 首轮线上（R 必亮规则之前）暴露的问题与修复：14/26 题模板名/整句错（纯算术题被
  `bind:sum` 选中「一共 八」），逐帧定位为 step6 L 二次放电 → step7 G_sum 误放
  （`sum.gate_fired=True, r_fired=False`；`/snn/neuron?nid=47137` fire_count=21，
  权重核对无误）→ 加「R 必亮」选中规则后复跑 **26/26**。

### 8.21.8 单测与回归

- `test_bind_readout.py` **40 passed**：新增 `test_bind_templates_table_and_word_slots`
  （表序 sum→result、`_BIND_DECISIONS`、`_BIND_WORD_SLOTS` 0-15、`_INTERNAL_LEXEMES` 18、
  `_STATIC_OUTPUT_SLOTS` 20）、`test_ledger_teen_word_slot`（十二 → digit_value 12）、
  `test_ledger_sum_template_selected_and_priority`（两模板 G 同亮时取表序 sum；
  仅 result 亮取 result）、`test_ledger_gate_without_r_not_selected`（G_sum 亮但 R 未亮 →
  不选中）、`test_decode_output_on_writes_bind_sum_decision`、
  `test_attach_bind_reply_sum_template`（params 带 `bind_template="sum"`）、
  `test_bind_templates_zone_declared`、`test_encode_signal_injects_sum_cue_slot`
  （线索词注入 47139 / 非线索不注入）、`test_sum_cue_concept_tagged_arithmetic`；
  `test_live_config_declares_bind_readout` 补 teen 阈值/边/`47137 decay==0.85`/
  `bind_templates` 子网/latch `allow_out_to` 断言；账本用例补齐 R 放电。
- `test_arithmetic.py`：`test_conjunction_is_addition` 扩「3和5一共是多少 / 2和3总共多少 /
  4与4合计多少 / 2和3的和是多少」；`test_non_arithmetic_not_detected` 扩「我和同事一共 3 人 /
  3和5哪个大」；`test_real_arithmetic_detected` 扩三条和字句。
- `test_id_alloc.py`：`ZONES:29`（HEAD 28 + `bind.templates`）。
- **回归 13 文件 393 passed / 1 skipped**：`test_bind_readout` + `test_logic_bit_readout` +
  `test_bit_triggers` + `test_development_subnet_guard` + `test_snn_latch` +
  `test_snn_subnet_config` + `test_subnet_topology_diff` + `test_math_concept_gate` +
  `test_cultivate_chain` + `test_chat_snn_bits` + `test_arithmetic` + `test_id_alloc` +
  `test_chitchat_subconcepts`。

### 8.21.9 诚实边界

1. **读出仍只到 15**：4 位位读出 0≤v≤15，`bit_valid` 对 >15 不触发 → `9加7=16` 不 bind
   （回落规则层「结果是 16」）。要 16-99 需加读出位 + 更多整词槽，不在本节。
2. **两位字是整词槽，不是 BCD**：`十…十五` 各是一个独立 output 槽（配自己的位模式），
   不是「十位字 + 个位字」组合；11=1011 无法拆成十位 1/个位 1。加 16-99 的成本是
   每值一个槽 + 5 条边，按需再议。
3. **SNN 仍不算数值**：位值仍由 `arithmetic.solve` 求值注入；网内做的是「位 → 字（0-15）
   → 模板引导语 → 整句」的译码与整合。`bind:sum` 的线索词是闭集（5 个），「一共」等由
   `_encode_signal` 注入 input 槽；线索词业务句（我和同事一共 3 人）不构成算式 → 数学侧
   不触发位/valid → L 不亮 → 不出 bind。
4. **线上 `G_sum` 误放的运行时差异未定位**：离线探针（含 decay 0.85 与 vectorized/view 模式）
   不复现，线上容器（vectorized+view）纯算术题仍见 `sum.gate_fired=True, r_fired=False`
   （L 二次放电残膜顶起）。已由「R 必亮」选中规则兜底（模板身份以 R 槽为准）；G 误放本身
   留在网内（不影响输出，账本 `last.templates.sum.gate_fired` 可见），后续若定位可再收紧。
5. **模板只有两个**：`bind:result`、`bind:sum`。新增模板 = data 声明一条
   「线索输入槽 → R 语块 → G → 输出槽」链 + `_BIND_TEMPLATES` 加一项 + 注册表加动作名
   + `_STATIC_OUTPUT_SLOTS` 自动派生，选择逻辑不用改（表序即优先级）。
6. **开关**：`BRAIN_BIND_RESULT=0` 一次关全部 bind 模板（含 sum）→ 回到 §8.19 行为
   （`chat` + 规则层）；拓扑仍在网内运行、账本照记。
7. **长句偶发 coordinator `snn timeout`** 与 bind 无关（§8.20.11 已对照实验），本表 26 题
   无超时。
