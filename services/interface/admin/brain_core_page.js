// ZZCC 管理平台 — Brain Core 类脑中枢看板
// 数据源: /api/v1/brain/core/status
// 展示: 运行状态 / tick / 信号处理 / 内源时间感知 / 记忆 / 推理统计 / 配置

let brainCoreState = null;

async function renderBrainCore(container) {
  container.innerHTML = '<div class="loading">加载中...</div>';
  try {
    const status = await apiGet('/brain/core/status');
    brainCoreState = status;
    // 并行拉 SNN readiness(自主接管评分)
    let snnStatus = null;
    try {
      snnStatus = await apiGet('/brain/snn/status');
    } catch (e) { /* SNN 状态拉取失败不阻塞看板 */ }
    drawBrainCore(container, status, snnStatus);
  } catch (e) {
    container.innerHTML = `<div class="error-box">加载失败：${e.message}</div>`;
  }
}

function drawBrainCore(container, status, snnStatus) {
  const cfg = status.config || {};
  const stats = status.stats || {};
  const endo = status.endogenous || {};
  const mem = status.memory || {};
  const sem = status.semantic || {};
  const wm = status.working_memory || {};
  const reasoning = status.reasoning || {};
  const rulesLoaded = status.rules_loaded ?? '-';
  const actions = status.actions || [];

  const running = status.running;
  const runTag = running ? 'tag-green' : 'tag-red';
  const runText = running ? '运行中' : '已停止';

  // 内源阶段
  const phaseMap = {
    active: ['tag-green', '活跃'],
    quiet: ['tag-yellow', '安静'],
    rest: ['tag-blue', '休息'],
  };
  const [phaseCls, phaseText] = phaseMap[endo.phase] || ['tag-blue', endo.phase || '-'];

  // 信号处理率
  const gated = stats.signals_gated_out ?? 0;
  const seen = stats.signals_seen ?? 0;

  // 推理命中率
  const l1c = reasoning.l1_calls || 0, l1h = reasoning.l1_hits || 0;
  const l2c = reasoning.l2_calls || 0, l2h = reasoning.l2_hits || 0;
  const l3c = reasoning.l3_calls || 0, l3h = reasoning.l3_hits || 0;
  const snnc = reasoning.snn_calls || 0, snnh = reasoning.snn_hits || 0;
  const pct = (h, c) => c > 0 ? (h / c * 100).toFixed(0) + '%' : '-';

  // 自主接管 readiness
  const rd = (snnStatus && snnStatus.readiness) || {};
  const rdScore = (rd.score ?? 0).toFixed(2);
  const rdStage = rd.stage || 'teacher_led';
  const rdRaw = rd.raw || {};
  const rdComp = rd.components || {};
  const rdWeights = rd.weights || {};
  const rdLabel = {
    explore_converged: '探索收敛',
    representation_stable: '表征收敛',
    teacher_aligned: '教师对齐',
    ewc_consolidated: '固化度',
    self_consistent: '自我一致',
  };
  const rdRows = Object.keys(rdLabel).map(k => {
    const v = rdComp[k] ?? 0;
    const w = rdWeights[k] ?? 0;
    return `<tr><td>${rdLabel[k]}</td><td>${(v * 100).toFixed(0)}%</td><td>${(w * 100).toFixed(0)}%</td><td style="color:var(--text-dim)">${(v * w * 100).toFixed(1)}%</td></tr>`;
  }).join('');

  container.innerHTML = `
    <!-- LLM 教师配置：让外部记录 api_key 的 LLM 参与教师标注（知识蒸馏） -->
    <div class="panel" style="margin-bottom:16px">
      <div class="panel-title">🤖 LLM 教师配置 <span style="font-size:12px;color:var(--text-dim);font-weight:400">（蒸馏标注：LLM 对比 SNN 决策，一致→强化 / 分歧→纠偏）</span></div>
      <div class="panel-body" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;min-height:auto">
        <input id="llm-teach-key" type="password" placeholder="API Key${cfg.has_api_key ? '（已配置，留空不修改）' : ''}" style="width:260px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 10px;font-size:12px">
        <select id="llm-teach-proto" style="background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 8px;font-size:12px">
          <option value="openai" ${cfg.protocol === 'openai' ? 'selected' : ''}>OpenAI</option>
          <option value="anthropic" ${cfg.protocol === 'anthropic' ? 'selected' : ''}>Anthropic</option>
          <option value="gemini" ${cfg.protocol === 'gemini' ? 'selected' : ''}>Gemini</option>
        </select>
        <input id="llm-teach-base" placeholder="API Base${cfg.api_base ? ' (' + cfg.api_base + ')' : '（默认）'}" value="${cfg.api_base || ''}" style="width:280px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 10px;font-size:12px">
        <input id="llm-teach-model" placeholder="模型${cfg.model ? '（当前: ' + cfg.model + '）' : ''}" value="${cfg.model || ''}" style="width:200px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:6px 10px;font-size:12px">
        <button class="btn btn-primary" onclick="llmTeachSave()">💾 保存</button>
        <button class="btn" onclick="llmTeachTest()">🔌 测试连接</button>
        <span id="llm-teach-status" style="font-size:12px;color:var(--text-dim)">${cfg.has_api_key ? '✅ LLM 已配置' : '⚠️ 未配置 LLM（蒸馏跳过）'}</span>
      </div>
    </div>

    <!-- 控制条 -->
    <div class="panel" style="margin-bottom:16px">
      <div class="panel-title">控制</div>
      <div class="panel-body" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;min-height:auto">
        <button class="btn btn-primary" onclick="brainCoreStart()" ${running ? 'disabled' : ''}>▶ 启动</button>
        <button class="btn btn-danger" onclick="brainCoreStop()" ${running ? '' : 'disabled'}>⏹ 停止</button>
        <button class="btn" onclick="brainCoreTick()">⚡ 手动 tick</button>
        <span style="font-size:12px;color:var(--text-dim)">
          tick 间隔 <b>${cfg.interval_seconds ?? '-'}s</b> · 批处理 <b>${cfg.batch_limit ?? '-'}</b> · 执行动作 <b>${cfg.execute_actions ? '开' : '关'}</b>
        </span>
        <span style="font-size:12px;color:var(--text-dim);margin-left:auto">
          上次 tick: ${fmtTime(stats.last_tick_at)} · 上次处理: ${fmtTime(stats.last_processed_at)}
        </span>
      </div>
    </div>

    <!-- KPI 行 -->
    <div class="grid">
      <div class="card">
        <div class="card-label">运行状态</div>
        <div class="card-value sm"><span class="tag ${runTag}">${runText}</span></div>
        <div class="card-sub">tick 间隔 ${cfg.interval_seconds ?? '-'}s</div>
      </div>
      <div class="card">
        <div class="card-label">tick 总数</div>
        <div class="card-value">${stats.ticks ?? '-'}</div>
        <div class="card-sub">开始于 ${fmtTime(stats.started_at)}</div>
      </div>
      <div class="card">
        <div class="card-label">信号处理</div>
        <div class="card-value">${stats.signals_processed ?? 0}<span style="font-size:16px;color:var(--text-dim)"> / ${seen}</span></div>
        <div class="card-sub">门控 ${gated} · 动作 ${stats.actions_executed ?? 0}</div>
      </div>
      <div class="card">
        <div class="card-label">内源阶段</div>
        <div class="card-value sm"><span class="tag ${phaseCls}">${phaseText}</span></div>
        <div class="card-sub">空闲 ${Math.round((endo.idle_seconds || 0) / 60)}min · 内源 ${endo.endogenous_count ?? 0} 次</div>
      </div>
      <div class="card">
        <div class="card-label">记忆条目</div>
        <div class="card-value">${status.memory_entries ?? '-'}</div>
        <div class="card-sub">工作记忆 ${wm.total_entries ?? 0} 条</div>
      </div>
      <div class="card">
        <div class="card-label">语义记忆</div>
        <div class="card-value ${sem.enabled ? 'green' : 'red'}">${sem.enabled ? '在线' : '离线'}</div>
        <div class="card-sub">写 ${sem.writes ?? 0} · 读 ${sem.retrieves ?? 0} · 错误 ${sem.errors ?? 0}</div>
      </div>
    </div>

    <!-- 内源时间感知 -->
    <div class="panel">
      <div class="panel-title">内源时间感知</div>
      <div class="panel-body">
        <div class="grid" style="grid-template-columns:repeat(4,1fr)">
          <div><div class="card-label">阶段</div><div class="card-value sm"><span class="tag ${phaseCls}">${phaseText}</span></div></div>
          <div><div class="card-label">空闲时长</div><div class="card-value sm">${Math.round((endo.idle_seconds || 0) / 60)}<span style="font-size:12px;color:var(--text-dim)">min</span></div></div>
          <div><div class="card-label">安静阈值</div><div class="card-value sm">${Math.round((endo.quiet_threshold_seconds || 0) / 60)}<span style="font-size:12px;color:var(--text-dim)">min</span></div></div>
          <div><div class="card-label">休息阈值</div><div class="card-value sm">${Math.round((endo.rest_threshold_seconds || 0) / 60)}<span style="font-size:12px;color:var(--text-dim)">min</span></div></div>
        </div>
        <div style="margin-top:12px;font-size:12px;color:var(--text-dim)">
          内源最小间隔 ${Math.round((endo.min_interval_seconds || 0) / 60)}min · 最近内源活动 ${fmtTime(stats.last_endogenous_ts ? new Date(stats.last_endogenous_ts * 1000).toISOString() : null)}
        </div>
      </div>
    </div>

    <!-- 推理→学习机制图 -->
    <div class="panel">
      <div class="panel-title">推理 → 学习机制（SNN 迭代路径）</div>
      <div class="panel-body">
        <div class="mech-flow">
          <!-- 入口 -->
          <div class="mech-col">
            <div class="mech-node mech-entry">主动<br><span class="mech-sub">/brain/ask</span></div>
            <div class="mech-node mech-entry">被动<br><span class="mech-sub">/observe → BrainCore tick (15s)</span></div>
          </div>
          <div class="mech-arrow">→</div>
          <!-- 推理引擎 -->
          <div class="mech-col mech-center">
            <div class="mech-node mech-engine">推理引擎<br><span class="mech-sub">ReasoningEngine.reason()</span></div>
            <div class="mech-node mech-region">rule 0.80</div>
            <div class="mech-node mech-region">statistical 0.60</div>
            <div class="mech-node mech-region mech-snn">snn 0.55 ⭐</div>
            <div class="mech-node mech-region">llm 0.50</div>
            <div class="mech-node mech-region">semantic 0.20</div>
            <div class="mech-node mech-region">episodic 0.20</div>
            <div class="mech-node mech-region mech-shadow">shadow 0.10（只观察）</div>
          </div>
          <div class="mech-arrow">→</div>
          <!-- SNN 迭代 -->
          <div class="mech-col">
            <div class="mech-node mech-snn-node">snn_region.reason()</div>
            <div class="mech-node mech-iter">step_with_learning<br><span class="mech-sub">10 步传播 + 探索 + EWC</span></div>
            <div class="mech-node mech-nolearn">推理时无学习<br><span class="mech-sub">hebbian=False<br>structural=False</span></div>
          </div>
        </div>
        <!-- 学习路径（独立） -->
        <div class="mech-learn">
          <div class="mech-learn-label">学习路径（独立于推理）</div>
          <div class="mech-flow">
            <div class="mech-col">
              <div class="mech-node mech-learn-node">LLM 蒸馏<br><span class="mech-sub">_llm_teach_snn</span></div>
              <div class="mech-node mech-learn-node">用户反馈<br><span class="mech-sub">/brain/learn</span></div>
              <div class="mech-node mech-learn-node">手动<br><span class="mech-sub">/snn/train</span></div>
            </div>
            <div class="mech-arrow">→</div>
            <div class="mech-col">
              <div class="mech-node mech-learn-target">train_from_feedback<br><span class="mech-sub">权重演化 / 结构可塑性</span></div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 推理统计 + 配置 -->
    <div class="grid" style="grid-template-columns:1fr 1fr">
      <div class="panel">
        <div class="panel-title">推理统计</div>
        <div class="panel-body">
          <table class="topo-table" style="width:100%">
            <thead><tr><th>层级</th><th>调用</th><th>命中</th><th>命中率</th></tr></thead>
            <tbody>
              <tr><td>L1 规则</td><td>${l1c}</td><td>${l1h}</td><td>${pct(l1h, l1c)}</td></tr>
              <tr><td>L2 语义</td><td>${l2c}</td><td>${l2h}</td><td>${pct(l2h, l2c)}</td></tr>
              <tr><td>L3 LLM</td><td>${l3c}</td><td>${l3h}</td><td>${pct(l3h, l3c)}</td></tr>
              <tr><td>SNN</td><td>${snnc}</td><td>${snnh}</td><td>${pct(snnh, snnc)}</td></tr>
            </tbody>
          </table>
          <div style="margin-top:8px;font-size:12px;color:var(--text-dim)">规则加载 ${rulesLoaded} · 动作执行器 ${actions.length}</div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-title">丘脑 + 记忆</div>
        <div class="panel-body">
          <div style="font-size:12px;color:var(--text-dim);margin-bottom:8px">丘脑（信号门控）</div>
          <div style="display:flex;gap:16px;flex-wrap:wrap">
            <div><span class="tag tag-blue">seen ${cfg.thalamus?.seen ?? '-'}</span></div>
            <div><span class="tag tag-blue">min_urgency ${cfg.thalamus?.min_urgency ?? '-'}</span></div>
            <div><span class="tag tag-blue">dedupe_ttl ${cfg.thalamus?.dedupe_ttl ?? '-'}s</span></div>
          </div>
          <div style="font-size:12px;color:var(--text-dim);margin:12px 0 8px">工作记忆（MemoryBroker）</div>
          <div style="display:flex;gap:16px;flex-wrap:wrap">
            <div><span class="tag tag-purple">会话 ${wm.sessions ?? '-'}</span></div>
            <div><span class="tag tag-purple">条目 ${wm.total_entries ?? '-'}</span></div>
            <div><span class="tag tag-purple">TTL ${Math.round((wm.ttl_seconds || 0) / 60)}min</span></div>
            <div><span class="tag tag-purple">上限/会话 ${wm.max_per_session ?? '-'}</span></div>
          </div>
          <div style="font-size:12px;color:var(--text-dim);margin:12px 0 8px">语义记忆（SemanticStore）</div>
          <div style="font-size:12px;color:var(--text-dim)">
            ${sem.enabled ? `空间 <b>${sem.space || '-'}</b> · schema ${sem.schema_ready ? '就绪' : '未就绪'} · 写 ${sem.writes || 0} · 读 ${sem.retrieves || 0}` : '语义记忆未启用'}
          </div>
        </div>
      </div>
    </div>
    <!-- 自主接管 readiness 面板 -->
    <div class="panel" style="margin-bottom:16px">
      <div class="panel-title">自主接管 readiness（把"意识"操作化为可观测判据）</div>
      <div class="panel-body">
        <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:12px">
          <div style="text-align:center">
            <div style="font-size:36px;font-weight:700;${rdScoreColor(rdScore)}">${rdScore}</div>
            <div style="font-size:12px;color:var(--text-dim)">score / 1.0</div>
          </div>
          <div>
            <span class="tag ${rdStageColor(rdStage)}">${rdStageText(rdStage)}</span>
            <div style="font-size:12px;color:var(--text-dim);margin-top:4px">${rdStageDesc(rdStage)}</div>
          </div>
        </div>
        <table class="topo-table" style="width:100%">
          <thead><tr><th>指标</th><th>分值</th><th>权重</th><th>加权</th></tr></thead>
          <tbody>
            ${rdRows}
          </tbody>
        </table>
        <div style="margin-top:8px;font-size:12px;color:var(--text-dim)">
          探索率 ${rdRaw?.exploration_rate ?? '-'} · 教师对齐 ${rdRaw?.agreement ?? 0}/(${rdRaw?.agreement ?? 0}+${rdRaw?.disagreement ?? 0}) · EWC 均值 ${rdRaw?.ewc_mean ?? '-'}
        </div>
      </div>
    </div>
  `;
}

