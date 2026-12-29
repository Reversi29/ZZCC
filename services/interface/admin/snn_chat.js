// ZZCC 管理平台 — SNN 微信式聊天窗口
// 与 SNN 智能体的交互窗口：文本/图片/语音/视频/文件/位置 + 语音/视频通话
// 样式类似微信：左他人气泡/右自己气泡，多媒体渲染，通话用 SRS 流

const CHAT_API = '/api/v1';

// ── 全局状态 ──
let chatState = {
  bot: null,        // SNN 智能体账号
  room: null,       // DM 房间
  messages: [],     // 消息列表
  sessionId: null,  // brain 会话 id
  polling: null,    // 消息轮询定时器
  call: null,       // 通话状态 {state, streamId, rtmp, hls}
  botToken: null,   // bot 访问令牌（发消息用）
  adminKey: null,   // 管理平台密钥
};

// ── 工具 ──
function chatFetch(path, opts = {}) {
  const key = chatState.adminKey || sessionStorage.getItem('adminKey') || '';
  const headers = { 'Accept': 'application/json', ...(opts.headers || {}) };
  if (key) headers['X-API-Key'] = key;
  if (chatState.botToken && !headers['Authorization']) headers['Authorization'] = 'Bearer ' + chatState.botToken;
  return fetch(CHAT_API + path, {
    ...opts,
    headers,   // headers 必须在 ...opts 之后：否则 opts.headers(Content-Type) 会覆盖掉构造的 X-API-Key/Authorization
  }).then(async r => {
    const j = await r.json().catch(() => ({}));
    // 401 自动重试一次：重新 start 刷新 token（token 过期/失效场景）
    if (r.status === 401 && !opts._retried) {
      try {
        const res = await chatPost('/chat/snn/start', { auto_create: true });
        if (res && res.data) {
          chatState.botToken = res.data.admin_access_token || '';
          chatState.room = res.data.room || chatState.room;
        }
      } catch (e) { /* 忽略重试失败 */ }
      return chatFetch(path, { ...opts, _retried: true });
    }
    if (!r.ok) throw new Error(j.detail || `API ${r.status}: ${path}`);
    return j;
  });
}

function chatPost(path, body) {
  return chatFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
}

function chatUpload(path, file) {
  const fd = new FormData();
  fd.append('file', file);
  const key = chatState.adminKey || sessionStorage.getItem('adminKey') || '';
  const headers = { 'Accept': 'application/json' };
  if (key) headers['X-API-Key'] = key;
  return fetch(CHAT_API + path, {
    method: 'POST',
    headers,
    body: fd,
  }).then(async r => {
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || `API ${r.status}: ${path}`);
    return j;
  });
}

// ── 群聊模式（三方：用户 / SNN / LLM 老师）─────────────────────
// 用户 2026-12-10：SNN 群聊里和 LLM 老师交流，用户参与，
// SNN 世界观/价值观在对话中社会性形成。
// 后端：/api/v1/brain/chat/*（group_chat.py）。SNN 用 lexeme 语块表达
// （牙牙学语是正常的），LLM 老师评判+引导，反馈回灌塑造价值观。
let chatMode = 'dm';   // 'dm' 一对一 | 'group' 三方群聊

let groupState = {
  sessionId: null,
  messages: [],   // [{sender, text, ts, meta}]
  loading: false,
  verdictCount: { correct: 0, wrong: 0 },
  sessionList: [],  // [{id, created_at, message_count, last_message}]
};

const GROUP_META = {
  user: { avatar: '🧑', name: '我', side: 'msg-right' },
  snn: { avatar: '🤖', name: 'SNN', side: 'msg-left' },
  llm: { avatar: '🎓', name: 'LLM 老师', side: 'msg-left' },
};

