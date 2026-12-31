// SNN 类脑看板 — 高优先级模块
// KPI + 拓扑可视化（canvas）+ 决策趋势（ECharts）+ 决策历史表

// ECharts 从 static/echarts 加载（管理平台页面内联引用，避免依赖外网 CDN）
// 注意：ECharts 在 static/echarts/echarts.min.js，路径相对 /static/echarts/echarts.min.js

let snnState = null; // 最近一次 status+graph
let topologyCanvas = null;
let topoGraphCache = null; // 拓扑图数据缓存（供明细表渲染）

// ── 拓扑视口（虚拟化渲染，2026-12-12 用户要求） ──
// 生产网络 1592 神经元一次性全渲染会卡：节点全部压进 1000×420 画布
// （1095 个 exc 挤在 625px 宽），既慢又不可读。
// 改为：布局在【无限世界坐标】里算，画布只画【视口内 + 周边余量】的节点/边，
// 拖拽平移视口、滚轮缩放——每次只渲染窗口及窗口周围的神经元。
// 大网络阈值：超过此节点数不走力导向（60 轮 Barnes-Hut 实测 42786 节点 46 秒）。
// 走 O(n) 确定性网格布局，秒开。可用 ?layout=force 强制力导向做调试。
const TOPO_FORCE_MAX = 2500;

// ── 世界几何标定（2026-12-30）──
// 1 个突触步长(step) = TOPO_STEP_WORLD 世界单位（= 网格行距）；网格单元
// 22×21 ≈ 1.05 step²。zoom=1 时 1 世界单位 = 1 设备像素 → px/step = 21·zoom。
// 视口 W×H 像素在 zoom z 下覆盖世界面积 W·H/z² → 可见神经元 ≈ W·H/(462·z²)。
// 最小缩放由「视口内最多显示 TARGET 个神经元」反解：
//   z_min = sqrt(W·H / (462 · TARGET))
// 实测（44.6k 节点、1400×500 CSS @dpr2 → W=2800,H=1000）：TARGET=8000 →
// z_min=0.87（px/step≈18），视口 ≈8030 个神经元（全网的 18%）。旧下限
// 0.02 会把 4.4 万节点 + 20 万边全部绘制，每帧几十万次 canvas 调用。
const TOPO_CELL_W = 22;
const TOPO_CELL_H = 21;
const TOPO_STEP_WORLD = 21;      // 1 step = 21 世界单位（网格行距）
const TOPO_CELL_AREA = TOPO_CELL_W * TOPO_CELL_H;   // 462 ≈ 1.05 step²
const TOPO_MIN_NODES_DEFAULT = 8000;   // 最小缩放下视口内目标神经元数
const TOPO_MIN_NODES_RANGE = [1000, 10000];  // 允许范围（?minnodes= 可调）
const TOPO_ZOOM_SPAN = 4;              // 最大缩放 = 最小缩放 × 4（随布局密度自适应）
const TOPO_RING_MIN_PX = 48;     // 预渲染环下限（设备像素）

const topoView = {
  layout: null,     // 世界坐标布局 {id: {x, y, type}}
  layoutMode: '',   // 'force' | 'grid' | 'cache' — HUD 显示用
  layoutMs: 0,      // 最近一次布局耗时（毫秒）
  nodes: [],
  edges: [],
  worldW: 100,
  worldH: 100,
  worldMinX: 0,     // 世界包围盒（平移夹紧用）
  worldMinY: 0,
  worldMaxX: 0,
  worldMaxY: 0,
  snapshotIso: '',  // 拓扑快照时间（后端 4h 刷新一次的快照）
  viewX: 0,        // 视口左上角（世界坐标）
  viewY: 0,
  zoom: 1,
  dragging: false,
  lastX: 0,
  lastY: 0,
  visible: 0,       // 当前视口内实际渲染的节点数
};

// 预渲染缓冲区（2026-12-30）：覆盖「视口 + 一圈晶格」的离屏画布。
// 平移时直接 drawImage 贴图，位移超过一圈才重绘——自动视窗/拖拽时
// 不再每帧重画视口内全部节点与边。
const topoBuf = {
  canvas: null,
  ctx: null,
  x0: 0, y0: 0,     // 缓冲区左上角（世界坐标）
  z: 0,             // 缓冲区对应的缩放
  wpx: 0, hpx: 0,   // 缓冲区尺寸（设备像素）
  layout: null,     // 布局引用（换了布局必须重绘）
  valid: false,
  outCnt: 0,        // 缓冲区内输出神经元数（决定是否画 id 标签）
  reanchors: 0,     // 增量重定位次数（自动巡视/拖拽时）
  fullMs: 0,        // 最近一次整幅重绘耗时
  bandMs: 0,        // 最近一次增量带区重绘耗时（累计）
  bandPx: 0,        // 最近一次增量带区宽度（像素）
};

// 自动视窗（自动巡视，2026-12-30）
// 视口沿一条平滑闭合曲线（Lissajous，周期 ~4 分钟）缓慢漂移，覆盖整个布局
// 范围；预渲染环让每帧只是 drawImage 贴图，视口贴近缓冲边缘时只增量重画
// 一条带区（见 renderTopology）。用户拖拽/滚轮立即暂停，空闲 5s 后继续。
const topoAuto = {
  on: false,
  pausedUntil: 0,   // 交互后暂停到此时刻（performance.now 毫秒）
  t0: 0,            // 相位起点
  phx: 0, phy: 0,   // 相位偏移（对齐当前视口，见 resetAutoPhase）
  resumePending: false,
  lastT: 0,
  frames: 0,
  active: false,
};
const AUTO_SPEED = 26;        // 世界单位/秒（z=8.2 时 ≈214 设备像素/秒）
const AUTO_RESUME_MS = 5000;  // 交互后暂停多久再继续

// 神经元彩色阵列（横向，配原生滚动条当扩展拖拽条）
const stripState = {
  nodes: [],       // 按 id 升序
  visible: 0,      // 当前页实际渲染的色块数
  box: 10,         // 方块边长
  gap: 2,
  source: null,    // 排序/统计对应的节点数组（换图后重排、页码归零）
  active: 0,       // fire_count>0 的神经元数（全量统计）
  page: 0,         // 当前页（0 起，分页渲染）
};

function loadECharts() {
  // ECharts 是全局变量，若未加载则动态引入
  if (typeof echarts !== 'undefined') return Promise.resolve();
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = '/static/echarts/echarts.min.js';
    s.onload = resolve;
    s.onerror = () => reject(new Error('ECharts 加载失败'));
    document.head.appendChild(s);
  });
}

// 2026-12-30：/snn/graph?compact=1 返回数组格式（节点 [id,type,fire] /
// 边 [s,t,w,step]，体积 ~60%）。解包成旧对象结构，下游渲染零改动。
function unpackGraph(g) {
  if (!g || !g.compact) return g;
  const T = g.types || ['input', 'exc', 'inh', 'mod', 'output'];
  const nodes = (g.nodes || []).map(a => ({ id: a[0], type: T[a[1]] || 'exc', fire_count: a[2] }));
  const edges = (g.edges || []).map(a => ({ source: a[0], target: a[1], weight: a[2], step: a[3] }));
  return { ...g, nodes, edges, compact: false };
}

// ── 渲染入口 ──
async function renderSnnDashboard(container) {
  container.innerHTML = '<div class="loading">加载中...</div>';
  try {
    await loadECharts();
    const [status, graph, decisions] = await Promise.all([
      apiGet('/brain/snn/status'),
      apiGet('/brain/snn/graph?compact=1'),
      apiGet('/brain/decisions', { limit: 30 }),
    ]);
    const g = unpackGraph(graph);
    snnState = { status, graph: g, decisions };
    drawSnn(container, status, g, decisions);
  } catch (e) {
    container.innerHTML = `<div class="error-box">加载失败：${e.message}</div>`;
  }
}

// ── 绘制主界面 ──
function drawSnn(container, status, graph, decisions) {
  const st = status.stats || {};
  const net = status.network || {};
  const decs = decisions.decisions || [];

  // 健康状态（status.health 是对象 {status, ...}）
  const healthObj = status.health || {};
  const health = healthObj.status || 'unknown';
  const healthTag = health === 'healthy' ? 'tag-green' :
    health === 'degraded' ? 'tag-yellow' : 'tag-red';
  const healthText = health === 'healthy' ? '健康' : health === 'degraded' ? '退化' : '未知';
  const noDecision = healthObj.consecutive_no_decision ?? '-';

  const penRatio = st.edges_penalized > 0 ?
    (st.edges_strengthened / st.edges_penalized).toFixed(2) : '∞';

  container.innerHTML = `
    <!-- KPI 行 -->
    <div class="grid">
      <div class="card">
        <div class="card-label">健康状态</div>
        <div class="card-value sm"><span class="tag ${healthTag}">${healthText}</span></div>
        <div class="card-sub">consecutive_no_decision: ${noDecision}</div>
      </div>
      <div class="card">
        <div class="card-label">神经元 / 边</div>
        <div class="card-value">${net.num_neurons ?? '-'}<span style="font-size:16px;color:var(--text-dim)"> / ${net.num_edges ?? '-'}</span></div>
        <div class="card-sub">活跃边: ${net.active_edges ?? '-'}</div>
      </div>
      <div class="card">
        <div class="card-label">训练计数</div>
        <div class="card-value ${(st.training_count || 0) > 60 ? 'yellow' : ''}">${st.training_count ?? '-'}</div>
        <div class="card-sub">护栏阈值 60</div>
      </div>
      <div class="card">
        <div class="card-label">加强/惩罚比</div>
        <div class="card-value ${parseFloat(penRatio) < 1.3 ? 'yellow' : 'green'}">${penRatio}</div>
        <div class="card-sub">强 ${st.edges_strengthened ?? 0} / 罚 ${st.edges_penalized ?? 0}</div>
      </div>
      <div class="card">
        <div class="card-label">推理调用</div>
        <div class="card-value">${st.reason_calls ?? '-'}</div>
        <div class="card-sub">命中 ${st.reason_hits ?? '-'}</div>
      </div>
      <div class="card">
        <div class="card-label">最近决策</div>
        <div class="card-value sm">${decisionTag(st.last_decision || '-')}</div>
        <div class="card-sub">conf ${st.last_confidence ?? '-'}</div>
      </div>
    </div>

    <!-- 第二行 KPI：泛化探针 + readiness 分量 + 结构健康（2026-12-19 用户：后台看板缺 SNN 指标） -->
    <div class="grid">
      <div class="card">
        <div class="card-label">泛化探针</div>
        <div class="card-value sm" id="gen-verdict">加载中...</div>
        <div class="card-sub" id="gen-detail">memorized_ratio —</div>
      </div>
      <div class="card">
        <div class="card-label">涌现评分</div>
        <div class="card-value sm" id="emergence-score">${((status.emergence?.emergence_score ?? 0) * 100).toFixed(0)}%</div>
        <div class="card-sub" id="emergence-detail">${status.emergence?.verdict ?? '—'}</div>
      </div>
      <div class="card">
        <div class="card-label">readiness</div>
        <div class="card-value sm">${(status.readiness?.score ?? 0).toFixed(3)}</div>
        <div class="card-sub" id="readiness-comp">分量...</div>
      </div>
      <div class="card">
        <div class="card-label">EWC 保护边</div>
        <div class="card-value">${st.ewc_protected_edges ?? net.ewc_count ?? '-'}</div>
        <div class="card-sub">EWC 均值 ${net.ewc_mean ?? '-'}</div>
      </div>
      <div class="card">
        <div class="card-label">发育演化</div>
        <div class="card-value sm">${st.dyn_edges ?? '-'} 边</div>
        <div class="card-sub">生长 ${st.dyn_grown_total ?? 0} · 修剪 ${st.dyn_pruned_total ?? 0} · 步长展布 ${st.dyn_step_spread ?? '-'}</div>
      </div>
      <div class="card">
        <div class="card-label">预测编码</div>
        <div class="card-value sm">匹配率 ${(st.prediction_match_prob ?? 0).toFixed(2)}</div>
        <div class="card-sub">误差 ${st.prediction_error ?? '-'} · P ${st.prediction_precision ?? '-'} / R ${st.prediction_recall ?? '-'} · 中继放电 ${st.prediction_concept_relay_fired ?? 0}</div>
      </div>
      <div class="card">
        <div class="card-label">学习率</div>
        <div class="card-value sm">η+ ${net.eta_plus ?? '-'}</div>
        <div class="card-sub">η− ${net.eta_minus ?? '-'} · 衰减 ${net.weight_decay ?? '-'}</div>
      </div>
    </div>

    <!-- 泛化探针详情（加载后填充） -->
    <div class="panel" id="gen-panel" style="display:none">
      <div class="panel-title"><span>泛化探针详情（grokking）</span></div>
      <div class="panel-body" id="gen-panel-body"></div>
    </div>

    <!-- 实时流面板（SSE：逐帧放电 + 共享神经元，流输出） -->
    <div class="panel">
      <div class="panel-title">
        <span>实时神经活动流</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="sse-status" class="tag tag-yellow">连接中...</span>
          <button class="btn btn-sm" id="sse-pause-btn" onclick="toggleLiveStream()">暂停</button>
        </div>
      </div>
      <div class="panel-body" id="live-stream-body">
        <div class="loading">正在连接 SSE 流...</div>
      </div>
    </div>

    <!-- 感知流面板（视觉/音频/文字三流可视化，2026-12-22 用户：看板加视觉流/音频波形/文字流） -->
    <div class="panel">
      <div class="panel-title">
        <span>感知流（视觉 / 音频 / 文字）</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="sensory-status" class="tag tag-yellow">等待数据...</span>
        </div>
      </div>
      <div class="panel-body">
        <div class="grid" style="grid-template-columns:1fr 1fr 1fr">
          <div class="card">
            <div class="card-label">视觉流</div>
            <canvas id="sensory-visual" width="300" height="120" style="width:100%;height:120px;background:#0d1117;border-radius:4px"></canvas>
            <div class="card-sub" id="sensory-visual-info">—</div>
          </div>
          <div class="card">
            <div class="card-label">音频波形</div>
            <canvas id="sensory-audio" width="300" height="120" style="width:100%;height:120px;background:#0d1117;border-radius:4px"></canvas>
            <div class="card-sub" id="sensory-audio-info">—</div>
          </div>
          <div class="card">
            <div class="card-label">文字流</div>
            <canvas id="sensory-text" width="300" height="120" style="width:100%;height:120px;background:#0d1117;border-radius:4px"></canvas>
            <div class="card-sub" id="sensory-text-info">—</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 涌现趋势面板（EI + 临界性曲线，用户 2026-12-23：看板显示涌现指标趋势） -->
    <div class="panel">
      <div class="panel-title">
        <span>涌现指标趋势（EI + 临界性）</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="emergence-sig" class="tag tag-yellow">检测中...</span>
          <button class="btn btn-sm" onclick="clearEmergenceHistory()">清空</button>
        </div>
      </div>
      <div class="panel-body">
        <div id="emergence-ei-chart" style="width:100%;height:180px"></div>
        <div id="emergence-crit-chart" style="width:100%;height:180px;margin-top:8px"></div>
        <div class="card-sub" id="emergence-note">每 60s 采样一次，曲线存 localStorage。EI：宏观信息传递；临界性：幂律指数+分支比。</div>
      </div>
    </div>

    <!-- 发育状态面板（增殖→突触探索→自发分簇，用户 2026-11-26） -->
    <div class="panel">
      <div class="panel-title">
        <span>发育状态</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="dev-stage" class="tag tag-purple">加载中</span>
          <button class="btn btn-sm" id="dev-tick-btn" onclick="runDevTick()">触发发育</button>
          <button class="btn btn-sm" onclick="refreshDevPanel()">刷新</button>
        </div>
      </div>
      <div class="panel-body" id="dev-panel-body">
        <div class="loading">发育状态加载中...</div>
      </div>
    </div>

    <!-- 工具通道面板（查字典 → 问老师 → 蒸馏，2026-12-30） -->
    <div class="panel">
      <div class="panel-title">
        <span>工具通道（查字典 / 问老师 / 蒸馏）</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="tools-tag" class="tag tag-yellow">加载中</span>
          <button class="btn btn-sm" onclick="refreshToolsPanel()">刷新</button>
        </div>
      </div>
      <div class="panel-body" id="tools-panel-body">
        <div class="loading">工具通道状态加载中...</div>
      </div>
    </div>

    <!-- 静息 / 节律面板（静息契约 + 放电适应，2026-12-31）：
         数据来自 /brain/snn/status 的 rest 段（mode/rest_leak/ahp_u/last）
         与 stats 的 rest_* 累计计数；字段缺失一律容错。 -->
    <div class="panel">
      <div class="panel-title">
        <span>静息 / 节律（静息契约 + 放电适应）</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="rest-tag" class="tag tag-yellow">加载中</span>
          <button class="btn btn-sm" onclick="refreshRestPanel()">刷新</button>
        </div>
      </div>
      <div class="panel-body" id="rest-panel-body" style="min-height:auto">
        <div class="loading">静息状态加载中...</div>
      </div>
    </div>

    <!-- 子网影子观测面板（2026-12-31）：persist 子网（时钟）照常运转、读出边
         全程静音时「如果放行会怎样」的读数。数据来自 /brain/snn/status 的
         subnet_shadow 段（enabled + 各子网 events_dropped / clock_period /
         phase_hist / 最近 8 窗）与 stats 的 shadow_* 累计计数；字段缺失一律容错。 -->
    <div class="panel">
      <div class="panel-title">
        <span>子网影子（读出边全程静音 · 如果放行会怎样）</span>
        <div style="display:flex;align-items:center;gap:10px">
          <span id="shadow-tag" class="tag tag-yellow">加载中</span>
          <button class="btn btn-sm" onclick="refreshShadowPanel()">刷新</button>
        </div>
      </div>
      <div class="panel-body" id="shadow-panel-body" style="min-height:auto">
        <div class="loading">影子状态加载中...</div>
      </div>
    </div>

    <!-- SNN 拓扑可视化 -->
    <div class="panel">
      <div class="panel-title">
        <span>SNN 网络拓扑</span>
        <div style="display:flex;align-items:center;gap:10px">
          <div class="legend">
            <span class="legend-item"><span class="legend-dot" style="background:#58a6ff"></span>输入</span>
            <span class="legend-item"><span class="legend-dot" style="background:#3fb950"></span>兴奋</span>
            <span class="legend-item"><span class="legend-dot" style="background:#f85149"></span>输出</span>
            <span class="legend-item"><span class="legend-dot" style="background:#bc8cff"></span>中继</span>
            <span class="legend-item"><span class="legend-dot" style="background:#d29922"></span>抑制</span>
          </div>
          <div class="legend" style="margin-left:8px">
            <span class="legend-item" style="color:#8b949e;font-size:11px">边步长:</span>
            <span class="legend-item"><span class="legend-dot" style="background:rgba(139,148,158,0.8)"></span>1(近/快)</span>
            <span class="legend-item"><span class="legend-dot" style="background:rgba(201,121,113,0.8)"></span>5</span>
            <span class="legend-item"><span class="legend-dot" style="background:rgba(248,100,80,0.8)"></span>8(远/慢)</span>
          </div>
          <a class="topo-link" href="#" onclick="toggleTopoTable('nodes');return false;">神经元表</a>
          <a class="topo-link" href="#" onclick="toggleTopoTable('edges');return false;">路径表</a>
        </div>
      </div>
      <div class="snn-canvas-wrap">
        <div class="topo-toolbar">
          <span class="topo-hud" id="topo-hud">…</span>
          <button class="topo-reset" id="topo-auto" title="视口沿平滑曲线缓慢巡视整个布局；拖拽/滚轮时暂停，空闲 5s 后继续">自动巡视</button>
          <button class="topo-reset" id="topo-reset">重置视图</button>
        </div>
        <canvas id="snn-graph" width="1400" height="500"></canvas>
      </div>

      <!-- 神经元彩色阵列（网格换行，2026-12-13 用户要求「不要都堆在一行，多来几行」）：
           全部神经元按 id 升序排成 grid 色块，按容器宽度自动换行。
           2026-12-30 性能修复：4.4 万+ 个色块一次性入 DOM 会卡顿 → 改为分页，
           每页只渲染 STRIP_PAGE_SIZE 个色块 + 上一页/下一页/页码下拉。
           行数/列数/总数/活跃数仍按全量统计显示。 -->
      <div class="neuron-strip-wrap">
        <div class="neuron-strip-hdr">
          <span>神经元阵列（按 ID 升序，网格换行 · 分页浏览）</span>
          <span class="neuron-strip-legend">
            <span class="nsl-item"><span class="nsl-dot" style="background:#58a6ff"></span>input</span>
            <span class="nsl-item"><span class="nsl-dot" style="background:#3fb950"></span>exc</span>
            <span class="nsl-item"><span class="nsl-dot" style="background:#d29922"></span>inh</span>
            <span class="nsl-item"><span class="nsl-dot" style="background:#bc8cff"></span>mod</span>
            <span class="nsl-item"><span class="nsl-dot" style="background:#f85149"></span>output</span>
            <span class="nsl-item"><span class="nsl-dot" style="background:#8b949e"></span>其他</span>
          </span>
        </div>
        <div class="neuron-strip" id="neuron-strip"></div>
        <div class="neuron-strip-hud" id="neuron-strip-hud"></div>
        <div class="neuron-strip-pager" id="neuron-strip-pager"></div>
        <div class="neuron-strip-hud" id="neuron-scroll-pos"></div>
      </div>
      <details class="topo-details" id="topo-nodes" hidden>
        <summary>神经元明细（${graph.nodes.length}）</summary>
        <div class="topo-table-wrap">
          <table>
            <thead><tr><th>ID</th><th>类型</th><th>膜电位</th><th>放电次数</th><th>last_fire</th></tr></thead>
            <tbody id="topo-nodes-body"></tbody>
          </table>
        </div>
        <div class="topo-pager" id="topo-nodes-pager"></div>
      </details>
      <details class="topo-details" id="topo-edges" hidden>
        <summary>路径明细（${graph.edges.length}）</summary>
        <div class="topo-table-wrap">
          <table>
            <thead><tr><th>源</th><th>目标</th><th>权重</th><th>步长</th></tr></thead>
            <tbody id="topo-edges-body"></tbody>
          </table>
        </div>
        <div class="topo-pager" id="topo-edges-pager"></div>
      </details>
    </div>

    <!-- 决策趋势 + 决策历史 -->
    <div class="panel">
      <div class="panel-title"><span>决策置信度趋势</span></div>
      <div class="panel-body"><div id="decision-chart" style="width:100%;height:220px"></div></div>
    </div>

    <div class="panel">
      <div class="panel-title"><span>最近决策</span></div>
      <div class="panel-body">
        <table>
          <thead><tr><th>时间</th><th>类型</th><th>决策</th><th>置信度</th><th>层级</th></tr></thead>
          <tbody>
            ${decs.map(d => `
              <tr>
                <td style="white-space:nowrap">${fmtTime(d.created_at)}</td>
                <td>${d.signal_type || '-'}</td>
                <td>${decisionTag(d.decision)}</td>
                <td>${d.confidence ?? '-'}</td>
                <td>L${d.reasoning_level ?? '-'}</td>
              </tr>`).join('') || '<tr><td colspan="5">暂无决策</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>
  `;

  // 绘制拓扑
  drawTopology(graph);
  // 绘制决策趋势
  drawDecisionChart(decs);

  // 启动 SSE 实时流（活动帧 + 共享神经元）
  initLiveStream();

  // 加载泛化探针（grokking 判据，第三层）
  loadGeneralizationProbe();

  // 2026-12-30 修复：发育状态面板旧代码只在点「刷新」时加载，首次进入
  // 一直停在「发育状态加载中...」。渲染时主动拉一次。
  refreshDevPanel();

  // 工具通道面板（/brain/snn/tools）：渲染时主动拉一次
  refreshToolsPanel();

  // 静息 / 节律面板（status.rest + stats.rest_*）：直接用首屏 status 渲染
  renderRestPanel(status);

  // 子网影子面板（status.subnet_shadow + stats.shadow_*）：直接用首屏 status 渲染
  renderShadowPanel(status);

  // 填充 readiness 分量（drawSnn 里未展示的 5 个分量）
  fillReadinessComponents(status);

  // 采样涌现指标（EI + 临界性），画趋势曲线（60s 节流）
  sampleEmergence(status.emergence);
  drawEmergenceCharts();

  // 首次加载后自动定位到拓扑面板（按钮/明细表可见）
  // scrollIntoView 比手动计算 scrollTo 更可靠（浏览器自行处理滚动容器）
  setTimeout(() => {
    const panel = document.querySelector('.snn-canvas-wrap');
    if (panel) {
      try {
        panel.scrollIntoView({ behavior: 'auto', block: 'start' });
        // 双保险：scrollIntoView 可能被 sticky topbar 遮住，手动再校正
        const rect = panel.getBoundingClientRect();
        if (rect.top < 60 && rect.top > -10) {
          window.scrollBy(0, rect.top - 80);
        }
      } catch (e) { /* 忽略 */ }
    }
    // URL ?open=nodes|edges 自动展开对应明细表（深链/调试入口）
    // 参数可能在 query（?open=）或 hash（#/snn?open=）中
    let openParam = new URLSearchParams(location.search).get('open');
    if (!openParam) {
      const hashQ = location.hash.indexOf('?');
      if (hashQ >= 0) {
        openParam = new URLSearchParams(location.hash.slice(hashQ + 1)).get('open');
      }
    }
    if (openParam === 'nodes' || openParam === 'edges') {
      toggleTopoTable(openParam);
    }
  }, 350);
}