// ── 控制操作 ──
async function brainCoreStart() {
  try {
    await apiPost('/brain/core/start');
    renderBrainCore(document.getElementById('content'));
  } catch (e) {
    alert('启动失败: ' + e.message);
  }
}

async function brainCoreStop() {
  try {
    await apiPost('/brain/core/stop');
    renderBrainCore(document.getElementById('content'));
  } catch (e) {
    alert('停止失败: ' + e.message);
  }
}

async function brainCoreTick() {
  try {
    await apiPost('/brain/core/tick');
    renderBrainCore(document.getElementById('content'));
  } catch (e) {
    alert('tick 失败: ' + e.message);
  }
}

function rdScoreColor(score) {
  const s = parseFloat(score);
  if (s >= 0.85) return 'color:var(--success)';
  if (s >= 0.65) return 'color:var(--primary)';
  if (s >= 0.35) return 'color:var(--warning)';
  return 'color:var(--text-dim)';
}

function rdStageColor(stage) {
  return {
    teacher_led: 'tag-yellow',
    joint: 'tag-blue',
    student_led: 'tag-green',
    autonomous: 'tag-green',
  }[stage] || 'tag-blue';
}

function rdStageText(stage) {
  return {
    teacher_led: '教师主导',
    joint: '联合决策',
    student_led: '学生自主',
    autonomous: '完全自主',
  }[stage] || stage;
}