function groupMessageHTML(m) {
  const meta = GROUP_META[m.sender] || { avatar: '💬', name: m.sender, side: 'msg-left' };
  const side = meta.side;
  const time = m.ts ? fmtChatTime(String(m.ts).replace(' ', 'T')) : '';
  let extra = '';
  if (m.sender === 'snn' && m.meta && m.meta.state) {
    const st = m.meta.state;
    const lex = m.meta.lexeme_id ? ' · 语块 <code>' + esc(m.meta.lexeme_id) + '</code>' : '';
    extra = '<div class="group-meta">🧠 ' + esc(st.decision || '?')
      + (typeof st.confidence === 'number' ? ' · conf=' + st.confidence.toFixed(2) : '')
      + lex + '</div>';
  }
  // LLM 老师的评判结果标记（反馈已回灌 = SNN 价值观被塑造的证据）
  if (m.sender === 'llm' && m.meta && m.meta.verdict !== undefined) {
    const ok = m.meta.verdict === true;
    extra = '<div class="group-meta">' + (ok ? '✅ SNN 说对了' : '❌ SNN 说偏了（反馈已回灌）') + '</div>';
  }
  // LLM 回复里的 [SNN_VERDICT:xxx] 是回灌协议标记，不展示给用户
  const body = m.sender === 'llm'
    ? String(m.text || '').replace(/\[SNN_VERDICT:(?:correct|wrong)\]/g, '').replace(/\n{3,}/g, '\n\n').trim()
    : m.text;
  // SNN 表达语音（微信语音气泡）：SNN 自己选择发语音时合成
  let voiceHTML = '';
  const voiceUrl = (m.sender === 'snn') && (m.meta && (m.meta.voice_url || (m.meta.state && m.meta.state.voice_url)));
  if (voiceUrl) {
    voiceHTML = '<div class="group-voice"><span class="voice-icon">\ud83d\udc41\ufe0f</span>'
      + '<audio controls preload="none" src="' + esc(voiceUrl) + '" class="voice-bubble"></audio></div>';
  }
  // SNN 静默（选择不说话）：显示静默提示
  let silentHTML = '';
  if (m.sender === 'snn' && m.meta && m.meta.state && m.meta.state.expression_mode === 'silent') {
    silentHTML = '<div class="group-meta">\ud83e\udd14 SNN 保持静默</div>';
  }
  return '<div class="chat-row ' + side + '">\n'
    + '  <div class="chat-avatar">' + meta.avatar + '</div>\n'
    + '  <div class="chat-bubble-wrap">\n'
    + '    <div class="chat-name">' + esc(meta.name) + '</div>\n'
    + '    <div class="chat-bubble"><div class="chat-text">' + esc(body).replace(/\n/g, '<br>') + '</div>' + extra + voiceHTML + silentHTML + '</div>\n'
    + '    <div class="chat-time">' + time + '</div>\n'
    + '  </div>\n</div>';
}

function renderGroupMessages() {
  const list = document.getElementById('chat-msg-list');
  if (!list || chatMode !== 'group') return;
  list.innerHTML = groupState.messages.map(groupMessageHTML).join('') ||
    '<div style="text-align:center;color:#6c7690;padding:20px;">开始群聊：SNN 会与 LLM 老师一起回应你的发言</div>';
  list.scrollTop = list.scrollHeight;
}

function updateGroupStats() {
  const el = document.getElementById('group-stats');
  if (!el) return;
  el.textContent = '会话 ' + (groupState.sessionId || '无') +
    ' · 反馈 ' + groupState.verdictCount.correct + '✓ / ' + groupState.verdictCount.wrong + '✗';
}

// 切换聊天模式（DM / 群聊），切后重渲染
async function switchChatMode(mode) {
  chatMode = mode;
  // 切到群聊时停掉 DM 轮询（否则 pollMessages 每 3s 把 DM 消息覆盖回列表）
  if (mode === 'group') stopPolling();
  else startPolling();
  document.querySelectorAll('.chat-mode-tab').forEach(t => {
    t.classList.toggle('active', t.dataset.mode === mode);
  });
  const statsEl = document.getElementById('group-stats');
  if (statsEl) statsEl.style.display = mode === 'group' ? 'block' : 'none';
  const selEl = document.getElementById('group-session-select');
  if (selEl) selEl.style.display = mode === 'group' ? 'block' : 'none';
  const newBtn = document.getElementById('group-new-btn');
  if (newBtn) newBtn.style.display = mode === 'group' ? 'block' : 'none';
  if (mode === 'group') {
    // 加载已有会话（历史恢复）；无则新建
    await groupLoadSessions();
  } else {
    renderMessages();
  }
}