// ── 拓扑可视化（canvas 手绘，虚拟化视口渲染） ──
// 生产网络 1592 神经元/9025 边。旧实现把全部节点压进 1000×420 画布：
// 力导向 O(n²) 全对斥力在 N>600 冻结（16.3s），网格布局虽快但 1095 个
// exc 挤在 625px 宽不可读。新实现：
//  1. 布局在【无限世界坐标】计算（O(n)，无画布尺寸耦合）；
//  2. 只渲染【视口内 + 余量】的节点/边，拖拽平移、滚轮缩放；
//  3. 视口外的节点不画边，避免跨屏长线。
function drawTopology(graph) {
  const canvas = document.getElementById('snn-graph');
  if (!canvas) return;
  topoGraphCache = graph;

  // canvas 属性尺寸必须匹配 CSS 显示尺寸（× devicePixelRatio）。
  // CSS 是 `width:100%; height:500px`：若属性写死 1400×500，浏览器会把
  // 1400 宽的绘制缓冲区压缩到容器实际宽度（视口 800 时约 600px）显示，
  // 布局按 1400 计算 → 节点横向间距减半、糊成色带（2026-12-13 实测）。
  // 正确做法：属性 = 显示尺寸 × dpr，绘制用设备像素，显示时缩放回 CSS 尺寸。
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const W = Math.max(300, Math.round(rect.width * dpr));
  const H = Math.max(200, Math.round(rect.height * dpr));
  if (canvas.width !== W || canvas.height !== H) {
    canvas.width = W;
    canvas.height = H;
  }

  const nodes = graph.nodes || [];
  const edges = graph.edges || [];

  // 世界坐标布局：小网络力导向（Barnes-Hut + 缓存 + 增量，2026-12-13），
  // 大网络回退 O(n) 网格布局（2026-12-27 实测：42786 节点力导向 60 轮耗时
  // 46440ms，页面打开即假死。此前的注释声称有 >2500 回退，但代码里没有实现，
  // 这次补上）。?layout=force 可强制力导向调试。
  topoView.nodes = nodes;
  topoView.edges = edges;
  let layout = null;
  let fromCache = false;
  let layoutMode = '';
  const forceOverride = new URLSearchParams(location.search).get('layout') === 'force';
  const tLayout0 = performance.now();
  // 2026-12-30：后端随 4 小时快照下发的预计算布局（按边步长做弹簧嵌入，
  // 神经元距离由边决定，不再钉在网格矩阵上）。前端只读坐标、零成本；
  // 快照缺失/布局计算失败时回退下面的网格布局。
  const pre = (graph && Array.isArray(graph.layout)
    && graph.layout.length === nodes.length) ? graph.layout : null;
  if (pre) {
    layout = {};
    for (let i = 0; i < nodes.length; i++) {
      layout[nodes[i].id] = { x: pre[i][0], y: pre[i][1] };
    }
    fromCache = false;
    layoutMode = 'pre';
  } else if (nodes.length > TOPO_FORCE_MAX && !forceOverride) {
    layout = layoutNodesGrid(nodes, W, H);
    fromCache = false;
    layoutMode = 'grid';
  } else {
    // 2026-12-14 用户「拓扑图不要分层这么明显，边的长度按实际步长来」：
    // 恢复力导向布局（边长∝step，见 layoutForce 的 ideal = BASE + step*STEP_SCALE），
    // 看连通团簇空间结构。径向布局分层明显、边长不反映 step，已弃用。
    const fr = layoutForce(nodes, edges);
    layout = fr.pos || fr;
    fromCache = fr.fromCache || false;
    layoutMode = fromCache ? 'cache' : 'force';
  }
  topoView.layoutMs = Math.round(performance.now() - tLayout0);
  topoView.layoutMode = layoutMode;
  // 标定（2026-12-30）：1 步长 = step=1 边的平均世界长度；每节点占的世界面积
  // 由后端 layout_meta.density 给出（网格布局沿用 TOPO_CELL_AREA）。
  // 最小缩放 = sqrt(W·H / (每节点面积 · TARGET))，见 topoMinZoom。
  let _lenSum = 0, _lenN = 0;
  for (const e of edges) {
    if ((e.step ?? 1) !== 1) continue;
    const a = layout[e.source], b = layout[e.target];
    if (!a || !b) continue;
    _lenSum += Math.hypot(b.x - a.x, b.y - a.y);
    _lenN++;
  }
  topoView.stepLen1 = _lenN ? (_lenSum / _lenN) : TOPO_STEP_WORLD;
  const _lm = (graph && graph.layout_meta) || {};
  topoView.densityCurve = Array.isArray(_lm.density_curve) ? _lm.density_curve : null;
  topoView.cellAreaFallback = (_lm.density > 0) ? _lm.density : TOPO_CELL_AREA;
  topoView.cellArea = topoCellArea();
  topoView.nodeScale = Math.max(0.2, Math.min(1,
    Math.sqrt(topoView.cellArea) / topoView.stepLen1));
  topoView.layout = layout;
  topoView.layoutFromCache = fromCache;
  // 调试/验证钩子：暴露只读布局快照给 CDP（验证边长∝step 用，不干扰渲染）
  window.__topoSnapshot = () => ({
    nodeCount: Object.keys(topoView.layout || {}).length,
    edgeCount: (topoView.edges || []).length,
    layoutFromCache: topoView.layoutFromCache,
    zoom: topoView.zoom,
    minZoom: topoMinZoom(),
    maxZoom: topoMaxZoom(),
    minNodes: topoMinNodes(),
    densityCurve: topoView.densityCurve,
    stepLen1: topoView.stepLen1,
    cellArea: topoView.cellArea,
    nodeScale: topoView.nodeScale,
    visible: topoView.visible,
    bufNodes: topoBuf.nodes,
    bufEdges: topoBuf.edges,
    snapshotIso: topoView.snapshotIso,
    worldW: topoView.worldW,
    worldH: topoView.worldH,
    avgLenByStep: (() => {
      const byStep = {};
      for (const e of (topoView.edges || [])) {
        const a = topoView.layout[e.source], b = topoView.layout[e.target];
        if (!a || !b) continue;
        const L = Math.hypot(b.x - a.x, b.y - a.y);
        const s = e.step ?? 1;
        if (!byStep[s]) byStep[s] = { sum: 0, n: 0 };
        byStep[s].sum += L; byStep[s].n++;
      }
      const out = {};
      for (const s in byStep) out[s] = Math.round(byStep[s].sum / byStep[s].n);
      return out;
    })(),
  });
  if (topoView.layout) {
    // 世界包围盒（力导向：min/max 遍历）
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const id in topoView.layout) {
      const p = topoView.layout[id];
      if (p.x < minX) minX = p.x;
      if (p.x > maxX) maxX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
    }
    topoView.worldW = Math.max(100, maxX - minX + 80);
    topoView.worldH = Math.max(100, maxY - minY + 80);
    topoView.worldMinX = minX;
    topoView.worldMinY = minY;
    topoView.worldMaxX = maxX;
    topoView.worldMaxY = maxY;
    // 初始视图：缩放到刚好装下整个网络（鸟瞰）。
    const fitZoom = Math.min(
      W / (maxX - minX + 80),
      H / (maxY - minY + 80),
    );
    // 2026-12-30：网格布局（4.4 万节点）不再鸟瞰全览——最小缩放由「视口
    // 最多显示 TARGET 个神经元」反解（见 topoMinZoom），初始视图 = 下限
    // 缩放并居中到网络中心（旧下限 0.02 会把 4.4 万节点全量绘制）。
    topoView.zoom = Math.max(topoMinZoom(), Math.min(topoMaxZoom(), fitZoom * 0.95)); // 留 5% 余量
    // ?zoom=N 调试入口：直接设定初始缩放（看节点清晰度用）
    const zp = new URLSearchParams(location.search).get('zoom');
    if (zp) {
      const z = parseFloat(zp);
      if (z > 0) topoView.zoom = Math.min(topoMaxZoom(), Math.max(topoMinZoom(), z));
    }
    const vw0 = W / topoView.zoom, vh0 = H / topoView.zoom;
    topoView.viewX = (minX + maxX) / 2 - vw0 / 2;
    topoView.viewY = (minY + maxY) / 2 - vh0 / 2;
    clampTopoView();
  }

  topoView.snapshotIso = (graph && graph.snapshot_iso) || '';
  topoBuf.valid = false;   // 换图/换布局 → 预渲染缓冲区作废

  renderTopology();
  renderNeuronStrip();
  initTopoInteraction();
  // ?autoview=1 深链/调试入口：进入即开启自动巡视
  const _av = new URLSearchParams(location.search).get('autoview');
  if (_av === '1' || _av === 'true') {
    setTopoAuto(true);
  } else {
    const btn = document.getElementById('topo-auto');
    if (btn) {
      btn.classList.toggle('active', topoAuto.on);
      btn.textContent = topoAuto.on ? '自动巡视：开' : '自动巡视';
    }
  }
  // 调试/验证钩子：自动视窗 + 增量重绘状态（CDP 用）
  window.__topoAuto = () => ({
    on: topoAuto.on,
    paused: performance.now() < topoAuto.pausedUntil,
    active: topoAuto.active,
    frames: topoAuto.frames,
    viewX: topoView.viewX,
    viewY: topoView.viewY,
    zoom: topoView.zoom,
    reanchors: topoBuf.reanchors,
    fullMs: topoBuf.fullMs,
    bandMs: topoBuf.bandMs,
    bandPx: topoBuf.bandPx,
    visible: topoView.visible,
  });
}

// 神经元彩色阵列（横向）
// 全部神经元按 id 升序排成网格色块，按容器宽度自动换行（2026-12-13 用户反馈
// 「不要都堆在一行，多来几行」）。grid auto-fill 8px 固定列宽 + 2px gap，
// max-height:300px 后纵向滚动。1592 节点在 447px 容器 → 每行 ≈31 格 → ≈52 行。
// active（fire_count>0）块描白边。
// 2026-12-30 性能修复：旧实现一次性 innerHTML 拼全部神经元（生产 44659 个
// <span class="nsl-cell">，整页 4.5 万+ DOM 节点，页面卡顿/内存高）。改为分页：
// 每页只渲染 STRIP_PAGE_SIZE 个色块 + 上一页/下一页/页码下拉，条带 DOM 节点数
// 恒定为 O(每页格数)，与网络规模无关；总数/活跃数/行数仍按全量统计显示。
const STRIP_PAGE_SIZE = 800;
const STRIP_TYPE_COLOR = {
  input: '#58a6ff',
  exc: '#3fb950',
  hidden: '#3fb950',
  inh: '#d29922',
  inhibitory: '#d29922',
  mod: '#bc8cff',
  output: '#f85149',
  relay: '#bc8cff',
};

