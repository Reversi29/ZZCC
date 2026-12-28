// SNN 交互台 — 与 SNN 双向交互界面
// 静态数据交换：HTTP 请求-响应（状态/拓扑/连接/操作）
// 流数据交换：SSE 实时推送（活动流/共享神经元/readiness/health）

// ── 状态 ──
let interactState = {
  status: null,       // 最近 status
  graph: null,        // 最近 graph
  connections: null,  // 最近 connections
  liveStream: null,   // EventSource 实例
  livePaused: false,
  liveFrameCount: 0,
  liveLastTs: null,
};

// ── 渲染入口 ──
async function renderSnnInteract(container) {
  container.innerHTML = '<div class="loading">加载中...</div>';
  try {
    await loadECharts();
    // 2026-12-27 性能修复：这里只需要网络的节点/边【数量】，不画拓扑图。
    // 旧实现拉 /snn/graph（7.87MB）+ /snn/connections（6.5MB）纯属浪费——
    // 两个大 payload 的下载和 JSON.parse 就是页面卡顿的主因之一。
    // 改为：数量从轻量的 /snn/status.network 取；connections 只要前 12 条。
    const [status, connections] = await Promise.all([
      apiGet('/brain/snn/status'),
      apiGet('/brain/snn/connections', { limit: 12 }),
    ]);
    const graph = {
      nodes: new Array(status.network?.num_neurons || 0),
      edges: new Array(status.network?.num_edges || 0),
    };
    interactState.status = status;
    interactState.graph = graph;
    interactState.connections = connections;
    drawInteract(container, status, graph, connections);
    initInteractStream();
  } catch (e) {
    container.innerHTML = `<div class="error-box">加载失败：${e.message}</div>`;
  }
}

// ── 主绘制 ──
function drawInteract(container, status, graph, connections) {
  const st = status.stats || {};
  const net = status.network || {};
  const healthObj = status.health || {};
  const health = healthObj.status || 'unknown';
  const healthTag = health === 'healthy' ? 'tag-green' :
    health === 'degraded' ? 'tag-yellow' : 'tag-red';
  const healthText = health === 'healthy' ? '健康' : health === 'degraded' ? '退化' : '未知';
  const ready = status.readiness || {};
  const shared = (status.shared_neurons || []).slice(0, 8);
  const conns = (connections.connections || []).slice(0, 12);

  // 拓扑概要
  const topoNodes = (graph.nodes || []).length;
  const topoEdges = (graph.edges || []).length;

  const sharedRows = shared.map(n => `
    <tr><td>${n.id}</td><td>${n.reason || '-'}</td><td>${(n.priority || 0).toFixed(3)}</td>
    <td>${n.fire_count ?? '-'}</td><td>${(n.ewc ?? 0).toFixed(2)}</td></tr>
  `).join('') || '<tr><td colspan="5" class="muted">暂无共享神经元</td></tr>';

  const connRows = conns.map(c => `
    <tr><td>${c.source}</td><td>${c.target}</td><td>${(c.weight ?? 0).toFixed(3)}</td>
    <td>${c.step}</td></tr>
  `).join('') || '<tr><td colspan="4" class="muted">暂无连接</td></tr>';

  container.innerHTML = `
    <div class="interact-layout">
      <!-- 左栏：静态数据 -->
      <div class="interact-left">
        <!-- 网络状态 -->
        <div class="card">
          <div class="card-head">
            <h3>网络状态（静态）</h3>
            <button class="btn btn-sm" onclick="refreshInteractStatic()">刷新</button>
          </div>
          <div class="kpi-row">
            <div class="kpi"><div class="kpi-val">${fmtNumber(net.num_neurons ?? '-')}</div><div class="kpi-label">神经元</div></div>
            <div class="kpi"><div class="kpi-val">${fmtNumber(net.num_edges ?? '-')}</div><div class="kpi-label">连接</div></div>
            <div class="kpi"><div class="kpi-val">${st.reason_calls ?? '-'}</div><div class="kpi-label">推理调用</div></div>
            <div class="kpi"><div class="kpi-val">${st.training_count ?? '-'}</div><div class="kpi-label">训练次数</div></div>
          </div>
          <div class="kpi-row">
            <div class="kpi"><div class="kpi-val"><span class="tag ${healthTag}">${healthText}</span></div><div class="kpi-label">健康</div></div>
            <div class="kpi"><div class="kpi-val">${(ready.score ?? 0).toFixed(3)}</div><div class="kpi-label">readiness</div></div>
            <div class="kpi"><div class="kpi-val">${ready.stage || '-'}</div><div class="kpi-label">阶段</div></div>
            <div class="kpi"><div class="kpi-val">${st.last_decision || '-'}</div><div class="kpi-label">最近决策</div></div>
          </div>
        </div>

        <!-- 拓扑概要 -->
        <div class="card">
          <div class="card-head"><h3>拓扑概要</h3></div>
          <div class="kpi-row">
            <div class="kpi"><div class="kpi-val">${topoNodes}</div><div class="kpi-label">图节点</div></div>
            <div class="kpi"><div class="kpi-val">${topoEdges}</div><div class="kpi-label">图边</div></div>
            <div class="kpi"><div class="kpi-val">${conns.length}</div><div class="kpi-label">强连接(前12)</div></div>
          </div>
        </div>

        <!-- 操作面板 -->
        <div class="card">
          <div class="card-head"><h3>操作（静态写入）</h3></div>
          <div class="op-grid">
            <button class="btn btn-sm" onclick="interactDisclose()">触发分享</button>
            <button class="btn btn-sm" onclick="interactDevTick()">发育 tick</button>
            <button class="btn btn-sm" onclick="interactSave()">保存网络</button>
            <button class="btn btn-sm btn-danger" onclick="interactReset()">重置网络</button>
          </div>
          <div id="interact-op-result" class="op-result"></div>
        </div>

        <!-- 连接列表 -->
        <div class="card">
          <div class="card-head"><h3>强连接（前12）</h3></div>
          <div class="table-wrap">
            <table class="table">
              <thead><tr><th>源</th><th>目标</th><th>权重</th><th>步长</th></tr></thead>
              <tbody>${connRows}</tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- 右栏：流数据 -->
      <div class="interact-right">
        <!-- 实时流 -->
        <div class="card">
          <div class="card-head">
            <h3>实时活动流（SSE）</h3>
            <div class="head-actions">
              <span class="tag tag-green" id="sse-status">连接中...</span>
              <button class="btn btn-sm" id="sse-pause-btn" onclick="toggleInteractStream()">暂停</button>
            </div>
          </div>
          <div class="kpi-row">
            <div class="kpi"><div class="kpi-val" id="sse-frame-count">0</div><div class="kpi-label">推送帧</div></div>
            <div class="kpi"><div class="kpi-val" id="sse-active-union">0</div><div class="kpi-label">活跃并集</div></div>
            <div class="kpi"><div class="kpi-val" id="sse-shared-count">0</div><div class="kpi-label">共享焦点</div></div>
            <div class="kpi"><div class="kpi-val" id="sse-last-ts">-</div><div class="kpi-label">最后推送</div></div>
          </div>
          <div class="stream-box">
            <div class="stream-label">活动帧（逐时间步放电）</div>
            <div id="sse-frames" class="stream-frames"></div>
          </div>
          <div class="stream-box">
            <div class="stream-label">共享神经元</div>
            <div id="sse-shared" class="stream-shared"></div>
          </div>
        </div>

        <!-- 手动注入测试 -->
        <div class="card">
          <div class="card-head"><h3>手动注入（测试信号）</h3></div>
          <div class="inject-form">
            <div class="form-row">
              <label>类型</label>
              <input id="inject-type" type="text" value="expense" placeholder="expense">
            </div>
            <div class="form-row">
              <label>金额</label>
              <input id="inject-amount" type="number" value="500" placeholder="500">
            </div>
            <div class="form-row">
              <label>紧急度</label>
              <input id="inject-urgency" type="number" value="30" placeholder="30">
            </div>
            <button class="btn btn-sm" onclick="interactInject()">注入信号</button>
          </div>
          <div id="inject-result" class="op-result"></div>
        </div>
      </div>
    </div>
  `;
}