// 列出群聊会话并加载最近一个有消息的会话（历史恢复）。
// 2026-12-10 修复：此前切群聊总是 POST 新建会话 → 新会话消息为空，
// 用户看不到任何历史。现改为先拉已有会话列表，默认打开最近活跃的。
async function groupLoadSessions(preferId) {
  try {
    const res = await chatFetch('/brain/chat/sessions');
    let list = (res.sessions || []).slice();
    // 后端按插入序返回，前端按创建时间倒序（新会话在上）
    list.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
    groupState.sessionList = list;
    renderGroupSessionSelect(preferId);
    // 默认选上次看过的会话（localStorage）；不在列表或已空则回退到最近有消息的
    const lastId = localStorage.getItem('groupLastSessionId');
    const lastTarget = list.find(s => s.id === lastId);
    if (lastTarget) {
      await groupOpenSession(lastTarget.id);
    } else {
      const target = list.find(s => s.message_count > 0);
      if (target) {
        await groupOpenSession(target.id);
      } else {
        await groupNewSession();
      }
    }
  } catch (e) {
    console.warn('群聊会话列表加载失败', e);
    await groupNewSession();
  }
}

// 打开指定会话：拉历史并渲染
async function groupOpenSession(sid) {
  if (!sid) return;
  groupState.sessionId = sid;
  // 记住上次看的是哪个会话（刷新/下次进来恢复）
  try { localStorage.setItem('groupLastSessionId', sid); } catch (e) { /* 静默 */ }
  groupState.verdictCount = { correct: 0, wrong: 0 };
  try {
    const h = await chatFetch('/brain/chat/history?session_id=' + sid);
    groupState.messages = (h.session && h.session.messages) || [];
    // 统计历史消息里的评判数（verdict meta）
    for (const m of groupState.messages) {
      if (m.sender === 'llm' && m.meta && m.meta.verdict !== undefined) {
        groupState.verdictCount[m.meta.verdict ? 'correct' : 'wrong']++;
      }
    }
  } catch (e) {
    console.warn('群聊历史加载失败', e);
    groupState.messages = [];
  }
  renderGroupMessages();
  updateGroupStats();
  syncGroupSessionSelect();
}

// 新建群聊会话
async function groupNewSession() {
  try {
    const res = await chatPost('/brain/chat/session', {});
    const sid = (res.session && (res.session.id || res.session.session_id)) || null;
    groupState.sessionId = sid;
    groupState.messages = [];
    groupState.verdictCount = { correct: 0, wrong: 0 };
    if (sid) {
      groupState.sessionList = [{ id: sid, created_at: '', message_count: 0, last_message: '' }, ...groupState.sessionList];
    }
  } catch (e) {
    console.warn('群聊会话创建失败', e);
  }
  renderGroupMessages();
  updateGroupStats();
  renderGroupSessionSelect(groupState.sessionId);
}

// 会话选择器 UI（下拉 + 新建）
function renderGroupSessionSelect(preferId) {
  const sel = document.getElementById('group-session-select');
  if (!sel) return;
  const list = groupState.sessionList || [];
  if (!list.length) { sel.innerHTML = ''; return; }
  const pick = preferId || groupState.sessionId || list[0].id;
  sel.innerHTML = list.map(s =>
    `<option value="${esc(s.id)}"${s.id === pick ? ' selected' : ''}>` +
    `${s.message_count ? '💬' : '＋'} ${esc(s.last_message || '(空会话)')} (${s.message_count})</option>`
  ).join('');
}

function syncGroupSessionSelect() {
  const sel = document.getElementById('group-session-select');
  if (sel && groupState.sessionId) sel.value = groupState.sessionId;
}

function onGroupSessionChange(e) {
  if (e.target.value) groupOpenSession(e.target.value);
}

// 发送后轻量刷新会话列表（不切换当前会话）
async function groupRefreshSessionList() {
  try {
    const res = await chatFetch('/brain/chat/sessions');
    let list = (res.sessions || []).slice();
    list.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
    groupState.sessionList = list;
    renderGroupSessionSelect(groupState.sessionId);
  } catch (e) { /* 静默 */ }
}