function renderNeuronStrip() {
  const strip = document.getElementById('neuron-strip');
  if (!strip) return;
  const nodes = topoView.nodes;
  if (!nodes || !nodes.length) return;

  // 同一份节点数组只排序/统计一次（翻页不重排）；换图（刷新）后页码归零
  if (stripState.source !== nodes) {
    stripState.nodes = nodes.slice().sort((a, b) => a.id - b.id);
    stripState.active = 0;
    for (const n of stripState.nodes) if (n.fire_count > 0) stripState.active++;
    stripState.source = nodes;
    stripState.page = 0;
  }
  const total = stripState.nodes.length;
  const pages = Math.max(1, Math.ceil(total / STRIP_PAGE_SIZE));
  if (stripState.page >= pages) stripState.page = pages - 1;
  if (stripState.page < 0) stripState.page = 0;
  const start = stripState.page * STRIP_PAGE_SIZE;
  const end = Math.min(total, start + STRIP_PAGE_SIZE);
  const slice = stripState.nodes.slice(start, end);

  // 只渲染当前页（≤ STRIP_PAGE_SIZE 个 span）
  let html = '';
  for (const n of slice) {
    const type = n.neuron_type || n.type || 'other';
    const color = STRIP_TYPE_COLOR[type] || '#8b949e';
    const active = n.fire_count > 0 ? ' nsl-active' : '';
    html += `<span class="nsl-cell${active}" title="id=${n.id} ${type}${n.fire_count ? ` fires=${n.fire_count}` : ''}" style="background:${color}"></span>`;
  }
  strip.innerHTML = html;

  stripState.visible = slice.length;
  const hud = document.getElementById('neuron-strip-hud');
  if (hud) {
    // 每行格数 = auto-fill 实际列数：(可用宽 + gap) / (格宽 + gap)，最后无 gap 故加回 2px。
    // padding:6px 0 左右为 0，故可用宽 = clientWidth。
    // 2026-12-14 格子 12px→8px（用户「再调小一点」），步距 14→10：438px → (438+2)/10 = 44 列。
    // 行数/总数/活跃数仍按全量统计（与分页无关）。
    const cols = Math.max(1, Math.floor((strip.clientWidth + 2) / 10));
    const rows = Math.ceil(total / cols);
    const pagingHint = total <= STRIP_PAGE_SIZE ? '单页显示' : `分页浏览，每页 ${STRIP_PAGE_SIZE} 个`;
    hud.textContent = `${total} 神经元 · 网格 ${rows} 行 × ${cols} 列（${stripState.active} 活跃，${pagingHint}）`;
  }

  // 分页控件：上一页 / 页码下拉 / 下一页 + 区间文字（总数始终显示）
  const pager = document.getElementById('neuron-strip-pager');
  if (pager) {
    if (total <= STRIP_PAGE_SIZE) {
      pager.innerHTML = `<span>共 ${total} 个</span>`;
    } else {
      let opts = '';
      for (let p = 0; p < pages; p++) {
        opts += `<option value="${p}"${p === stripState.page ? ' selected' : ''}>第 ${p + 1} / ${pages} 页</option>`;
      }
      pager.innerHTML = `
        <button class="btn btn-sm" onclick="stripPage(-1)" ${stripState.page === 0 ? 'disabled' : ''}>上一页</button>
        <select class="nsl-page-select" title="跳转页码" onchange="stripGotoPage(this.value)">${opts}</select>
        <button class="btn btn-sm" onclick="stripPage(1)" ${stripState.page >= pages - 1 ? 'disabled' : ''}>下一页</button>
        <span>第 ${stripState.page + 1} / ${pages} 页 · 第 ${start + 1}-${end} 个 · 共 ${total} 个</span>`;
    }
  }

  showStripRange();

  // 纵向滚动条（页内容超出 300px 时才有滚动）：按滚动位置在本页内换算 ≈ID。
  // 只绑一次，避免每次 render 叠加监听器（旧实现在这里重复 addEventListener）。
  if (!strip._nslBound) {
    strip._nslBound = true;
    strip.addEventListener('scroll', showStripRange, { passive: true });
  }
}

// 当前页 ID 区间（+ 页内滚动位置对应的 ≈ID）——原「滚动条 ≈ID N」的适配
function showStripRange() {
  const bar = document.getElementById('neuron-scroll-pos');
  const strip = document.getElementById('neuron-strip');
  if (!bar || !strip) return;
  const total = stripState.nodes.length;
  if (!total) { bar.textContent = ''; return; }
  const pages = Math.max(1, Math.ceil(total / STRIP_PAGE_SIZE));
  const start = stripState.page * STRIP_PAGE_SIZE;
  const end = Math.min(total, start + STRIP_PAGE_SIZE);
  const firstId = stripState.nodes[start].id;
  const lastId = stripState.nodes[end - 1].id;
  const maxScroll = strip.scrollHeight - strip.clientHeight;
  if (maxScroll <= 0) {
    bar.textContent = `第 ${stripState.page + 1} / ${pages} 页 · ID ${firstId} – ${lastId}`;
    return;
  }
  const ratio = Math.min(1, Math.max(0, strip.scrollTop / maxScroll));
  const idx = start + Math.round(ratio * (end - start - 1));
  bar.textContent = `第 ${stripState.page + 1} / ${pages} 页 · ID ${firstId} – ${lastId} · 当前 ≈ID ${stripState.nodes[idx].id}`;
}

// 翻页（inline onclick / onchange 调用，需为全局函数）
function stripPage(delta) {
  stripState.page += delta;
  renderNeuronStrip();
  const strip = document.getElementById('neuron-strip');
  if (strip) strip.scrollTop = 0;
}

function stripGotoPage(v) {
  const p = parseInt(v, 10);
  if (!Number.isFinite(p)) return;
  stripState.page = p;
  renderNeuronStrip();
  const strip = document.getElementById('neuron-strip');
  if (strip) strip.scrollTop = 0;
}

// 世界矩形内节点计数（视口 HUD 用；44k 次简单比较 ≈ 0.3ms）
function countNodesInRect(x0, y0, x1, y1) {
  let n = 0;
  const layout = topoView.layout;
  for (const id in layout) {
    const p = layout[id];
    if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1) n++;
  }
  return n;
}

// 每条边的世界包围盒（Float32Array：minX, minY, maxX, maxY），按布局缓存。
// 20.6 万条边：预计算一次 ≈ 10~20ms；之后「这条边在不在某矩形里」只比 4 个数。
// 两处要用：HUD 的边计数（每帧）、paintTopology 逐条筛边（带区重绘）。
let edgeBoxCache = { layout: null, n: 0, data: null };
function ensureEdgeBoxes() {
  if (edgeBoxCache.layout === topoView.layout &&
      edgeBoxCache.n === topoView.edges.length) return edgeBoxCache.data;
  const layout = topoView.layout, edges = topoView.edges;
  const d = new Float32Array(edges.length * 4);
  for (let i = 0; i < edges.length; i++) {
    const a = layout[edges[i].source], b = layout[edges[i].target];
    if (!a || !b) {   // 端点缺失 → 包围盒设成空集（任何矩形都不相交）
      d[i * 4] = Infinity; d[i * 4 + 1] = Infinity;
      d[i * 4 + 2] = -Infinity; d[i * 4 + 3] = -Infinity;
      continue;
    }
    d[i * 4] = a.x < b.x ? a.x : b.x;
    d[i * 4 + 1] = a.y < b.y ? a.y : b.y;
    d[i * 4 + 2] = a.x > b.x ? a.x : b.x;
    d[i * 4 + 3] = a.y > b.y ? a.y : b.y;
  }
  edgeBoxCache = { layout, n: edges.length, data: d };
  return d;
}

// 世界矩形内「两端都在矩形内」的边数（HUD 的「边 x/y」用）。
// 不能沿用 paintTopology 的计数：带区重绘时它只遍历与带区相交的边，
// 统计不全 → 自动巡视/拖拽平移时 HUD 的边数会停在整幅重绘时的旧值。
// 包围盒落在矩形内 ⇔ 两端都在矩形内（端点缺省的边包围盒为空集，已排除）。
function countEdgesInView(x0, y0, x1, y1) {
  const d = ensureEdgeBoxes();
  let n = 0;
  for (let i = 0, m = d.length; i < m; i += 4) {
    if (d[i] >= x0 && d[i + 1] >= y0 && d[i + 2] <= x1 && d[i + 3] <= y1) n++;
  }
  return n;
}

// 平移夹紧：视口最多超出世界包围盒 15%（避免拖到空白处丢失上下文）
function clampTopoView() {
  const c = document.getElementById('snn-graph');
  if (!c) return;
  const W = c.width, H = c.height, z = topoView.zoom || 1;
  const vw = W / z, vh = H / z;
  const minX = topoView.worldMinX, minY = topoView.worldMinY;
  const maxX = topoView.worldMaxX, maxY = topoView.worldMaxY;
  if (!(maxX > minX) || !(maxY > minY)) return;
  const pad = 0.15;
  if (vw >= (maxX - minX) * (1 + pad * 2)) {
    topoView.viewX = (minX + maxX) / 2 - vw / 2;
  } else {
    topoView.viewX = Math.min(Math.max(topoView.viewX, minX - vw * pad),
      maxX - vw * (1 - pad));
  }
  if (vh >= (maxY - minY) * (1 + pad * 2)) {
    topoView.viewY = (minY + maxY) / 2 - vh / 2;
  } else {
    topoView.viewY = Math.min(Math.max(topoView.viewY, minY - vh * pad),
      maxY - vh * (1 - pad));
  }
}

// 节点绘制半径（设备像素）：按 nodeScale 缩放，且不超过节点间距的 45%
// （力导向布局中心密到间距 ~2 世界单位，不设上限会把相邻节点糊在一起）。
function nodeRadius(type, z) {
  const _sp = Math.sqrt(topoView.cellArea || TOPO_CELL_AREA) * z;
  return Math.max(1, Math.min(
    (type === 'output' ? 8 : type === 'input' ? 6 : 5) * z * (topoView.nodeScale || 1),
    _sp * 0.45));
}

// 预渲染：把世界矩形 [x0, x0+wpx/z] × [y0, y0+hpx/z] 画进离屏画布。
// 调用方保证画的是「视口 + 一圈晶格」（环），返回矩形内节点/边计数。
// rect（可选，缓冲像素坐标 {x0,y0,x1,y1}）：只重画该矩形（增量带区）。
//   · 整个绘制裁剪在带区内：跨带区的长边（最长 6 步 ≈ 1000px）整条重画时，
//     落在旧区域的那截会被再叠一遍（alpha<1 叠加变亮），裁剪后带区外像素
//     一律不动，增量缓冲与「同原点整幅重绘」逐像素一致；
//   · 背景只填带区；节点按「圆（含白圈/标签）与带区是否相交」选——圆心在
//     带区外但伸进带区的节点也要重画，否则会被带区背景擦掉一半；
//   · 边按「包围盒与带区相交」选，整条画（裁剪保证只影响带区内）。
function paintTopology(ctx, x0, y0, wpx, hpx, z, rect) {
  const layout = topoView.layout;
  const rx0 = rect ? rect.x0 : 0, ry0 = rect ? rect.y0 : 0;
  const rx1 = rect ? rect.x1 : wpx, ry1 = rect ? rect.y1 : hpx;
  if (rect) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(rx0, ry0, rx1 - rx0, ry1 - ry0);
    ctx.clip();
  }
  ctx.fillStyle = '#0d1117';
  ctx.fillRect(rx0, ry0, rx1 - rx0, ry1 - ry0);
  const x1 = x0 + wpx / z, y1 = y0 + hpx / z;
  // 本次要画的区域（世界坐标）：整幅时 = 缓冲区；带区时 = 带区
  const bx0 = x0 + rx0 / z, by0 = y0 + ry0 / z;
  const bx1 = x0 + rx1 / z, by1 = y0 + ry1 / z;
  const toScreen = (p) => ({ x: (p.x - x0) * z, y: (p.y - y0) * z });

  // 区域内的节点
  const visibleNodes = [];
  const visibleIds = new Set();
  let _outCnt = 0;
  // 输出神经元 id 标签：可见输出神经元 > 60 个时必然互相重叠（4.4 万节点
  // 的最小缩放下有上千个），此时不画；放大到只剩几十个时再显示。
  // 带区重绘时按「整幅缓冲区的输出数」判断（topoBuf.outCnt），与整幅一致。
  let showOutputLabels = (rect ? (topoBuf.outCnt || 0) : 0) <= 60;
  if (!rect) {
    for (const n of topoView.nodes) {
      const p = layout[n.id];
      if (!p) continue;
      if (p.x >= bx0 && p.x <= bx1 && p.y >= by0 && p.y <= by1) {
        visibleNodes.push(n);
        visibleIds.add(n.id);
        if (n.neuron_type === 'output' || n.type === 'output') _outCnt++;
      }
    }
  } else {
    for (const n of topoView.nodes) {
      const p = layout[n.id];
      if (!p) continue;
      const type = n.neuron_type || n.type || 'hidden';
      const inBand = p.x >= bx0 && p.x <= bx1 && p.y >= by0 && p.y <= by1;
      if (!inBand) {
        // 半径 + 白圈(r·1.35+1) + 描边 + 可选标签的余量
        const rr = nodeRadius(type, z) * 1.4 + (showOutputLabels ? 44 : 4);
        if (p.x + rr / z < bx0 || p.x - rr / z > bx1 ||
            p.y + rr / z < by0 || p.y - rr / z > by1) continue;
      }
      visibleNodes.push(n);
      if (inBand) {
        visibleIds.add(n.id);
        if (type === 'output') _outCnt++;
      }
    }
  }
  if (!rect) {
    showOutputLabels = _outCnt <= 60;
  }

  // 边渲染（2026-12-13 用户「边也画出来」）
  // 旧实现两个硬伤：
  //  1. weight 有负值（抑制边，生产实测最低 -2.0），alpha = 0.08 + w*0.1
  //     算出负数 → canvas rgba 负 alpha 无效 → 抑制边直接不显示。
  //  2. edgeCap=5000 只画前 5000 条（生产 9782 边），拓扑信息损失近半。
  // 现全画 + 按 |weight| 设不透明度 + 兴奋/抑制分色 + 线宽按 zoom 补偿。
  let edgeDrawn = 0;
  // 边选中规则（整幅与带区统一）：包围盒与「本次绘制区域」相交即画（线宽余量
  // 3px）。不能用「两端都在缓冲区内」——那样贴着缓冲区边界的边在整幅重绘里
  // 被跳过，而增量缓冲里它还留着平移前画好的那截，增量与整幅就对不上。
  const _em = 3 / z;
  const _boxes = ensureEdgeBoxes();
  const _edges = topoView.edges;
  const _l0 = x0 - _em, _l1 = x1 + _em, _l2 = y0 - _em, _l3 = y1 + _em;
  const _b0 = bx0 - _em, _b1 = bx1 + _em, _b2 = by0 - _em, _b3 = by1 + _em;
  for (let _i = 0, _n = _edges.length; _i < _n; _i++) {
    const _q = _i * 4;
    const _mnx = _boxes[_q], _mny = _boxes[_q + 1], _mxx = _boxes[_q + 2], _mxy = _boxes[_q + 3];
    if (_mxx < _l0 || _mnx > _l1 || _mxy < _l2 || _mny > _l3) continue;
    // 带区重绘：包围盒与带区相交才重画（整条画，裁剪保证只影响带区内）
    if (rect && (_mxx < _b0 || _mnx > _b1 || _mxy < _b2 || _mny > _b3)) continue;
    const e = _edges[_i];
    const a = layout[e.source];
    const b = layout[e.target];
    const pa = toScreen(a), pb = toScreen(b);
    const w = e.weight || 0;
    const step = e.step ?? e.delay ?? 1;
    const stepT = Math.min(1, (step - 1) / 7);
    // 兴奋边（w>0）蓝灰，抑制边（w<0）亮紫红——负权重必须用 Math.abs，
    // 否则 alpha 为负、canvas 不画（实测抑制边全丢）。
    // 2026-12-30：力导向布局节点间距只有 1~2 世界单位、step=1 边长 21，
    // 原来的 alpha 0.16+0.18·|w|（多数边 |w|≈0.3 → 0.21）和线宽下限 0.5
    // 设备像素（dpr2 下 0.25 CSS px）在高分屏上基本看不见——HUD 统计
    // 「边 165377/206154」但用户看不到线。抬高下限：alpha ≥0.32、线宽 ≥1。
    const mag = Math.abs(w);
    const alpha = w < 0 ? 0.55 : Math.min(0.55, 0.28 + mag * 0.2);
    const r = w < 0 ? 240 : Math.round(150 + stepT * (248 - 150));
    const g = w < 0 ? 70 : Math.round(148 - stepT * (148 - 100));
    const b2 = w < 0 ? 210 : Math.round(158 - stepT * (158 - 80));
    ctx.strokeStyle = `rgba(${r}, ${g}, ${b2}, ${alpha})`;
    // 线宽随 zoom 补偿：鸟瞰加粗（否则 0.24px 在缩放下不可见），
    // 放大时保持细线避免糊。抑制边额外 +0.8 加粗。
    let lw = Math.max(1.0, Math.min(2.4, (0.5 + stepT * 0.6) / Math.max(0.6, z) * 1.3));
    if (w < 0) lw = Math.min(2.6, lw + 0.4);
    ctx.lineWidth = lw;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();
    edgeDrawn++;
  }
  ctx.lineWidth = 0.6;

  // 节点
  const typeColor = {
    input: '#58a6ff',
    exc: '#3fb950',
    hidden: '#3fb950',
    inh: '#d29922',
    inhibitory: '#d29922',
    mod: '#bc8cff',
    output: '#f85149',
    relay: '#bc8cff',
  };
  for (const n of visibleNodes) {
    const p = layout[n.id];
    if (!p) continue;
    const sp = toScreen(p);
    const type = n.neuron_type || n.type || 'hidden';
    const color = typeColor[type] || '#8b949e';
    // 最小半径 1px：缩放很小时也保证鸟瞰可见（节点数已被最小缩放封顶）。
    const r = nodeRadius(type, z);

    ctx.beginPath();
    ctx.arc(sp.x, sp.y, r, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.globalAlpha = 0.85;
    ctx.fill();
    ctx.globalAlpha = 1;
    ctx.strokeStyle = '#0d1117';
    ctx.lineWidth = 1;
    ctx.stroke();

    // 活跃标记（fire_count>0 = 这个神经元放电过）：白圈半径跟着节点半径走。
    // 旧写法 r + 3·z 在力导向布局下 z≈8 → 圈半径 32 设备像素（是节点半径的
    // 4 倍），2000 个活跃节点画出来满屏白圈，把节点和边都盖住了。
    if (n.fire_count > 0) {
      ctx.beginPath();
      ctx.arc(sp.x, sp.y, r * 1.35 + 1, 0, Math.PI * 2);
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.38)';
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    if (type === 'output' && showOutputLabels) {
      const _dpr = window.devicePixelRatio || 1;
      const _fs = Math.max(10, Math.min(30, 11 * _dpr));
      ctx.fillStyle = '#e6edf3';
      ctx.font = `${_fs}px sans-serif`;
      ctx.textAlign = 'center';
      ctx.fillText(String(n.id), sp.x, sp.y + (r + _fs + 2));
    }
  }
  if (rect) ctx.restore();
  return { nodes: visibleNodes.length, edges: edgeDrawn, outCnt: _outCnt };
}