// ── 静态刷新 ──
async function refreshInteractStatic() {
  try {
    const [status, connections] = await Promise.all([
      apiGet('/brain/snn/status'),
      apiGet('/brain/snn/connections', { limit: 12 }),
    ]);
    const graph = {
      nodes: new Array(status.network?.num_neurons || 0),
      edges: new Array(status.network?.num_edges || 0),
    };
    interactState.status = status;
    interactState.graph = graph;
    interactState.connections = connections;
    const container = document.getElementById('content');
    drawInteract(container, status, graph, connections);
  } catch (e) {
    console.error('刷新失败:', e);
  }
}

// ── SSE 流初始化 ──
function initInteractStream() {
  closeInteractStream();
  const el = document.getElementById('sse-status');
  try {
    const es = new EventSource('/api/v1/brain/snn/stream?interval=1.0');
    interactState.liveStream = es;
    es.onopen = () => {
      if (el) { el.className = 'tag tag-green'; el.textContent = '已连接'; }
    };
    es.onerror = () => {
      if (el) { el.className = 'tag tag-yellow'; el.textContent = '重连中...'; }
    };
    es.onmessage = (evt) => {
      if (interactState.livePaused) return;
      try {
        const data = JSON.parse(evt.data);
        renderInteractStream(data);
      } catch (e) {
        // 坏帧忽略
      }
    };
  } catch (e) {
    if (el) { el.className = 'tag tag-red'; el.textContent = '连接失败'; }
  }
}

function closeInteractStream() {
  if (interactState.liveStream) {
    interactState.liveStream.close();
    interactState.liveStream = null;
  }
}

function toggleInteractStream() {
  interactState.livePaused = !interactState.livePaused;
  const btn = document.getElementById('sse-pause-btn');
  const st = document.getElementById('sse-status');
  if (btn) btn.textContent = interactState.livePaused ? '继续' : '暂停';
  if (st) {
    st.className = interactState.livePaused ? 'tag tag-yellow' : 'tag tag-green';
    st.textContent = interactState.livePaused ? '已暂停' : '已连接';
  }
}