// 保留兼容入口
async function groupEnsureSession() {
  if (groupState.sessionId) return groupState.sessionId;
  await groupLoadSessions();
  return groupState.sessionId;
}

// 群聊发送：用户发言 → SNN 表达 → LLM 老师回应
async function groupSendText() {
  const input = document.getElementById('chat-input');
  const text = (input ? input.value : '').trim();
  if (!text || groupState.loading) return;
  if (input) input.value = '';
  groupState.loading = true;
  // 1. 本地先显示用户消息（乐观更新）
  groupState.messages.push({ sender: 'user', text, ts: new Date().toISOString(), meta: {} });
  renderGroupMessages();
  showChatTyping(true);
  try {
    const res = await chatPost('/brain/chat/message', {
      text, session_id: groupState.sessionId,
    });
    groupState.sessionId = res.session_id || groupState.sessionId;
    // 2. 取 SNN + LLM 回应（跳过已本地添加的 user）
    for (const m of (res.messages || [])) {
      if (m.sender === 'user') continue;
      groupState.messages.push(m);
      if (m.sender === 'llm' && m.meta && m.meta.verdict !== undefined) {
        groupState.verdictCount[m.meta.verdict ? 'correct' : 'wrong']++;
      }
    }
    updateGroupStats();
    // 刷新会话列表（新消息数变化）
    groupRefreshSessionList();
  } catch (e) {
    groupState.messages.push({
      sender: 'llm', text: '⚠️ 群聊请求失败: ' + e.message,
      ts: new Date().toISOString(), meta: {},
    });
  } finally {
    groupState.loading = false;
    showChatTyping(false);
    renderGroupMessages();
  }
}

function showChatTyping(on) {
  const box = document.getElementById('chat-typing');
  if (!box) return;
  box.style.display = on ? 'block' : 'none';
  box.textContent = on ? 'SNN 与 LLM 老师正在回应...' : 'SNN 智能体正在输入...';
}

// ── 工具 ──
// 注意：必须与 app.js 的全局 fmtTime 区分命名——旧代码同名，且本文件在
// index.html 里后加载，会覆盖 app.js 的 fmtTime，导致 SNN 看板/决策历史
// 的时间列被换成「月-日 时:分」且丢掉 UTC→本地换算（实测早 8 小时）。
function fmtChatTime(ts) {
  const d = new Date(ts);
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  if (sameDay) return `${hh}:${mm}`;
  return `${d.getMonth() + 1}-${d.getDate()} ${hh}:${mm}`;
}