function renderTopology() {
  const canvas = document.getElementById('snn-graph');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  const layout = topoView.layout;
  if (!layout) return;
  const z = topoView.zoom;
  const vw = W / z, vh = H / z;

  // 预渲染环：一圈晶格（22·z 设备像素），下限 48px 保证平移不抖。
  // 缓冲区覆盖「视口 + 四周各一环」；平移时直接贴图，位移超过环才重绘。
  const ringPx = Math.max(TOPO_RING_MIN_PX,
    Math.round((topoView.stepLen1 || TOPO_CELL_W) * z));
  const wpx = W + 2 * ringPx, hpx = H + 2 * ringPx;
  const full = !topoBuf.valid || topoBuf.layout !== layout || topoBuf.z !== z
    || topoBuf.wpx !== wpx || topoBuf.hpx !== hpx;
  if (full) {
    if (!topoBuf.canvas) {
      topoBuf.canvas = document.createElement('canvas');
      topoBuf.ctx = topoBuf.canvas.getContext('2d');
    }
    if (topoBuf.canvas.width !== wpx) topoBuf.canvas.width = wpx;
    if (topoBuf.canvas.height !== hpx) topoBuf.canvas.height = hpx;
    topoBuf.x0 = topoView.viewX - ringPx / z;
    topoBuf.y0 = topoView.viewY - ringPx / z;
    topoBuf.z = z; topoBuf.wpx = wpx; topoBuf.hpx = hpx; topoBuf.layout = layout;
    const _t0 = performance.now();
    const stats = paintTopology(topoBuf.ctx, topoBuf.x0, topoBuf.y0, wpx, hpx, z);
    topoBuf.fullMs = Math.round(performance.now() - _t0);
    topoBuf.nodes = stats.nodes;
    topoBuf.edges = stats.edges;
    topoBuf.outCnt = stats.outCnt;
    topoBuf.valid = true;
  } else {
    // 增量平移（2026-12-30 自动视窗）：整幅重绘 4.4 万节点/17 万边要 ~430ms，
    // 视口每挪过预渲染环就卡一下，自动巡视根本跑不顺。改为：视口仍在缓冲区
    // 内就直接贴图；贴到边缘时把旧像素整体平移复用，只重画新露出的带区
    // （48px 宽 ≈ 5~27ms）。带区绘制整体裁剪在带区内（见 paintTopology），
    // 整条重画的边不会把旧区域再叠一遍。
    let dx = Math.round((topoView.viewX - topoBuf.x0) * z);
    let dy = Math.round((topoView.viewY - topoBuf.y0) * z);
    const MARGIN = 16, SHIFT = 48;
    let sx = 0, sy = 0;
    if (dx < MARGIN) sx = dx - (MARGIN + SHIFT);
    else if (dx + W > wpx - MARGIN) sx = dx - (wpx - W - MARGIN - SHIFT);
    if (dy < MARGIN) sy = dy - (MARGIN + SHIFT);
    else if (dy + H > hpx - MARGIN) sy = dy - (hpx - H - MARGIN - SHIFT);
    if (Math.abs(sx) >= wpx || Math.abs(sy) >= hpx) {
      topoBuf.valid = false;      // 跳太远（快速拖拽）→ 整幅重绘
      return renderTopology();
    }
    if (sx || sy) {
      topoBuf.ctx.drawImage(topoBuf.canvas, -sx, -sy);
      topoBuf.x0 += sx / z;
      topoBuf.y0 += sy / z;
      dx -= sx; dy -= sy;
      const bands = [];
      if (sx > 0) bands.push({ x0: wpx - sx, y0: 0, x1: wpx, y1: hpx });
      else if (sx < 0) bands.push({ x0: 0, y0: 0, x1: -sx, y1: hpx });
      const xa = sx > 0 ? 0 : -sx, xb = sx > 0 ? wpx - sx : wpx;
      if (sy > 0) bands.push({ x0: xa, y0: hpx - sy, x1: xb, y1: hpx });
      else if (sy < 0) bands.push({ x0: xa, y0: 0, x1: xb, y1: -sy });
      const _t0 = performance.now();
      for (const b of bands) {
        const st = paintTopology(topoBuf.ctx, topoBuf.x0, topoBuf.y0, wpx, hpx, z, b);
        topoBuf.nodes += st.nodes;
        topoBuf.edges += st.edges;
        // outCnt 取最大值而非累加：它只用来判断「要不要画输出 id 标签」（≤60），
        // 累加会随巡视次数单调变大，放大到几十个输出时标签反而不显示了。
        if (st.outCnt > (topoBuf.outCnt || 0)) topoBuf.outCnt = st.outCnt;
      }
      topoBuf.bandMs = Math.round(performance.now() - _t0);
      topoBuf.bandPx = Math.abs(sx) + Math.abs(sy);
      topoBuf.reanchors++;
    }
  }
  // 贴到主画布（整数像素偏移，避免插值模糊）
  const sx2 = Math.round((topoView.viewX - topoBuf.x0) * z);
  const sy2 = Math.round((topoView.viewY - topoBuf.y0) * z);
  ctx.clearRect(0, 0, W, H);
  ctx.drawImage(topoBuf.canvas, sx2, sy2, W, H, 0, 0, W, H);

  topoView.visible = countNodesInRect(topoView.viewX, topoView.viewY,
    topoView.viewX + vw, topoView.viewY + vh);
  topoView.edgeTotal = topoView.edges.length;
  topoView.edgeDrawn = countEdgesInView(topoView.viewX, topoView.viewY,
    topoView.viewX + vw, topoView.viewY + vh);
  updateTopoHud();
}

// 视口 HUD（当前可见/总数 + 缩放 + 步长标定 + 快照时间）
function updateTopoHud() {
  const el = document.getElementById('topo-hud');
  if (!el) return;
  const pxPerStep = ((topoView.stepLen1 || TOPO_STEP_WORLD) * topoView.zoom
    / (window.devicePixelRatio || 1)).toFixed(0);
  el.textContent = `视口 ${topoView.visible}/${topoView.nodes.length} 节点 · 边 ${topoView.edgeDrawn ?? 0}/${topoView.edgeTotal ?? topoView.edges.length} · 缩放 ${(topoView.zoom / Math.max(1e-6, topoMinZoom())).toFixed(1)}×` +
    ` · 1步长≈${pxPerStep}px` +
    (topoView.snapshotIso ? ` · 快照 ${topoView.snapshotIso.slice(5, 16).replace('T', ' ')}Z` : '') +
    ` · ${topoView.layoutMode || '?'}` +
    (topoView.layoutMs ? `（${topoView.layoutMs}ms）` : '') +
    (topoAuto.on ? (performance.now() < topoAuto.pausedUntil
      ? ' · 自动巡视（已暂停，拖拽/滚轮后空闲 5s 继续）' : ' · 自动巡视中') : '');
}

// ── 自动视窗：巡视路径（2026-12-30）──────────────────────────
// 视口中心沿 Lissajous 闭合曲线缓慢漂移：
//   x = cx + Ax·sin(ωx·t)，y = cy + Ay·sin(ωy·t + 1.1)
// Ax/Ay = 布局半宽/半高 − 半个视口（保证视口不出布局范围）× 0.92；
// ωx/ωy = AUTO_SPEED / Ax(Ay) → 两轴最大线速度都 ≈ AUTO_SPEED 世界单位/秒，
// 两轴周期不同（≈4 分钟）→ 路径不重复、不走直线。
function autoGeometry() {
  const c = document.getElementById('snn-graph');
  const z = topoView.zoom || 1;
  const vw = ((c && c.width) || 1400) / z;
  const vh = ((c && c.height) || 500) / z;
  const cx = (topoView.worldMinX + topoView.worldMaxX) / 2;
  const cy = (topoView.worldMinY + topoView.worldMaxY) / 2;
  const ax = Math.max(0, (topoView.worldMaxX - topoView.worldMinX) / 2 - vw / 2) * 0.92;
  const ay = Math.max(0, (topoView.worldMaxY - topoView.worldMinY) / 2 - vh / 2) * 0.92;
  return {
    cx, cy, ax, ay, vw, vh,
    wx: ax > 1 ? AUTO_SPEED / ax : 0,
    wy: ay > 1 ? AUTO_SPEED / ay : 0,
  };
}

// 相位对齐：让巡视曲线在 t=0 时正好经过当前视口中心（开启/暂停恢复时
// 从当前视野自然起步，不跳、不快速「飞回」曲线）。
function resetAutoPhase() {
  const g = autoGeometry();
  const ux = g.ax > 1 ? Math.max(-1, Math.min(1,
    (topoView.viewX + g.vw / 2 - g.cx) / g.ax)) : 0;
  const uy = g.ay > 1 ? Math.max(-1, Math.min(1,
    (topoView.viewY + g.vh / 2 - g.cy) / g.ay)) : 0;
  topoAuto.phx = Math.asin(ux);
  topoAuto.phy = Math.asin(uy) - 1.1;   // 抵消 y 轴的 +1.1 相位偏移
  topoAuto.t0 = performance.now();
}

function autoTargetCenter(now) {
  const t = Math.max(0, (now - topoAuto.t0) / 1000);
  const g = autoGeometry();
  return {
    x: g.cx + g.ax * Math.sin(g.wx * t + (topoAuto.phx || 0)),
    y: g.cy + g.ay * Math.sin(g.wy * t + 1.1 + (topoAuto.phy || 0)),
  };
}

function autoTick(now) {
  if (!topoAuto.on) { topoAuto.active = false; return; }
  const canvas = document.getElementById('snn-graph');
  if (!canvas || !topoView.layout || !canvas.isConnected) {
    topoAuto.active = false;       // 页面切走/重渲染 → 停止循环
    return;
  }
  topoAuto.active = true;
  const dt = Math.min(0.1, Math.max(0, (now - (topoAuto.lastT || now)) / 1000));
  topoAuto.lastT = now;
  if (now < topoAuto.pausedUntil || document.hidden) {
    topoAuto.resumePending = true;
    requestAnimationFrame(autoTick);
    return;
  }
  if (topoAuto.resumePending) {
    // 暂停结束：从用户留下的位置重新对齐相位，接着巡视
    topoAuto.resumePending = false;
    resetAutoPhase();
  }
  const tgt = autoTargetCenter(now);
  const z = topoView.zoom || 1;
  const vw = canvas.width / z, vh = canvas.height / z;
  // 指数平滑（时间常数 0.6s）追目标 + 限速（≤3×AUTO_SPEED）：平滑跟随曲线，
  // 稳态滞后 ≈ 速度×0.6s（约 16 世界单位）。
  const k = 1 - Math.exp(-dt / 0.6);
  const ccx = topoView.viewX + vw / 2, ccy = topoView.viewY + vh / 2;
  let mx = (tgt.x - ccx) * k, my = (tgt.y - ccy) * k;
  const maxStep = AUTO_SPEED * 3 * dt;
  const mlen = Math.hypot(mx, my);
  if (mlen > maxStep) { mx *= maxStep / mlen; my *= maxStep / mlen; }
  if (mlen > 1e-4) {
    topoView.viewX = ccx + mx - vw / 2;
    topoView.viewY = ccy + my - vh / 2;
    clampTopoView();
    requestTopoRender();
  }
  topoAuto.frames++;
  requestAnimationFrame(autoTick);
}

function setTopoAuto(on) {
  topoAuto.on = !!on;
  if (topoAuto.on) {
    topoAuto.lastT = 0;
    topoAuto.pausedUntil = 0;
    topoAuto.resumePending = false;
    resetAutoPhase();
    if (!topoAuto.active) requestAnimationFrame(autoTick);
  }
  const btn = document.getElementById('topo-auto');
  if (btn) {
    btn.classList.toggle('active', topoAuto.on);
    btn.textContent = topoAuto.on ? '自动巡视：开' : '自动巡视';
  }
  requestTopoRender();
}

// 拓扑交互：拖拽平移 + 滚轮缩放
// 2026-12-30 修复（两处）：
//  1. window 级监听（mousemove/mouseup/resize）只能注册一次。旧实现把守卫
//     挂在 canvas 元素上（canvas._topoInit），但每次 renderSnnDashboard 都重建
//     容器 DOM → 新 canvas → 守卫失效 → 每刷新一次多一套 window 监听，且每个
//     监听都会调用全量 renderTopology()（4.4 万节点 + 20 万边）→ 刷新几次后
//     拖拽/缩放明显卡顿。改为模块级守卫 + 处理函数里动态查当前 canvas。
//  2. 拖拽/滚轮每次事件都同步全量重绘 → 用 requestAnimationFrame 合并到一帧。
let topoWindowBound = false;
let topoRenderPending = false;

function topoMinNodes() {
  let n = TOPO_MIN_NODES_DEFAULT;
  try {
    const q = new URLSearchParams(location.search).get('minnodes');
    if (q) n = parseFloat(q);
  } catch (e) { /* 忽略 */ }
  if (!(n > 0)) n = TOPO_MIN_NODES_DEFAULT;
  return Math.max(TOPO_MIN_NODES_RANGE[0], Math.min(TOPO_MIN_NODES_RANGE[1], n));
}

// 每节点占的世界面积：后端 layout_meta.density_curve = [[K, 面积], ...]（离中心
// 最近的 K 个节点的平均面积）。按当前目标神经元数查表 + 线性插值；缺曲线时
// 退回 layout_meta.density / TOPO_CELL_AREA（网格布局 / 旧快照）。
function topoCellArea() {
  const curve = topoView.densityCurve;
  const T = topoMinNodes();
  if (curve && curve.length) {
    if (T <= curve[0][0]) return curve[0][1];
    for (let i = 1; i < curve.length; i++) {
      const k0 = curve[i - 1][0], a0 = curve[i - 1][1];
      const k1 = curve[i][0], a1 = curve[i][1];
      if (T <= k1) return a0 + (a1 - a0) * (T - k0) / Math.max(1, k1 - k0);
    }
    return curve[curve.length - 1][1];
  }
  return topoView.cellAreaFallback || TOPO_CELL_AREA;
}

// 最小缩放（2026-12-30）：不再允许缩到「看见全部 4.4 万神经元」。
// 视口 W×H 设备像素在 zoom z 下覆盖世界面积 W·H/z²，除以「每节点占的面积」
// 即视口内神经元数：可见数 ≈ W·H / (cell · z²) → 令其 = TARGET 反解 z_min。
// cell 由后端按布局实测给出（力导向布局中心密、外围疏，所以是 K 曲线）。
// 即「1 步长 = 21·z 设备像素」，z_min 由「视口最多 TARGET 个神经元」决定
// （?minnodes= 可调，范围 1000–10000）。小网络（力导向）维持 0.25。
function topoMinZoom() {
  if (topoView.layoutMode !== 'grid' && topoView.layoutMode !== 'pre') return 0.25;
  const c = document.getElementById('snn-graph');
  const W = (c && c.width) || 1400;
  const H = (c && c.height) || 500;
  const cell = topoCellArea();
  const z = Math.sqrt((W * H) / (cell * topoMinNodes()));
  return Math.max(0.05, Math.min(40, z));
}

// 最大缩放：力导向布局的缩放尺度比网格大一个量级（1 步长 = 21·z 像素），
// 上限跟着最小缩放走，否则滚轮上限写死 4 会把缩放范围锁死。
function topoMaxZoom() {
  return Math.min(80, topoMinZoom() * TOPO_ZOOM_SPAN);
}

function requestTopoRender() {
  if (topoRenderPending) return;
  topoRenderPending = true;
  requestAnimationFrame(() => {
    topoRenderPending = false;
    renderTopology();
  });
}