function renderInteractStream(data) {
  interactState.liveFrameCount++;
  interactState.liveLastTs = data.ts;
  const fc = document.getElementById('sse-frame-count');
  const ac = document.getElementById('sse-active-union');
  const sc = document.getElementById('sse-shared-count');
  const ts = document.getElementById('sse-last-ts');
  if (fc) fc.textContent = interactState.liveFrameCount;
  if (ts) ts.textContent = data.ts ? new Date(data.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '-';

  const astream = data.activity_stream || {};
  const frames = astream.frames || [];
  const activeUnion = astream.active_union || [];
  const shared = data.shared_neurons || [];
  if (ac) ac.textContent = activeUnion.length;
  if (sc) sc.textContent = shared.length;

  // 活动帧
  const framesEl = document.getElementById('sse-frames');
  if (framesEl) {
    if (!frames.length) {
      framesEl.innerHTML = '<div class="muted">暂无活动帧</div>';
    } else {
      framesEl.innerHTML = frames.slice(-4).map(f => {
        const act = (f.active || []).join(',');
        return `<div class="stream-frame"><span class="sf-step">t${f.step}</span><span class="sf-act">[${act}]</span></div>`;
      }).join('');
    }
  }

  // 共享神经元
  const sharedEl = document.getElementById('sse-shared');
  if (sharedEl) {
    if (!shared.length) {
      sharedEl.innerHTML = '<div class="muted">暂无共享神经元</div>';
    } else {
      sharedEl.innerHTML = shared.slice(0, 6).map(n =>
        `<div class="shared-item"><span class="sh-id">#${n.id}</span><span class="sh-reason">${n.reason || '-'}</span><span class="sh-pri">${(n.priority || 0).toFixed(2)}</span></div>`
      ).join('');
    }
  }
}

// ── 操作处理 ──
async function interactDisclose() {
  const el = document.getElementById('interact-op-result');
  if (el) el.textContent = '触发分享中...';
  try {
    const r = await apiPost('/brain/snn/disclose');
    if (el) el.innerHTML = `<span class="tag tag-green">分享成功</span> ${(r.shared_neurons || []).length} 个`;
  } catch (e) {
    if (el) el.innerHTML = `<span class="tag tag-red">失败</span> ${e.message}`;
  }
}

async function interactDevTick() {
  const el = document.getElementById('interact-op-result');
  if (el) el.textContent = '发育 tick 中...';
  try {
    const r = await apiPost('/brain/dev/tick');
    if (el) el.innerHTML = `<span class="tag tag-green">tick 完成</span> pressure=${r.pressure ?? '-'} neurons=${r.dev_neurons ?? '-'}`;
  } catch (e) {
    if (el) el.innerHTML = `<span class="tag tag-red">失败</span> ${e.message}`;
  }
}

async function interactSave() {
  const el = document.getElementById('interact-op-result');
  if (el) el.textContent = '保存中...';
  try {
    const r = await apiPost('/brain/snn/save');
    if (el) el.innerHTML = `<span class="tag tag-green">已保存</span> ${r.ok ? 'ok' : '?'}`;
  } catch (e) {
    if (el) el.innerHTML = `<span class="tag tag-red">失败</span> ${e.message}`;
  }
}

async function interactReset() {
  if (!confirm('确认重置 SNN 网络？此操作会清空当前学习状态！')) return;
  const el = document.getElementById('interact-op-result');
  if (el) el.textContent = '重置中...';
  try {
    const r = await apiPost('/brain/snn/reset-network');
    if (el) el.innerHTML = `<span class="tag tag-yellow">已重置</span> ${r.ok ? 'ok' : '?'}`;
    refreshInteractStatic();
  } catch (e) {
    if (el) el.innerHTML = `<span class="tag tag-red">失败</span> ${e.message}`;
  }
}

// ── 手动注入 ──
async function interactInject() {
  const type = document.getElementById('inject-type')?.value || 'expense';
  const amount = parseFloat(document.getElementById('inject-amount')?.value || '500');
  const urgency = parseInt(document.getElementById('inject-urgency')?.value || '30');
  const el = document.getElementById('inject-result');
  if (el) el.textContent = '注入中...';
  try {
    const body = {
      signal: {
        type,
        payload: { amount, text: `${type} ${amount} 元` },
        urgency,
      },
      execute_actions: false,
    };
    const r = await apiPost('/brain/ask', body);
    if (el) {
      const decision = r.decision || '?';
      const conf = r.confidence != null ? r.confidence.toFixed(2) : '?';
      el.innerHTML = `<span class="tag ${decision === 'escalate' || decision === 'reject' ? 'tag-red' : 'tag-green'}">${decision}</span> conf=${conf}`;
    }
  } catch (e) {
    if (el) el.innerHTML = `<span class="tag tag-red">失败</span> ${e.message}`;
  }
}

// ── 注册页面 ──
registerPage('snn_interact', {
  title: 'SNN 交互台',
  render: renderSnnInteract,
  refresh: refreshInteractStatic,
});