function fmtSize(bytes) {
  if (!bytes && bytes !== 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// 消息内容转渲染（微信式：URL 转链接，换行保留）
function renderBodyText(text) {
  // SNN 真实输出：body 为 JSON 编码（用户 2026-12-01 要求"不要格式化字符，
  // 要 snn 真实输出内容编码后的东西"）。识别 JSON 渲染为结构化卡片。
  if (typeof text === 'string' && text.trim().startsWith('{') && text.includes('"')) {
    try {
      const obj = JSON.parse(text);
      return renderSnnCognitionCard(obj);
    } catch (_) { /* 非 JSON 则回退纯文本 */ }
  }
  return esc(text).replace(/\n/g, '<br>').replace(
    /(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>'
  );
}

// SNN 认知真实输出卡片：把概念/感受/决策/模态以结构化键值展示
function renderSnnCognitionCard(obj) {
  const row = (label, val) =>
    `<div style="display:flex;justify-content:space-between;gap:10px;
        padding:2px 0;"><span style="color:#8a93a6;flex-shrink:0;">${esc(label)}</span>
        <span style="color:#dbe2ef;text-align:right;word-break:break-word;">${val}</span></div>`;
  const chips = (items) => items && items.length
    ? items.map(i => `<span style="display:inline-block;background:#2a3040;border-radius:10px;
        padding:1px 8px;margin:2px;font-size:11px;">${esc(i)}</span>`).join('')
    : '<span style="color:#8a93a6;">无</span>';

  const dom = obj.dominant_concepts || obj.dominant || [];
  const domDesc = dom.length
    ? dom.map(d => `${d.concept || d.name || d}(strength=${(d.strength ?? d.value ?? 0).toFixed(2)})`).join(' · ')
    : '(无)';
  const cvec = obj.concepts || {};
  const cvecDesc = Object.keys(cvec).length
    ? Object.entries(cvec).filter(([,v]) => v > 0.05)
        .sort((a,b) => b[1]-a[1]).map(([k,v]) => `${k}:${v.toFixed(2)}`).join(' ')
    : '(无)';
  const sent = obj.sentiments || obj.sentience || {};
  const sentDesc = Object.keys(sent).length
    ? Object.entries(sent).filter(([,v]) => v > 0.05)
        .map(([k,v]) => `${k}:${v.toFixed(2)}`).join(' ')
    : '(平静)';
  const modal = obj.modal_order || obj.activation_order || {};
  const modalDesc = Object.keys(modal).length
    ? Object.entries(modal).map(([k,v]) => `${k}(${typeof v === 'number' ? v.toFixed(1) : v}s)`).join(', ')
    : 'structured_event';
  const decision = obj.decision || obj.decision_label || 'chat';
  const conf = typeof obj.confidence === 'number' ? obj.confidence : 0;

  // 对外求知提示块：SNN 主动声明“我不认识这个”，请求外部判断依据。
  // 生物对应：未知刺激 → 主动询问。用户可见即可审查。
  const curiosity = obj.curiosity || null;
  let curiosityHTML = '';
  if (curiosity) {
    const unknown = (curiosity.unknown_types || [])
      .map(u => `${esc(u.type || '?')}${u.known === false ? '(未知)' : ''}`)
      .join('、');
    curiosityHTML = `<div style="margin-top:6px;padding:6px 8px;background:#2a2333;
        border:1px solid #4a3a55;border-radius:8px;">
        <div style="color:#c9a8e8;font-size:11px;font-weight:600;">🔍 SNN 主动求知</div>
        <div style="color:#aab3c5;font-size:11px;margin-top:2px;">
          遇到不认识的类型：${unknown || '(无)'}
        </div>
        ${curiosity.reason ? `<div style="color:#8a93a6;font-size:10px;margin-top:2px;">${esc(curiosity.reason)}</div>` : ''}
      </div>`;
  }

  return `<div class="chat-cog-card" style="background:#1c2333;border:1px solid #2a3040;border-radius:10px;
      padding:8px 10px;font-size:12px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;">
      ${row('🧠 主导概念', domDesc)}
      ${row('📐 概念向量', cvecDesc)}
      ${row('⏱ 模态时序', modalDesc)}
      ${row('🌈 感受', sentDesc)}
      ${row('🎯 决策', `${esc(decision)}(conf=${conf.toFixed(2)})`)}
      ${curiosityHTML}
    </div>`;
}


// ── 消息渲染 ──
function messageHTML(m) {
  const isMe = m.sender === chatState.bot.id ? false : true;
  const side = isMe ? 'msg-right' : 'msg-left';
  const avatar = isMe ? '🧑' : '🤖';
  const name = isMe ? '我' : (chatState.bot.display_name || 'SNN 智能体');
  const time = fmtChatTime(m.timestamp);

  let contentHTML = '';
  const mt = m.msgtype || 'm.text';

  if (mt === 'm.image') {
    const url = m.url || m.body;
    contentHTML = `<img class="chat-img" src="${esc(url)}" alt="图片" onclick="window.open('${esc(url)}','_blank')">`;
  } else if (mt === 'm.audio') {
    const url = m.url || m.body;
    contentHTML = `<audio controls src="${esc(url)}" class="chat-audio"></audio>`;
  } else if (mt === 'm.video') {
    const url = m.url || m.body;
    contentHTML = `<video controls src="${esc(url)}" class="chat-video"></video>`;
  } else if (mt === 'm.file') {
    const url = m.url || m.body;
    const fname = (m.body || '文件').split('/').pop();
    contentHTML = `<a class="chat-file" href="${esc(url)}" download="${esc(fname)}">📄 ${esc(fname)}${m.size ? ` <span class="file-size">(${fmtSize(m.size)})</span>` : ''}</a>`;
  } else if (mt === 'm.location') {
    const lat = m.lat, lon = m.lon;
    const mapUrl = `https://uri.amap.com/marker?position=${lon},${lat}&name=${encodeURIComponent(m.body || '位置')}`;
    contentHTML = `<a class="chat-loc" href="${mapUrl}" target="_blank" rel="noopener">📍 ${esc(m.body || '位置')}<br><span class="loc-coord">${lat}, ${lon}</span></a>`;
  } else if (mt === 'm.call') {
    const cs = m.call_state || 'ended';
    const icon = cs === 'ringing' ? '📞' : cs === 'end' ? '📵' : '📱';
    contentHTML = `<div class="chat-call">${icon} 通话${cs === 'end' ? '已结束' : ''} <span class="call-state">(${esc(cs)})</span></div>`;
  } else {
    contentHTML = `<div class="chat-text">${renderBodyText(m.body)}</div>`;
  }

  return `<div class="chat-row ${side}">
    <div class="chat-avatar">${avatar}</div>
    <div class="chat-bubble-wrap">
      <div class="chat-name">${esc(name)}</div>
      <div class="chat-bubble">${contentHTML}</div>
      <div class="chat-time">${time}</div>
    </div>
  </div>`;
}

function renderMessages() {
  // 群聊模式下不渲染 DM 消息（DM 轮询 pollMessages 会覆盖群聊列表）
  if (chatMode !== 'dm') return;
  const list = document.getElementById('chat-msg-list');
  if (!list) return;
  list.innerHTML = chatState.messages.map(messageHTML).join('');
  // 滚动到底
  list.scrollTop = list.scrollHeight;
}

// ── 消息发送 ──
async function sendText() {
  // 群聊模式：走三方群聊（用户+SNN+LLM老师）
  if (chatMode === 'group') return groupSendText();
  const input = document.getElementById('chat-input');
  const text = (input.value || '').trim();
  if (!text) return;
  input.value = '';
  await sendMessage({ body: text, msgtype: 'm.text' });
  // 触发 SNN 回复
  await requestSnnReply(text);
}

async function sendMessage(payload) {
  // 防御：token 未就绪时先重新获取（避免静默 401）
  if (!chatState.botToken || !chatState.room) {
    try {
      const res = await chatPost('/chat/snn/start', { auto_create: true });
      chatState.room = res.data.room;
      chatState.botToken = res.data.admin_access_token || '';
    } catch (e) {
      alert('聊天初始化失败: ' + e.message);
      throw e;
    }
  }
  const roomId = chatState.room.room_id;
  try {
    const res = await chatPost(`/chat/rooms/${roomId}/messages`, payload);
    // 本地乐观追加
    chatState.messages.push({
      event_id: res.data.event_id,
      sender: res.data.sender,
      msgtype: res.data.msgtype,
      body: res.data.body,
      timestamp: res.data.timestamp,
      url: res.data.url,
      mime: res.data.mime,
      size: res.data.size,
      lat: res.data.lat,
      lon: res.data.lon,
      call_state: res.data.call_state,
    });
    renderMessages();
    return res;
  } catch (e) {
    alert('发送失败: ' + e.message);
    throw e;
  }
}

async function requestSnnReply(question) {
  const box = document.getElementById('chat-typing');
  if (box) box.style.display = 'block';
  try {
    const res = await chatPost('/chat/snn/reply', {
      room_id: chatState.room.room_id,
      question,
      session_id: chatState.sessionId,
      engine: 'v2',
    });
    chatState.sessionId = res.data.session_id || chatState.sessionId;
    // bot 回复追加
    chatState.messages.push({
      event_id: res.data.event_id,
      sender: res.data.sender,
      msgtype: 'm.text',
      body: res.data.body,
      timestamp: res.data.timestamp,
      decision: res.data.decision,
      confidence: res.data.confidence,
    });
    renderMessages();
    return res;
  } catch (e) {
    console.error('SNN reply error', e);
    return null;
  } finally {
    if (box) box.style.display = 'none';
  }
}

// ── 多媒体发送 ──
async function uploadAndSend(file, msgtype) {
  try {
    const up = await chatUpload('/chat/media', file);
    const payload = { body: file.name, msgtype, url: up.data.url, mime: up.data.mime, size: up.data.size };
    await sendMessage(payload);
    // 图片/视频/音频也触发 SNN 回复（让 SNN 感知多媒体）
    await requestSnnReply(`[${msgtype}] ${file.name}`);
  } catch (e) {
    alert('上传失败: ' + e.message);
  }
}

function pickAndSend(msgtype) {
  const input = document.getElementById('chat-file-input');
  input.accept = msgtype === 'm.image' ? 'image/*' : msgtype === 'm.audio' ? 'audio/*' : msgtype === 'm.video' ? 'video/*' : '';
  input.onchange = () => {
    if (input.files.length) uploadAndSend(input.files[0], msgtype);
    input.value = '';
  };
  input.click();
}

function sendLocation() {
  const lat = prompt('纬度 (lat):', '31.2304');
  const lon = prompt('经度 (lon):', '121.4737');
  if (lat === null || lon === null) return;
  const name = prompt('位置名称:', '当前位置');
  sendMessage({ body: name || '位置', msgtype: 'm.location', lat: parseFloat(lat), lon: parseFloat(lon) }).catch(() => {});
}

// ── 通话（SRS 流）──
async function startCall(isVideo) {
  const streamId = `snn_call_${Date.now()}`;
  const res = await chatPost('/chat/call', {
    room_id: chatState.room.room_id,
    call_state: 'ringing',
    stream_id: streamId,
  });
  chatState.call = { state: 'ringing', streamId, ...res.data };
  await sendMessage({
    body: isVideo ? '视频通话' : '语音通话',
    msgtype: 'm.call',
    call_state: 'ringing',
  }).catch(() => {});
  updateCallUI();
}

async function endCall() {
  if (chatState.call) {
    await chatPost('/chat/call', {
      room_id: chatState.room.room_id,
      call_state: 'end',
      stream_id: chatState.call.streamId,
    }).catch(() => {});
    await sendMessage({ body: '通话结束', msgtype: 'm.call', call_state: 'end' }).catch(() => {});
  }
  chatState.call = null;
  updateCallUI();
}

function updateCallUI() {
  const panel = document.getElementById('chat-call-panel');
  if (!panel) return;
  if (!chatState.call) { panel.style.display = 'none'; return; }
  panel.style.display = 'block';
  const st = chatState.call.state;
  panel.innerHTML = `<div class="call-head">📞 ${st === 'ringing' ? '正在呼叫 SNN 智能体...' : st === 'end' ? '通话已结束' : '通话中'}</div>
    <div class="call-body">
      <div class="call-info">流: ${esc(chatState.call.streamId)}</div>
      <div class="call-info">RTMP 推: <code>${esc(chatState.call.rtmp_url)}</code></div>
      <div class="call-info">HLS 拉: <code>${esc(chatState.call.hls_url)}</code></div>
      <video id="call-remote-video" autoplay playsinline style="width:100%;max-height:220px;background:#000"></video>
      <div class="call-actions">
        <button class="btn btn-danger" onclick="endCall()">结束通话</button>
      </div>
    </div>`;
}

// ── 轮询消息 ──
async function pollMessages() {
  if (!chatState.room) return;
  try {
    const res = await chatFetch(`/chat/rooms/${chatState.room.room_id}/messages?limit=100`);
    const msgs = res.data.messages || [];
    // 若服务端消息比本地多，刷新（合并去重）
    if (msgs.length !== chatState.messages.length) {
      chatState.messages = msgs;
      renderMessages();
    }
  } catch (e) {
    // 轮询失败静默
  }
}

function startPolling() {
  stopPolling();
  chatState.polling = setInterval(pollMessages, 3000);
}

function stopPolling() {
  if (chatState.polling) { clearInterval(chatState.polling); chatState.polling = null; }
}

// ── 初始化 ──
async function renderSnnChat(container) {
  container.innerHTML = `
    <div class="chat-container">
      <div class="chat-sidebar">
        <div class="chat-sidebar-head">消息</div>
        <div id="chat-contact" class="chat-contact">
          <div class="chat-contact-avatar">🤖</div>
          <div class="chat-contact-info">
            <div class="chat-contact-name">SNN 智能体</div>
            <div class="chat-contact-status">● 在线</div>
          </div>
        </div>
      </div>
      <div class="chat-main">
        <div class="chat-mode-tabs">
          <button class="chat-mode-tab active" data-mode="dm" onclick="switchChatMode('dm')">💬 一对一</button>
          <button class="chat-mode-tab" data-mode="group" onclick="switchChatMode('group')">👥 三方群聊</button>
          <select id="group-session-select" class="group-session-select" style="display:none" onchange="onGroupSessionChange(event)"></select>
          <button id="group-new-btn" class="group-new-btn" style="display:none" onclick="groupNewSession()" title="新建会话">＋</button>
          <span id="group-stats" class="group-stats" style="display:none"></span>
        </div>
        <div class="chat-header">
          <div class="chat-header-title">SNN 智能体 <span class="chat-header-badge">AI</span></div>
          <div class="chat-header-actions">
            <button class="btn btn-sm" onclick="startCall(false)" title="语音通话">📞</button>
            <button class="btn btn-sm" onclick="startCall(true)" title="视频通话">📹</button>
          </div>
        </div>
        <div id="chat-call-panel" class="chat-call-panel" style="display:none"></div>
        <div id="chat-msg-list" class="chat-msg-list"></div>
        <div id="chat-typing" class="chat-typing" style="display:none">SNN 智能体正在输入...</div>
        <div class="chat-toolbar">
          <button class="tool-btn" onclick="pickAndSend('m.image')" title="图片">🖼️</button>
          <button class="tool-btn" onclick="pickAndSend('m.audio')" title="语音">🎤</button>
          <button class="tool-btn" onclick="pickAndSend('m.video')" title="视频">🎬</button>
          <button class="tool-btn" onclick="pickAndSend('m.file')" title="文件">📎</button>
          <button class="tool-btn" onclick="sendLocation()" title="位置">📍</button>
        </div>
        <div class="chat-input-row">
          <input type="file" id="chat-file-input" style="display:none">
          <textarea id="chat-input" class="chat-input" placeholder="输入消息，Enter 发送" rows="1"></textarea>
          <button class="btn btn-primary chat-send-btn" onclick="sendText()">发送</button>
        </div>
      </div>
    </div>`;

  // 绑定 Enter 发送
  const input = document.getElementById('chat-input');
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendText();
    }
  });

  // 管理平台密钥：URL ?adminKey=xxx 存入 sessionStorage（同其他管理页）
  const qs = new URLSearchParams(location.search);
  if (qs.get('adminKey')) sessionStorage.setItem('adminKey', qs.get('adminKey'));
  chatState.adminKey = sessionStorage.getItem('adminKey') || '';

  // 获取/创建 SNN 聊天
  try {
    const res = await chatPost('/chat/snn/start', { auto_create: true });
    chatState.bot = res.data.bot;
    chatState.admin = res.data.admin;
    chatState.room = res.data.room;
    chatState.botToken = res.data.admin_access_token || '';
    chatState.sessionId = `chat_snn_${Date.now()}`;
    const nameEl = document.querySelector('.chat-contact-name');
    if (nameEl) nameEl.textContent = chatState.bot.display_name || 'SNN 智能体';

    // 加载历史消息
    const msgsRes = await chatFetch(`/chat/rooms/${chatState.room.room_id}/messages?limit=100`);
    chatState.messages = msgsRes.data.messages || [];
    renderMessages();
    startPolling();
  } catch (e) {
    document.getElementById('chat-msg-list').innerHTML = `<div class="chat-error">加载聊天失败: ${esc(e.message)}</div>`;
  }
}

// 页面注册
registerPage('snn_chat', {
  title: 'SNN 聊天',
  render: renderSnnChat,
  onUnload: stopPolling,
});