function initTopoInteraction() {
  const canvas = document.getElementById('snn-graph');
  if (!canvas) return;
  if (!canvas._topoInit) {
    canvas._topoInit = true;

    canvas.addEventListener('mousedown', (ev) => {
      topoView.dragging = true;
      topoView.lastX = ev.clientX;
      topoView.lastY = ev.clientY;
      canvas.style.cursor = 'grabbing';
      // 自动巡视：用户接管 → 暂停，空闲 5s 后继续
      topoAuto.pausedUntil = performance.now() + AUTO_RESUME_MS;
      requestTopoRender();
    });
    canvas.addEventListener('wheel', (ev) => {
      ev.preventDefault();
      topoAuto.pausedUntil = performance.now() + AUTO_RESUME_MS;
      requestTopoRender();
      const rect = canvas.getBoundingClientRect();
      const scale = canvas.width / (rect.width || canvas.width);
      // 鼠标屏幕坐标 → 缓冲区坐标（画布缓冲区与显示尺寸可能不一致）
      const mx = (ev.clientX - rect.left) * scale;
      const my = (ev.clientY - rect.top) * scale;
      // 缩放锚定到鼠标位置（世界坐标固定点）
      const wx = topoView.viewX + mx / topoView.zoom;
      const wy = topoView.viewY + my / topoView.zoom;
      const factor = ev.deltaY < 0 ? 1.2 : 1 / 1.2;
      const nz = Math.min(topoMaxZoom(), Math.max(topoMinZoom(), topoView.zoom * factor));
      topoView.zoom = nz;
      topoView.viewX = wx - mx / nz;
      topoView.viewY = wy - my / nz;
      clampTopoView();
      requestTopoRender();
    }, { passive: false });
    canvas.style.cursor = 'grab';

    // 自动巡视开关
    const autoBtn = document.getElementById('topo-auto');
    if (autoBtn) {
      autoBtn.addEventListener('click', () => setTopoAuto(!topoAuto.on));
    }
    // 重置视图按钮
    const reset = document.getElementById('topo-reset');
    if (reset) {
      reset.addEventListener('click', () => {
        // 回到 fit 视图（鸟瞰全览）
        const c = document.getElementById('snn-graph');
        const rect = c ? c.getBoundingClientRect() : null;
        const dpr = window.devicePixelRatio || 1;
        const W = rect ? Math.max(300, Math.round(rect.width * dpr)) : 1400;
        const H = rect ? Math.max(200, Math.round(rect.height * dpr)) : 500;
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        for (const id in topoView.layout) {
          const p = topoView.layout[id];
          if (p.x < minX) minX = p.x;
          if (p.y < minY) minY = p.y;
          if (p.x > maxX) maxX = p.x;
          if (p.y > maxY) maxY = p.y;
        }
        const fitZoom = Math.min(W / (maxX - minX + 80), H / (maxY - minY + 80));
        topoView.zoom = Math.max(topoMinZoom(), Math.min(topoMaxZoom(), fitZoom * 0.95));
        // 居中到网络中心（不再贴左上角：网格布局最小缩放只覆盖局部）
        const vw = W / topoView.zoom, vh = H / topoView.zoom;
        topoView.viewX = (minX + maxX) / 2 - vw / 2;
        topoView.viewY = (minY + maxY) / 2 - vh / 2;
        clampTopoView();
        renderTopology();
      });
    }
  }

  if (!topoWindowBound) {
    topoWindowBound = true;
    window.addEventListener('mousemove', (ev) => {
      if (!topoView.dragging) return;
      topoAuto.pausedUntil = performance.now() + AUTO_RESUME_MS;
      const c = document.getElementById('snn-graph');
      if (!c) return;
      const rect = c.getBoundingClientRect();
      // 缓冲区宽度（canvas.width）≠ CSS 显示宽度（rect.width），
      // 鼠标屏幕位移需换算到缓冲区像素，再除 zoom 得世界位移。
      const scale = c.width / (rect.width || c.width);
      const dx = (ev.clientX - topoView.lastX) * scale;
      const dy = (ev.clientY - topoView.lastY) * scale;
      topoView.lastX = ev.clientX;
      topoView.lastY = ev.clientY;
      topoView.viewX -= dx / topoView.zoom;
      topoView.viewY -= dy / topoView.zoom;
      clampTopoView();
      requestTopoRender();
    });
    window.addEventListener('mouseup', () => {
      if (!topoView.dragging) return;
      topoView.dragging = false;
      const c = document.getElementById('snn-graph');
      if (c) c.style.cursor = 'grab';
    });
    // 窗口尺寸变化时重设 canvas 缓冲区尺寸并重渲染。
    // CSS `width:100%` 随视口变化，缓冲区必须跟随，否则布局坐标系漂移。
    let resizeTimer = null;
    window.addEventListener('resize', () => {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        const c = document.getElementById('snn-graph');
        if (!c) return;
        const r = c.getBoundingClientRect();
        const dpr = window.devicePixelRatio || 1;
        c.width = Math.max(300, Math.round(r.width * dpr));
        c.height = Math.max(200, Math.round(r.height * dpr));
        // 画布尺寸变了 → 最小缩放（由 W·H 反解）可能变化，重新夹紧
        topoView.zoom = Math.max(topoView.zoom, topoMinZoom());
        clampTopoView();
        renderTopology();
      }, 120);
    });
  }
}

// ── 拓扑明细表（神经元/路径） ──
// 2026-12-27 性能修复：旧实现一次性 innerHTML 拼全部行。生产 42786 神经元 /
// 101898 条边 → 一次插入 4 万+ 行，浏览器布局与绘制阻塞数秒到数十秒，
// 表现为「管理平台卡」。改为分页渲染：每页 200 行，只渲染当前页。
const TOPO_PAGE_SIZE = 200;
const topoTableState = {
  nodes: { page: 0 },
  edges: { page: 0 },
};

function renderTopoTablePage(kind) {
  if (!topoGraphCache) return;
  const st = topoTableState[kind];
  const rows = kind === 'nodes' ? (topoGraphCache.nodes || []) : (topoGraphCache.edges || []);
  const total = rows.length;
  const pages = Math.max(1, Math.ceil(total / TOPO_PAGE_SIZE));
  if (st.page >= pages) st.page = pages - 1;
  if (st.page < 0) st.page = 0;
  const start = st.page * TOPO_PAGE_SIZE;
  const slice = rows.slice(start, start + TOPO_PAGE_SIZE);

  const body = document.getElementById(kind === 'nodes' ? 'topo-nodes-body' : 'topo-edges-body');
  const pager = document.getElementById(kind === 'nodes' ? 'topo-nodes-pager' : 'topo-edges-pager');
  if (!body) return;

  if (!total) {
    body.innerHTML = `<tr><td colspan="${kind === 'nodes' ? 5 : 4}">无数据</td></tr>`;
  } else if (kind === 'nodes') {
    body.innerHTML = slice.map(n => `
      <tr>
        <td>${n.id}</td>
        <td>${(n.neuron_type || n.type || '-')}</td>
        <td>${(n.membrane ?? '-')}</td>
        <td>${(n.fire_count ?? 0)}</td>
        <td>${(n.last_fire_time ?? '-')}</td>
      </tr>`).join('');
  } else {
    body.innerHTML = slice.map(e => `
      <tr>
        <td>${e.source}</td>
        <td>${e.target}</td>
        <td>${e.weight}</td>
        <td>${e.step ?? e.delay ?? '-'}</td>
      </tr>`).join('');
  }

  if (pager) {
    pager.innerHTML = total <= TOPO_PAGE_SIZE ? `共 ${total} 条` : `
      <button class="btn btn-sm" onclick="topoPage('${kind}',-1)" ${st.page === 0 ? 'disabled' : ''}>上一页</button>
      <span>第 ${st.page + 1} / ${pages} 页 · 第 ${start + 1}-${Math.min(total, start + TOPO_PAGE_SIZE)} 条 · 共 ${total} 条</span>
      <button class="btn btn-sm" onclick="topoPage('${kind}',1)" ${st.page >= pages - 1 ? 'disabled' : ''}>下一页</button>`;
  }
}

function topoPage(kind, delta) {
  const st = topoTableState[kind];
  if (!st) return;
  st.page += delta;
  renderTopoTablePage(kind);
  const wrap = document.getElementById(kind === 'nodes' ? 'topo-nodes' : 'topo-edges');
  const tbl = wrap && wrap.querySelector('.topo-table-wrap');
  if (tbl) tbl.scrollTop = 0;
}

function toggleTopoTable(kind) {
  const details = document.getElementById(kind === 'nodes' ? 'topo-nodes' : 'topo-edges');
  if (!details) return;
  // 切换：用原生 open 属性（<details> 展开由 open 控制，hidden 只控显示）
  const willOpen = !details.open;
  if (willOpen && topoGraphCache) {
    renderTopoTablePage(kind);
  }
  details.open = willOpen;
  // hidden 属性会强制 display:none，与 open 独立——必须同步移除/设置
  // 否则 <details hidden> 即使 open=true 仍不可见
  if (willOpen) {
    details.removeAttribute('hidden');
  } else {
    details.setAttribute('hidden', '');
  }
}

// 按类型分层布局
// ── 网格布局（O(n)，大网络专用，世界坐标） ──────────────
// 力导向 O(n²) 全对斥力在 N>600 时冻结（N=1592 实测 16.3s），
// 网格布局按类型分列、列内网格展开，1ms 内完成且无重叠。
//
// 2026-12-12 虚拟化改造：布局不再受画布 W/H 限制，在无限世界坐标
// 计算（每类型固定列宽、列内固定行距，多子列向 x 展开），画布只
// 渲染视口内节点——1592 节点全展开后世界约 1200×840，用户拖拽
// 平移/滚轮缩放浏览。
//
// 注意：不能照搬 layoutNodes 的 `groups[type] ? type : 'hidden'` 首判。
// layoutNodes 预置了 5 个空数组（空数组是 truthy）故能正常工作；
// 这里 groups 从 {} 动态建，首次见到的 type 恒不存在于 groups，
// 所有节点都会 fallback 到 hidden 单列（2026-12-12 实测 bug：
// 1592 节点 x 坐标仅 486/500/514 三个值）。
// 生产节点类型来自 NeuronType 枚举：input/exc/inh/mod/output，
// 按真实值分组，未知类型归入 'other' 列。
function layoutNodesGrid(nodes, W, H) {
  const layout = {};
  const groups = {};
  for (const n of nodes) {
    const type = n.neuron_type || n.type || 'other';
    (groups[type] = groups[type] || []).push(n);
  }
  // 分列顺序：信号流方向（输入 → 兴奋计算 → 抑制 → 调节 → 输出），其余排后
  const order = ['input', 'exc', 'inh', 'mod', 'output'];
  const present = order.filter(k => groups[k] && groups[k].length)
    .concat(Object.keys(groups).filter(k => order.indexOf(k) < 0));
  if (!present.length) return layout;

  const pad = 30;              // 世界内边距
  const gapY = 11;            // 行间距
  const subW = 22;            // 子列间距（节点直径 10 + 间隙）
  const stepY = 10 + gapY;    // 行距
  const colGap = 60;          // 类型列间距（信号流方向留白，便于阅读）
  // 每列行数：2026-12-30 改为自适应。旧值写死 40 → 4.4 万节点排成
  // 2.5 万 × 0.9 千 的 27:1 细长条，鸟瞰缩放只剩 2%、整张图被压成
  // 18px 高的带子（实测 HUD「缩放 2% · 视口 27203/44565」）。
  // 按画布长宽比反解：宽/高 = (n/R*subW)/(R*stepY) ≈ W/H
  //   → R = sqrt(n * subW / (aspect * stepY))
  const _n = Math.max(1, nodes.length);
  const _aspect = (W && H) ? Math.max(0.3, Math.min(4, W / H)) : 1.25;
  const rowsPerCol = Math.max(8, Math.min(400,
    Math.round(Math.sqrt(_n * subW / (_aspect * stepY)))));

  // 预计算各类型列宽 = 其占用的子列总宽（避免跨列重叠）。
  // 2026-12-12 踩过的坑：固定 colW=120 但 exc 有 1095 个节点→子列 28×22=616px，
  // 远超列宽 120，exc 节点会越过列边界叠到 inh/mod 列上。改为按子列数算列宽。
  let cursor = pad;
  present.forEach((t) => {
    const arr = groups[t];
    const subCols = Math.max(1, Math.ceil(arr.length / rowsPerCol));
    const xBase = cursor;
    cursor += subCols * subW + colGap;

    arr.forEach((n, i) => {
      const row = i % rowsPerCol;
      const col = Math.floor(i / rowsPerCol);
      layout[n.id] = {
        x: xBase + col * subW + subW / 2,
        y: pad + row * stepY,
      };
    });
  });
  return layout;
}

// ── 同心圆径向布局（2026-12-14 用户「拓扑图布局呈圆形」） ──
// 节点按类型分带、从圆心向外填充同心圆环。
// 类型带顺序（内→外）即信号流的反向：决策核心在内，感知外围在外。
//   output(决策核心) → relay → mod → inh → exc → input(感知外围)
// 优点：
//   1. O(n) 确定性布局，无需力导向迭代（1694 节点 <5ms）。
//   2. 世界半径仅约 460（力导向 3980×4320），fit zoom 从 0.09 提到 ~0.6，
//      节点在鸟瞰下仍清晰可辨——圆形布局顺带解决「缩放太小糊成色带」。
//   3. 类型分带：信号流方向一目了然（输入环 → 计算环 → 抑制环 → 输出核心）。
function layoutRadial(nodes) {
  const layout = {};
  if (!nodes.length) return layout;
  const SPACING = 15;   // 环向节点最小间距（世界坐标）
  const RING_GAP = 13;  // 子环径向间距
  const TYPE_GAP = 40;  // 类型带间距
  const START_R = 20;   // 最内环半径（避免 r=0 所有点重叠）
  // 类型带顺序（内→外），信号流反向：output 核心 → input 外围
  const order = ['output', 'relay', 'mod', 'inh', 'exc', 'input'];
  const groups = {};
  for (const n of nodes) {
    const t = n.neuron_type || n.type || 'other';
    (groups[t] = groups[t] || []).push(n);
  }
  const ordered = order.filter(t => groups[t] && groups[t].length)
    .concat(Object.keys(groups).filter(t => order.indexOf(t) < 0));
  let r = START_R;
  let phase = 0;
  for (const t of ordered) {
    const arr = groups[t];
    let placed = 0;
    while (placed < arr.length) {
      const cap = Math.max(6, Math.round(2 * Math.PI * r / SPACING));
      const slice = arr.slice(placed, placed + cap);
      const count = slice.length;
      slice.forEach((n, i) => {
        const th = (2 * Math.PI * i) / count + phase;
        layout[n.id] = {
          x: r * Math.cos(th),
          y: r * Math.sin(th),
          type: t,
        };
      });
      placed += count;
      r += RING_GAP;
      phase += 0.35; // 子环错开角度，避免节点径向对齐成直线
    }
    r += TYPE_GAP;
  }
  return layout;
}

function layoutNodes(nodes, W, H) {
  const layout = {};
  const groups = { input: [], hidden: [], output: [], relay: [], inhibitory: [] };
  for (const n of nodes) {
    const type = n.neuron_type || n.type || 'hidden';
    const key = groups[type] ? type : 'hidden';
    groups[key].push(n);
  }
  const zones = {
    input: { x: 60, y: 40, h: H - 80 },
    hidden: { x: 300, y: 40, h: H - 80 },
    output: { x: W - 70, y: 40, h: H - 80 },
    relay: { x: 180, y: 10, h: 60 },
    inhibitory: { x: 600, y: H - 50, h: 40 },
  };
  for (const [type, arr] of Object.entries(groups)) {
    if (!arr.length) continue;
    const z = zones[type] || zones.hidden;
    arr.forEach((n, i) => {
      layout[n.id] = {
        x: z.x + (type === 'relay' ? (i % 2) * 40 : 0),
        y: z.y + (arr.length === 1 ? z.h / 2 : (i * z.h) / (arr.length - 1 || 1)),
      };
    });
  }
  return layout;
}

// ── 步长驱动的力导向布局（Barnes-Hut 四叉树加速 + 缓存 + 增量） ──
// 神经元间距离反映传播步长(step): 步长大→自然距离远(传播慢), 步长小→近。
// 力导向: 弹簧力拉向理想长度(base + step*scale), 库仑排斥推开节点。
//
// 2026-12-13 用户要求「像以前一样计算距离显示，但不要每次刷新都从头计算。
// 把计算结果缓存到本地，只有改变时进行增量计算」：
//  1. Barnes-Hut 四叉树: 库仑排斥从 O(n²) 降到 O(n log n)。1592 节点全量迭代
//     从 16.3s 降到亚秒级（实测约 0.4-0.8s），不再冻结主线程。
//  2. localStorage 缓存: 布局键 = 节点签名(ids+类型) + 边签名。签名未变直接
//     读缓存（0 计算）；签名变了才重算。
//  3. 增量计算: 图变化小时（新增/删除少量节点/边），以旧布局为初始位置，
//     只迭代少量轮次让新节点就位，旧节点小幅调整——不从头算。

// 四叉树节点
class BHNode {
  constructor() {
    this.x = 0; this.y = 0;    // 质心
    this.mass = 0;             // 总质量（=节点数）
    this.size = 0;             // 象限边长
    this.ox = 0; this.oy = 0;  // 象限左上角
    this.children = null;      // [4] 子象限
    this.point = null;         // 叶子且含单节点: {x, y, id}
  }
}

// 建树式四叉树（比插入递归更稳，无同象限堆积导致的无限递归）。
// 深度保护 20 层 + 同坐标塌缩为质心，保证有限终止。
function bhBuild(nodes, pos) {
  const items = [];
  for (const n of nodes) {
    const p = pos[n.id];
    if (!p) continue;
    items.push({ x: p.x, y: p.y, id: n.id });
  }
  if (!items.length) return null;

  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const it of items) {
    if (it.x < minX) minX = it.x;
    if (it.x > maxX) maxX = it.x;
    if (it.y < minY) minY = it.y;
    if (it.y > maxY) maxY = it.y;
  }
  const span = Math.max(maxX - minX, maxY - minY) + 1;
  const ox = minX - 1, oy = minY - 1;
  return bhBuildRec(items, ox, oy, span * 1.05, 0);
}

function bhBuildRec(items, ox, oy, size, depth) {
  const node = new BHNode();
  node.ox = ox; node.oy = oy; node.size = size;

  if (items.length === 1) {
    const it = items[0];
    node.point = { x: it.x, y: it.y, id: it.id };
    node.mass = 1; node.x = it.x; node.y = it.y;
    return node;
  }

  // 深度保护：超过 20 层不再细分，塌缩为质心（多点近似）
  if (depth >= 20) {
    let sx = 0, sy = 0;
    for (const it of items) { sx += it.x; sy += it.y; }
    node.mass = items.length;
    node.x = sx / items.length;
    node.y = sy / items.length;
    return node;  // children/point 均 null → 质心近似节点
  }

  const half = size / 2;
  const q = [[], [], [], []];
  for (const it of items) {
    const k = ((it.x - ox >= half ? 1 : 0) + (it.y - oy >= half ? 2 : 0));
    q[k].push(it);
  }

  const children = new Array(4).fill(null);
  let any = false;
  for (let i = 0; i < 4; i++) {
    if (q[i].length) {
      children[i] = bhBuildRec(q[i], ox + (i & 1 ? half : 0), oy + (i & 2 ? half : 0), half, depth + 1);
      any = true;
    }
  }
  if (!any) {
    // 全部点同坐标：塌缩为质心
    let sx = 0, sy = 0;
    for (const it of items) { sx += it.x; sy += it.y; }
    node.mass = items.length;
    node.x = sx / items.length;
    node.y = sy / items.length;
    return node;
  }
  node.children = children;

  let sx = 0, sy = 0, m = 0;
  for (const c of children) {
    if (!c) continue;
    sx += c.x * c.mass; sy += c.y * c.mass; m += c.mass;
  }
  node.x = sx / m; node.y = sy / m; node.mass = m;
  return node;
}