function rdStageDesc(stage) {
  return {
    teacher_led: '教师主导：学生 shadow 观察，教师喂数据',
    joint: '联合决策：教师纠偏但学生已占主导',
    student_led: '学生自主：教师仅异常/低置信时介入',
    autonomous: '完全自主：教师只做定期抽查',
  }[stage] || '';
}

// LLM 教师配置：保存 key/模型/端点到 /brain/config
async function llmTeachSave() {
  const key = document.getElementById('llm-teach-key').value.trim();
  const proto = document.getElementById('llm-teach-proto').value;
  const base = document.getElementById('llm-teach-base').value.trim();
  const model = document.getElementById('llm-teach-model').value.trim();
  const body = { protocol: proto };
  if (key) body.api_key = key;
  if (base) body.api_base = base;
  if (model) body.model = model;
  const st = document.getElementById('llm-teach-status');
  st.textContent = '保存中...';
  try {
    const res = await apiPost('/brain/config', body);
    if (res.ok) {
      st.textContent = '✅ 已保存' + (res.config?.has_api_key ? '（LLM 已配置）' : '（仍无 key）');
      document.getElementById('llm-teach-key').value = '';
    } else {
      st.textContent = '❌ 保存失败：' + JSON.stringify(res);
    }
  } catch (e) {
    st.textContent = '❌ 请求失败：' + e.message;
  }
}

// 测试 LLM 连接（/brain/config/test）
async function llmTeachTest() {
  const st = document.getElementById('llm-teach-status');
  st.textContent = '测试中...';
  try {
    const res = await apiPost('/brain/config/test', {});
    st.textContent = res.ok ? '✅ 连接正常' : '❌ ' + (res.error || res.detail || '连接失败');
  } catch (e) {
    st.textContent = '❌ 测试失败：' + e.message;
  }
}

registerPage('braincore', {
  title: 'Brain Core 看板',
  render: renderBrainCore,
});