// 对单点施加库仑斥力（Barnes-Hut 近似）
// px/py = 受力点坐标（固定）；qx/qy = 当前树节点的质心坐标。
// 斥力分量累加到 out（主调用再反号）。不修改树。
function bhRepulsion(node, px, py, qx, qy, out, REPULSION, theta) {
  const dx = qx - px, dy = qy - py;
  const dist = Math.hypot(dx, dy);
  if (dist < 1) return;  // 同点，跳过

  // 1) 内节点且足够远 → 用质心近似（Barnes-Hut 判据）
  if (node.children) {
    if (node.size / dist < theta) {
      const f = (REPULSION * node.mass) / (dist * dist);
      out.x += (dx / dist) * f;
      out.y += (dy / dist) * f;
      return;
    }
    for (const c of node.children) {
      if (!c) continue;
      // 递归传子象限质心（不是受力点自身坐标，否则 dx 恒为 0，斥力为零）
      bhRepulsion(c, px, py, c.x, c.y, out, REPULSION, theta);
    }
    return;
  }

  // 2) 塌缩质心节点（bhBuildRec 深度保护 / 同坐标塌缩）：children 与 point
  //    均 null 但 mass>1。必须用质心近似，否则该类节点斥力为零。
  if (!node.point && node.mass > 0) {
    const f = (REPULSION * node.mass) / (dist * dist);
    out.x += (dx / dist) * f;
    out.y += (dy / dist) * f;
    return;
  }

  // 3) 叶子单点：用其真实坐标（不用质心近似）
  if (node.point && node.point.id !== null) {
    const ddx = node.point.x - px, ddy = node.point.y - py;
    const dd = Math.hypot(ddx, ddy);
    if (dd < 1) return;
    const f = REPULSION / (dd * dd);
    out.x += (ddx / dd) * f;
    out.y += (ddy / dd) * f;
  }
}

// 布局签名（用于缓存判定）：节点 ids+类型 + 边 (s,t,step)
function layoutSignature(nodes, edges) {
  let s = '';
  for (const n of nodes) s += n.id + ':' + (n.neuron_type || n.type || '?') + ',';
  s += '|';
  for (const e of edges) s += e.source + '>' + e.target + ':' + (e.step ?? e.delay ?? 1) + ',';
  return s;
}

// 布局缓存键 + 存取
const LAYOUT_CACHE_KEY = 'snn_topo_layout_v2';
function layoutCacheLoad() {
  try {
    const raw = localStorage.getItem(LAYOUT_CACHE_KEY);
    if (!raw) return null;
    const d = JSON.parse(raw);
    return d && d.signature && d.pos ? d : null;
  } catch (e) { return null; }
}
function layoutCacheSave(d) {
  try { localStorage.setItem(LAYOUT_CACHE_KEY, JSON.stringify(d)); } catch (e) { /* 配额满忽略 */ }
}

// 力导向布局入口：
// 1. 签名未变 → 返回缓存（0 计算）
// 2. 签名变了 → 若旧缓存存在且变化小（节点增减 < 25% 且边增减 < 40%）→ 增量
//    以旧位置为初始，迭代 ITERS_INC 轮；否则全量从类型分区初始迭代 ITERS 轮。
function layoutForce(nodes, edges) {
  const sig = layoutSignature(nodes, edges);
  const cache = layoutCacheLoad();
  if (cache && cache.signature === sig) {
    return { pos: cache.pos, fromCache: true };
  }

  const pos = {};
  let useIncremental = false;
  if (cache && cache.pos) {
    // 变化规模评估
    const oldIds = new Set(Object.keys(cache.pos));
    const newIds = new Set(nodes.map(n => n.id));
    let add = 0, del = 0;
    for (const id of newIds) if (!oldIds.has(id)) add++;
    for (const id of oldIds) if (!newIds.has(id)) del++;
    const nodeDelta = (add + del) / Math.max(1, newIds.size);
    if (nodeDelta < 0.25) useIncremental = true;
  }

  // 初始位置：增量→旧位置；全量→类型分区（用固定参考尺寸，力导向世界约 1000×800）
  if (useIncremental && cache.pos) {
    for (const n of nodes) {
      const c = cache.pos[n.id];
      pos[n.id] = c ? { x: c.x, y: c.y } : layoutNodes([n], 1000, 800)[n.id] || { x: 300 + Math.random() * 60, y: 300 + Math.random() * 60 };
    }
  } else {
    const lp = layoutNodes(nodes, 1000, 800);
    for (const n of nodes) {
      pos[n.id] = lp[n.id] ? { x: lp[n.id].x, y: lp[n.id].y } : { x: 300 + Math.random() * 60, y: 300 + Math.random() * 60 };
    }
  }

  const ITERS = useIncremental ? 30 : 60;   // 增量轮次少
  const BASE = 40;
  const STEP_SCALE = 22;
  // 2026-12-14 用户「边的长度按实际步长来，看到团簇空间结构」：
  // 参数扫描实测（1694 节点/10382 边）：REP=200/SPRING=0.35/GRAVITY=0.01
  // idealErr=19.1（最小）、fitZoom=0.638、世界 603×704。
  // 边长贴合 ideal=BASE+step*STEP_SCALE，团簇清晰、fitZoom 可辨认节点。
  // 旧参数 REP=1400/SPR=0.04 斥力主导导致节点摊平、边长不贴 step。
  const REPULSION = 200;
  const SPRING_K = 0.35;   // 弹簧常数（抬高让边长贴合 ideal，团簇清晰）
  const GRAVITY = 0.01;    // 向心引力（防节点飘到边界，聚拢簇状）
  const THETA = 0.85;      // Barnes-Hut 开角（越小越准、越慢）
  const MAX_STEP = 12;

  const es = [];
  for (const e of edges) {
    if (!pos[e.source] || !pos[e.target]) continue;
    const step = e.step ?? e.delay ?? 1;
    es.push({ s: e.source, t: e.target, step });
  }

  for (let iter = 0; iter < ITERS; iter++) {
    const forces = {};
    for (const n of nodes) forces[n.id] = { x: 0, y: 0 };

    // 弹簧
    for (const e of es) {
      const a = pos[e.s], b = pos[e.t];
      const dx = b.x - a.x, dy = b.y - a.y;
      const dist = Math.max(1, Math.hypot(dx, dy));
      const ideal = BASE + e.step * STEP_SCALE;
      const force = (dist - ideal) * SPRING_K;
      const fx = (dx / dist) * force, fy = (dy / dist) * force;
      forces[e.s].x += fx; forces[e.s].y += fy;
      forces[e.t].x -= fx; forces[e.t].y -= fy;
    }

    // 库仑排斥（Barnes-Hut 四叉树）
    // 传 root 质心（不是点自身坐标）：若传点自身，dist=0 会被「同点跳过」
    // 直接 return，斥力全失效 → 节点重叠（2026-12-13 基准实测重叠 300 对）。
    const root = bhBuild(nodes, pos);
    if (root) {
      for (const n of nodes) {
        const f = { x: 0, y: 0 };
        bhRepulsion(root, pos[n.id].x, pos[n.id].y, root.x, root.y, f, REPULSION, THETA);
        forces[n.id].x -= f.x;
        forces[n.id].y -= f.y;
      }
    }

    // 应用力（含向心引力：把节点往整体质心轻拉，防止斥力把节点推到边界）
    // 质心 = 当前所有节点位置平均（每迭代计算，O(n)）
    let cx = 0, cy = 0;
    for (const n of nodes) { cx += pos[n.id].x; cy += pos[n.id].y; }
    cx /= nodes.length; cy /= nodes.length;
    for (const n of nodes) {
      const id = n.id;
      const f = forces[id];
      // 向心引力：朝质心的微弱拉力
      f.x -= (pos[id].x - cx) * GRAVITY;
      f.y -= (pos[id].y - cy) * GRAVITY;
      const mag = Math.hypot(f.x, f.y);
      if (mag < 0.01) continue;
      const scale = Math.min(MAX_STEP / mag, 0.5);
      pos[id].x += f.x * scale;
      pos[id].y += f.y * scale;
      // 世界范围约束（0~4000 足够）
      pos[id].x = Math.max(20, Math.min(3980, pos[id].x));
      pos[id].y = Math.max(20, Math.min(3980, pos[id].y));
    }
  }

  const result = { pos, fromCache: false };
  layoutCacheSave({ signature: sig, pos });
  return result;
}

// ── 泛化探针（grokking 第三层判据，2026-12-19 接入护栏）──
async function loadGeneralizationProbe() {
  const verdictEl = document.getElementById('gen-verdict');
  const detailEl = document.getElementById('gen-detail');
  const panel = document.getElementById('gen-panel');
  if (!verdictEl) return;
  try {
    const g = await apiGet('/brain/snn/generalization');
    const verdict = g.verdict || 'unknown';
    const tag = verdict === 'generalizing' ? 'tag-green' :
      verdict === 'memorizing' ? 'tag-red' : 'tag-yellow';
    const text = verdict === 'generalizing' ? '泛化' :
      verdict === 'memorizing' ? '记忆表' :
      verdict === 'mixed' ? '混合' : verdict;
    verdictEl.innerHTML = `<span class="tag ${tag}">${text}</span>`;
    detailEl.textContent = `memorized_ratio ${(g.memorized_ratio ?? 0).toFixed(2)} · ${g.pairs_tested ?? 0} 对`;
    if (panel) {
      panel.style.display = '';
      const body = document.getElementById('gen-panel-body');
      if (body) {
        const rows = (g.details || []).map(d => {
          const pair = Array.isArray(d.pair) ? d.pair.join(' × ') : (d.pair || '-');
          const ratio = d.extra_ratio ?? 0;
          return `
          <tr>
            <td>${pair}</td>
            <td>${ratio.toFixed(3)}</td>
            <td>${(d.union_coverage ?? 0).toFixed(2)}</td>
            <td style="color:${ratio > 0.4 ? '#f85149' : '#3fb950'}">${ratio > 0.4 ? '⚠ 记忆表' : '✓ 泛化'}</td>
          </tr>`;
        }).join('') || '<tr><td colspan="4" style="color:var(--text-dim)">无细节</td></tr>';
        body.innerHTML = `
          <div style="font-size:12px;color:var(--text-dim);margin-bottom:6px">
            未共现概念组合探针：组合响应中成分外新输出占比（高=记忆表）
          </div>
          <table>
            <thead><tr><th>组合</th><th>extra_ratio</th><th>并集覆盖</th><th>判定</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>`;
      }
    }
  } catch (e) {
    verdictEl.innerHTML = '<span class="tag tag-yellow">加载失败</span>';
    detailEl.textContent = e.message;
  }
}

// ── readiness 5 分量（drawSnn 里只显示 score，分量缺失）──
function fillReadinessComponents(status) {
  const el = document.getElementById('readiness-comp');
  if (!el) return;
  const comp = (status.readiness || {}).components || {};
  const names = {
    explore_converged: '探索收敛',
    representation_stable: '表征稳定',
    teacher_aligned: '教师对齐',
    ewc_consolidated: 'EWC固化',
    self_consistent: '自洽',
  };
  const parts = Object.entries(comp).map(([k, v]) => {
    const n = names[k] || k;
    const color = v > 0.6 ? '#3fb950' : v > 0.4 ? '#d29922' : '#f85149';
    return `<span style="color:${color}">${n} ${(v ?? 0).toFixed(2)}</span>`;
  });
  el.innerHTML = parts.join(' · ') || '<span style="color:var(--text-dim)">无分量</span>';
}

// ── 决策趋势图（ECharts） ──
function drawDecisionChart(decs) {
  const el = document.getElementById('decision-chart');
  if (!el || !window.echarts) return;
  // 2026-12-30：旧实例不 dispose 会在每次刷新后泄漏（刷新按钮修好后刷新变频繁）
  if (el._echart) { el._echart.dispose(); el._echart = null; }
  const chart = echarts.init(el);
  el._echart = chart;
  const sorted = [...decs].reverse().slice(0, 20);
  chart.setOption({
    backgroundColor: 'transparent',
    grid: { left: 40, right: 20, top: 20, bottom: 30 },
    tooltip: { trigger: 'axis', backgroundColor: '#1c2128', borderColor: '#30363d', textStyle: { color: '#e6edf3' } },
    xAxis: {
      type: 'category',
      data: sorted.map(d => (d.created_at ? d.created_at.slice(5, 16) : '')),
      axisLine: { lineStyle: { color: '#30363d' } },
      axisLabel: { color: '#8b949e', fontSize: 10 },
    },
    yAxis: {
      type: 'value',
      max: 1,
      axisLine: { lineStyle: { color: '#30363d' } },
      splitLine: { lineStyle: { color: '#21262d' } },
      axisLabel: { color: '#8b949e', fontSize: 10 },
    },
    series: [{
      type: 'line',
      data: sorted.map(d => d.confidence || 0),
      smooth: true,
      symbol: 'circle',
      symbolSize: 5,
      lineStyle: { color: '#58a6ff', width: 2 },
      itemStyle: { color: '#58a6ff' },
      areaStyle: { color: 'rgba(88, 166, 255, 0.1)' },
    }],
  });
}

// ── 涌现指标趋势（EI + 临界性，2026-12-23 用户：看板显示两条曲线）──
const EMERGENCE_HIST_KEY = 'snn_emergence_history_v1';
const EMERGENCE_MAX_POINTS = 60; // 最多 60 个采样点（60s × 60 = 1h）

function getEmergenceHistory() {
  try {
    return JSON.parse(localStorage.getItem(EMERGENCE_HIST_KEY)) || [];
  } catch (e) { return []; }
}

function saveEmergenceHistory(h) {
  try { localStorage.setItem(EMERGENCE_HIST_KEY, JSON.stringify(h)); } catch (e) { /* 配额满忽略 */ }
}

function clearEmergenceHistory() {
  localStorage.removeItem(EMERGENCE_HIST_KEY);
  drawEmergenceCharts();
}

// 采样当前 emergence 并追加历史（节流：同一值 60s 内不重复采样）
function sampleEmergence(emergence) {
  if (!emergence) return;
  const h = getEmergenceHistory();
  const now = Date.now();
  const last = h[h.length - 1];
  if (last && now - last.ts < 60000) return; // 60s 节流
  h.push({
    ts: now,
    ei: emergence.ei?.ei_norm ?? 0,
    crit: emergence.criticality?.criticality_score ?? 0,
    score: emergence.emergence_score ?? 0,
    verdict: emergence.verdict ?? 'unknown',
  });
  if (h.length > EMERGENCE_MAX_POINTS) h.splice(0, h.length - EMERGENCE_MAX_POINTS);
  saveEmergenceHistory(h);
  drawEmergenceCharts();
}

function drawEmergenceCharts() {
  const h = getEmergenceHistory();
  const sigEl = document.getElementById('emergence-sig');
  if (sigEl) {
    const last = h[h.length - 1];
    if (last) {
      sigEl.textContent = `score ${(last.score * 100).toFixed(0)}% · ${last.verdict}`;
      sigEl.className = 'tag ' + (last.verdict === 'emerging' ? 'tag-green' : 'tag-yellow');
    } else {
      sigEl.textContent = '等待采样...';
    }
  }
  drawEmergenceLine('emergence-ei-chart', h.map(x => x.ei), '#58a6ff', 'EI（有效信息）');
  drawEmergenceLine('emergence-crit-chart', h.map(x => x.crit), '#3fb950', '临界性');
}

// 十六进制颜色 → rgba（ECharts 的 areaStyle 不接受「rgb() 再补 alpha」的写法）
function hexToRgba(hex, alpha) {
  const h = String(hex || '').replace('#', '');
  if (h.length !== 3 && h.length !== 6) return hex;
  const full = h.length === 3 ? h.split('').map(c => c + c).join('') : h;
  const n = parseInt(full, 16);
  if (isNaN(n)) return hex;
  const r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
  return `rgba(${r},${g},${b},${alpha})`;
}

function drawEmergenceLine(elId, values, color, name) {
  const el = document.getElementById(elId);
  if (!el || !window.echarts) return;
  if (el._echart) { el._echart.dispose(); }
  const chart = echarts.init(el);
  el._echart = chart;
  const times = getEmergenceHistory().map(x => {
    const d = new Date(x.ts);
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
  });
  chart.setOption({
    backgroundColor: 'transparent',
    grid: { left: 40, right: 20, top: 20, bottom: 30 },
    tooltip: { trigger: 'axis', backgroundColor: '#1c2128', borderColor: '#30363d', textStyle: { color: '#e6edf3' } },
    title: { text: name, textStyle: { color: '#8b949e', fontSize: 11 }, left: 4, top: 0 },
    xAxis: {
      type: 'category',
      data: times,
      axisLine: { lineStyle: { color: '#30363d' } },
      axisLabel: { color: '#8b949e', fontSize: 9 },
    },
    yAxis: {
      type: 'value',
      max: 1,
      axisLine: { lineStyle: { color: '#30363d' } },
      splitLine: { lineStyle: { color: '#21262d' } },
      axisLabel: { color: '#8b949e', fontSize: 10 },
    },
    series: [{
      type: 'line',
      data: values,
      smooth: true,
      symbol: 'circle',
      symbolSize: 4,
      lineStyle: { color, width: 2 },
      itemStyle: { color },
      // 2026-12-30：旧代码对十六进制颜色做 replace(')', ', 0.1)') 是空操作，
      // 面积填充变成全不透明色块盖住网格线。改为显式 hex→rgba。
      areaStyle: { color: hexToRgba(color, 0.12) },
    }],
  });
}

// ── 发育面板（增殖→突触探索→自发分簇）──
async function refreshDevPanel() {
  const body = document.getElementById('dev-panel-body');
  const stageEl = document.getElementById('dev-stage');
  if (!body) return;
  body.innerHTML = '<div class="loading">加载中...</div>';
  try {
    const dev = await apiGet('/brain/dev/status');
    const stageMap = { embryo: '胚胎', proliferating: '增殖', exploring: '探索', differentiated: '分化' };
    if (stageEl) {
      stageEl.textContent = stageMap[dev.stage] || dev.stage;
    }
    const clusters = (dev.clusters || []).map(c => c.length);
    body.innerHTML = `
      <div class="grid" style="margin-bottom:8px">
        <div class="card"><div class="card-label">发育阶段</div><div class="card-value sm">${stageMap[dev.stage] || dev.stage}</div></div>
        <div class="card"><div class="card-label">动态区神经元</div><div class="card-value">${dev.dev_neurons ?? '-'}</div></div>
        <div class="card"><div class="card-label">骨架边</div><div class="card-value ${(dev.dev_edges||0) > 0 ? 'green' : 'yellow'}">${dev.dev_edges ?? 0}</div></div>
        <div class="card"><div class="card-label">自发分簇</div><div class="card-value">${clusters.length || '-'}</div></div>
        <div class="card"><div class="card-label">探索累计</div><div class="card-value">${dev.explored_edges ?? 0}</div></div>
        <div class="card"><div class="card-label">修剪累计</div><div class="card-value">${dev.pruned_edges ?? 0}</div></div>
      </div>
      <div style="font-size:12px;color:var(--text-dim);margin-bottom:6px">
        增殖 ${dev.proliferated ?? 0} 神经元 · 分簇大小: ${clusters.length ? clusters.join(', ') : '未分簇'}
      </div>
      ${(dev.dev_edges||0) > 0
        ? '<div style="font-size:12px;color:var(--green)">✅ 骨架已形成：动态区内部边 > 0（增殖分化的网络骨架）</div>'
        : '<div style="font-size:12px;color:var(--yellow)">⚠️ 骨架未形成：动态区内部边 = 0（增殖了但没探索连接）</div>'}
    `;
  } catch (e) {
    body.innerHTML = `<div class="error-box">发育状态加载失败：${e.message}</div>`;
  }
}

// ── 工具通道面板（/brain/snn/tools，2026-12-30）──
// 展示 SNN 自己的工具通道：不确定度探针 → 自动入队 → 后台 worker（查字典 → 问老师 → 蒸馏）。
// 数据来自 GET /api/v1/brain/snn/tools（{ok, data}）。
function _fmtEpoch(ts) {
  if (!ts) return '-';
  try { return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false }); }
  catch (e) { return String(ts); }
}

async function refreshToolsPanel() {
  const body = document.getElementById('tools-panel-body');
  const tag = document.getElementById('tools-tag');
  if (!body) return;
  try {
    const resp = await apiGet('/brain/snn/tools');
    const d = (resp && resp.data) ? resp.data : resp;
    if (!d || d.enabled === false) {
      if (tag) { tag.className = 'tag tag-yellow'; tag.textContent = '未启用'; }
      body.innerHTML = '<div class="card-sub">工具通道未启用（BRAIN_TOOL_RUNTIME=0 或尚未初始化）</div>';
      return;
    }
    const loop = d.loop || {};
    const ledger = loop.ledger || {};
    const stats = d.stats || {};
    const last = stats.tool_explore_last || null;
    const actions = loop.actions || {};
    const actionText = Object.keys(actions).length
      ? Object.entries(actions).map(([k, v]) => `${k}:${v}`).join(' · ') : '—';
    const pending = (d.pending || []).join('、') || '—';
    if (tag) {
      tag.className = 'tag ' + (d.running ? 'tag-green' : 'tag-yellow');
      tag.textContent = d.running ? '运行中' : '空闲';
    }
    const recent = (d.recent || []).slice().reverse();
    body.innerHTML = `
      <div class="grid" style="margin-bottom:8px">
        <div class="card"><div class="card-label">探针触发</div><div class="card-value">${stats.tool_probe_calls ?? 0}</div><div class="card-sub">u ≥ 阈值的推理次数</div></div>
        <div class="card"><div class="card-label">自动入队</div><div class="card-value ${(stats.tool_explore_submitted || 0) > 0 ? 'green' : ''}">${stats.tool_explore_submitted ?? 0}</div><div class="card-sub">SNN 不确定时自己提交</div></div>
        <div class="card"><div class="card-label">提交 / 完成 / 失败</div><div class="card-value sm">${d.submitted ?? 0} / ${d.done ?? 0} / ${d.failed ?? 0}</div><div class="card-sub">队列 ${d.queued ?? 0}/${d.max_queue ?? '-'} · 待处理 ${pending}</div></div>
        <div class="card"><div class="card-label">老师</div><div class="card-value sm">${d.has_teacher ? (d.teacher_model || '已挂载') : '未挂载'}</div><div class="card-sub">账本 asked ${ledger.asked ?? '-'} / budget ${ledger.budget ?? '-'}</div></div>
        <div class="card"><div class="card-label">探索循环</div><div class="card-value sm">${loop.steps ?? 0} 步</div><div class="card-sub">问老师 ${loop.asked ?? 0} · 蒸馏 ${loop.distilled ?? 0} · 复习 ${loop.reviewed ?? 0}</div></div>
        <div class="card"><div class="card-label">动作分布</div><div class="card-value sm">${actionText}</div><div class="card-sub">账本条目 ${ledger.n_entries ?? '-'} · 冲突 ${ledger.conflict_samples ?? 0}</div></div>
      </div>
      <div style="font-size:12px;color:var(--text-dim);margin-bottom:6px">
        最近一次探针：${last ? `字「${last.char}」 u=${last.u} 原因=${last.probe_reason || '-'} 入队=${last.queued ? '是' : '否'} @ ${_fmtEpoch(last.ts)}` : '—'}
      </div>
      <table>
        <thead><tr><th>时间</th><th>字</th><th>u</th><th>动作</th><th>原因</th><th>蒸馏</th><th>verdict</th><th>耗时</th></tr></thead>
        <tbody>
          ${recent.map(r => `<tr>
            <td style="white-space:nowrap">${_fmtEpoch(r.ts)}</td>
            <td>${r.char ?? '-'}</td>
            <td>${r.u ?? '-'}</td>
            <td>${r.action ?? '-'}</td>
            <td>${r.reason ?? '-'}</td>
            <td>${r.distilled ? '<span class="tag tag-green">是</span>' : '<span class="tag tag-yellow">否</span>'}</td>
            <td>${r.verdict ?? '-'}</td>
            <td>${r.ms != null ? (r.ms / 1000).toFixed(1) + 's' : '-'}</td>
          </tr>`).join('') || '<tr><td colspan="8">暂无探索记录</td></tr>'}
        </tbody>
      </table>
    `;
  } catch (e) {
    if (tag) { tag.className = 'tag tag-red'; tag.textContent = '加载失败'; }
    body.innerHTML = `<div class="error-box">工具通道加载失败：${e.message}</div>`;
  }
}

// ── 静息 / 节律面板（静息契约 + 放电适应，2026-12-31）──
// status.rest = {mode, rest_leak, max_rest_ticks, ahp_u, ahp_tau, last:{...}}
// stats.rest_* = 累计沉降/最大沉降/兜底次数（snn_region._record_rest_stats 累计）
// 所有字段都可能缺失（旧后端 / 首次启动），一律用 ?. / 默认值容错。
function _restFmt(v, digits) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return n.toFixed(digits === undefined ? 3 : digits);
}

function renderRestPanel(status) {
  const body = document.getElementById('rest-panel-body');
  const tag = document.getElementById('rest-tag');
  if (!body) return;
  const rest = (status && status.rest) || {};
  const st = (status && status.stats) || {};
  const last = rest.last || {};
  const mode = rest.mode || '—';
  const fallback = !!last.fallback_reset;
  const windows = Number(st.rest_windows || 0);
  const settleSum = Number(st.rest_settle_ticks_sum || 0);
  const settleMax = Number(st.rest_settle_ticks_max || 0);
  const settleLast = (last.settle_ticks ?? st.rest_settle_ticks_last ?? null);
  const fallbackCnt = Number(st.rest_fallback_count || 0);
  const settleAvg = windows > 0 ? settleSum / windows : 0;
  const maxAdapt = last.max_adapt;
  const adaptPeak = st.rest_max_adapt_peak;
  const maxTicks = rest.max_rest_ticks;

  if (tag) {
    if (fallback) {
      tag.className = 'tag tag-red';
      tag.textContent = `兜底强清 · ${mode}`;
    } else if (mode === 'relax' || mode === 'persist') {
      tag.className = 'tag tag-green';
      tag.textContent = `静息 ${mode}`;
    } else {
      tag.className = 'tag tag-yellow';
      tag.textContent = `静息 ${mode}`;
    }
  }

  const fallbackBanner = fallback
    ? `<div class="error-box" style="margin-bottom:8px;padding:8px 12px;color:var(--red);border-color:var(--red)">
         ⚠ 最近一次开窗沉降超过 max_rest_ticks=${maxTicks ?? '—'}，已走兜底强制 reset（膜电位/适应量被清零）
       </div>`
    : '';

  const quiescentTxt = last.quiescent === undefined ? '—' : (last.quiescent ? '是' : '否');
  const adaptSettledTxt = last.adapt_settled === undefined ? '—' : (last.adapt_settled ? '是' : '否');

  body.innerHTML = `
    ${fallbackBanner}
    <div class="grid" style="margin-bottom:8px">
      <div class="card">
        <div class="card-label">静息模式</div>
        <div class="card-value sm">${mode}</div>
        <div class="card-sub">rest_leak ${_restFmt(rest.rest_leak, 2)} · max_rest_ticks ${maxTicks ?? '—'}</div>
      </div>
      <div class="card">
        <div class="card-label">最近一次沉降</div>
        <div class="card-value sm ${fallback ? 'red' : 'green'}">${settleLast ?? '—'} tick</div>
        <div class="card-sub">静默 ${quiescentTxt} · 适应沉降 ${adaptSettledTxt} · 膜峰 ${_restFmt(last.max_membrane, 2)} · 在途 ${last.pending ?? '—'} · 不应期 ${last.refractory ?? '—'}</div>
      </div>
      <div class="card">
        <div class="card-label">兜底强清</div>
        <div class="card-value sm ${fallbackCnt > 0 ? 'red' : ''}">${fallbackCnt} 次</div>
        <div class="card-sub">最近一次：${fallback ? '是（已强清）' : '否'}</div>
      </div>
      <div class="card">
        <div class="card-label">累计 / 最大沉降</div>
        <div class="card-value sm">Σ ${settleSum} / max ${settleMax} tick</div>
        <div class="card-sub">平均 ${settleAvg.toFixed(2)} tick · 开窗 ${windows} 次</div>
      </div>
      <div class="card">
        <div class="card-label">放电适应（AHP）</div>
        <div class="card-value sm">max_adapt ${_restFmt(maxAdapt, 4)}</div>
        <div class="card-sub">ahp_u ${_restFmt(rest.ahp_u, 4)} · τ ${rest.ahp_tau ?? '—'} · 峰值 ${_restFmt(adaptPeak, 4)}</div>
      </div>
    </div>
    <div class="card-sub">沉降 = 推理开窗前零输入静息 tick（叠加 rest_leak 静息漏电）；超 max_rest_ticks 仍未静默 → 兜底强清。AHP：每次放电阈值上抬 ahp_u，τ tick 衰减。</div>
  `;
}

async function refreshRestPanel() {
  const body = document.getElementById('rest-panel-body');
  if (!body) return;
  try {
    const resp = await apiGet('/brain/snn/status');
    const d = (resp && resp.data) ? resp.data : resp;
    renderRestPanel(d);
  } catch (e) {
    body.innerHTML = `<div class="error-box">静息状态加载失败：${e.message}</div>`;
  }
}

// ── 子网影子面板（persist 子网读出边全程静音，2026-12-31）──
// status.subnet_shadow = {enabled, subnets:{name:{events_dropped, readout_fires,
//   clock_period, clock_cadence, rotating, windows_total, fallback_windows,
//   period_ok_windows, phase_hist, by_target, readout_ticks, windows:[最近 8 窗]}}}
// stats.shadow_* = _record_shadow_stats 的累计（丢弃事件/读出事件/窗数/兜底窗/周期稳定窗）
// 字段都可能缺失（旧后端 / 影子未启用），一律用 ?. / 默认值容错。

function _shadowNum(v) {
  const n = Number(v);
  return isFinite(n) ? n : 0;
}

function _shadowPhaseText(hist) {
  const h = hist || {};
  const keys = Object.keys(h).sort((a, b) => {
    const na = parseInt(a, 10), nb = parseInt(b, 10);
    if (isNaN(na) && isNaN(nb)) return a < b ? -1 : 1;
    if (isNaN(na)) return 1;
    if (isNaN(nb)) return -1;
    return na - nb;
  });
  if (!keys.length) return '—';
  return keys.map(k => `${k === 'other' ? '其他' : k}:${_shadowNum(h[k])}`).join(' · ');
}

function _shadowPhaseBars(hist) {
  const h = hist || {};
  const keys = Object.keys(h).sort((a, b) => {
    const na = parseInt(a, 10), nb = parseInt(b, 10);
    if (isNaN(na) && isNaN(nb)) return a < b ? -1 : 1;
    if (isNaN(na)) return 1;
    if (isNaN(nb)) return -1;
    return na - nb;
  });
  const total = keys.reduce((s, k) => s + _shadowNum(h[k]), 0);
  if (!total) return '<div class="card-sub">（暂无被丢弃事件）</div>';
  return keys.map(k => {
    const v = _shadowNum(h[k]);
    const pct = total > 0 ? (v * 100 / total) : 0;
    const label = (k === 'other') ? '其他' : ('相位 ' + k);
    return `<div style="display:flex;align-items:center;gap:6px;margin:2px 0;font-size:12px">
      <span style="width:52px;color:var(--text-dim)">${label}</span>
      <div style="flex:1;background:rgba(139,148,158,0.15);height:8px;border-radius:4px">
        <div style="width:${pct.toFixed(1)}%;height:100%;background:var(--accent);border-radius:4px"></div>
      </div>
      <span style="width:64px;text-align:right">${v} · ${pct.toFixed(0)}%</span>
    </div>`;
  }).join('');
}

function _shadowBoolText(v) {
  if (v === true) return '是';
  if (v === false) return '否';
  return '—';
}

function renderShadowPanel(status) {
  const body = document.getElementById('shadow-panel-body');
  const tag = document.getElementById('shadow-tag');
  if (!body) return;
  const ss = (status && status.subnet_shadow) || {};
  const st = (status && status.stats) || {};
  const enabled = !!ss.enabled;
  const subnets = ss.subnets || {};
  const names = Object.keys(subnets);
  const dropped = Number(st.shadow_events_dropped || 0);
  const readoutEv = Number(st.shadow_readout_events || 0);
  const readoutFires = Number(st.shadow_readout_fires || 0);
  const winCnt = Number(st.shadow_windows || 0);
  const fbCnt = Number(st.shadow_fallback_windows || 0);
  const okCnt = Number(st.shadow_clock_period_ok_windows || 0);

  if (!enabled && !names.length) {
    if (tag) {
      tag.className = 'tag';
      tag.style.background = 'rgba(139,148,158,0.15)';
      tag.style.color = '#8b949e';
      tag.textContent = '影子未启用';
    }
    body.innerHTML = `<div class="card-sub" style="color:var(--text-dim)">
      影子模式未启用（env <code>BRAIN_SNN_SUBNET_SHADOW=0</code>）。开启后：persist 子网（时钟）照常运转、
      读出边全程静音，此处显示「如果放行会怎样」的读数——被丢弃的读出事件数、时钟周期稳定性、相位分布、最近 8 窗。
    </div>`;
    return;
  }
  if (tag) {
    tag.className = enabled ? 'tag tag-green' : 'tag tag-yellow';
    tag.style.background = '';
    tag.style.color = '';
    tag.textContent = enabled ? '影子开启' : '影子已关（保留统计）';
  }

  const subnetHtml = names.map(name => {
    const sub = subnets[name] || {};
    const period = sub.clock_period;
    const cadence = sub.clock_cadence;
    const rotating = sub.rotating;
    const subDropped = Number(sub.events_dropped || 0);
    const subFires = Number(sub.readout_fires || 0);
    const wTotal = Number(sub.windows_total || 0);
    const wFb = Number(sub.fallback_windows || 0);
    const wOk = Number(sub.period_ok_windows || 0);
    const byTgt = sub.by_target || {};
    const byTgtTxt = Object.keys(byTgt).map(k => `→${k}: ${_shadowNum(byTgt[k])}`).join(' · ') || '—';
    const wins = (sub.windows || []).slice(-8);
    const rows = wins.map(w => `<tr>
        <td style="white-space:nowrap">${w.t0 ?? '—'}→${w.t1 ?? '—'}</td>
        <td class="${w.fallback_reset ? 'red' : ''}">${w.settle_ticks ?? '—'}${w.fallback_reset ? ' (兜底)' : ''}</td>
        <td>${w.clock_fires ?? '—'}</td>
        <td>${w.clock_period ?? '—'}</td>
        <td>${w.readout_events ?? '—'}</td>
        <td>${_shadowPhaseText(w.phase_hist)}</td>
      </tr>`).join('');
    return `
      <div class="card-sub" style="margin:10px 0 4px;color:var(--text)">子网 <b>${name}</b>（persist · 时钟）</div>
      <div class="grid" style="margin-bottom:8px">
        <div class="card">
          <div class="card-label">时钟周期稳定性</div>
          <div class="card-value sm ${rotating === true ? 'green' : (rotating === false ? 'yellow' : '')}">周期 ${period ?? '—'}</div>
          <div class="card-sub">节拍 ${cadence ?? '—'} · 逐拍轮转 ${_shadowBoolText(rotating)} · 最近 ${wTotal} 窗（兜底 ${wFb} · 周期稳定 ${wOk}）</div>
        </div>
        <div class="card">
          <div class="card-label">被丢弃的读出事件</div>
          <div class="card-value sm">${subDropped}</div>
          <div class="card-sub">落点：${byTgtTxt} · 读出神经元实际放电 ${subFires}（影子下应恒 0）</div>
        </div>
        <div class="card">
          <div class="card-label">相位分布（滞后 mod 周期）</div>
          <div style="margin-top:4px">${_shadowPhaseBars(sub.phase_hist)}</div>
        </div>
      </div>
      <table>
        <thead><tr><th>窗（t0→t1）</th><th>沉降 tick</th><th>时钟放电</th><th>周期</th><th>读出事件</th><th>相位</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="6">暂无窗口记录</td></tr>'}</tbody>
      </table>`;
  }).join('');

  body.innerHTML = `
    <div class="grid" style="margin-bottom:8px">
      <div class="card">
        <div class="card-label">影子开关</div>
        <div class="card-value sm ${enabled ? 'green' : ''}">${enabled ? '开' : '关'}</div>
        <div class="card-sub">env BRAIN_SNN_SUBNET_SHADOW · 关时全路径零行为变化</div>
      </div>
      <div class="card">
        <div class="card-label">丢弃事件总数</div>
        <div class="card-value sm">${dropped}</div>
        <div class="card-sub">窗内读出事件 ${readoutEv} · 读出神经元实际放电 ${readoutFires}</div>
      </div>
      <div class="card">
        <div class="card-label">影子观测窗</div>
        <div class="card-value sm">${winCnt}</div>
        <div class="card-sub">兜底强清窗 ${fbCnt} · 时钟周期稳定窗 ${okCnt}</div>
      </div>
    </div>
    ${subnetHtml || '<div class="card-sub">影子已开启，但暂无 persist 子网（无子网或尚无窗口记录）。</div>'}
    <div class="card-sub">影子模式：persist 子网（时钟）照常运转，其指向子网外的读出边在到达阶段全程被丢弃（不只沉降期）。
      丢弃数 = 非影子时读出神经元会收到的脉冲数（A 读出 0→4 一事件一放；相位读出 B 要 0→5 与 1→5 同拍才放，两事件一放）。</div>
  `;
}

async function refreshShadowPanel() {
  const body = document.getElementById('shadow-panel-body');
  if (!body) return;
  try {
    const resp = await apiGet('/brain/snn/status');
    const d = (resp && resp.data) ? resp.data : resp;
    renderShadowPanel(d);
  } catch (e) {
    body.innerHTML = `<div class="error-box">影子状态加载失败：${e.message}</div>`;
  }
}

async function runDevTick() {
  const btn = document.getElementById('dev-tick-btn');
  const body = document.getElementById('dev-panel-body');
  if (btn) { btn.disabled = true; btn.textContent = '发育中...'; }
  try {
    await apiPost('/brain/dev/tick', {});
    await refreshDevPanel();
  } catch (e) {
    if (body) body.innerHTML = `<div class="error-box">发育触发失败：${e.message}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '触发发育'; }
  }
}

// ── SSE 实时流（流输出：逐帧放电 + 共享神经元）──
let liveStream = null;       // EventSource 实例
let liveStreamPaused = false;
let liveStreamFrameCount = 0;

// 固定大小的滚动窗口：只保留最近 N 帧的文本行。
// 为什么需要：后端每次推送「最近一次推理」的整段轨迹，前端若把每帧的
// frameInfo 直接追加进 DOM，行数会随推送次数无限累积，窗口越刷越长
// （早期版本就是这样，刷新几分钟后整个面板被撑爆）。
// 这里用环形缓冲 + 固定高度滚动容器，行数由窗口大小决定，与运行时长无关。
const LIVE_WINDOW_DEFAULT = 40;   // 默认窗口帧数
const LIVE_WINDOW_MIN = 10;
const LIVE_WINDOW_MAX = 200;
const LIVE_WINDOW_KEY = 'snn_live_window_size';
let liveWindow = [];              // [{ ts, text, fresh }]
let liveWindowHovered = false;    // 悬停时冻结渲染，避免用户上滚看历史被新帧打断

function getLiveWindowSize() {
  try {
    const v = parseInt(localStorage.getItem(LIVE_WINDOW_KEY), 10);
    if (Number.isFinite(v)) {
      return Math.min(LIVE_WINDOW_MAX, Math.max(LIVE_WINDOW_MIN, v));
    }
  } catch (e) { /* 忽略 */ }
  return LIVE_WINDOW_DEFAULT;
}

function setLiveWindowSize(v) {
  const n = Math.min(LIVE_WINDOW_MAX, Math.max(LIVE_WINDOW_MIN, parseInt(v, 10) || LIVE_WINDOW_DEFAULT));
  try { localStorage.setItem(LIVE_WINDOW_KEY, String(n)); } catch (e) { /* 配额满忽略 */ }
  // 立即裁剪到新窗口，避免缩小滑块后要等下一帧才生效
  if (liveWindow.length > n) liveWindow = liveWindow.slice(liveWindow.length - n);
  const label = document.getElementById('live-window-size');
  if (label) label.textContent = n;
  const info = document.getElementById('live-window-info');
  if (info) info.textContent = `当前 ${liveWindow.length} 帧 · 固定高度滚动，仅保留最近 ${n} 帧`;
  renderLiveWindow();
  return n;
}

function pushLiveFrame(text) {
  const size = getLiveWindowSize();
  const now = new Date();
  const ts = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}:${String(now.getSeconds()).padStart(2, '0')}`;
  liveWindow.push({ ts, text, fresh: true });
  // 环形裁剪：只留最近 size 条，与运行时长无关
  if (liveWindow.length > size) liveWindow.splice(0, liveWindow.length - size);
}

function renderLiveWindow() {
  const el = document.getElementById('live-window-body');
  if (!el) return;
  // 悬停冻结：鼠标在窗口内时不重排，避免用户上滚看历史被新帧拽走。
  // 缓冲仍在后台累积（pushLiveFrame 不受影响），离开时补渲染一次。
  if (liveWindowHovered) return;
  if (!liveWindow.length) {
    el.innerHTML = '<span style="color:var(--text-dim)">暂无帧（等待推理）</span>';
    return;
  }
  // 记录滚动位置：用户上滚看历史时，不应被新帧拽回顶部
  const prevTop = el.scrollTop;
  // 最新的在最上面，阅读时不用滚到底部
  el.innerHTML = liveWindow.slice().reverse().map(f =>
    `<div class="stream-frame${f.fresh ? ' fresh' : ''}"><span class="ts">${f.ts}</span>${f.text}</div>`
  ).join('');
  el.scrollTop = prevTop;
  // 动画只播一次
  liveWindow.forEach(f => { f.fresh = false; });
}

// 清空窗口（切换页面/重置流时用）
function clearLiveWindow() {
  liveWindow = [];
  renderLiveWindow();
}

function initLiveStream() {
  const body = document.getElementById('live-stream-body');
  const statusEl = document.getElementById('sse-status');
  if (!body) return;
  // 清理旧连接
  if (liveStream) {
    liveStream.close();
    liveStream = null;
  }
  liveStreamPaused = false;
  const pauseBtn = document.getElementById('sse-pause-btn');
  if (pauseBtn) { pauseBtn.textContent = '暂停'; pauseBtn.classList.remove('btn-danger'); }
  // 重连时清空窗口与计数：否则新连接的帧会和上次残留混在一起
  liveWindow = [];
  liveStreamFrameCount = 0;
  body.innerHTML = '<div class="loading">正在连接 SSE 流...</div>';

  try {
    const es = new EventSource('/api/v1/brain/snn/stream?interval=3.0');
    liveStream = es;
    es.onopen = () => {
      if (statusEl) { statusEl.textContent = '已连接'; statusEl.className = 'tag tag-green'; }
    };
    es.onerror = () => {
      if (statusEl) { statusEl.textContent = '重连中...'; statusEl.className = 'tag tag-yellow'; }
    };
    es.onmessage = (ev) => {
      if (liveStreamPaused) return;
      try {
        const data = JSON.parse(ev.data);
        liveStreamFrameCount++;
        renderLiveStream(body, data);
      } catch (e) { /* 忽略坏帧 */ }
    };
  } catch (e) {
    body.innerHTML = `<div class="error-box">SSE 连接失败：${e.message}</div>`;
    if (statusEl) { statusEl.textContent = '失败'; statusEl.className = 'tag tag-red'; }
  }
}

function toggleLiveStream() {
  const btn = document.getElementById('sse-pause-btn');
  liveStreamPaused = !liveStreamPaused;
  if (btn) {
    btn.textContent = liveStreamPaused ? '继续' : '暂停';
    btn.classList.toggle('btn-danger', liveStreamPaused);
  }
  const statusEl = document.getElementById('sse-status');
  if (statusEl) {
    statusEl.textContent = liveStreamPaused ? '已暂停' : '已连接';
    statusEl.className = 'tag ' + (liveStreamPaused ? 'tag-yellow' : 'tag-green');
  }
}

function renderLiveStream(body, data) {
  const astream = data.activity_stream || {};
  const frames = astream.frames || [];
  const activeUnion = astream.active_union || [];
  // 窗口累计并集：本次推理整个窗口内放过电的全部神经元。
  // 瞬时口径（active_union）因放电后膜电位清零+不应期，每步只抓到 3-5 个。
  const windowUnion = astream.window_union || activeUnion;
  const shared = data.shared_neurons || [];
  const readiness = data.readiness || {};
  const health = data.health || {};

  // 活动帧摘要：每步瞬时放电 + 窗口累计。
  // 关键改动（2026-12-26 用户：那个数组窗口加滑动条改成固定大小）：
  // 原来把整段 frameInfo 直接写进 DOM，每次推送都追加，行数无限累积。
  // 现在逐帧推进环形缓冲，由窗口大小决定行数，与运行时长无关。
  const frameLines = frames.map(f => {
    const active = (f.active || []).map(String).join(', ');
    const wf = (f.window_fired || []).map(String).join(', ');
    return `step ${f.step ?? '?'}: 本步 [${active || '无放电'}] · 窗口累计 ${wf ? `[${wf}]` : '—'}`;
  });
  // 一次推送可能带多帧（后端推的是整段轨迹），全部按顺序入窗
  frameLines.forEach(line => pushLiveFrame(line));
  const winSize = getLiveWindowSize();

  // 共享神经元表格
  const sharedRows = shared.map(s => `
    <tr>
      <td>${s.id}</td>
      <td>${s.reason || '-'}</td>
      <td>${(s.priority ?? 0).toFixed(2)}</td>
      <td>${s.fires ?? 0}</td>
      <td>${(s.ewc ?? 0).toFixed(3)}</td>
    </tr>`).join('') || '<tr><td colspan="5">暂无共享神经元（触发 disclose 或累积活跃后出现）</td></tr>';

  // 骨架只建一次：滑块若随每帧重建，用户拖动时会被下一帧打断。
  // 后续推送只更新数值节点（卡片/时间/窗口内容/表格体），不动结构。
  if (!document.getElementById('live-window-body')) {
    body.innerHTML = `
      <div class="grid" style="margin-bottom:8px">
        <div class="card"><div class="card-label">推送帧数</div><div class="card-value" id="live-push-count">0</div></div>
        <div class="card"><div class="card-label">活动帧</div><div class="card-value" id="live-frame-count">0</div></div>
        <div class="card"><div class="card-label">活跃神经元（窗口）</div><div class="card-value" id="live-window-union">0</div></div>
        <div class="card"><div class="card-label">活跃（瞬时）</div><div class="card-value sm" id="live-active-union">0</div></div>
        <div class="card"><div class="card-label">共享焦点</div><div class="card-value" id="live-shared-count">0</div></div>
        <div class="card"><div class="card-label">readiness</div><div class="card-value sm" id="live-readiness">0</div></div>
      </div>
      <div style="font-size:12px;color:var(--text-dim);margin-bottom:6px" id="live-meta"></div>
      <div class="stream-toolbar">
        <label>
          窗口帧数
          <input type="range" id="live-window-slider"
                 min="${LIVE_WINDOW_MIN}" max="${LIVE_WINDOW_MAX}" step="5" value="${winSize}"
                 oninput="setLiveWindowSize(this.value)">
          <span id="live-window-size" class="tag tag-blue">${winSize}</span>
        </label>
        <span id="live-window-info"></span>
      </div>
      <div class="stream-window" id="live-window-body"></div>
      <div class="stream-shared">
        <table style="margin-top:4px">
          <thead><tr><th>ID</th><th>原因</th><th>优先级</th><th>放电</th><th>EWC</th></tr></thead>
          <tbody id="live-shared-body"></tbody>
        </table>
      </div>
    `;
    // 悬停冻结：鼠标在窗口内时不重排，用户上滚看历史不会被新帧拽走
    const winEl = document.getElementById('live-window-body');
    if (winEl) {
      winEl.addEventListener('mouseenter', () => { liveWindowHovered = true; });
      winEl.addEventListener('mouseleave', () => {
        liveWindowHovered = false;
        renderLiveWindow();
      });
    }
  }

  const setText = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = v;
  };
  setText('live-push-count', liveStreamFrameCount);
  setText('live-frame-count', astream.frame_count ?? 0);
  setText('live-window-union', windowUnion.length);
  setText('live-active-union', activeUnion.length);
  setText('live-shared-count', shared.length);
  setText('live-readiness', (readiness.score ?? 0).toFixed(3));
  setText('live-meta',
    `最后推送: ${new Date(data.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })} · health: ${health.status || '-'}`);
  setText('live-window-info',
    `当前 ${liveWindow.length} 帧 · 固定高度滚动，仅保留最近 ${winSize} 帧`);

  const sharedBody = document.getElementById('live-shared-body');
  if (sharedBody) sharedBody.innerHTML = sharedRows;

  renderLiveWindow();

  // 感知流三通道（视觉/音频/文字）
  renderSensoryStream(data.sensory_stream);
}

// ── 感知流可视化（视觉/音频/文字，低帧率 1s SSE） ──
function renderSensoryStream(sensory) {
  if (!sensory) return;
  const statusEl = document.getElementById('sensory-status');
  if (statusEl) {
    statusEl.textContent = '更新中...';
    statusEl.className = 'tag tag-green';
  }

  // 视觉流：逐帧强度直方图
  const visual = sensory.visual || [];
  drawSensoryBars('sensory-visual', visual.map(v => v.total_strength || 0), '#58a6ff');
  const visInfo = document.getElementById('sensory-visual-info');
  if (visInfo) {
    const frames = visual.length;
    const total = visual.reduce((a, b) => a + (b.total_strength || 0), 0);
    visInfo.textContent = frames ? `${frames} 帧 · 总强度 ${total.toFixed(2)}` : '暂无视觉帧';  
  }

  // 音频流：逐帧音色槽强度波形（8 槽叠加）
  const audio = sensory.audio || [];
  drawSensoryAudio('sensory-audio', audio);
  const audInfo = document.getElementById('sensory-audio-info');
  if (audInfo) {
    const frames = audio.length;
    const maxT = audio.reduce((m, a) => Math.max(m, ...(a.timbre || [])), 0);
    audInfo.textContent = frames ? `${frames} 帧 · 峰值音色 ${maxT.toFixed(2)}` : '暂无音频帧';
  }

  // 文字流：信号类型 + 特征编码
  const text = sensory.text || {};
  drawSensoryText('sensory-text', text);
  const txtInfo = document.getElementById('sensory-text-info');
  if (txtInfo) {
    const neurons = text.neurons || [];
    const typeName = text.signal_type !== null && text.signal_type !== undefined ?
      `类型${text.signal_type}` : '未知';
    txtInfo.textContent = neurons.length ? `${neurons.length} 输入神经元 · ${typeName}` : '无文字信号';
  }
}

// 通用柱状图（视觉流强度谱）
function drawSensoryBars(canvasId, values, color) {
  const canvas = document.getElementById(canvasId);
  if (!canvas || !values.length) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const max = Math.max(...values, 0.01);
  const bw = W / values.length;
  values.forEach((v, i) => {
    const bh = (v / max) * (H - 8);
    ctx.fillStyle = color;
    ctx.fillRect(i * bw + 1, H - bh, bw - 2, bh);
  });
  ctx.strokeStyle = 'rgba(139,148,158,0.4)';
  ctx.strokeRect(0.5, 0.5, W - 1, H - 1);
}

// 音频波形：逐帧 8 音色槽叠加成波形（峰值为包络）
function drawSensoryAudio(canvasId, frames) {
  const canvas = document.getElementById(canvasId);
  if (!canvas || !frames.length) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const maxV = Math.max(...frames.flatMap(f => f.timbre || []), 0.01);
  const step = W / frames.length;
  ctx.beginPath();
  frames.forEach((f, i) => {
    const total = (f.timbre || []).reduce((a, b) => a + b, 0);
    const h = (total / maxV / 8) * (H - 8);
    const x = i * step;
    const y = (H - h) / 2;
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = '#3fb950';
  ctx.lineWidth = 1.5;
  ctx.stroke();
  // 填充
  ctx.lineTo(W, H);
  ctx.lineTo(0, H);
  ctx.closePath();
  ctx.fillStyle = 'rgba(63,185,80,0.15)';
  ctx.fill();
}

// 文字流：信号类型槽 + 特征槽（0-15 编码）
function drawSensoryText(canvasId, text) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const neurons = text.neurons || [];
  // 16 个编码槽（0-15），按是否在 neurons 中点亮
  const slots = Array.from({length: 16}, (_, i) => neurons.includes(i));
  const cellW = W / 16, cellH = H / 2;
  slots.forEach((on, i) => {
    ctx.fillStyle = on ? '#d29922' : 'rgba(139,148,158,0.2)';
    ctx.fillRect(i * cellW + 2, cellH * 0.5, cellW - 4, cellH - 4);
  });
  // 标注信号类型
  if (text.signal_type !== null && text.signal_type !== undefined) {
    ctx.fillStyle = '#8b949e';
    ctx.font = '10px sans-serif';
    ctx.fillText(`类型${text.signal_type}`, 4, cellH - 2);
  }
  ctx.strokeStyle = 'rgba(139,148,158,0.4)';
  ctx.strokeRect(0.5, 0.5, W - 1, H - 1);
}

// 注册页面
registerPage('snn', {
  title: 'SNN 类脑看板',
  render: renderSnnDashboard,
});
