

// ══════════════════════════════════════════
// UTILITIES
// ══════════════════════════════════════════
/* escapeHtml/jsStr 已收敛至 /web/common.js（§七） */

/* B1 · N-03②：后端 display_name / backend_icon 携带 emoji 品牌图标，
   统一在渲染层剥离；图形位改由 design-system.css §18 的 16px 线性伪元素承担。 */
const EMOJI_RE_B1 = /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}\u{1F000}-\u{1F2FF}\u{2B00}-\u{2BFF}]/gu;
const stripEmojiB1 = s => String(s ?? '').replace(EMOJI_RE_B1, '').trim();

const MODES = ['normal', 'dispatch'];

function renderMarkdown(text) {
  // 适配 Markdown（本地实现，零依赖）：模型高频输出的围栏代码块 / 表格 / 标题 /
  // 有序+无序列表 / 引用块 / 分隔线 / 加粗 / 斜体 / 删除线 / 行内代码 / 链接。
  // 安全顺序：先提取代码占位 提取链接占位（避免 URL 被整体转义）整体转义 
  // 块级结构 内联装饰 还原占位。
  const raw = String(text || '');
  const blocks = [];      // 围栏代码块
  const inlineCodes = []; // 行内代码
  const links = [];       // Markdown 链接 [text](url)
  let html = raw.replace(/```([\w+-]*)\n?([\s\S]*?)```|~~~\n?([\s\S]*?)~~~/g, (m, lang, code) => {
    blocks.push(`<pre><code>${escapeHtml((code || '').trim())}</code></pre>`);
    return `\x00B${blocks.length - 1}\x00`;
  });
  // 先提取 Markdown 链接：text 与 url 分别转义，避免 URL 被 escapeHtml 破坏
  html = html.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (m, linkText, url) => {
    links.push({ text: escapeHtml(linkText), url: escapeHtml(url) });
    return `\x00L${links.length - 1}\x00`;
  });
  html = escapeHtml(html);
  // 行内代码先占位（转义后反引号为 &#96;），内部不做任何内联转换
  html = html.replace(/&#96;([^&#96;\n]+)&#96;/g, (m, c) => {
    inlineCodes.push(`<code>${c}</code>`);
    return `\x00C${inlineCodes.length - 1}\x00`;
  });

  // ── 块级结构：逐行处理 ──
  const lines = html.split('\n');
  const out = [];
  let inTable = false, inList = null, inQuote = false;
  const closeTable = () => { if (inTable) { out.push('</tbody></table>'); inTable = false; } };
  const closeList = () => { if (inList) { out.push(inList === 'ol' ? '</ol>' : '</ul>'); inList = null; } };
  const closeQuote = () => { if (inQuote) { out.push('</blockquote>'); inQuote = false; } };
  for (const line of lines) {
    const trimmed = line.trim();
    // 表格行（│ 分隔；分隔行 :---: 跳过）
    if (trimmed.startsWith('|') && trimmed.endsWith('|')) {
      closeList(); closeQuote();
      const cells = trimmed.slice(1, -1).split('|').map(c => c.trim());
      if (cells.every(c => /^:?-{2,}:?$/.test(c))) continue;  // 分隔行
      if (!inTable) { out.push('<table><tbody>'); inTable = true; }
      out.push('<tr>' + cells.map(c => `<td>${escapeHtml(c)}</td>`).join('') + '</tr>');
      continue;
    }
    closeTable();
    // 标题（# h3，避免 h1/h2 过大的视觉层次）
    const h = trimmed.match(/^(#{1,6})\s+(.*)$/);
    if (h) {
      closeList(); closeQuote();
      const level = Math.min(h[1].length + 2, 6);
      out.push(`<h${level}>${h[2]}</h${level}>`);
      continue;
    }
    // 分隔线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      closeList(); closeQuote();
      out.push('<hr>');
      continue;
    }
    // 引用块（转义后 > 为 &gt;）
    if (/^&gt;\s?/.test(line)) {
      closeList();
      if (!inQuote) { out.push('<blockquote>'); inQuote = true; }
      out.push(line.replace(/^&gt;\s?/, ''));
      continue;
    }
    closeQuote();
    // 有序列表（1. / 2、 均可）
    const ol = line.match(/^(\d+)[.、]\s+(.*)$/);
    if (ol) {
      if (inList !== 'ol') { closeList(); out.push('<ol>'); inList = 'ol'; }
      out.push(`<li>${ol[2]}</li>`);
      continue;
    }
    // 无序列表
    const ul = line.match(/^[-*•]\s+(.*)$/);
    if (ul) {
      if (inList !== 'ul') { closeList(); out.push('<ul>'); inList = 'ul'; }
      out.push(`<li>${ul[1]}</li>`);
      continue;
    }
    closeList();
    out.push(line);
  }
  closeTable(); closeList(); closeQuote();
  html = out.join('\n');
  // 结构标签之间不留换行（.msg-content 是 pre-wrap，标签间换行会渲染成多余空行）
  html = html.replace(/>\n</g, '><');

  // ── 内联装饰（转义后文本安全）──
  html = html.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  // 斜体：前面须是行首/空白/括号，避免误伤列表符与加粗残余
  html = html.replace(/(^|[\s(（【])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
  html = html.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  // 还原链接占位（text/url 已分别转义）
  // 2026-10-13（P1-61）：改前不判空——正文里含字面 `\x00L0\x00` 时 links[0] 不存在，
  // ln.url 抛 TypeError 打断整页消息渲染。占位符对不上就丢弃（下面 B/C 同理）。
  html = html.replace(/\x00L(\d+)\x00/g, (_, i) => {
    const ln = links[+i];
    if (!ln) return '';
    return `<a href="${ln.url.replace(/"/g, '&quot;')}" target="_blank" rel="noopener noreferrer">${ln.text}</a>`;
  });
  // 还原占位
  html = html.replace(/\x00B(\d+)\x00/g, (_, i) => {
    const b = blocks[+i];
    return b === undefined ? '' : b;   // 2026-10-13（P1-61）：同上，避免插入 undefined
  });
  html = html.replace(/\x00C(\d+)\x00/g, (_, i) => {
    const c = inlineCodes[+i];
    return c === undefined ? '' : c;   // 2026-10-13（P1-61）：同上
  });
  return html;
}

// U14：toast 支持可选操作按钮（action = {label, onClick}）。
// 注意：真正的「撤销删除会话」需要后端恢复接口（当前没有），
// 所以这里只提供机制，实际动作由调用方决定。
function showToast(message, type = 'info', action = null) {
  const container = document.getElementById('toastContainer');
  // U12：最多同时 3 条——长讨论反复插话/告警时 toast 不再堆满右屏
  while (container.children.length >= 3) container.firstChild.remove();
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  const text = document.createElement('span');
  text.textContent = message;         // 用 textContent 而非 innerHTML：消息含后端下发文本
  toast.appendChild(text);
  if (action && action.label && typeof action.onClick === 'function') {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'toast-action';
    btn.textContent = action.label;
    btn.addEventListener('click', () => {
      try { action.onClick(); } finally { toast.remove(); }
    });
    toast.appendChild(btn);
  }
  container.appendChild(toast);
  // 带操作按钮的 toast 留久一点，给用户反应时间
  setTimeout(() => { toast.remove(); }, action ? 8000 : 4000);
  return toast;
}

function timeNow() {
  return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

// ══════════════════════════════════════════
// 审计#14：自动滚底仅当用户已在底部；翻看历史时显示「跳转最新」按钮
// ══════════════════════════════════════════
const SCROLL_NEAR_BOTTOM = 80;
function _nearBottom(el) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < SCROLL_NEAR_BOTTOM;
}
function _afterAppend(container) {
  if (_nearBottom(container)) {
    container.scrollTop = container.scrollHeight;
  } else {
    document.getElementById('jumpBottom').style.display = '';
  }
}
function jumpToBottom() {
  const c = document.getElementById('messages');
  c.scrollTop = c.scrollHeight;
  document.getElementById('jumpBottom').style.display = 'none';
}

// ══════════════════════════════════════════
// N1：讨论完成通知（features.alldone_notify）
// 长讨论（60 轮上限）动辄数分钟，用户切到别的窗口后无从得知何时结束。
// 三件套「系统通知 + 提示音 + 标题闪烁」互相独立降级：通知需授权、
// 音频需用户手势解锁、标题闪烁无依赖 —— 任一不可用不影响其余两项。
// D12：正常完成 / 有成员阵亡 / 全部阵亡 / 看门狗中止都提醒；
//      用户主动停止不提醒（人在场，且是自己按的）。
// ══════════════════════════════════════════
const NOTIFY_KINDS = {
  done:    { icon: '', text: '讨论完成',            tone: 'ok'   },
  partial: { icon: '', text: '讨论完成（有成员失败）', tone: 'warn' },
  failed:  { icon: '', text: '讨论失败',            tone: 'err'  },
  timeout: { icon: '⏱', text: '讨论被系统终止',       tone: 'err'  },
};

function ensureNotifyPermission() {
  // 浏览器要求授权调用发生在用户手势内 —— 挂在「发送」按钮上。
  // 静默失败：拒绝授权只影响系统通知，提示音与标题闪烁照常工作。
  try {
    if (!('Notification' in window)) return;
    if (Notification.permission === 'default') {
      const p = Notification.requestPermission();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    }
  } catch (e) { /* 环境不支持则跳过 */ }
}

function _notifyBeep(tone) {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    const ctx = new AC();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain); gain.connect(ctx.destination);
    osc.type = 'sine';
    // 完成=升调短音，异常=降调长音：不看屏幕也能分辨
    const ok = (tone === 'ok');
    osc.frequency.setValueAtTime(ok ? 880 : 440, ctx.currentTime);
    if (ok) osc.frequency.setValueAtTime(1175, ctx.currentTime + 0.12);
    gain.gain.setValueAtTime(0.0001, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.18, ctx.currentTime + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + (ok ? 0.34 : 0.55));
    osc.start();
    osc.stop(ctx.currentTime + (ok ? 0.4 : 0.6));
    setTimeout(() => { try { ctx.close(); } catch (e) {} }, 1000);
  } catch (e) { /* 无音频设备/被策略拦截则静默 */ }
}

// 标题闪烁：单例，避免多会话并发结束时叠加多个 interval
let _titleFlashTimer = null;
let _titleFlashBase = null;
let _titleFlashText = null;
function _flashTitle(text) {
  _titleFlashText = text;
  if (_titleFlashTimer) return;   // 已在闪 只更新文案，不叠加
  _titleFlashBase = document.title;
  _titleFlashTimer = setInterval(() => {
    document.title = (document.title === _titleFlashBase) ? _titleFlashText : _titleFlashBase;
  }, 900);
  const stop = () => {
    if (!_titleFlashTimer) return;
    clearInterval(_titleFlashTimer);
    _titleFlashTimer = null;
    if (_titleFlashBase) document.title = _titleFlashBase;
    window.removeEventListener('focus', stop);
  };
  window.addEventListener('focus', stop);   // 用户回来即停
  setTimeout(stop, 120000);                 // 兜底：2 分钟后自停，防标签页被遗忘时无限闪
}

// 把 done 帧信息映射到提醒类型（D12）
function classifyRunEnd(data) {
  // 2026-10-27：优先看 models_errored（本轮真实失败过的成员）——models_failed
  // 只含「连续 3 次失败被移出候选」者，全员失败但未达阈值时它会误判为正常完成。
  const failedCount = (Array.isArray(data.models_errored)
    ? data.models_errored : (data.models_failed || [])).length;
  const participated = (data.models_participated || []).length;
  if (data.ended_by === 'cancelled') return 'timeout';   // 调用方已排除用户主动停止
  if (failedCount > 0 && participated > 0 && failedCount >= participated) return 'failed';
  if (failedCount > 0) return 'partial';
  return 'done';
}

function notifyRunEnd(kind, data = {}) {
  if (typeof featOn === 'function' && !featOn('alldone_notify')) return;  // 打包裁剪
  const meta = NOTIFY_KINDS[kind] || NOTIFY_KINDS.done;
  const label = meta.icon + ' ' + meta.text;
  _flashTitle(label);
  _notifyBeep(meta.tone);
  try {
    if (!('Notification' in window) || Notification.permission !== 'granted') return;
    const rounds = data.rounds || 0;
    const cnt = data.messages_count || 0;
    const _errCount = (Array.isArray(data.models_errored)
      ? data.models_errored : (data.models_failed || [])).length;
    const body = `${rounds} 轮 · ${cnt} 条消息`
      + (kind === 'timeout' ? '（运行超时，未生成总结）' : '')
      + (kind === 'partial' ? `（${_errCount} 位成员失败）` : '');
    const nf = new Notification(label + ' — weidai-roundtable', {
      body,
      tag: 'run-end',   // 同 tag 覆盖，多会话并发结束时不堆叠
      renotify: true,
    });
    nf.onclick = () => { try { window.focus(); nf.close(); } catch (e) {} };
  } catch (e) { /* 通知失败不影响其余两项提醒 */ }
}

// ══════════════════════════════════════════
// LOCAL STORAGE
// ══════════════════════════════════════════
const LS_KEY = 'agent_platform_state';
let _saveStateTimer = null;
function saveState() {
  // 审计复核#25：只存小状态（模型选择/主持人/模式）——消息以服务端为权威
  //（loadMessages 全量拉取）。此前每条消息全量 JSON.stringify(state.msgs)
  // 为 O(n) 重写 + 5MB 配额满后静默丢状态 + 聊天记录明文落盘。
  if (_saveStateTimer) clearTimeout(_saveStateTimer);
  _saveStateTimer = setTimeout(() => {
    try {
      // P2-6（2026-12-17）：lastFrameId 一并持久化——此前只存内存，刷新后
      // last_id=0 全量回放（已显示的 token 帧以打字机重复出现，见发布门禁 P2-6）
      const toSave = { activeModels: state.activeModels, moderator: state.moderator,
                       mode: state.mode, lastFrameId: state.lastFrameId };
      localStorage.setItem(LS_KEY, JSON.stringify(toSave));
    } catch(e) {}
  }, 500);
}
function loadState() {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (raw) {
      const saved = JSON.parse(raw);
      // 审计#34：localStorage 可被篡改，mode 必须校验在允许集合内
      if (Array.isArray(saved.activeModels)) state.activeModels = saved.activeModels.filter(x => typeof x === 'string');
      if (saved.moderator) state.moderator = saved.moderator;
      if (saved.mode && MODES.includes(saved.mode)) state.mode = saved.mode;
      // P2-6（2026-12-17）：恢复 lastFrameId（同样防篡改：只收 16 位 hex sid → 非负整数）
      if (saved.lastFrameId && typeof saved.lastFrameId === 'object') {
        for (const k of Object.keys(saved.lastFrameId)) {
          if (/^[0-9a-f]{16}$/.test(k) && Number.isInteger(saved.lastFrameId[k])
              && saved.lastFrameId[k] >= 0) {
            state.lastFrameId[k] = saved.lastFrameId[k];
          }
        }
      }
    }
  } catch(e) {}
}

// ══════════════════════════════════════════
// STATE
// ══════════════════════════════════════════
const AGENT_AVATARS = { planner: '', coder: '', reviewer: '', user_proxy: '', user: '', moderator: '' };

// 主持人兜底：取第一个已配置模型（不硬编码品牌默认）
function _moderatorFallback(activeList) {
  const list = activeList || state.activeModels || [];
  return list[0] || '';
}

// 模型身份（启动时从 /api/model-identities 加载）
let MODEL_IDS = {};
function getAgentIcon(speaker) {
  if (AGENT_AVATARS[speaker]) return AGENT_AVATARS[speaker];
  const info = MODEL_IDS[speaker];
  return info ? info.icon : '';
}

const state = {
  sid: null,
  mode: 'normal',
  activeModels: [],
  moderator: '',
  joinedModels: null,
  skippedModels: {},
  running: {},
  lastSelected: {},  // 2026-10-03：上一次 selection 的目标（判断「主持人成员」交接用，替代 pendingPass）
  msgs: {},
  es: {},
  sseRetries: {},
  tasks: {},     // sid -> 任务列表（能力5）
  paused: {},    // sid -> 是否暂停（能力3）
  typing: {},    // sid -> {speaker, brand}（能力7）
  modelStates: {}, // U6：sid -> {brand: 'ok'|'fail'}，供进度点阵用
  selections: {}, // sid -> 选人决策记录（P1-4）
  files: {},      // sid -> 会话文件列表（P0-3）
  streams: {},    // sid -> 流式打字机气泡 {speaker, el, text}
  stopped: {},    // sid -> true：用户已手动终止（侧栏不再显示"运行中"）
  _forceIdle: {}, // sid -> true：done/error 帧到达后强制侧栏切 idle（防异步时序导致仍显示"运行中"）
  lastFrameId: {}, // F0-1：sid -> 已收到的最后一帧 SSE id（新连接携带 last_id 续传）
  directiveMode: false, // L-6：强制指令模式（下一条插话以最高优先级注入）
  replyRef: null, // N9/N20：引用/定向追问态 {mid, speaker, label}，随下一条插话发出
  sessionFilter: '', // N10：会话搜索关键词（纯客户端过滤）
  _renaming: false,  // N10：重命名编辑中（期间跳过列表重建）
  agentHealth: {},   // N19：sid -> {backend|显示名 -> 健康度}
  kbRef: null,       // N24：选中的知识库总结 {key,title,summary}，随下次开场注入
  allSkills: [],     // 批次六：可用 Skill 列表
  sessionSkills: [], // 批次六：本会话启用的 Skill id 集合
  skillUploadEnabled: false,  // 批次六：运行期开关（后台「客户端显示选项」）
  pendingSkills: {}, // 批次六：sid -> {speaker -> [技能名]} 待贴徽标
  msgsMeta: {},   // sid -> { tokens, count } 消息统计缓存，避免 O(N²) 重算
  bannerShown: {}, // sid -> true：本轮已展示过"主持人不会主动宣布结束"提示
};

// ══════════════════════════════════════════
// API HELPERS
// ══════════════════════════════════════════
async function api(path, options = {}, timeoutMs = 15000) {
  // 审计复核#12：自动携带管理令牌（sessionStorage，与管理页同标签页共享）——
  // 会话列表/创建接口挂管理员鉴权后，未配置令牌时仅本机回环放行
  const token = sessionStorage.getItem('admin_token') || '';
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  if (token) headers['X-Admin-Token'] = token;
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(path, { ...options, headers, signal: ctrl.signal });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      // F8：错误对象附带状态码，调用方以 e.status 精确判断，避免字符串匹配误伤
      const e = new Error(body.detail || `HTTP ${res.status}`);
      e.status = res.status;
      throw e;
    }
    return res.json();
  } catch (e) {
    if (e.name === 'AbortError') {
      const err = new Error('请求超时');
      err.status = 408;
      throw err;
    }
    throw e;
  } finally {
    clearTimeout(t);
  }
}

// ══════════════════════════════════════════
// SESSION MANAGEMENT
// ══════════════════════════════════════════
async function createSession() {
  const allBackends = knownBackends();
  if (!allBackends.length && !modelLoadFailed) {
    showToast('模型配置加载中，请稍候', 'info');
    return;
  }
  if (!state.activeModels || state.activeModels.length === 0) {
    showToast('暂无可选模型，请检查模型配置', 'error');
    return;
  }
  try {
    const data = await api('/api/sessions', {
      method: 'POST',
      body: JSON.stringify({
        name: `会话 ${new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}`,
        active_models: state.activeModels,
      }),
    });
    state.sid = data.session_id;
    state.msgs[state.sid] = [];
    state.sseRetries[state.sid] = 0;
    connectSSE(state.sid);
    switchTo(state.sid);
    refreshSessions(true);
    document.getElementById('msgInput').focus();
    showToast('会话已创建', 'success');
    return data.session_id;  // F8：返回新 sid，供 _doSendMessage 校验会话归属
  } catch (e) {
    showToast('创建会话失败: ' + e.message, 'error');
  }
}

// U11：SSE 高频 status 帧会连续触发刷新（每次一个 GET），300ms 内合并为一次；
// 关键路径（done/error/创建/删除/停止）用 force=true 强制立即刷新
let _lastSessionsRefresh = 0;
async function refreshSessions(force = false) {
  const now = Date.now();
  if (!force && now - _lastSessionsRefresh < 300) return;
  // N10：重命名编辑中不重建列表——否则输入框会被 innerHTML 清空冲掉
  if (state._renaming) return;
  _lastSessionsRefresh = now;
  try {
    const sessions = await api('/api/sessions');
    const el = document.getElementById('sessionList');
    const fragment = document.createDocumentFragment();
    state.sessionNames = state.sessionNames || {};
    // N10：过滤发生在本函数内（关键词 state.sessionFilter），但数据来自本次
    // /api/sessions 响应——不是「纯客户端过滤、不发接口」。输入侧由 sessionSearch
    // 的 250ms debounce 收敛请求（2026-10-13 修正注释，见 P1-62）。
    const canManage = featOn('session_manage');
    const kw = (state.sessionFilter || '').trim().toLowerCase();
    const visible = kw
      ? sessions.filter(s => ((s.name || '') + ' ' + s.id).toLowerCase().includes(kw))
      : sessions;
    let _sessionGroup = '';
    visible.forEach(s => {
      state.sessionNames[s.id] = s.name || s.id.slice(0, 8);
      // F0-2：以服务端 run_status 为准同步运行状态（刷新/断线后恢复正确状态；
      // 服务端 chat 处理器同步置 running，POST 后本地已置 true 的场景也以服务端为准）
      // 修复：服务端 run_status 与本地 _forceIdle 集合取并集——
      //  done 帧到达后即便服务端 session_status 因异步推送时序未及时回 idle，
      //  本地强制 idle 也立即生效（避免"超时被系统终止"提示出现后侧栏仍显示"运行中"）
      if (state._forceIdle && state._forceIdle[s.id]) {
        state.running[s.id] = false;
      } else {
        state.running[s.id] = s.run_status === 'running';
      }
      // 用户手动终止的会话不再显示"运行中"（服务端线程可能还在收尾，本地立即降级）
      const isRunning = state.running[s.id] && !state.stopped[s.id];
      const isActive = s.id === state.sid;
      const isPinned = !!s.pinned;   // N10：置顶（服务端按 pinned DESC 排好序）
      const item = document.createElement('div');
      item.className = `session-item ${isActive ? 'active' : ''}${isPinned ? ' pinned' : ''}${isRunning ? ' running' : ''}`;
      // B1 · K-02：真实分组标题（服务端已按 pinned DESC 排序，此处只在分组切换处插入）
      const _g = isPinned ? '置顶' : (isRunning ? '运行中' : '全部会话');
      if (_g !== _sessionGroup) {
        _sessionGroup = _g;
        const gh = document.createElement('div');
        gh.className = 'session-group';
        gh.setAttribute('role', 'presentation');
        gh.textContent = _g;
        fragment.appendChild(gh);
      }
      item.setAttribute('role', 'option');
      item.setAttribute('tabindex', '0');
      item.dataset.sid = s.id;
      item.id = 'sess-' + s.id;
      // 审计#27：listbox 语义补全——选中态 aria-selected + listbox 的 aria-activedescendant
      item.setAttribute('aria-selected', isActive ? 'true' : 'false');
      item.innerHTML = `
        <span class="session-dot ${isRunning ? 'running' : 'idle'}"></span>
        <span class="session-name" title="${canManage ? '双击重命名' : ''}">${escapeHtml(s.name || s.id.slice(0, 8))}</span>
        <span class="session-badge ${isRunning ? 'run' : 'idle'}">${isRunning ? '运行中' : (s.msg_count || 0) + '条'}</span>
        ${canManage ? `<button class="session-pin" title="${isPinned ? '取消置顶' : '置顶会话'}" aria-label="${isPinned ? '取消置顶' : '置顶会话'}" aria-pressed="${isPinned ? 'true' : 'false'}"><svg class="icon-16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 4h6l-1 5 3 3v2H7v-2l3-3-1-5z"></path><path d="M12 14v6"></path></svg></button>` : ''}
        <!-- 2026-11-10：分支功能已按用户要求移除，会话行不再渲染 .session-fork -->
        ${isRunning ? '' : '<button class="session-del" title="删除会话" aria-label="删除会话">×</button>'}`;
      item.addEventListener('click', () => switchTo(s.id));
      item.addEventListener('keydown', (e) => { if (e.key === 'Enter') switchTo(s.id); });
      // N10：置顶切换 / 双击重命名（都拦住冒泡，避免顺带切换会话）
      // 2026-11-10：分支功能已移除，不再绑定 .session-fork 点击事件
      if (canManage) {
        const pinBtn = item.querySelector('.session-pin');
        if (pinBtn) pinBtn.addEventListener('click', (e) => { e.stopPropagation(); togglePin(s.id, isPinned); });
        const nameEl = item.querySelector('.session-name');
        if (nameEl) nameEl.addEventListener('dblclick', (e) => {
          e.stopPropagation();
          beginRenameSession(s.id, nameEl, s.name || '');
        });
      }
      // U10：运行中的会话不渲染删除按钮（点击必报错，属无效入口）
      const delBtn = item.querySelector('.session-del');
      if (delBtn) delBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        deleteSession(s.id);
      });
      fragment.appendChild(item);
    });
    // N10：搜索无命中时给出反馈（此时列表非空，:empty::after 不生效）
    if (kw && !visible.length) {
      const hint = document.createElement('div');
      hint.className = 'session-empty';
      hint.textContent = `没有匹配「${state.sessionFilter.trim()}」的会话`;
      fragment.appendChild(hint);
    }
    el.innerHTML = '';
    el.appendChild(fragment);
    // 审计#27：listbox 指向当前选中项，供屏幕阅读器播报
    if (state.sid) el.setAttribute('aria-activedescendant', 'sess-' + state.sid);
    else el.removeAttribute('aria-activedescendant');
  } catch (e) {
    // 2026-10-13（P1-60）：改前这里 `/* silent */` 静默吞错——列表被清空后由 CSS
    // 的 :empty::after 补上「暂无会话」，把接口故障（5xx/超时/401）呈现成「没有会话」。
    // 现在在列表内渲染失败态 + 重试按钮（不用 toast：SSE 帧会高频触发本函数，
    // 故障时会把 toast 刷满）。
    const el = document.getElementById('sessionList');
    if (el) {
      el.innerHTML = '';
      const box = document.createElement('div');
      box.className = 'session-empty';
      box.textContent = '会话列表加载失败：' + ((e && e.message) || '请稍后重试');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = '重试';
      retry.style.cssText = 'display:block;margin:6px auto 0;border:none;background:none;'
        + 'color:var(--accent);cursor:pointer;font-size:var(--fs-2);text-decoration:underline';
      retry.addEventListener('click', () => refreshSessions(true));
      box.appendChild(retry);
      el.appendChild(box);
    }
  }
}

// ══ N10：会话置顶 / 重命名（搜索见 refreshSessions 的客户端过滤）══

async function togglePin(sid, isPinned) {
  try {
    await api(`/api/sessions/${sid}`, {
      method: 'PATCH', body: JSON.stringify({ pinned: !isPinned }),
    });
    showToast(isPinned ? '已取消置顶' : '已置顶', 'success');
    refreshSessions(true);
  } catch (e) {
    showToast('操作失败: ' + e.message, 'error');
  }
}

/** 双击会话名 原地替换成输入框。Enter/失焦提交，Esc 取消。 */
function beginRenameSession(sid, nameEl, current) {
  if (state._renaming) return;
  state._renaming = true;
  const input = document.createElement('input');
  input.className = 'session-rename-input';
  input.value = current;
  input.maxLength = 40;                       // 与服务端 SESSION_NAME_MAX 一致
  input.setAttribute('aria-label', '会话名称');
  nameEl.replaceWith(input);
  input.focus();
  input.select();
  let done = false;
  const finish = async (commit) => {
    if (done) return;
    done = true;
    state._renaming = false;
    const val = input.value.trim();
    if (commit && val && val !== current) {
      try {
        await api(`/api/sessions/${sid}`, {
          method: 'PATCH', body: JSON.stringify({ name: val }),
        });
        showToast('会话已重命名', 'success');
      } catch (e) {
        showToast('重命名失败: ' + e.message, 'error');
      }
    }
    refreshSessions(true);
  };
  input.addEventListener('keydown', (e) => {
    e.stopPropagation();   // 会话项自身有 Enter 切换会话，编辑时必须拦住
    if (e.key === 'Enter') finish(true);
    else if (e.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
  input.addEventListener('click', (e) => e.stopPropagation());
}

function switchTo(sid) {
  state.sid = sid;
  // UX-3：切换会话后收起移动端抽屉，露出聊天区
  document.body.classList.remove('sidebar-open');
  document.body.classList.remove('panel-open');
  // 审计复核#25：关闭非当前会话的空闲 EventSource——
  // 此前并发连接数 = 打开过的运行中会话数，切走不释放
  for (const [other, es] of Object.entries(state.es)) {
    if (other !== sid && !state.running[other]) {
      try { es.close(); } catch (err) {}
      delete state.es[other];
    }
  }
  updateHeader();
  loadMessages(sid);
  loadTasks(sid);
  loadSelections(sid);
  loadFiles(sid);
  loadAgentHealth(sid);   // N19：切会话时刷新成员健康度
  loadSessionSkills(sid); // 批次六：回显本会话启用的 Skill
  updateMetrics();
  refreshSessions();
  setRunningUI(!!state.running[sid]);
  if (state.running[sid] && !state.es[sid]) connectSSE(sid);
}

async function deleteSession(sid) {
  if (state.running[sid]) {
    showToast('会话正在运行中，无法删除', 'error');
    return;
  }
  // U1：客户端删除后，文件与知识库勾选条目立即清理；对话历史、任务、Token 等
  // 后台保留 30 天供复盘，30 天后自动物理清除。
  if (!confirm('确定删除该会话？文件与相关知识库条目将立即清理；会话记录后台保留 30 天，30 天后自动清除。')) return;
  try {
    await api(`/api/sessions/${sid}`, { method: 'DELETE' });
  } catch (e) {
    // P1-D-4：删除会话需管理员令牌，客户端无令牌时引导到后台
    if (e.status === 401 || e.message.includes('令牌')) {
      showToast('删除会话需管理员权限，请到「后台管理 会话列表」操作', 'error');
      return;
    }
    // 审计修复#9 配套：服务端拒绝非法/不存在的 sid（400/404）时，
    // 多为 localStorage 遗留的僵尸会话——服务端已无此会话，
    // 清理本地记录即达成删除目的，降级为提示而非报错
    if (e.status === 400 || e.status === 404 || e.message.includes('非法') || e.message.includes('不存在')) {
      showToast('服务端无此会话，已清理本地记录', 'info');
      // 继续执行下方本地清理
    } else {
      showToast(`删除失败: ${e.message}`, 'error');
      return;
    }
  }
  delete state.msgs[sid];
  delete state.running[sid];
  delete state.lastSelected[sid];
  delete state.sseRetries[sid];
  delete state.tasks[sid];
  delete state.paused[sid];
  delete state.typing[sid];
  delete state.selections[sid];
  delete state.files[sid];
  delete state.stopped[sid];
  delete state._forceIdle[sid];
  delete state.lastFrameId[sid];  // F0-1：SSE 帧 id 记录随会话清理
  delete state.msgsMeta[sid];     // 统计缓存随会话清理
  delete state.bannerShown[sid];  // 横幅标记随会话清理
  // 2026-11-29（WEB-4 修复）：补齐此前漏清的按 sid 建键状态。
  // 这些键在会话删除后永久残留（sid 不复用，属慢速内存增长）。
  // modelStates 另在 SSE error 帧收尾处也会漏（见该处修复）。
  delete state.modelStates[sid];
  delete state.streams[sid];
  delete state.pendingSkills[sid];
  delete state.agentHealth[sid];
  delete state.sessionNames[sid];
  delete state.sessionModes[sid];
  renderFiles(sid);
  saveState();
  if (state.es[sid]) { try { state.es[sid].close(); } catch(e){} delete state.es[sid]; }
  if (state.sid === sid) {
    state.sid = null;
    showEmptyState();
    document.getElementById('chatTitle').textContent = '选择一个会话开始';
    document.getElementById('chatId').textContent = '';
    setRunningUI(false);
  }
  refreshSessions(true);
  showToast('会话已从列表移除（后台保留 30 天，期间可到「后台管理 会话列表」复盘）', 'info');
}

// N24 + 功能门：知识库上下文按钮的可见性只有这一个判定源——
// 空闲（非运行中） && 后台「知识库上下文」开关 && 功能清单勾选 knowledge。
// 2026-10-04 修复：此前 setRunningUI 单独写这个按钮、且只查 CLIENT_DISPLAY——
// 副本里跑完一场讨论后（setRunningUI(false)）会把被功能门隐藏的按钮重新显示；
// 现在两个触发点（运行状态切换 / 配置加载 applyGates）共用本函数，判断单一化。
function refreshKbBtn(effRunning) {
  const btnKb = document.getElementById('btnKb');
  if (!btnKb) return;
  btnKb.style.display = (!effRunning && CLIENT_DISPLAY['知识库上下文'] && featOn('knowledge')) ? '' : 'none';
  if (effRunning) {
    const kp = document.getElementById('kbPicker');
    if (kp) kp.style.display = 'none';
  }
}

function setRunningUI(running) {
  // UX-2 修复：用户已手动停止（旧线程收尾中）时按"非运行"渲染——
  // 发送键保持禁用，避免立即重发撞服务端 409；done 帧到达后自然恢复
  const eff = running && !state.stopped[state.sid];
  // 审计#19：发送键恒定占位（disabled 而非隐藏），运行控制按钮固定在聊天头部
  document.getElementById('btnStop').style.display = eff ? '' : 'none';
  document.getElementById('btnPause').style.display = eff ? '' : 'none';
  document.getElementById('btnResume').style.display = 'none';
  if (eff && state.paused[state.sid]) {
    document.getElementById('btnPause').style.display = 'none';
    document.getElementById('btnResume').style.display = '';
  }
  document.getElementById('btnSend').disabled = eff;
  // 批次六：运行中禁改技能勾选（服务端在开场时读取，改了也不生效 直接置灰）
  renderSkillCheckList();
  // N24：知识库入口只在空闲期有意义（运行中插话不会重新开场），顺便收起选择器
  refreshKbBtn(eff);
  // L-6：强制指令按钮仅运行中可用；退出运行时复位开关状态
  const btnDir = document.getElementById('btnDirective');
  if (btnDir) btnDir.style.display = eff ? '' : 'none';
  if (!eff) {
    state.directiveMode = false;
    if (btnDir) btnDir.classList.remove('active');
    const _dchip = document.getElementById('directiveChip');  // 第十轮 UX 修复（乙-10）
    if (_dchip) _dchip.style.display = 'none';
    // N9/N20：引用态只在运行中有效（插话通道要求 running），退出运行时一并复位
    if (state.replyRef) clearReplyRef();
  }
  const input = document.getElementById('msgInput');
  input.placeholder = eff
    ? '输入消息（点击发送按钮提交）…'
    : '输入任务（Enter 换行）';
  if (!eff) {
    state.paused[state.sid] = false;
    hideTyping();
  }
}

async function stopChat() {
  if (!state.sid || !state.running[state.sid]) return;
  // U2：停止不可恢复（在途回复被中断、本轮讨论结束），误点成本高，加确认
  if (!confirm('确定停止当前讨论？在途回复将被中断，本轮讨论立即结束且无法恢复。')) return;
  // 修复：先同步置本地状态 + UI，避免请求慢/超时时用户再输入触发误判
  // （此前 stop 请求 in-flight 期间 state.running 仍为 true，用户再次输入会走
  //  interject 路径并打到正在收尾的会话，常出现"请求超时"误提示）
  state.stopped[state.sid] = true;
  setRunningUI(false);
  refreshSessions(true);
  addSysMsg('⏹ 用户手动终止了讨论');
  try {
    // stop 接口本身很快返回；给 30s 兜底防 LLM SDK 卡死时同步依赖被拖住
    await api(`/api/chat/${state.sid}/stop`, { method: 'POST' }, 30000);
  } catch(e) {
    // 即便后端响应失败/超时，本地已置 stopped，UI 已切非运行态；done 帧兜底收尾
    if (e.status === 408) {
      showToast('停止请求超时，本地已切换为非运行态；如侧栏仍显示"运行中"请刷新页面', 'info');
    } else if (e.status !== 400) {
      showToast('终止请求异常: ' + e.message, 'info');
    }
  } finally {
    // 不立即关闭 EventSource——等服务端 done 事件统一收尾；5 秒后补一次刷新兜底
    setTimeout(() => refreshSessions(true), 5000);
  }
}

// ══════════════════════════════════════════
// 会话导出（Markdown，仅用户输入 + 各模型输出，不含系统提示词）
// ══════════════════════════════════════════
// ══════════════════════════════════════════
// N2：会话导出（服务端生成，支持 Markdown / Word）
// 原先纯前端拼 Markdown：只有一种格式，且裁掉主持人总结（当时按「只显示用户
// 输入与模型输出」实现）。改为弹窗选格式，并把主持人总结做成可选项（D11 默认开）。
// 服务端生成的好处：能出 docx、能复用 knowledge.py 的 XML 过滤、且与知识库导出同款。
// ══════════════════════════════════════════
function exportSessionMd() {
  const sid = state.sid;
  if (!sid) {
    showToast('请先选择一个会话', 'info');
    return;
  }
  _modalTrigger = document.getElementById('btnExport');
  document.getElementById('exportModal').classList.add('open');
  _untrapExport = _trapFocus(document.getElementById('exportModal'));
}

function closeExportModal() {
  document.getElementById('exportModal').classList.remove('open');
  if (_untrapExport) { _untrapExport(); _untrapExport = null; }
  if (_modalTrigger) { try { _modalTrigger.focus(); } catch (e) {} _modalTrigger = null; }
}

async function _doExport() {
  const sid = state.sid;
  if (!sid) return;
  const btn = document.getElementById('exportConfirm');
  const fmtEl = document.querySelector('input[name="exportFmt"]:checked');
  const fmt = fmtEl ? fmtEl.value : 'md';
  const includeSummary = document.getElementById('exportSummary').checked;
  const includeMeta = document.getElementById('exportMeta').checked;
  const includeMembers = document.getElementById('exportMembers').checked;
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = '导出中…';
  try {
    // 直接 fetch 而非 api()：响应是文件流，api() 会按 JSON 解析
    const url = `/api/sessions/${sid}/export?fmt=${fmt}`
      + `&include_summary=${includeSummary ? 1 : 0}`
      + `&include_meta=${includeMeta ? 1 : 0}`
      + `&include_members=${includeMembers ? 1 : 0}`;
    const resp = await fetch(url);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try { detail = (await resp.json()).detail || detail; } catch (e) { /* 非 JSON 错误体 */ }
      throw new Error(detail);
    }
    const blob = await resp.blob();
    // 中文文件名走 RFC 5987（Content-Disposition: filename*=UTF-8''…）
    const cd = resp.headers.get('Content-Disposition') || '';
    const m = /filename\*=UTF-8''([^;]+)/i.exec(cd);
    const filename = m ? decodeURIComponent(m[1]) : `会话导出.${fmt}`;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
    showToast(`已导出 ${filename}`, 'success');
    closeExportModal();
  } catch (e) {
    showToast('导出失败: ' + e.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = originalText;
  }
}

document.getElementById('exportConfirm').addEventListener('click', _doExport);

// ══════════════════════════════════════════
// TYPING / 暂停 / 继续（能力3、7）
// ══════════════════════════════════════════
function showTyping(sid, customText) {
  const el = document.getElementById('typingIndicator');
  const txt = document.getElementById('typingText');
  if (customText) { txt.textContent = customText; el.classList.add('show'); return; }
  const t = state.typing[sid || state.sid];
  if (!t) return;
  txt.textContent = `${t.icon || ''} ${t.brand} 正在输入…`;
  el.classList.add('show');
}

function hideTyping(sid) {
  const el = document.getElementById('typingIndicator');
  el.classList.remove('show');
  // UX 修复（用户审查）：无参调用此前只隐藏 DOM 不清状态——隐藏的可能是当前
  // 会话的指示器，对应 state.typing 条目应一并清除，避免残留
  const target = sid || state.sid;
  if (target) delete state.typing[target];
}

async function pauseChat() {
  if (!state.sid || !state.running[state.sid]) return;
  try {
    await api(`/api/chat/${state.sid}/pause`, { method: 'POST' });
    state.paused[state.sid] = true;
    // 第十轮 UX 修复（甲-4）：本地不再抢先发系统消息——SSE paused 帧随后到达并
    // 透传后端文案（含「下一轮边界生效」限定），避免两条互相矛盾的提示
    document.getElementById('btnPause').style.display = 'none';
    document.getElementById('btnResume').style.display = '';
  } catch (e) { showToast('暂停失败: ' + e.message, 'error'); }
}

async function resumeChat() {
  if (!state.sid || !state.running[state.sid]) return;
  try {
    await api(`/api/chat/${state.sid}/resume`, { method: 'POST' });
    state.paused[state.sid] = false;
    // 第十轮 UX 修复（甲-4 同类）：继续也由 SSE resumed 帧统一提示，本地不重复发
    document.getElementById('btnResume').style.display = 'none';
    document.getElementById('btnPause').style.display = '';
  } catch (e) { showToast('继续失败: ' + e.message, 'error'); }
}

// L-6：强制指令模式开关——下一条消息走 P1-5 最高优先级队列立即注入
function toggleDirective() {
  state.directiveMode = !state.directiveMode;
  const btn = document.getElementById('btnDirective');
  if (btn) btn.classList.toggle('active', state.directiveMode);
  // 第十轮 UX 修复（乙-10）：常显 chip——开启状态一眼可见，不会「切个窗口就忘了」
  const chip = document.getElementById('directiveChip');
  if (chip) chip.style.display = state.directiveMode ? '' : 'none';
  showToast(state.directiveMode
    ? '强制指令：下一条消息将立即注入群聊执行'
    : '已退出强制指令模式', 'info');
}

// ══════════════════════════════════════════
// 任务看板（能力5）
// ══════════════════════════════════════════
const TASK_COLS = [
  { key: 'pending', title: '未开始', pill: 'pill-pending' },  // 2026-10-03 用户反馈：任务已分好待执行，叫「待分配」突兀；与后端 TASK_STATUS_CN 口径一致
  { key: 'in_progress', title: '进行中', pill: 'pill-progress' },
  { key: 'done', title: '完成', pill: 'pill-done' },
  { key: 'failed', title: '失败', pill: 'pill-failed' },
];
const PRIORITY_CN = { high: '高', medium: '中', low: '低' };

// U13：任务卡点击 跳转到对应的「任务-N-...」消息
function _onTaskBoardClick(e) {
  const item = e.target.closest('.task-item');
  if (!item) return;
  const tid = item.dataset.tid;
  if (tid) scrollToTaskMessage(tid);
}
function _onTaskBoardAction(e) {
  const btn = e.target.closest('button');
  if (!btn) return;
  const item = btn.closest('.task-item');
  if (!item) return;
  const tid = item.dataset.tid;
  if (!tid) return;
  const action = btn.dataset.action;
  if (action === 'patch') {
    patchTask(tid, btn.dataset.status);
  } else if (action === 'reassign') {
    reassignTask(tid, btn);
  } else if (action === 'delete') {
    deleteTask(tid);
  }
}

function renderTaskBoard(sid) {
  const card = document.getElementById('taskCard');
  const board = document.getElementById('taskBoard');
  const tasks = state.tasks[sid || state.sid] || [];
  if (!tasks.length) {
    card.style.display = 'none';
    return;
  }
  // 客户端显示选项：后台勾选「任务看板」才展示
  card.style.display = CLIENT_DISPLAY['任务看板'] ? '' : 'none';
  document.getElementById('taskCounts').textContent =
    ` ${tasks.filter(t => t.status === 'done').length}/${tasks.length} 完成`;
  // U13：事件委托——一个监听器覆盖所有任务卡（含重渲染后的新卡）
  if (!board._linked) {
    board.addEventListener('click', _onTaskBoardClick);
    board.addEventListener('click', _onTaskBoardAction);
    // 2026-11-29（WEB-6）：键盘可达——Enter/Space 触发与点击相同的跳转
    board.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const item = e.target.closest('.task-item');
      if (!item) return;
      e.preventDefault();
      if (item.dataset.tid) scrollToTaskMessage(item.dataset.tid);
    });
    board._linked = true;
  }
  board.innerHTML = TASK_COLS.map(col => {
    const items = tasks.filter(t => t.status === col.key);
    return `<div>
      <div class="task-col-title">${col.title}（${items.length}）</div>
      ${items.length ? items.map(t => `
        <!-- 2026-11-29（WEB-6）：任务卡主体是 div，此前只有 click 委托，
             键盘/读屏用户无法触发「跳转到对应消息」。补 tabindex+role+keydown。 -->
        <div class="task-item t-${['pending','in_progress','done','failed'].includes(t.status) ? t.status : 'pending'}" data-tid="${escapeHtml(t.id)}"
             tabindex="0" role="button" title="点击跳转到该任务对应的消息">
          <div class="t-title">${escapeHtml(t.id)}. ${escapeHtml(t.title || '')}</div>
          <div class="t-meta">
            ${t.assignee ? `${escapeHtml(t.assignee)} · ` : ''}
            <span class="task-pill pill-${['high','medium','low'].includes(t.priority) ? t.priority : 'medium'}">${PRIORITY_CN[t.priority] || '中'}</span>
          </div>
          <!-- B1 修复：看板操作按钮此前未渲染（patchTask/reassignTask/deleteTask 为死代码，
                用户在聊天页只能看不能管）——操作后群聊内会以主持人名义通知 -->
          <div class="t-actions">
            <button class="task-act" data-action="patch" data-status="in_progress">▶ 进行中</button>
            <button class="task-act" data-action="patch" data-status="done">完成</button>
            <button class="task-act" data-action="patch" data-status="failed">失败</button>
            <button class="task-act" data-action="reassign">⟳ 重派</button>
            <button class="task-act task-act-del" data-action="delete">删除</button>
          </div>
        </div>`).join('') : '<div style="color:var(--text-muted);font-size:10px;padding:4px 0">—</div>'}
    </div>`;
  }).join('');
}

// P1-6：看板操作 API
async function patchTask(tid, status) {
  const sid = state.sid;
  if (!sid) return;
  try {
    const data = await api(`/api/sessions/${sid}/tasks/${tid}`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    });
    // 2026-09-27 第四轮复审（P2-6）：重复点同一状态 服务端幂等 200 + unchanged，
    // 前端给友好提示而非「任务不存在」红色报错
    showToast((data && data.unchanged) ? `任务 #${tid} 已是该状态` : `任务 #${tid} 状态已更新`,
              (data && data.unchanged) ? 'info' : 'success');
  } catch (e) { showToast('操作失败: ' + e.message, 'error'); }
}

// U6：重派弹窗（下拉选择参与模型显示名，替代 prompt() 手打易错）
let _reassignTid = null;
function _trapFocus(modal) {
  const focusables = Array.from(modal.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'))
    .filter(el => !el.disabled && el.offsetParent !== null);
  if (!focusables.length) return () => {};
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  function onKey(e) {
    if (e.key !== 'Tab') return;
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }
  modal.addEventListener('keydown', onKey);
  return () => modal.removeEventListener('keydown', onKey);
}

let _untrapEdit = null;
let _untrapReassign = null;
let _untrapExport = null;   // N2：导出弹窗的焦点陷阱释放函数
let _modalTrigger = null;

function reassignTask(tid, triggerEl) {
  const sid = state.sid;
  if (!sid) return;
  _reassignTid = tid;
  _modalTrigger = triggerEl || document.activeElement;
  const sel = document.getElementById('reassignSelect');
  const brands = state.activeModels
    .map(b => (MODEL_IDS[b] || { brand: b }).brand)
    .filter(Boolean);
  sel.innerHTML = brands.map(b =>
    `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`).join('');
  const modal = document.getElementById('reassignModal');
  modal.classList.add('open');
  sel.focus();
  if (_untrapReassign) _untrapReassign();
  _untrapReassign = _trapFocus(modal);
}
function closeReassignModal() {
  document.getElementById('reassignModal').classList.remove('open');
  if (_untrapReassign) { _untrapReassign(); _untrapReassign = null; }
  _reassignTid = null;
  if (_modalTrigger) { try { _modalTrigger.focus(); } catch (e) {} _modalTrigger = null; }
}
async function saveReassign() {
  if (!_reassignTid) return;
  const assignee = document.getElementById('reassignSelect').value;
  if (!assignee) return;
  try {
    await api(`/api/sessions/${state.sid}/tasks/${_reassignTid}/reassign`, {
      method: 'POST',
      body: JSON.stringify({ assignee }),
    });
    showToast(`任务 #${_reassignTid} 已重分配给 ${assignee}`, 'success');
    closeReassignModal();
  } catch (e) { showToast('重派失败: ' + e.message, 'error'); }
}

async function deleteTask(tid) {
  const sid = state.sid;
  if (!sid) return;
  if (!confirm(`确定删除任务 #${tid}？`)) return;
  try {
    await api(`/api/sessions/${sid}/tasks/${tid}`, { method: 'DELETE' });
    showToast(`任务 #${tid} 已删除`, 'info');
  } catch (e) { showToast('删除失败: ' + e.message, 'error'); }
}

async function loadTasks(sid) {
  // 用户反馈：查看历史会话时右栏残留上一个会话的任务看板——切换会话后立即
  // 按新会话重绘（await 之前的语句同步执行），响应/异常也一律重绘（含空态）
  if (!state.tasks[sid]) state.tasks[sid] = [];
  if (state.sid === sid) renderTaskBoard(sid);
  try {
    const data = await api(`/api/sessions/${sid}/tasks`);
    if (state.sid !== sid) return;  // 快速切换守卫：旧响应不得覆盖新会话
    state.tasks[sid] = data.tasks || [];
    if (state.sid === sid) renderTaskBoard(sid);
  } catch (e) {
    if (state.sid === sid) { state.tasks[sid] = []; renderTaskBoard(sid); }
  }
}

function toggleStrategy() {
  const p = document.getElementById('strategyPanel');
  const open = p.style.display === 'none';
  p.style.display = open ? '' : 'none';
  // 审计#7：折叠箭头与实际状态一致
  const fold = document.querySelector('#strategyCard .fold');
  if (fold) fold.textContent = '协作策略 ' + (open ? '▾' : '▸');
}

// ══════════════════════════════════════════
// P0-3：文件上传与查看
// ══════════════════════════════════════════
function renderFiles(sid) {
  const strip = document.getElementById('fileStrip');
  const files = state.files[sid || state.sid] || [];
  if (!files.length) { strip.style.display = 'none'; strip.innerHTML = ''; return; }
  strip.style.display = 'flex';
  strip.innerHTML = '';
  const fragment = document.createDocumentFragment();
  files.forEach(f => {
    const chip = document.createElement('div');
    chip.className = 'file-chip';
    chip.title = f.filename || '';
    chip.dataset.fid = f.id;
    chip.dataset.sid = sid || state.sid;
    const fname = document.createElement('span');
    fname.className = 'fname';
    fname.textContent = f.filename || '';
    const size = document.createElement('span');
    size.style.cssText = 'color:var(--ink-3);font-size:10px';
    size.textContent = ((f.size_bytes || 0) / 1024).toFixed(0) + 'KB';
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'file-del';
    del.title = '删除此文件（不会注入讨论）';
    del.setAttribute('aria-label', '删除文件');
    del.textContent = '×';
    del.dataset.fid = f.id;
    del.addEventListener('click', (e) => {
      e.stopPropagation();
      delFile(f.id, e);
    });
    chip.addEventListener('click', () => {
      window.open('/files/' + f.id + '/view?sid=' + (sid || state.sid), '_blank');
    });
    chip.appendChild(fname);
    chip.appendChild(size);
    chip.appendChild(del);
    fragment.appendChild(chip);
  });
  strip.appendChild(fragment);
}

// 2026-09-27 第六轮复审（P3-9）：主界面文件此前没有任何删除入口（传错只能去
// 后台删）——chip 上加 ×，复用既有 DELETE 端点
async function delFile(fileId, ev) {
  const sid = state.sid;
  if (!sid) return;
  if (!confirm('删除此文件？它将不再注入后续讨论。')) return;
  try {
    await api(`/api/sessions/${sid}/files/${fileId}`, { method: 'DELETE' });
    showToast('文件已删除', 'success');
    await loadFiles(sid);
  } catch (e) { showToast('删除失败: ' + e.message, 'error'); }
}

async function loadFiles(sid) {
  // 与 loadTasks/loadSelections 同款修复：切换会话立即按新会话重绘，
  // 避免响应返回前文件条残留上一个会话的文件
  if (!state.files[sid]) state.files[sid] = [];
  if (state.sid === sid) renderFiles(sid);
  try {
    const data = await api(`/api/sessions/${sid}/files`);
    if (state.sid !== sid) return;  // 快速切换守卫
    state.files[sid] = data.files || [];
    if (state.sid === sid) renderFiles(sid);
  } catch (e) {
    if (state.sid === sid) { state.files[sid] = []; renderFiles(sid); }
  }
}

function uploadFile(input) {
  // 2026-09-27 第六轮复审（P0-1）：拖拽通道直接传 File 对象（无 .files），
  // 此前在首行静默返回 整条拖拽上传链路是死的。归一化入口。
  const f = (input instanceof File) ? input : (input.files && input.files[0]);
  if (!f) return;
  if (!state.sid) {
    // 同源问题：发送消息无会话会自动建会话，上传却装死——给出明确提示
    showToast('请先新建或选择一个会话，再上传文件', 'info');
    return;
  }
  // U13：客户端预检（与服务端 20MB 上限一致）——超限立即提示，不再白传
  if (f.size > 20 * 1024 * 1024) {
    if (input !== f && 'value' in input) input.value = '';
    showToast('文件超过 20MB 限制，请压缩后重试', 'error');
    return;
  }
  const ALLOWED_TYPES = {
    '.pdf': ['application/pdf'],
    '.pptx': ['application/vnd.openxmlformats-officedocument.presentationml.presentation', 'application/octet-stream'],
    '.docx': ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'application/octet-stream'],
    '.txt': ['text/plain'],
    '.md': ['text/plain', 'text/markdown', 'application/octet-stream'],
  };
  const ext = ('.' + (f.name.split('.').pop() || '')).toLowerCase();
  const allowedMimes = ALLOWED_TYPES[ext];
  if (!allowedMimes) {
    if (input !== f && 'value' in input) input.value = '';
    showToast('不支持的文件类型，仅支持 PDF/PPTX/DOCX/TXT/MD', 'error');
    return;
  }
  if (!allowedMimes.includes(f.type) && f.type !== '') {
    if (input !== f && 'value' in input) input.value = '';
    showToast('文件类型与扩展名不匹配', 'error');
    return;
  }
  const btn = document.getElementById('btnAttach');
  // BUG 修复（用户审查）：上传中允许重复点击 并发上传同一文件、列表重复条目。
  // 上传期间禁用按钮，onload/onerror 恢复
  if (btn.dataset.uploading === '1') { if (input !== f && 'value' in input) input.value = ''; return; }
  btn.dataset.uploading = '1';
  btn.disabled = true;
  const fd = new FormData();
  fd.append('file', f);
  const xhr = new XMLHttpRequest();
  xhr.open('POST', `/api/sessions/${state.sid}/files`);
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round(e.loaded / e.total * 100);
      btn.textContent = `${pct}%`;
    }
  };
  const _uploadDone = () => { btn.dataset.uploading = ''; btn.disabled = false; };
  xhr.onload = () => {
    _uploadDone();
    btn.textContent = '';
    if (input !== f && 'value' in input) input.value = '';
    if (xhr.status >= 200 && xhr.status < 300) {
      // F8：成功响应的 JSON 解析加保护——解析失败明确提示而非静默吞掉
      let d;
      try { d = JSON.parse(xhr.responseText); } catch (err) {
        showToast('响应解析失败', 'error');
        return;
      }
      showToast(d.injected ? '上传成功，已注入群聊' : '上传成功，将在下次群聊开始时注入', 'success');
      loadFiles(state.sid);
    } else {
      let msg = '上传失败';
      try { msg = JSON.parse(xhr.responseText).detail || msg; } catch (e) {}
      showToast(msg, 'error');
    }
  };
  xhr.onerror = () => { _uploadDone(); btn.textContent = ''; if (input !== f && 'value' in input) input.value = ''; showToast('上传失败: 网络错误', 'error'); };
  xhr.onabort = () => { _uploadDone(); btn.textContent = ''; };
  xhr.send(fd);
}

// ══════════════════════════════════════════
// 选人决策可视化（P1-4）
// ══════════════════════════════════════════
const METHOD_CN = { mention: '提及', interject: '插话', mod_intervene: '主持介入',
                    mod_wrapup: '兜底收尾', round_robin: '轮转', terminate: '结束' };

function renderSelections(sid) {
  const el = document.getElementById('selectionList');
  const list = state.selections[sid || state.sid] || [];
  const card = document.getElementById('selectionCard');
  // 审计#20：有发言决策记录时才展示卡片；客户端显示选项：后台勾选「发言决策」才展示
  if (card) card.style.display = (CLIENT_DISPLAY['发言决策'] && list.length) ? '' : 'none';
  if (!list.length) { el.innerHTML = '<span style="color:var(--text-muted)">暂无记录</span>'; return; }
  el.innerHTML = list.slice(-20).reverse().map(s => {
    const methodCn = METHOD_CN[s.method] || s.method;
    // P5-契约：历史记录的 selected_agent 直接存显示名（已含图标，如 "deepseek"、
    // "正方辩手A"、"主持人"），直接展示，不再二次拼接图标；
    // SSE 帧仍带 icon/brand 字段（保持原样），仅当 icon 非空时才渲染图标位
    const icon = s.icon || (s.selected === '__end__' ? '' : '');
    const safeIcon = escapeHtml(String(icon));
    const safeMethod = escapeHtml(String(methodCn));
    const rawName = s.brand || s.selected;
    const name = rawName === '__end__' ? '结束' : rawName;
    return `<div style="display:flex;align-items:center;gap:6px;padding:3px 0;border-bottom:1px solid var(--border-subtle)">
      <span style="color:var(--text-muted);font-variant-numeric:tabular-nums;width:24px;flex-shrink:0">#${s.round}</span>
      ${safeIcon ? `<span style="flex-shrink:0">${safeIcon}</span>` : ''}
      <span style="color:var(--text-primary);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeHtml(name)}</span>
      <span style="margin-left:auto;flex-shrink:0;padding:1px 6px;border-radius:8px;font-size:10px;font-weight:600;background:var(--accent-soft);color:var(--accent)">${safeMethod}</span>
      <span style="font-size:10px;color:var(--text-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:90px" title="${escapeHtml(s.reason || '')}">${escapeHtml((s.reason || '').slice(0, 12))}</span>
    </div>`;
  }).join('');
}

async function loadSelections(sid) {
  // 用户反馈：发言决策卡此前同 loadTasks 的空态问题——无记录的会话不重绘，
  // 右栏残留上一个会话的决策列表。改为立即重绘 + 响应/异常一律重绘
  if (!state.selections[sid]) state.selections[sid] = [];
  if (state.sid === sid) renderSelections(sid);
  try {
    const data = await api(`/api/sessions/${sid}/selections`);
    if (state.sid !== sid) return;  // 快速切换守卫
    // P5-契约：selected_agent 已是显示名（含图标），不再填充占位图标，渲染时直接展示
    state.selections[sid] = (data.selections || []).map(s => ({
      round: s.round_num, selected: s.selected_agent, brand: s.selected_agent,
      icon: '', method: s.selection_method, reason: s.reason,
    }));
    if (state.sid === sid) renderSelections(sid);
  } catch (e) {
    if (state.sid === sid) { state.selections[sid] = []; renderSelections(sid); }
  }
}

function getStrategy() {
  const num = (id) => { const v = parseInt(document.getElementById(id).value); return isNaN(v) || v < 0 ? null : v; };
  const s = {};
  // 2026-10-27：轮数含提问轮——设成 1 会让用户消息占满额度、没有任何成员发言，
  // 而 run 仍以「正常完成」收尾（真机 pkg-13-5 实测静默无回复）。前端与服务端
  // 都钳到 ≥2（routers/chat.py::_effective_max_rounds 同口径）。
  const r = num('stMaxRounds');     if (r !== null && r > 0) s.max_rounds = Math.max(2, r);
  const i = num('stModInterval');   if (i !== null) s.moderator_interval = i;
  const m = num('stModMax');        if (m !== null) s.moderator_max = m;
  const t = num('stTurnsPerAgent'); if (t !== null) s.max_turns_per_agent = t;
  const x = num('stMaxMsgs');       if (x !== null && x > 0) s.max_total_messages = x;
  const sc = num('stSummaryChars'); if (sc !== null) s.summary_chars = sc;
  const hm = num('stHistoryMsgs');  if (hm !== null) s.history_messages = hm;
  return s;
}

function showEmptyState() {
  // U11：新会话此前是一片白，给一个明确的空态而不是空白页
  document.getElementById('messages').innerHTML = `
    <div class="empty-state">
        <svg class="empty-icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"></circle><path d="M12 8v8M8 12h8"></path></svg>
        <!-- 空态首段说明已按 2026-11-10 用户要求移除 -->
        <!-- 空态「新建会话」按钮已按 2026-11-10 用户要求移除；左侧「+ 新建会话」仍是入口 -->
        <div class="empty-sub">在下方输入任务开始协作 · Enter 换行</div>
      
    </div>`;
}

// ══════════════════════════════════════════
// MESSAGE LOADING & RENDERING
// ══════════════════════════════════════════
async function loadMessages(sid) {
  // F1-1：清空容器前先清理该会话残留的流式气泡——切换会话后新 run 的
  // 打字机不沿用旧 sid 状态，避免气泡串会话
  state.streams[sid] = null;
  const container = document.getElementById('messages');
  container.innerHTML = '<div class="empty-state"><div class="spinner"></div></div>';

  // 修复：服务端为权威数据源，每次切换会话都重新拉取并覆盖本地缓存
  // （此前 localStorage 旧快照非空时会跳过服务端，导致新消息永远不显示）
  let msgs = [];
  let totalCount = 0;
  let loadErr = null;   // 2026-10-02：服务端读取失败（区别于「本来就没有消息」）
  let data = null;      // 2026-10-06 审查修复：此前 const 声明在 try 内，
                        // catch 之后的 `if (data && data.session...)` 在服务端
                        // 不可达时抛 ReferenceError，中断渲染尾部（讨论结束提示等）
  try {
    // F1-3：默认只回最近 500 条，显式取 1000 条（服务端历史上限）
    data = await api(`/api/sessions/${sid}/messages?limit=1000`);
    totalCount = data.total || 0;
    // migration 22：会话模式（该会话最近一次运行模式）——回放消息无 mode 时，
    // 用户消息标签以此回落，避免错标成当前 UI 模式开关的值
    state.sessionModes = state.sessionModes || {};
    state.sessionModes[sid] = (data.session && data.session.mode) || '';
    // 审计修复#13：await 返回后校验当前会话——快速切换会话时
    // 旧会话的慢响应不得覆盖新会话的渲染
    if (state.sid !== sid) return;
    // 审计#35：运行中以服务端为权威并合并——按 id/内容去重，保留服务端快照
    // 之后的本地 SSE 增量（此前按长度比较会整体丢弃服务端持久化数据）
    if (state.running[sid] && state.msgs[sid] && state.msgs[sid].length
        && (data.messages || []).length) {
      state.msgs[sid] = mergeMessages(state.msgs[sid], data.messages || []);
      msgs = state.msgs[sid];
    } else {
      state.msgs[sid] = data.messages || [];
      msgs = state.msgs[sid];
    }
    resetMsgMeta(sid);
  } catch (e) {
    // F8：与成功路径同款守卫——快速切换会话时旧请求的失败回调不得渲染到新会话容器
    if (state.sid !== sid) return;
    // 服务端不可达时回退本地缓存（离线兜底）
    msgs = state.msgs[sid] || [];
    // 2026-10-02 独立审查修复：失败此前完全静默——缓存为空时用户看到的是
    // 「此会话还没有消息」（假空态，与服务端 503「消息列表暂不可用」矛盾）。
    // 记下错误，空态与有缓存两条路径都如实告知。
    loadErr = e;
  }

  if (!msgs.length) {
    container.innerHTML = loadErr
      ? `<div class="empty-state">
          
          <div class="empty-text">消息加载失败</div>
          <div class="empty-sub">${escapeHtml(loadErr.message || '存储暂不可用，请稍后重试')}</div>
        </div>`
      : `<div class="empty-state">
          
          <div class="empty-text">此会话还没有消息</div>
          <div class="empty-sub">在下方输入任务开始协作</div>
        </div>`;
    return;
  }

  container.innerHTML = '';
  const fragment = document.createDocumentFragment();
  // 2026-10-13（P1-61）：改前 forEach 整体在 try 之外——单条消息渲染抛错会让整个
  // loadMessages 的 Promise 拒绝、消息区半渲染（其余消息全不出现）。改为单条容错：
  // 失败只 console.error 并跳过该条，不中断其它消息。
  msgs.forEach(m => {
    try {
      appendMsgToDOM(fragment, m.speaker, m.content, m.round, m.tokens, m.time,
                     m.display_name, m.backend_icon, m.backend_color, m.side, m.id,
                     m.mode || (state.sessionModes && state.sessionModes[sid]) || '', container, true);
    } catch (err) {
      console.error('消息渲染失败（已跳过该条）:', m && m.id, err);
    }
  });
  container.appendChild(fragment);
  // 2026-10-02 独立审查修复：上述读取失败但本地有缓存时，明确标注「显示的是缓存」，
  // 避免用户把旧内容误当最新（此前静默降级，无任何提示）
  if (loadErr) {
    const warn = document.createElement('div');
    warn.className = 'sys-msg error';
    warn.textContent = `消息同步失败（当前显示本地缓存）：${loadErr.message || ''}`;
    container.insertBefore(warn, container.firstChild);
  }
  // 2026-09-26 第二轮复审（P2-3）：技能徽标落库（migration 21）——回放路径
  // 按 skills 字段恢复徽标（实时路径仍走 skill_call 帧的 pendingSkills）
  msgs.forEach(m => {
    if (m.skills && m.skills.length && m.id) attachSkillBadges(m.id, m.skills);
  });
  // 2026-09-26 用户反馈：会话结束提示此前是前端瞬态（刷新即消失），
  // 历史视图无从得知讨论已收敛——ended 会话在尾部派生「讨论结束」提示
  // （主持人单独的【讨论结束】协议串已不在消息流，通知只此一处）
  if (data && data.session && data.session.status === 'ended') {
    const endRounds = data.session.total_rounds
      || msgs.reduce((mx, m) => Math.max(mx, m.round || 0), 0);
    const notice = document.createElement('div');
    notice.className = 'sys-msg';
    notice.textContent = `【讨论结束，共 ${endRounds} 轮】`;
    container.appendChild(notice);
  }
  container.scrollTop = container.scrollHeight;
  document.getElementById('jumpBottom').style.display = 'none';
  // UX-8：历史超过 1000 条被截断时给出明确提示（与知识库页口径一致）
  // U9：提示带知识库直达链接（此前是断头文案）
  if (totalCount > msgs.length) {
    const note = document.createElement('div');
    note.className = 'sys-msg';
    // P3（2026-12-17）：知识库链接必须同受「知识库入口」门控（此前硬编码 <a href="/kb">，
    // 裁剪掉该开关后链接仍在，点击撞 404/无权限）
    const _kbGate = CLIENT_DISPLAY['知识库入口'] && featOn('knowledge');
    note.innerHTML = `该会话共 ${totalCount} 条消息，仅展示最近 ${msgs.length} 条${
      _kbGate ? `（完整历史见 <a href="/kb" target="_blank" style="color:var(--accent)">知识库</a>）` : ''}`;
    container.insertBefore(note, container.firstChild);
  }
  container.scrollTop = container.scrollHeight;  // 全量重渲染：强制回到底部
  document.getElementById('jumpBottom').style.display = 'none';
  updateMetrics();  // 用户反馈：历史会话加载完成后刷新「当前消耗」卡，不再残留上一会话数字
  applyFold(container);       // U1：长会话默认折叠前半段
  renderMiniMap(container);   // U2：右缘导航条
}

// U2：滚动时同步导航条游标（rAF 节流，避免长列表滚动掉帧）
let _miniMapRaf = 0;
function _onMessagesScroll() {
  if (_miniMapRaf) return;
  _miniMapRaf = requestAnimationFrame(() => { _miniMapRaf = 0; syncMiniMapCursor(); });
}

// 审计#35：本地（SSE 增量）与服务端快照的合并——服务端权威，本地只补充快照之后的新消息
function mergeMessages(local, server) {
  const keys = new Set();
  for (const m of server) {
    if (m.id) keys.add('id:' + m.id);
    keys.add([m.speaker, m.content, m.round].join('\x00'));
  }
  const tail = [];
  for (const m of local) {
    const k = [m.speaker, m.content, m.round].join('\x00');
    // 2026-10-02 独立审查修复：有 id 的条目只按 id 去重——原实现无条件套内容
    // 三元组，同内容同轮次的两条真实发言（如运行中连发两条「继续」，round 相同）
    // 在服务端快照只含其中一条时，另一条被误判为同一条整体丢弃（消息消失）。
    // 无 id 的条目（localOnly 锚点 / 落库失败兜底）保留内容键去重。
    if (m.id ? keys.has('id:' + m.id) : keys.has(k)) continue;
    tail.push(m);
  }
  return server.concat(tail);
}

function appendMsgToDOM(container, speaker, content, round, tokens, time, displayName, backendIcon, backendColor, side, mid, msgMode, scrollContainer, skipScroll) {
  const empty = container.querySelector ? container.querySelector('.empty-state') : null;
  if (empty) empty.remove();

  const isUser = speaker === 'user' || speaker === 'user_proxy';
  // P5：服务端 display_name 已含图标（如 "DeepSeek"、"我"），直接展示，
  // 不再前置 backend_icon——此前 icon+label 拼接导致 "DeepSeek" 双图标
  const label = displayName || ((backendIcon ? backendIcon + ' ' : '') + speaker);
  // N5：speaker 现在是服务端下发的匿名 alias（不再是 backend），查不到
  // AGENT_AVATARS/MODEL_IDS。改用随条目下发的 backend_icon —— 它本来就是显示名
  // 对应的图标，比查表更准。语义字（user/moderator 等）
  // 仍会走 getAgentIcon 兜底。
  const avatarIcon = backendIcon || getAgentIcon(speaker);
  // 审计修复#3：backend_color 白名单校验（服务端数据注入 style 属性，
  // 此前仅处理 4 位 hex 简写，其余原样注入）
  const rawColor = backendColor || '#888';
  const hex6 = /^#[0-9a-fA-F]{3,8}$/.test(rawColor)
    ? (rawColor.length === 4 ? rawColor.replace(/#([0-9a-fA-F])([0-9a-fA-F])([0-9a-fA-F])/, '#$1$1$2$2$3$3') : rawColor)
    : '#888';

  const el = document.createElement('div');
  el.className = `msg ${isUser ? 'user-msg' : ''}`;
  // U3：把品牌色提升为元素级变量，供左侧竖条/任务 pill/@提及共用 ——
  // 此前颜色只出现在头像上，「颜色=谁」的空间记忆建立不起来。
  el.style.setProperty('--sk-color', hex6);
  if (mid) el.id = 'msg-' + mid;  // UX-4：编辑修正按 id 原地更新，避免全量重渲染跳底
  const editBtn = (!isUser && mid)
    ? `<button class="msg-edit" title="编辑此消息（人类修正）" aria-label="编辑此消息" data-mid="${escapeHtml(mid)}">编辑</button>` : '';
  // N9/N20：引用追问（自己写问题）/ 定向追问（一键让 TA 展开说说）。两者共用
  // 同一条插话通道，服务端按 ref_mid / target 组合文案 —— 前端只管把锚点带上。
  // 受 quote_followup 勾选控制（打包裁剪时入口不渲染，后端也无专属路由可拦）
  const canFollowup = !isUser && !!mid && featOn('quote_followup');
  const quoteBtn = canFollowup
    ? `<button class="msg-quote" title="引用这条发言追问" aria-label="引用这条发言追问" data-mid="${escapeHtml(mid)}" data-speaker="${escapeHtml(speaker)}" data-label="${escapeHtml(stripEmojiB1(label))}">引用</button>` : '';
  // 用户消息时间戳旁的模式简写（群聊/任务）：使用消息发送时的模式
  const MODE_CN = { normal: '群聊', dispatch: '任务' };
  const modeTag = isUser ? `<span class="mode-tag">${MODE_CN[msgMode || state.mode] || ''}</span>` : '';
  el.innerHTML = `
    <div class="msg-avatar ${escapeHtml(speaker)}" style="background:${hex6}22;color:${hex6}" aria-hidden="true"></div>
    <div class="msg-body">
      <div class="msg-meta">
        <span class="msg-sender">${escapeHtml(stripEmojiB1(label))}</span>
        <span class="msg-time">${escapeHtml(time || '')}</span>${modeTag}
        ${round ? `<span class="msg-round">#${round}</span>` : ''}
        ${editBtn}${quoteBtn}
      </div>
      <div class="msg-content">${renderMarkdown(content)}</div>
    </div>`;
  container.appendChild(el);
  // N23 改版：主持人那条「主持人（待办）」消息上挂导出按钮
  // —— 只在讨论结束时**确实识别到待办**才会出现这条消息，没识别到就没有
  // 2026-10-04：补功能门——todo_extract 被裁剪时导出端点是 404，入口不渲染
  if (!isUser && mid && /待办/.test(label || '') && featOn('todo_extract')) renderTodoButton(el, state.sid);
  if (!skipScroll) _afterAppend(scrollContainer || container);  // 审计#14：仅在用户处于底部时自动滚底
}

// ══ N9/N20：引用追问 / 定向追问 ══
// 两者共用一条插话通道（POST /interject 的 ref_mid / target 字段，服务端组合文案），
// 差别只在这里：N9 让用户自己写追问语，N20 一键填入默认追问语。

/** 取被引用消息的正文与轮次：优先查内存消息（有完整原文），DOM 兜底 */
function _quotedMessage(mid) {
  const m = ((state.msgs || {})[state.sid] || []).find(x => x.id === mid);
  if (m) return { content: m.content || '', round: m.round || 0 };
  const el = document.getElementById('msg-' + mid);
  const c = el ? el.querySelector('.msg-content') : null;
  const rEl = el ? el.querySelector('.msg-round') : null;
  return { content: c ? c.textContent : '',
           round: rEl ? (parseInt(String(rEl.textContent).replace(/\D/g, ''), 10) || 0) : 0 };
}

function _quoteExcerpt(mid, maxLen = 120) {
  // 渲染后的纯文本里会残留 Markdown 标记（**加粗**、# 标题、- 列表），抹掉再截断
  const t = _quotedMessage(mid).content
    .replace(/[*`#>&\-]{1,}/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  return t.length > maxLen ? t.slice(0, maxLen) + '…' : t;
}

function renderReplyChip() {
  const chip = document.getElementById('quoteChip');
  if (!chip) return;
  const r = state.replyRef;
  // 必须切内联 display：本条的标记写的是 style="display:none"，
  // 用 chip.hidden 只切属性、改不了内联样式 引用条永远不显示（已踩过）
  chip.style.display = r ? 'flex' : 'none';
  if (!r) return;
  const { round } = _quotedMessage(r.mid);
  const full = _quoteExcerpt(r.mid, 100000);          // 悬停看全文
  const shown = _quoteExcerpt(r.mid, 120);            // 条上最多两行
  const verb = '引用';
  const txt = document.getElementById('quoteChipText');
  if (txt) {
    txt.textContent = `${verb} ${r.label || '这条发言'}`
      + (round ? `（第 ${round} 轮）` : '') + '：' + (shown || '（原文略）');
    txt.title = full || '';
  }
}

function _markReplyButtons() {
  const r = state.replyRef;
  document.querySelectorAll('.msg-quote.active').forEach(b => b.classList.remove('active'));
  if (!r) return;
  const el = document.getElementById('msg-' + r.mid);
  const btn = el ? el.querySelector('.msg-quote') : null;
  if (btn) btn.classList.add('active');  // 悬停才可见的按钮被选中后常显，便于取消
}

/** N9：引用某条发言追问（用户自己写问题）；再次点击同一条 = 取消 */
function quoteMessage(mid, speaker, label, triggerEl) {
  if (state.replyRef && state.replyRef.mid === mid) { clearReplyRef(); return; }
  state.replyRef = { mid, speaker, label, mode: 'quote' };
  renderReplyChip();
  _markReplyButtons();
  const input = document.getElementById('msgInput');
  if (input) input.focus();
  showToast(`已引用 ${label || '这条发言'}，输入追问后发送`, 'info');
}

/** N20：定向追问 —— 让这条发言的人展开说说（预填追问语，可直接发送或改写） */
function clearReplyRef() {
  state.replyRef = null;
  renderReplyChip();
  _markReplyButtons();
}

// P1-5：人类修正 — 编辑 Agent 消息（U5：弹窗替代 prompt()，长文本可排版可取消）
let _editingMid = null;

// 2026-09-27 第五轮复审（P1）：消息编辑的就地更新——SSE message_edited 帧与
// 本地保存成功路径共用（已结束会话 SSE 已关闭，不能只靠帧渲染）
function _applyMessageEdited(sid, mid, newContent) {
  const list = state.msgs[sid] || [];
  const idx = list.findIndex(m => m.id === mid);
  if (idx < 0) return;
  list[idx].content = newContent;
  if (state.sid === sid) {
    const el = document.getElementById('msg-' + mid);
    if (el) {
      const body = el.querySelector('.msg-content');
      if (body) body.innerHTML = renderMarkdown(newContent);
    }
  }
}
async function editMessage(mid, triggerEl) {
  if (!state.sid) return;
  const entry = (state.msgs[state.sid] || []).find(m => m.id === mid);
  _editingMid = mid;
  _modalTrigger = triggerEl || document.activeElement;
  const ta = document.getElementById('editMsgText');
  ta.value = entry ? entry.content : '';
  const modal = document.getElementById('editMsgModal');
  modal.classList.add('open');
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
  if (_untrapEdit) _untrapEdit();
  _untrapEdit = _trapFocus(modal);
}
function closeEditMsgModal() {
  document.getElementById('editMsgModal').classList.remove('open');
  if (_untrapEdit) { _untrapEdit(); _untrapEdit = null; }
  _editingMid = null;
  if (_modalTrigger) { try { _modalTrigger.focus(); } catch (e) {} _modalTrigger = null; }
}
async function saveEditMsg() {
  if (!_editingMid) return;
  const text = document.getElementById('editMsgText').value.trim();
  if (!text) { showToast('内容不能为空', 'error'); return; }
  const current = (state.msgs[state.sid] || []).find(m => m.id === _editingMid);
  if (current && text === current.content) { closeEditMsgModal(); return; }
  try {
    await api(`/api/sessions/${state.sid}/messages/${_editingMid}`, {
      method: 'PATCH',
      body: JSON.stringify({ content: text }),
    });
    showToast('消息已修正，群聊将以修正内容为准', 'success');
    // 2026-09-27 第五轮复审（P1）：不能把 UI 更新外包给 SSE 帧——已结束的
    // 会话 SSE 早已关闭、帧无人消费。落库成功后本地就地重渲染（运行中时
    // SSE 帧随后到达，_applyMessageEdited 幂等无害）
    _applyMessageEdited(state.sid, _editingMid, text);
    closeEditMsgModal();
  } catch (e) { showToast('编辑失败: ' + e.message, 'error'); }
}

function addSysMsg(text, isError = false) {
  const container = document.getElementById('messages');
  const el = document.createElement('div');
  el.className = `sys-msg ${isError ? 'error' : ''}`;
  el.textContent = text;
  container.appendChild(el);
  _afterAppend(container);
}

// P0-1：Agent 调用失败警示条（浅红横幅）
function addErrorBanner(text, sticky = false, retrySpeaker = '') {
  const container = document.getElementById('messages');
  const el = document.createElement('div');
  el.className = 'sys-msg error-banner';
  const label = document.createElement('span');
  label.textContent = '' + text;
  el.appendChild(label);
  // N4：失败成员一键重试。用 createElement + addEventListener 而非 innerHTML，
  // 避免把后端下发的错误文本拼进 HTML（与全站「先转义再插入」的做法一致）
  if (retrySpeaker) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'banner-retry';
    btn.textContent = '重试';
    btn.title = '让该成员重新回答本轮';
    btn.setAttribute('aria-label', '重试该成员发言');
    btn.addEventListener('click', () => retryFailedAgent(retrySpeaker, btn));
    el.appendChild(btn);
    // 2026-10-02 用户反馈：旁边再加「踢出」——直接移出本场讨论，不用等重试
    const kick = document.createElement('button');
    kick.type = 'button';
    kick.className = 'banner-kick';
    kick.textContent = '踢出';
    kick.title = '直接将该成员移出本场讨论（不等重试）';
    kick.setAttribute('aria-label', '踢出该成员');
    kick.addEventListener('click', () => excludeFailedAgent(retrySpeaker, kick));
    el.appendChild(kick);
  }
  if (sticky) el.dataset.sticky = '1';
  container.appendChild(el);
  _afterAppend(container);
  // UX-7 修复：横幅 20s 后自动消失，最多保留 3 条——
  // 长会话多模型轮流失败时横幅不再永久堆积满屏
  // U4：连续失败 3 次「已移出本轮」的横幅常驻（不自动消失、不参与 3 条裁剪），
  // 否则用户事后对某模型缺席的原因完全无感
  if (!sticky) {
    const banners = container.querySelectorAll('.sys-msg.error-banner:not([data-sticky])');
    while (banners.length > 3) banners[0].remove();
    setTimeout(() => { if (el.parentNode) el.remove(); }, 20000);
  }
}

// ══════════════════════════════════════════
// U5/U6：阶段状态行 + 进度感（与 N12 告警可见化 / N19 健康提示同源）
// ══════════════════════════════════════════
function setRunStatus(kind, text) {
  const bar = document.getElementById('runStatus');
  if (!bar) return;
  if (!text) { bar.style.display = 'none'; return; }
  bar.style.display = 'flex';
  bar.classList.toggle('warn', kind === 'warn');
  bar.classList.toggle('err', kind === 'err');
  document.getElementById('runStatusIcon').textContent =
    kind === 'warn' ? '' : (kind === 'err' ? '' : '');
  document.getElementById('runStatusText').textContent = text;
}

function resetRunStatus() { setRunStatus('info', ''); }

// U6：进度 = 已用轮次 / 上限；点阵 = 各模型本轮状态
function updateRunProgress(sid, rounds, maxRounds, modelStates) {
  const rs = document.getElementById('metricRounds');
  const fill = document.getElementById('metricBarFill');
  const dots = document.getElementById('metricDots');
  if (rs) rs.textContent = (rounds || 0) + ' / ' + (maxRounds || 60);
  if (fill) {
    const pct = maxRounds ? Math.min(100, Math.round((rounds || 0) / maxRounds * 100)) : 0;
    fill.style.width = pct + '%';
  }
  if (dots && modelStates) {
    dots.innerHTML = Object.keys(modelStates).map(b =>
      `<span class="dot ${modelStates[b]}" title="${escapeHtml(b)}：${modelStates[b] === 'fail' ? '本轮流失败' : (modelStates[b] === 'ok' ? '已发言' : '待发言')}"></span>`
    ).join('');
  }
}

// ══════════════════════════════════════════
// U8：斜杠命令（比自然语言插话快，也不占顶栏空间）
// ══════════════════════════════════════════
const SLASH_CMDS = {
  '结束': () => { stopChat(); },
};

// 返回 true 表示已当作命令处理，调用方不再发送
async function trySlashCommand(text) {
  if (!text.startsWith('/')) return false;
  let body = text.slice(1).trim();
  if (!body) return false;
  const [head, ...rest] = body.split(/\s+/);
  const arg = rest.join(' ').trim();

  if (SLASH_CMDS[head]) { SLASH_CMDS[head](); return true; }

  const sid = state.sid;
  if (!sid) return false;
  const send = async (msg) => {
    try {
      await api(`/api/chat/${sid}/interject`, {
        method: 'POST',
        body: JSON.stringify({ message: msg, directive: true }),
      });
      showToast('指令已排队，下一位选人时立即执行', 'success');
    } catch (e) { showToast('指令发送失败: ' + e.message, 'error'); }
  };

  if (head === '总结') {
    await send('请立即对当前讨论做最终总结，并以【讨论结束】结尾。');
    return true;
  }
  if (head === '转派') {
    if (!arg) { showToast('用法：/转派 显示名', 'info'); return true; }
    await send(`请把下一次发言机会转交给 @${arg}，并说明转交理由。`);
    return true;
  }
  showToast(`未知命令 /${head}（按 ? 查看全部）`, 'info');
  return true;
}

// ── U15：快捷键面板 ──
// 2026-10-03 用户要求：删去「快捷键与斜杠命令」参考表（连同上方的「Ctrl/⌘ K」提示）。
// `?` 仍保留为打开/关闭「关于」面板的快捷键（许可证/版本信息仍在其中）。
async function openKeysModal() {
  const btn = document.getElementById('btnAbout');
  if (btn) btn.click();                       // 走「关于」原本的打开路径
}
function closeKeysModal() {
  const m = document.getElementById('aboutModal');
  if (m) m.classList.remove('show');
}

// ── U10：拖拽上传 ──
let _dragDepth = 0;
function initDragDrop() {
  const veil = document.getElementById('dropVeil');
  const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
  window.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    _dragDepth++; veil.classList.add('on');
  });
  window.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener('dragleave', (e) => {
    if (!hasFiles(e)) return;
    _dragDepth = Math.max(0, _dragDepth - 1);
    if (!_dragDepth) veil.classList.remove('on');
  });
  window.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    _dragDepth = 0; veil.classList.remove('on');
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) uploadFile(f);   // 复用既有上传通道（含类型/大小预检 + 进度条）
  });
}

// ══════════════════════════════════════════
// U1：轮次折叠 —— 几十条消息的长会话，默认只显示后半段
// 保留首条（用户的开场提问，是整场讨论的锚点），其余早期消息折叠。
// ══════════════════════════════════════════
const FOLD_THRESHOLD = 30;   // 超过这个条数才折叠

function applyFold(container) {
  container = container || document.getElementById('messages');
  if (!container || container.querySelector('.fold-divider')) return;
  const msgs = Array.from(container.querySelectorAll('.msg'));
  if (msgs.length <= FOLD_THRESHOLD) return;

  const keepHead = 1;                                   // 保留首条（开场提问）
  const hideEnd = Math.floor(msgs.length / 2);           // 折叠前 50%
  const hidden = msgs.slice(keepHead, hideEnd);
  if (hidden.length < 5) return;                         // 折叠太少不值得
  hidden.forEach(el => { el.hidden = true; });

  const divider = document.createElement('div');
  divider.className = 'fold-divider';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = `展开早期讨论（${hidden.length} 条）`;
  let open = false;
  btn.addEventListener('click', () => {
    open = !open;
    hidden.forEach(el => { el.hidden = !open; });
    btn.textContent = open ? '收起早期讨论' : `展开早期讨论（${hidden.length} 条）`;
  });
  divider.appendChild(btn);
  msgs[keepHead].parentNode.insertBefore(divider, msgs[keepHead]);
}

// ══════════════════════════════════════════
// U2：迷你导航条 —— 消息区右缘的时间轴
// 每格 = 一条发言，颜色 = 发言人品牌色（沿用 U3 的 --sk-color），主持人有描边。
// 点击按比例跳转；滚动时高亮当前所在位置。
// ══════════════════════════════════════════
function renderMiniMap(container) {
  const map = document.getElementById('miniMap');
  if (!map) return;
  container = container || document.getElementById('messages');
  const msgs = Array.from(container.querySelectorAll('.msg'));
  if (msgs.length < 8) { map.innerHTML = ''; return; }

  map.innerHTML = '';
  const frag = document.createDocumentFragment();
  msgs.forEach((el, i) => {
    const t = document.createElement('span');
    t.className = 'tick';
    const c = el.style.getPropertyValue('--sk-color') || '#888';
    t.style.background = c;
    t.dataset.idx = i;
    frag.appendChild(t);
  });
  const cur = document.createElement('span');
  cur.className = 'cursor';
  frag.appendChild(cur);
  map.appendChild(frag);
  map._msgs = msgs;
  map._cursor = cur;

  if (!map._clickBound) {
    map.addEventListener('click', (e) => {
      const tick = e.target.closest('.tick');
      if (!tick) return;
      const idx = parseInt(tick.dataset.idx, 10);
      const target = (map._msgs || [])[idx];
      if (!target) return;
      if (target.hidden) {                    // U1 折叠中的消息：先展开
        const btn = container.querySelector('.fold-divider button');
        if (btn) btn.click();
      }
      target.scrollIntoView({ block: 'center', behavior: 'smooth' });
      target.classList.remove('msg-flash');
      void target.offsetWidth;                // 重置动画
      target.classList.add('msg-flash');
      setTimeout(() => target.classList.remove('msg-flash'), 1600);
    });
    map._clickBound = true;
  }
  syncMiniMapCursor();
}

function syncMiniMapCursor() {
  const map = document.getElementById('miniMap');
  if (!map || !map._msgs || !map._msgs.length) return;
  const container = document.getElementById('messages');
  const top = container.scrollTop;
  const h = container.scrollHeight || 1;
  const ratio = Math.min(1, Math.max(0, top / h));
  if (map._cursor) map._cursor.style.top = (ratio * 100) + '%';
  // 高亮当前视口内第一条对应的刻度
  let active = 0;
  for (let i = 0; i < map._msgs.length; i++) {
    if (map._msgs[i].offsetTop - container.offsetTop >= top - 40) { active = i; break; }
  }
  Array.from(map.children).forEach(el => {
    if (el.classList.contains('tick')) el.style.opacity = (+el.dataset.idx === active) ? '1' : '.7';
  });
}

// ══════════════════════════════════════════
// U13：任务看板 消息流联动
// 点任务卡 滚到对应那条「任务-N-...」消息并高亮（tid 关联数据现成）
// ══════════════════════════════════════════
function scrollToTaskMessage(tid) {
  const sid = state.sid;
  if (!sid || tid == null) return;
  const marker = `【任务-${tid}-`;
  const msgs = Array.from(document.querySelectorAll('#messages .msg'));
  const hit = msgs.find(el => (el.textContent || '').includes(marker));
  if (!hit) { showToast(`未找到任务 ${tid} 对应的消息（可能在折叠区或已被裁剪）`, 'info'); return; }
  if (hit.hidden) {
    const btn = document.querySelector('#messages .fold-divider button');
    if (btn) btn.click();
  }
  hit.scrollIntoView({ block: 'center', behavior: 'smooth' });
  hit.classList.remove('msg-flash');
  void hit.offsetWidth;
  hit.classList.add('msg-flash');
  setTimeout(() => hit.classList.remove('msg-flash'), 1600);
}

// N4：请求让某位失败成员重试发言。后端会在下一次选人时把它设为下一位发言人，
// 并先重置其失败计数（否则连续失败 ≥3 次的成员会被 P0-1 守卫继续跳过）。
async function retryFailedAgent(speaker, btn) {
  const sid = state.sid;
  if (!sid || !speaker) return;
  if (!state.running[sid] || state.stopped[sid]) {
    showToast('讨论已结束，直接发送新消息即可继续', 'info');
    return;
  }
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = '已请求…';
  try {
    await api(`/api/chat/${sid}/retry-agent`, {
      method: 'POST',
      body: JSON.stringify({ speaker }),
    });
    showToast('已请求该成员重试，将在下一次选人时生效', 'success');
    // 2026-09-27 第五轮复审（P2）：此前只有 catch 还原按钮——重试后再次失败
    // 走新的 agent_error 帧（新横幅），旧按钮永久灰死「已请求…」。15s 冷却
    // 后自动解锁，可再次请求
    setTimeout(() => { btn.disabled = false; btn.textContent = original; }, 15000);
  } catch (e) {
    showToast('重试请求失败: ' + e.message, 'error');
    btn.disabled = false;
    btn.textContent = original;
  }
}

// 2026-10-02 用户反馈：失败横幅「踢出」——直接把该成员移出本场讨论，
// 不等重试、不等连续失败 3 次自动淘汰；同时从本地参与模型里移除（后续发送不再包含）
async function excludeFailedAgent(speaker, btn) {
  const sid = state.sid;
  if (!sid || !speaker) return;
  btn.disabled = true;
  btn.textContent = '已请求…';
  try {
    const data = await api(`/api/chat/${sid}/exclude-agent`, {
      method: 'POST',
      body: JSON.stringify({ speaker }),
    });
    // 本地参与模型同步（与 toggleModel 的关闭分支同语义）
    const _i = data.backend ? state.activeModels.indexOf(data.backend) : -1;
    if (_i >= 0 && state.activeModels.length > 1) {
      state.activeModels.splice(_i, 1);
      if (state.moderator === data.backend) state.moderator = _moderatorFallback();
      saveState();
      renderModelCheckList();
    }
    showToast(`${data.brand || '该成员'} 已被移出本场讨论`, 'success');
    // 横幅就地标记「已踢出」，锁掉两个按钮
    const bn = btn.closest('.error-banner');
    if (bn) {
      const rt = bn.querySelector('.banner-retry');
      if (rt) rt.disabled = true;
      btn.disabled = true;
      btn.textContent = '已踢出';
    }
  } catch (e) {
    showToast('踢出失败: ' + e.message, 'error');
    btn.disabled = false;
    btn.textContent = '踢出';
  }
}

// ══════════════════════════════════════════
// ALERTS
// ══════════════════════════════════════════
function showAlert(level, text) {
  const panel = document.getElementById('alertPanel');
  const card = document.getElementById('alertCard');
  // P0-A：有告警时才显示整张卡片；客户端显示选项：后台勾选「告警」才展示
  if (card) card.style.display = CLIENT_DISPLAY['告警'] ? '' : 'none';

  const item = document.createElement('div');
  item.className = `alert-item ${level === 'error' ? 'error' : 'warning'}`;
  item.textContent = (level === 'error' ? '' : '') + text;
  panel.prepend(item);

  // Keep max 5
  while (panel.children.length > 5) panel.lastChild.remove();
  // Auto-remove after 8s；清空后隐藏卡片
  setTimeout(() => {
    if (item.parentNode) item.remove();
    if (!panel.children.length && card) card.style.display = 'none';
  }, 8000);
}

// ══════════════════════════════════════════
// SSE STREAMING（能力7：原生重连 + Last-Event-ID 回放，服务端带 id: 序号）
// ══════════════════════════════════════════
function connectSSE(sid) {
  if (state.es[sid]) {
    try {
      const old = state.es[sid];
      old.onopen = null;
      old.onmessage = null;
      old.onerror = null;
      old.close();
    } catch(e){}
  }

  // F0-1：新连接携带 last_id（默认 0）——否则服务端按 lid=0 全量回放
  // 环形缓冲（跨 run 不清空），上一轮的 done 帧会误杀新 run
  const es = new EventSource(`/api/stream/${sid}?last_id=${state.lastFrameId[sid] || 0}`);
  state.es[sid] = es;

  es.onopen = () => {
    state.sseRetries[sid] = 0;
    if (state.sid === sid) hideTyping();
  };

  es.onmessage = (e) => {
    let msg;
    try { msg = JSON.parse(e.data); } catch(err) { return; }
    state.lastFrameId[sid] = msg.id;  // F0-1：逐帧记录最新 id，供下次连接续传
    saveState();  // P2-6：帧 id 持久化（saveState 自带 500ms 防抖，token 洪峰不放大写入）
    state.sseRetries[sid] = 0;

    switch (msg.event) {
      case 'status': {
        const st = msg.data.status || '';
        if (st === 'paused') {
          state.paused[sid] = true;
          if (state.sid === sid) {
            // 第十轮 UX 修复（甲-4）：透传后端文案（含「下一轮边界生效」——此前前端
            // 硬编码丢掉了这个关键限定，用户以为按钮坏了/系统卡了）
            addSysMsg('⏸ ' + (msg.data.message || '会话已暂停'));
            document.getElementById('btnPause').style.display = 'none';
            document.getElementById('btnResume').style.display = '';
          }
          break;
        }
        if (st === 'resumed') {
          state.paused[sid] = false;
          if (state.sid === sid) {
            addSysMsg('▶ ' + (msg.data.message || '会话已继续'));
            document.getElementById('btnResume').style.display = 'none';
            document.getElementById('btnPause').style.display = '';
          }
          break;
        }
        if (st === 'planning' || st === 'planning_failed') {
          if (state.sid === sid && msg.data.message) addSysMsg(`${msg.data.message}`);
          break;
        }
        if (st === 'interject_pending') {
          // P0-3：插话 60s 未消费的排队提示
          if (state.sid === sid) {
            addSysMsg(msg.data.message || '⏳ 插话仍在排队…');
            showToast('⏳ ' + (msg.data.message || '插话仍在排队'), 'info');
          }
          break;
        }
        if (st === 'all_done') {
          // P0-2：全部任务完成，主持人收尾中
          if (state.sid === sid && msg.data.message) addSysMsg(msg.data.message);
          break;
        }
        // UX-6：开场消息可能已附加空闲期上传的文件内容（服务端拼接）——
        // 以 started 帧的完整消息同步本地渲染的开场气泡（localOnly 锚点），
        // 刷新前后内容一致，且与后续 loadMessages 合并去重口径一致
        if (st === 'started' && msg.data.message) {
          const arr = state.msgs[sid] || [];
          let entry = null;
          for (let i = arr.length - 1; i >= 0; i--) {
            if (arr[i].speaker === 'user' && arr[i].localOnly) { entry = arr[i]; break; }
          }
          if (entry && entry.content !== msg.data.message) {
            entry.content = msg.data.message;
            if (state.sid === sid) {
              const el = document.getElementById('msg-local-run');
              if (el) {
                const body = el.querySelector('.msg-content');
                if (body) body.innerHTML = renderMarkdown(msg.data.message);
              }
            }
          }
        }
        // P1-11：后端可能回退实际运行模式，收到 started 帧后按实际 mode 同步 UI，
        // 避免顶栏显示与实际运行不一致
        // F1-4：仅当正在查看本会话时才同步顶栏模式——后台会话启动不得改写前台 UI
        if (msg.data.mode && MODES.includes(msg.data.mode) && msg.data.mode !== state.mode
            && state.sid === sid) {
          const MODE_LABELS = { normal: '自由讨论', dispatch: '任务调派' };
          setMode(msg.data.mode, true);
          showToast(`实际运行模式为「${MODE_LABELS[msg.data.mode]}」`, 'info');
        }
        state.running[sid] = true;
        state.joinedModels = msg.data.models || [];
        state.skippedModels = msg.data.skipped || {};
        state.sessionStartTime = Date.now() / 1000;
        state.paused[sid] = false;
        state.tasks[sid] = state.tasks[sid] || [];
        if (state.sid === sid) {
          if (msg.data.system_message) addSysMsg(msg.data.system_message);
          setRunningUI(true);
          updateMetrics();
        }
        refreshSessions();
        break;
      }

      case 'todo_candidates': {
        // N23 改版：讨论结束时服务端自动识别到待办 主持人会补一条带导出按钮的消息
        if (state.sid === sid && (msg.data.count || 0) > 0) {
          showToast(`识别到 ${msg.data.count} 条待办，可在主持人消息里一键导出`, 'success');
        }
        break;
      }
      case 'skill_call': {
        // 批次六 N27：成员调用了 Skill。协议串已被服务端从正文里剥掉，
        // 这里记下待挂的徽标，等这条 agent_message 落地时贴到它旁边。
        const sp = msg.data.speaker;
        if (msg.data.ok) {
          const m = state.pendingSkills[sid] || (state.pendingSkills[sid] = {});
          (m[sp] = m[sp] || []).push(msg.data.skill);
        } else if (state.sid === sid && msg.data.reason) {
          showToast(`${msg.data.skill}：${msg.data.reason}`, 'info');
        }
        break;
      }
      case 'agent_message': {
        const { speaker: sp, display_name: dn, content: ct, round: rn, tokens: tk,
                backend: be, backend_icon: bi, backend_color: bc, side: sd, id: mid } = msg.data;
        // 2026-09-26 第二轮复审（P2-4）：重连重放帧的时间戳用服务端 msg.data.time
        // （此前 timeNow() 是重连时刻，刷新走 DB 后时间跳变）
        const entry = { id: mid, speaker: sp, display_name: dn || sp, content: ct, round: rn,
                        tokens: tk, backend: be, backend_icon: bi, backend_color: bc,
                        side: sd, time: msg.data.time || timeNow(), mode: state.mode };
        if (!state.msgs[sid]) state.msgs[sid] = [];

        // 2026-09-26 重构（用户反馈四项同源）：气泡收尾必须发生在去重**之前**——
        // 刷新/重连重放时该消息往往已在列表里（下面 dedup 会 break），
        // 若收尾在后，打字机气泡会带着光标永闪、无时间戳、无轮次、正文还是
        // 未渲染 markdown 的裸 token 文本。
        let streamDone = false;
        if (state.sid === sid) {
          const st = state.streams[sid];
          if (st && st.speaker === sp) {
            // 原地补全 meta：时间在气泡创建时已带；此处补轮次。
            // （2026-09-26 修复：此前气泡 meta 只有发言人，收尾时 querySelector
            // '.msg-time' 落空被静默跳过 用户反馈「输出时不带时间，刷新后才有」）
            const _meta = st.el.querySelector('.msg-meta');
            if (_meta) {
              const _t = _meta.querySelector('.msg-time');
              // 2026-09-26 第二轮复审（P2-5）：无条件用收尾帧时间覆盖首 token 时间——
              // 服务端落库的是生成结束时刻，此前「首 token 时刻」与刷新后跳变
              if (_t) _t.textContent = entry.time || _t.textContent;
              if (rn && !_meta.querySelector('.msg-round')) {
                const _r = document.createElement('span');
                _r.className = 'msg-round';
                _r.textContent = '#' + rn;
                _meta.appendChild(_r);
              }
              // 2026-09-26 审查修复（P0-3）：补消息 id 与编辑/引用按钮——
              // 此前流式落地的消息没有 el.id，/按钮要刷新后才出现，
              // 技能徽标 attachSkillBadges 依赖 msg-<mid> 永远贴不上
              if (mid && !st.el.id) st.el.id = 'msg-' + mid;
              if (mid && !_meta.querySelector('.msg-edit')) {
                const _e = document.createElement('button');
                _e.type = 'button';
                _e.className = 'msg-edit';
                _e.title = '编辑此消息（人类修正）';
                _e.setAttribute('aria-label', '编辑此消息');
                _e.dataset.mid = mid;
                _e.textContent = '';
                _meta.appendChild(_e);
              }
              if (mid && featOn('quote_followup') && !_meta.querySelector('.msg-quote')) {
                const _q = document.createElement('button');
                _q.type = 'button';
                _q.className = 'msg-quote';
                _q.title = '引用这条发言追问';
                _q.setAttribute('aria-label', '引用这条发言追问');
                _q.dataset.mid = mid;
                _q.dataset.speaker = sp;
                _q.dataset.label = dn || sp;
                _q.textContent = '';
                _meta.appendChild(_q);
              }
            }
            st.el.querySelector('.msg-content').innerHTML = renderMarkdown(ct);
            st.el.classList.remove('streaming');
            // 2026-09-26 第二轮复审（疑似-1）：markdown 重排改变高度，
            // 与 appendMsgToDOM 末尾一致刷新滚动/跳底状态
            const _c = document.getElementById('messages');
            if (_c) _afterAppend(_c);
            state.streams[sid] = null;
            streamDone = true;
          } else if (st) {
            // 收尾帧与流式气泡发言人不同（孤儿气泡）：整条移除，
            // 不再留在 DOM 里与下方的完整消息形成「重复消息」观感
            if (st.el && st.el.isConnected) st.el.remove();
            state.streams[sid] = null;
          }
          // 有消息落地 = 没人正在输入（原条件要求 speaker 匹配，重放/时序
          // 错位时旧「xxx 正在输入…」会残留闪烁）
          if (state.typing[sid]) hideTyping(sid);
        }

        // P1-22：按消息 id 去重（SSE 断线重连重放时浏览器已渲染过的帧不再追加）
        if (mid && state.msgs[sid].some(m => m.id === mid)) break;
        state.msgs[sid].push(entry);
        addMsgMeta(sid, tk);
        saveState();

        if (state.sid === sid) {
          if (!streamDone) {
            const container = document.getElementById('messages');
            appendMsgToDOM(container, sp, ct, rn, tk, entry.time, dn, bi, bc, entry.side, entry.id, entry.mode);
          }
          // 批次六：把这条消息触发的 Skill 调用贴成徽标（协议串已在服务端剥离）
          const pend = (state.pendingSkills[sid] || {})[sp];
          if (pend && pend.length) {
            delete state.pendingSkills[sid][sp];
            attachSkillBadges(mid, pend);
          }
          updateMetrics();
        }
        break;
      }

      case 'user_message': {
        // 人类插话（能力3）：服务器推送，明确的"我"样式
        const { id: mid, speaker: sp, display_name: dn, content: ct, round: rn,
                backend_icon: bi, backend_color: bc } = msg.data;
        if (!state.msgs[sid]) state.msgs[sid] = [];
        // F2：按消息 id 去重（断线重连重放时插话消息不重复追加）
        if (mid && state.msgs[sid].some(m => m.id === mid)) break;
        // 防御性去重（修复"会话结束后聊天框显示重复用户消息"）：
        // mid 为空（DB 写入失败兜底）或本地存在相同 (speaker, content, round)
        // 的 localOnly 锚点时，去重并替换本地那条，避免出现两条 user 气泡。
        // 2026-10-02 独立审查修复：必须限定「无 id 的本地条目」——此前不限 id，
        // 用户在运行中两次插话内容相同（如连发两条「继续」）且轮次相同时，第二条
        // 帧会命中第一条（已落库、带 id）触发替换分支且不再追加 第二条消息被
        // 静默吞掉（无气泡、无计数，刷新后才出现）。
        const dupIdx = state.msgs[sid].findIndex(m =>
          !m.id && m.speaker === sp && m.content === ct && m.round === rn);
        const entry = { id: mid, speaker: sp, display_name: dn || '我', content: ct, round: rn,
                        tokens: 0, backend: 'user', backend_icon: bi || '',
                        backend_color: bc || '#F472B6', time: msg.data.time || timeNow(), mode: state.mode };
        if (dupIdx >= 0) {
          // 用带 id 的 server 版本替换本地 localOnly（无 id）那条，统一权威
          state.msgs[sid][dupIdx] = entry;
          if (state.sid === sid) {
            // 原地重渲染该条消息（如存在 DOM 节点）
            const localEl = document.getElementById('msg-local-run');
            if (localEl && sp === 'user') {
              localEl.id = 'msg-' + (mid || 'fallback-' + Date.now());
              const body = localEl.querySelector('.msg-content');
              if (body) body.innerHTML = renderMarkdown(ct);
              saveState();
              updateMetrics();
              break;
            }
          }
          saveState();
          break;
        }
        state.msgs[sid].push(entry);
        addMsgMeta(sid, 0);
        saveState();
        if (state.sid === sid) {
          const container = document.getElementById('messages');
          appendMsgToDOM(container, sp, ct, rn, 0, entry.time, dn, bi, bc, null, mid, state.mode);
          updateMetrics();
        }
        break;
      }

      case 'typing': {
        // 能力7：下一位发言者确定即推送"正在输入"
        state.typing[sid] = { speaker: msg.data.speaker, brand: msg.data.brand, icon: msg.data.icon };
        if (state.sid === sid) {
          showTyping(sid);
          // 2026-09-26 用户拍板：去掉状态条里的「xxx 正在发言」（与右下角
          // 「xxx 正在输入…」打字指示器重复），谁在发言只看打字指示器
        }
        // 2026-09-26 审查修复（P1-1）：typing 帧 = 新消息边界，重置上一轮的
        // 转交 pass 标记（否则同一位发言者的下一条消息 token 被整体吞掉）；
        // 气泡已被移除的场合一并清流状态，让下一条消息重建气泡
        const _stPass = state.streams[sid];
        if (_stPass && _stPass.pass) {
          _stPass.pass = false;
          if (_stPass.el && !_stPass.el.isConnected) state.streams[sid] = null;
        }
        break;
      }

      case 'token': {
        // token 级流式：打字机气泡（第一个 token 建气泡，后续追加）
        if (state.sid !== sid) break;
        // B6 修复：后端重试前推送的重置哨兵——清掉上一轮尝试的残缺气泡，
        // 避免两次尝试的 token 拼接成错乱文本
        if (msg.data.token === '\x00stream-reset\x00') {
          const st0 = state.streams[sid];
          if (st0 && st0.speaker === msg.data.speaker) {
            if (st0.el && st0.el.isConnected) st0.el.remove();
            state.streams[sid] = null;
          }
          break;
        }
        hideTyping(sid);
        const container = document.getElementById('messages');
        const key = msg.data.speaker;
        let st = state.streams[sid];
        if (!st || st.speaker !== key) {
          // 2026-09-26 加固：发言人切换时若旧气泡还没等到收尾帧（agent_message
          // 未到/被吞），剥掉它的流式光标——否则孤儿光标永久闪烁
          if (st && st.el && st.el.isConnected) st.el.classList.remove('streaming');
          const el = document.createElement('div');
          const rawColor = msg.data.color || '#888';
          const hex = /^#[0-9a-fA-F]{3,8}$/.test(rawColor) ? rawColor : '#888';
          el.className = 'msg streaming';
          el.innerHTML = `
            <div class="msg-avatar ${escapeHtml(key)}" style="background:${hex}22;color:${hex}" aria-hidden="true"></div>
            <div class="msg-body">
              <div class="msg-meta"><span class="msg-sender">${escapeHtml(stripEmojiB1(msg.data.brand || key))}</span><span class="msg-time">${timeNow()}</span></div>
              <div class="msg-content"></div>
            </div>`;
          const empty = container.querySelector('.empty-state');
          if (empty) empty.remove();
          container.appendChild(el);
          st = state.streams[sid] = { speaker: key, el, text: '' };
        }
        st.text += msg.data.token;
        // 修复（用户反馈"主持人【转交】消息条仍显示"）：
        // 后端 _on_message 回调虽拦截【转交】不推 agent_message 帧，但流式
        // token 已逐字推到前端并渲染了打字机气泡。这里在 token 累积时检测：
        // 一旦包含「【转交】」立即移除气泡（提示由 selection 帧的交接判定带出），后续 token 忽略
        if (!st.pass && st.text.includes('【转交】')) {
          if (st.el && st.el.isConnected) st.el.remove();
          st.pass = true;  // 标记为转交模式：后续 token 不再追加
          // 2026-09-26 审查修复（P1-1）：此处**不要** null 掉 state.streams——
          // 否则同一发言人（主持人）紧随的 token 会新建一个无 pass 标记的气泡，
          // 「if (st.pass) break」守卫成死代码，转交后残文永久残留。保留对象，
          // 由 typing 帧（新消息边界）重置（见 typing case）。
          // 2026-10-03 用户反馈：此处不再置转交标记——提示改由 selection 帧的
          // 「主持人成员」交接判定驱动（见 selection case），与标记是否出现无关
          break;
        }
        if (st.pass) break;  // 转交模式：忽略后续 token
        // V2 视觉重构：水墨晕染式渐显替代逐字硬闪。
        // inkAppend（common.js）给每个 token 套一层 inline span，透明度 + 墨晕平滑过渡，
        // 动画结束自动摊平为文本节点；不改变盒模型、不触发重排、不影响中文换行。
        // 保留 O(n) 增量语义（原每帧全量 textContent 重设为 O(n²)）。
        {
          const _body = st.el.querySelector('.msg-content');
          if (window.inkAppend) window.inkAppend(_body, msg.data.token);
          else if (_body) _body.appendChild(document.createTextNode(msg.data.token));
        }
        _afterAppend(container);
        break;
      }

      case 'selection': {
        // P1-4：选人决策实时可视化
        // U6：记录本轮各模型状态与轮次进度
        {
          const ms = state.modelStates[sid] || (state.modelStates[sid] = {});
          if (msg.data.brand && msg.data.selected !== '__end__') ms[msg.data.brand] = 'ok';
          const maxR = Math.max(2, parseInt((document.getElementById('stMaxRounds') || {}).value, 10) || 60);
          updateRunProgress(sid, msg.data.round || 0, maxR, ms);
          // 2026-09-26 用户拍板：不再显示「主持人审核中…」状态提示
        }
        if (!state.selections[sid]) state.selections[sid] = [];
        state.selections[sid].push(msg.data);
        if (state.selections[sid].length > 30) state.selections[sid].shift();
        // 主持人转交提示（2026-10-03 用户反馈改版：**一律显示**）
        // 旧口径靠主持人输出【转交】标记置 pendingPass —— 导致「主持人有实质
        // 发言后交接」「调派模式（提示词里根本没有【转交】约定）」永远不显示，
        // 用户实测「有时候显示有时候不显示」。新口径只看交接事实：上一次选人
        // 是主持人、这一次是成员 提示。三个模式行为一致。
        {
          const _prevSel = state.lastSelected[sid];
          const _curSel = msg.data.selected;
          if (_prevSel === 'moderator' && _curSel !== '__end__' && _curSel !== 'moderator'
              && state.sid === sid) {
            // 2026-09-26 第二轮复审（P2-8）：addSysMsg 用 textContent 渲染，
            // 此处 escapeHtml 造成双重转义（&/< 显示成 &amp;），去掉
            addSysMsg(`主持人转交到 @${msg.data.brand || _curSel}`);
          }
          state.lastSelected[sid] = _curSel;
        }
        if (state.sid === sid) renderSelections(sid);
        break;
      }

      case 'pass':
        // 主持人【转交】（消息不进消息流）——2026-10-03 起前端**无需**在此置标记：
        // 「主持人转交到 @X」由 selection 帧的「主持人成员」交接判定带出。
        // 保留本分支以显式消费该帧（协议可读性），不再有副作用。
        break;

      case 'task_update': {
        // 能力5：任务看板实时更新
        if (msg.data.tasks) {
          state.tasks[sid] = msg.data.tasks;
        } else if (msg.data.task && Array.isArray(state.tasks[sid])) {
          const idx = state.tasks[sid].findIndex(t => t.id === msg.data.task.id);
          if (idx >= 0) state.tasks[sid][idx] = msg.data.task;
          else state.tasks[sid].push(msg.data.task);
        }
        if (state.sid === sid) renderTaskBoard(sid);
        break;
      }

      case 'file_added': {
        // P0-3：文件上传成功（本会话）
        loadFiles(sid);
        break;
      }

      case 'file_removed': {
        if (Array.isArray(state.files[sid])) {
          state.files[sid] = state.files[sid].filter(f => f.id !== msg.data.file_id);
          if (state.sid === sid) renderFiles(sid);
        }
        break;
      }

      case 'session_renamed': {
        // P0-2：会话自动命名完成 刷新侧栏列表 + 顶部标题
        refreshSessions(true).then(() => {
          if (state.sid === sid) { updateHeader(); showToast(`会话已命名：${msg.data.name}`, 'info'); }
        });
        break;
      }

      case 'message_edited': {
        // P1-5：消息被人类修正 更新内存并原地重渲染该条
        // UX-4 修复：此前 loadMessages(sid) 全量重渲染并强制滚底，
        // 编辑历史消息后视口被甩到最底部、阅读位置丢失
        _applyMessageEdited(sid, msg.data.id, msg.data.content);
        break;
      }

      case 'message_skipped': {
        // 调派模式「未获点名，等待主持人调派」不展示（用户反馈）——
        // 清理该发言人的流式气泡（token 已推过，但不落库、不进消息流）
        const st0 = state.streams[sid];
        if (st0 && st0.speaker === msg.data.speaker) {
          if (st0.el && st0.el.isConnected) st0.el.remove();
          state.streams[sid] = null;
        }
        break;
      }

      case 'agent_error': {
        // P0-1：某模型调用失败（重试后仍失败），群聊继续
        hideTyping(sid);
        // U5/U6：失败要在状态行里说清楚，而不是只留一条 20 秒后消失的横幅
        {
          const ms = state.modelStates[sid] || (state.modelStates[sid] = {});
          if (msg.data.brand) ms[msg.data.brand] = 'fail';
          updateRunProgress(sid, null, null, ms);
          if (state.sid === sid) {
            setRunStatus('err', (msg.data.brand || '成员') + ' 调用失败，已跳过');
            loadAgentHealth(sid);   // N19：失败后立刻刷新健康度，标灰/角标即时可见
          }
        }
        // B6 修复：失败者的流式气泡是残缺文本，移除（最终占位消息不再下发）
        const errSt = state.streams[sid];
        if (errSt && errSt.speaker === msg.data.speaker) {
          if (errSt.el && errSt.el.isConnected) errSt.el.remove();
          state.streams[sid] = null;
        }
        if (state.sid === sid) {
          // U4：removed=true（连续失败 3 次移出本轮）的横幅常驻，事后可查
          // N4：带上 speaker，横幅上出「重试」按钮
          addErrorBanner(msg.data.message || `${msg.data.brand || msg.data.speaker} 暂时不可用，已跳过`,
                         !!msg.data.removed, msg.data.speaker || '');
        }
        break;
      }

      case 'agent_excluded': {
        // 2026-10-02 用户反馈：成员被用户踢出本场讨论（即时生效，不等重试）
        hideTyping(sid);
        const _kst = state.streams[sid];
        if (_kst && _kst.speaker === msg.data.speaker) {
          if (_kst.el && _kst.el.isConnected) _kst.el.remove();
          state.streams[sid] = null;
        }
        if (state.sid === sid) {
          addSysMsg(`${msg.data.brand || '成员'} 已被移出本场讨论`);
          loadAgentHealth(sid);
        }
        break;
      }

      case 'done': {
        state.running[sid] = false;
        // P0-C #4（2026-12-17）：错误收尾的 done 帧（服务端异常路径在 error 帧
        // 后补推，保证回放断流）——UI 与提醒已由 error 帧处理，这里只收口连接，
        // 防 error/done 双帧竞态弹出「讨论结束，共 0 轮」或完成通知。
        if (msg.data.ended_by === 'error') {
          try { es.close(); } catch (_e) {}
          delete state.es[sid];
          break;
        }
        // U5/U6：讨论结束 收起状态行，进度落到最终值
        if (state.sid === sid) resetRunStatus();
        updateRunProgress(sid, msg.data.rounds || 0,
                          Math.max(2, parseInt((document.getElementById('stMaxRounds') || {}).value, 10) || 60),
                          state.modelStates[sid] || {});
        delete state.modelStates[sid];
        state._forceIdle[sid] = true;  // 强制侧栏切 idle，防异步时序导致仍显示"运行中"
        state.paused[sid] = false;
        delete state.lastSelected[sid];  // 2026-10-03：run 结束清交接基准，下一轮首个 selection 不误报
        hideTyping(sid);
        // F1-2：done 收尾——保留流式半截文本，仅移除闪烁光标，再清流状态
        const doneSt = state.streams[sid];
        if (doneSt) {
          const el = doneSt.el;
          if (el && el.isConnected) el.classList.remove('streaming');
          state.streams[sid] = null;
        }
        // N1：提醒不受「当前是否在该会话」限制——用户切走才正是需要通知的场景。
        // 用户主动停止不提醒（人在场，且是自己按的）。
        const _userStopped = !!state.stopped[sid];
        if (!_userStopped) notifyRunEnd(classifyRunEnd(msg.data), msg.data);

        if (state.sid === sid) {
          if (msg.data.ended_by === 'cancelled') {
            // 说明为什么没有主持人总结（取消的会话按设计不总结）
            if (state.stopped[sid]) {
              addSysMsg('⏹ 讨论已手动终止，不生成总结。可在左侧选择其他会话继续，或重新发送任务。');
            } else {
              addSysMsg('⏱ 讨论因运行超时被系统终止，不生成总结。可重新发送任务继续。');
            }
          } else {
            addSysMsg(`【讨论结束，共 ${msg.data.rounds || 0} 轮】— ${msg.data.messages_count} 条消息，${(msg.data.total_tokens || 0).toLocaleString()} tokens`);
            // N1：有成员阵亡时说明清楚，避免用户误以为全员参与了本轮。
            // 2026-10-27：优先用 models_errored（本轮真实失败过的成员）——models_failed
            // 只含「连续 3 次失败被移出候选」者，全员失败但未达阈值时为空（真机实测
            // 假 Key 场景 4 次失败却提示正常完成）。
            const _ne = msg.data.models_errored || [];
            const _nf = msg.data.models_failed || [];
            if (_ne.length) {
              addSysMsg(`${_ne.length} 位成员本轮调用失败（已跳过），其余成员继续完成了讨论。`);
            } else if (_nf.length) {
              addSysMsg(`${_nf.length} 位成员本轮多次调用失败已被移出候选，其余成员继续完成了讨论。`);
            }
          }
          setRunningUI(false);
          renderTaskBoard(sid);
          // 2026-09-27 第四轮复审（P1-3）：待办抽取跑在 daemon 线程、必晚于
          // done 帧（其 agent_message 帧在 SSE 已关闭后到达）。
          // 2026-10-02 独立审查修复：固定 1.5s 重拉对「一次 LLM 调用（数秒）」而言
          // 几乎必扑空，消息实际仍要切会话/刷新才能看到。改为轮询「最后一条消息 id
          // 是否变化」——基准取 done 帧时刻的本地末条（抽取产物一落库即变化，抽取快
          // 于首轮轮询也不会漏判；不用 /todos 是因为它带上一轮残留记录，会误判）。
          if (CLIENT_DISPLAY['待办生成']) {
            const _arr0 = state.msgs[sid] || [];
            const _baseId = _arr0.length ? (_arr0[_arr0.length - 1].id || '') : '';
            let _todoTries = 0;
            const _pollTodoMsg = async () => {
              if (state.sid !== sid) return;      // 已切走：不打扰
              _todoTries += 1;
              try {
                const d = await api(`/api/sessions/${sid}/messages?limit=1`);
                const cur = (d.messages && d.messages[0] && d.messages[0].id) || '';
                if (cur && cur !== _baseId) { loadMessages(sid); return; }
              } catch (e) { /* 单次失败继续重试 */ }
              if (_todoTries < 6) setTimeout(_pollTodoMsg, 2500);
            };
            setTimeout(_pollTodoMsg, 2000);
          }
        }
        updateHeader();
        refreshSessions(true);
        updateMetrics();
        es.close();
        delete state.es[sid];
        // 修复（会话结束后聊天框显示重复用户消息）：
        // done 帧到达时本地 localOnly 锚点（无 id）仍在 state.msgs[sid] 末尾，
        // 若用户继续在该会话输入新消息会再 push 一条 localOnly，导致聊天框
        // 渲染两条 user 气泡（看起来像"用户又重新发送了一次消息"）。
        // 不在此处调 loadMessages（会强制滚到底部打断用户查看历史），
        // 改为在下次 _doSendMessage 时清理旧 localOnly（见 send 流程）
        break;
      }

      case 'error': {
        state.running[sid] = false;
        state._forceIdle[sid] = true;  // 同 done：强制侧栏切 idle
        // 2026-09-26 第二轮复审（P2-6）：与 done 对齐复位交接基准——
        // 否则下一轮首个 selection 会误报「主持人转交到 @X」（2026-10-03：改 lastSelected）
        delete state.lastSelected[sid];
        hideTyping(sid);
        // F1-2：error 同样清理流式气泡——保留半截文本，去掉闪烁光标
        const errSt = state.streams[sid];
        if (errSt) {
          const el = errSt.el;
          if (el && el.isConnected) el.classList.remove('streaming');
          state.streams[sid] = null;
        }
        // 2026-11-29（WEB-4 修复）：error 帧此前不清 modelStates（done 帧清），
        // 导致异常收尾的会话进度点阵数据永久驻留。
        delete state.modelStates[sid];
        // 第十轮 UX 修复（甲-1）：启动即失败（如「没有可用模型」）时用户消息从未落库、
        // 本地只剩一个无 id 的开场锚点——把原文退回输入框并清理空气泡，别让字被吞掉。
        // 仅当锚点仍在消息末尾（其后无任何产出）时触发；运行中途失败不受影响。
        if (state.sid === sid) {
          const _arr = state.msgs[sid] || [];
          const _last = _arr[_arr.length - 1];
          if (_last && _last.localOnly && !_last.id && _last.speaker === 'user') {
            const _inp = document.getElementById('msgInput');
            if (_inp && !_inp.value.trim()) { _inp.value = _last.content || ''; _inp.focus(); }
            _arr.pop();
            const _node = document.getElementById('msg-local-run');
            if (_node) _node.remove();
            saveState();
          }
        }
        if (state.sid === sid) {
          addSysMsg(`错误: ${msg.data.message}`, true);
          setRunningUI(false);
        }
        showAlert('error', `会话错误: ${(msg.data.message || '').slice(0, 80)}`);
        updateHeader();
        refreshSessions(true);
        es.close();
        delete state.es[sid];
        break;
      }

      case 'resync':
        // 审计修复#7：断线期间消息超过服务端缓冲窗口 全量回放重建
        state.streams[sid] = null;
        if (state.sid === sid) loadMessages(sid);
        break;
    }
  };

  es.onerror = () => {
    // 忽略已被替换的旧连接事件
    if (state.es[sid] !== es) return;
    // EventSource 原生自动重连（自动携带 Last-Event-ID，服务端据此回放缓冲帧，消息不丢）
    state.sseRetries[sid] = (state.sseRetries[sid] || 0) + 1;
    if (state.running[sid] && state.sid === sid) {
      showTyping(sid, '连接中断，自动重连中…');
    }
    if (state.sseRetries[sid] > 30) {
      // 审计修复#22 + UX 修复（用户审查）：长时间连不上（约90秒）时关闭并清理
      // 死 EventSource——否则它阻断后续 connectSSE，且 state.es 残留导致状态错乱。
      // 此前上限仅对运行中会话生效；空闲会话会每 ~3s 永久重试，积累无效请求。
      // 清理后：切回会话（运行中）或开启新一轮时自动重建连接
      try { es.close(); } catch (err) {}
      delete state.es[sid];
      if (state.running[sid]) {
        state.running[sid] = false;
        updateHeader();
        refreshSessions(true);
        // 审计#36：重连失败必须让用户知情，避免误以为还在运行
        if (state.sid === sid) {
          setRunningUI(false);
          showToast('实时连接已断开，请刷新页面恢复', 'error');
        }
      }
    }
  };
}

// ══════════════════════════════════════════
// STATS & METRICS
// ══════════════════════════════════════════
function resetMsgMeta(sid) {
  const msgs = state.msgs[sid] || [];
  state.msgsMeta[sid] = {
    tokens: msgs.reduce((sum, m) => sum + (m.tokens || 0), 0),
    count: msgs.length,
  };
}
function addMsgMeta(sid, tokens) {
  if (!state.msgsMeta[sid]) resetMsgMeta(sid);
  state.msgsMeta[sid].tokens += (tokens || 0);
  state.msgsMeta[sid].count += 1;
}
async function updateMetrics() {
  if (!state.sid) return;
  try {
    if (!state.msgsMeta[state.sid]) resetMsgMeta(state.sid);
    const meta = state.msgsMeta[state.sid];
    document.getElementById('metricTokens').textContent = meta.tokens.toLocaleString();
    document.getElementById('metricMsgs').textContent = meta.count;
  } catch (e) { /* silent */ }
}

// ══════════════════════════════════════════
// HEADER & AGENT CHIPS
// ══════════════════════════════════════════
function updateHeader() {
  const sid = state.sid;
  // 会话名与左侧会话列表一致（来自服务端 sessions 表）
  const name = sid ? (state.sessionNames[sid] || `会话 ${sid.slice(0, 8)}`) : '';
  document.getElementById('chatTitle').textContent = sid ? name : '选择一个会话开始';
  document.getElementById('chatId').textContent = sid ? `ID:${sid.slice(0, 12)}` : '';
}

let modelLoadFailed = false;  // R3：身份接口失败状态（渲染失败提示 + 重试按钮）
let modelLoaded = false;      // 身份接口已加载完成（区分「加载中」与「已加载但为空」）
async function loadModelIdentities() {
  modelLoadFailed = false;
  try {
    const data = await api('/api/model-identities');
    MODEL_IDS = data.identities || {};
    // 审计#40：模型列表动态化——清理 localStorage 中已不存在的后端
    state.activeModels = state.activeModels.filter(b => MODEL_IDS[b]);
    if (!state.activeModels.length) {
      state.activeModels = Object.keys(MODEL_IDS).filter(b => b !== 'moderator');
    }
    if (!state.activeModels.includes(state.moderator)) state.moderator = _moderatorFallback();
  } catch(e) {
    // R3：失败状态明确提示，不再永远显示「加载中...」
    modelLoadFailed = true;
    showToast('模型配置加载失败，请检查服务后重试', 'error');
  }
  modelLoaded = true;  // 无论成败，加载已完成
  renderModelCheckList();
  saveState();
}

// 审计#40：从 /api/model-identities 动态获取后端列表（moderator 为角色名，非模型）
function knownBackends() {
  return Object.keys(MODEL_IDS).filter(b => b !== 'moderator');
}

// ══ 批次六：Skill（会话级勾选 + 调用可视化 + 上传入口）══
// 生命周期与用户确认的口径一致：name+description 常驻成员上下文，正文按需（调用后下一轮）。
// 勾选改动在**下一轮讨论**生效（服务端在开场时读取本会话的启用集合）。
function attachSkillBadges(mid, names) {
  const el = mid ? document.getElementById('msg-' + mid) : null;
  const meta = el ? el.querySelector('.msg-meta') : null;
  if (!meta || !names || !names.length) return;
  names.forEach(n => {
    const b = document.createElement('span');
    b.className = 'skill-badge';
    b.textContent = `${n}`;
    b.title = '这条发言调用了该技能（正文已注入它的本轮上下文）';
    meta.appendChild(b);
  });
}

async function loadSkills() {
  try {
    const data = await api('/api/skills');
    state.allSkills = data.skills || [];
    state.skillUploadEnabled = !!data.upload_enabled;
  } catch (e) { state.allSkills = []; }
  renderSkillCheckList();
}

async function loadSessionSkills(sid) {
  // 2026-10-27：未勾选 session_skills 的副本不该请求该端点——此前每次切会话都
  // 打一发 404（真机 pkg-13-5 实测，功能被裁剪但前端仍无条件拉取）。
  if (!featOn('session_skills')) { state.sessionSkills = []; renderSkillCheckList(); return; }
  if (!sid) { state.sessionSkills = []; renderSkillCheckList(); return; }
  try {
    const data = await api(`/api/sessions/${sid}/skills`);
    // P2-8（2026-12-17）：快速切换守卫——A 的慢响应不得覆盖 B 的勾选列表
    // （此前无此守卫，且会把 A 的集合 PUT 到 B，写错 B 的 Skill 配置）
    if (state.sid !== sid) return;
    state.sessionSkills = (data.skills || []).map(s => s.id);
  } catch (e) {
    if (state.sid !== sid) return;
    state.sessionSkills = [];
  }
  renderSkillCheckList();
}

function renderSkillCheckList() {
  const card = document.getElementById('skillCard');
  if (!card) return;
  // 2026-10-04：补功能门——清单勾选属 session_skills、上传入口属 skill_authoring，
  // 此前只查「有没有内容」，被裁剪的副本仍会亮出点击即 404 的入口
  const canPick = featOn('session_skills');
  const canUpload = state.skillUploadEnabled && featOn('skill_authoring');
  const list = canPick ? (state.allSkills || []) : [];
  // 一个技能都没有且上传入口关着 整张卡不出现（不给用户看空壳）
  const show = list.length > 0 || canUpload;
  card.style.display = show ? '' : 'none';
  if (!show) return;
  const el = document.getElementById('skillCheckList');
  if (el) {
    el.innerHTML = list.length ? list.map(s => {
      const on = (state.sessionSkills || []).includes(s.id);
      const warn = s.fitness !== 'ok'
        ? `<span class="skill-warn" title="${escapeHtml(s.fitness_note || '')}">${s.fitness === 'unsuitable' ? '' : 'ℹ'}</span>` : '';
      const running = !!state.running[state.sid];
      return `<div class="skill-row">
        <label class="skill-toggle" title="${escapeHtml(s.description || '')}">
          <input type="checkbox" class="skill-toggle-input" data-skill-id="${escapeHtml(s.id)}" ${on ? 'checked' : ''} ${running ? 'disabled' : ''}>
          <span class="skill-name">${escapeHtml(s.name)}</span>${warn}
        </label>
        <span class="skill-desc">${escapeHtml(s.description || '')}</span>
      </div>`;
    }).join('') : '<div class="skill-hint">还没有可用的技能</div>';
  }
  const row = document.getElementById('skillUploadRow');
  if (row) row.style.display = (canUpload && !state.running[state.sid]) ? '' : 'none';
}

async function toggleSessionSkill(skillId) {
  if (!state.sid) {
    showToast('先选择或新建一个会话', 'info');
    // 2026-09-27 第四轮复审（P3-8）：无会话时勾选框已被浏览器先行勾上，
    // 必须回滚重绘，否则观感是「设置存不住」
    renderSkillCheckList();
    return;
  }
  const cur = new Set(state.sessionSkills || []);
  if (cur.has(skillId)) cur.delete(skillId); else cur.add(skillId);
  try {
    const data = await api(`/api/sessions/${state.sid}/skills`, {
      method: 'PUT', body: JSON.stringify({ skill_ids: [...cur] }),
    });
    state.sessionSkills = (data.skills || []).map(s => s.id);
    renderSkillCheckList();
    showToast(data.count ? `已启用 ${data.count} 个技能（下一轮讨论生效）` : '已取消全部技能', 'success');
  } catch (e) {
    showToast('技能设置失败: ' + e.message, 'error');
    renderSkillCheckList();
  }
}

// 2026-10-03 用户需求：上传 = 选择文件 + 自定义名字两步走（此前选中即落库，
// 名字只能由文件内容决定）。选中文件先读文本预填名称/描述，确认后带覆盖值导入。
let _skillUploadFile = null;

async function uploadSkillFile(input) {
  const f = input.files && input.files[0];
  if (!f) return;
  _skillUploadFile = f;
  // 预填：frontmatter name/description 优先，其次一级标题，再次文件名
  let name = f.name.replace(/\.(md|markdown|txt)$/i, '');
  let desc = '';
  try {
    const text = await f.text();
    const fm = text.match(/^---\s*\r?\n([\s\S]*?)\r?\n---/);
    const meta = fm ? fm[1] : '';
    const nm = meta.match(/^\s*name:\s*(.+)$/m);
    if (nm) name = nm[1].trim().replace(/^["']|["']$/g, '');
    else {
      const h1 = text.match(/^#\s+(.+)$/m);
      if (h1) name = h1[1].trim();
    }
    const dm = meta.match(/^\s*description:\s*(.+)$/m);
    if (dm) desc = dm[1].trim().replace(/^["']|["']$/g, '');
  } catch (e) { /* 读取失败保持文件名兜底 */ }
  document.getElementById('skillUploadName').value = name.slice(0, 40);
  document.getElementById('skillUploadDesc').value = desc.slice(0, 200);
  document.getElementById('skillUploadFileName').textContent =
    `已选择：${f.name}（${(f.size / 1024).toFixed(1)} KB）`;
  document.getElementById('skillUploadModal').classList.add('open');
  document.getElementById('skillUploadName').focus();
  input.value = '';   // 复位：允许重复选择同一个文件
}

function closeSkillUploadModal() {
  document.getElementById('skillUploadModal').classList.remove('open');
  _skillUploadFile = null;
}

async function confirmSkillUpload() {
  const f = _skillUploadFile;
  if (!f) { showToast('请先选择 SKILL.md 文件', 'info'); return; }
  const name = document.getElementById('skillUploadName').value.trim();
  if (!name) { showToast('请填写技能名称', 'info'); return; }
  const btn = document.getElementById('skillUploadConfirm');
  btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append('file', f);
    fd.append('name', name);
    fd.append('description', document.getElementById('skillUploadDesc').value.trim());
    // 客户端上传走运行期开关（不是令牌）：开关关着时入口根本不渲染，
    // 服务端还会再拦一道（403），两层一致
    // C-3（2026-10-04 审查）：带来源标识头——服务端公开上传路径据此拒 CSRF
    const r = await fetch('/api/skills/import', {
      method: 'POST', body: fd, headers: { 'X-Requested-With': 'XMLHttpRequest' } });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || '导入失败');
    const s = data.skill || {};
    closeSkillUploadModal();
    showToast(`已导入「${s.name}」${s.fitness !== 'ok' ? '（' + (s.fitness_note || '') + '）' : ''}`,
              s.fitness === 'unsuitable' ? 'info' : 'success');
    await loadSkills();
    state.sessionSkills = state.sessionSkills || [];
  } catch (e) {
    showToast('导入失败: ' + e.message, 'error');
  } finally {
    btn.disabled = false;
  }
}
document.getElementById('skillUploadConfirm')?.addEventListener('click', confirmSkillUpload);
document.getElementById('skillUploadModal')?.addEventListener('click', function(e) {
  if (e.target === this) closeSkillUploadModal();
});

// ══ N23：讨论结论 任务看板 ══
// 只抽取、不自动落库：总结是自然语言，抽取难免偏差，误建任务会污染看板。
// 流程 = 抽取候选 勾选确认 逐条 POST /tasks。
let _extractCandidates = [];
// 抽取态：idle / loading / ready / none —— 按钮此前**始终可点**，抽取失败或抽到 0 条时
// 点下去只回一句误导性的「没有勾选任何任务」（用户真实场景是「这个会话没有主持人总结」）。
let _extractState = 'idle';
let _extractReason = '';
let _todoSid = '';   // 这次导出属于哪个会话（用于标记 status=created）

function _setExtractButton() {
  const btn = document.getElementById('extractTasksSave');
  if (!btn) return;
  if (_extractState === 'loading') {
    btn.disabled = true; btn.textContent = '抽取中…'; btn.title = '正在用主持人模型读总结';
    return;
  }
  if (_extractState === 'ready') {
    const n = document.querySelectorAll('#extractTasksBody input[data-cand]:checked').length;
    btn.disabled = n === 0;
    btn.textContent = `创建勾选的任务（${n}）`;
    btn.title = n ? '' : '至少勾选一条';
    return;
  }
  if (_extractState === 'none') {
    btn.disabled = true; btn.textContent = '无可创建的任务'; btn.title = _extractReason;
    return;
  }
  btn.disabled = true; btn.textContent = '创建勾选的任务'; btn.title = '';
}

/** 渲染候选清单（勾选框 + 优先级 + 负责人）—— 弹窗由主持人消息上的按钮唤起 */
function _renderExtractCandidates() {
  const body = document.getElementById('extractTasksBody');
  body.innerHTML = `
    <div style="margin-bottom:8px;color:var(--ink-3)">本次讨论识别到 ${_extractCandidates.length} 条待办，勾选后才会加入看板：</div>
    ${_extractCandidates.map((t, i) => `
      <label style="display:flex;gap:8px;align-items:flex-start;padding:7px 6px;border-bottom:1px solid var(--line);cursor:pointer">
        <input type="checkbox" data-cand="${i}" checked style="width:auto;margin-top:3px">
        <span style="flex:1">
          <span style="font-weight:600">${escapeHtml(t.title)}</span>
          <span class="task-pill pill-${t.priority === 'high' ? 'high' : (t.priority === 'low' ? 'low' : 'medium')}"
                style="margin-left:6px">${t.priority === 'high' ? '高' : (t.priority === 'low' ? '低' : '中')}</span>
          ${t.assignee ? `<span style="margin-left:6px;color:var(--ink-3)">@${escapeHtml(t.assignee)}</span>` : ''}
          ${t.description ? `<div style="color:var(--ink-3);font-size:11px;margin-top:2px">${escapeHtml(t.description)}</div>` : ''}
        </span>
      </label>`).join('')}`;
  // 勾选变化 按钮上的计数同步（此前不问不响，用户不知道勾了几条）
  body.querySelectorAll('input[data-cand]').forEach(cb => {
    cb.addEventListener('change', _setExtractButton);
  });
}

/** 打开确认弹窗（候选来自讨论结束时服务端自动抽取的结果） */
function openTodoModal(sid, tasks) {
  _todoSid = sid;
  _extractCandidates = tasks || [];
  _extractState = _extractCandidates.length ? 'ready' : 'none';
  _extractReason = '没有待办候选';
  document.getElementById('extractTasksTitle').textContent = '导出待办任务';
  if (_extractState === 'ready') _renderExtractCandidates();
  else document.getElementById('extractTasksBody').innerHTML =
    '<span style="color:var(--ink-3)">没有待办候选</span>';
  document.getElementById('extractTasksModal').classList.add('open');
  _setExtractButton();
}

/** 主持人「待办」消息上的导出按钮：候选从服务端读（刷新/重启后仍可用） */
function renderTodoButton(el, sid) {
  const bodyEl = el.querySelector('.msg-body');
  if (!bodyEl) return;
  const wrap = document.createElement('div');
  wrap.className = 'todo-actions';
  wrap.innerHTML = '<button type="button" class="todo-export" disabled>待办任务加载中…</button>';
  bodyEl.appendChild(wrap);
  const btn = wrap.querySelector('.todo-export');
  const paint = (tasks, status) => {
    if (!tasks.length) { wrap.remove(); return; }   // 没有候选就什么都不显示
    if (status === 'created') {
      btn.disabled = true;
      btn.classList.add('done');
      btn.textContent = `已导出 ${tasks.length} 条待办`;
      return;
    }
    btn.disabled = false;
    btn.textContent = `导出待办任务（${tasks.length} 条）`;
    btn.addEventListener('click', () => openTodoModal(sid, tasks));
  };
  api(`/api/sessions/${sid}/todos`).then(d => {
    paint(d.tasks || [], d.status || 'none');
  }).catch(() => wrap.remove());
}
function closeExtractTasks() {
  document.getElementById('extractTasksModal').classList.remove('open');
  _extractCandidates = [];
  _extractState = 'idle';
  _todoSid = '';
  _setExtractButton();
}

async function saveExtractedTasks() {
  const picked = [...document.querySelectorAll('#extractTasksBody input[data-cand]:checked')]
    .map(cb => _extractCandidates[Number(cb.dataset.cand)])
    .filter(Boolean);
  if (!picked.length) {
    showToast(_extractReason || '没有勾选任何任务（勾选后按钮上会显示条数）', 'info');
    return;
  }
  const btn = document.getElementById('extractTasksSave');
  btn.disabled = true;
  let ok = 0;
  try {
    for (const t of picked) {
      try {
        await api(`/api/sessions/${state.sid}/tasks`, {
          method: 'POST',
          body: JSON.stringify({ title: t.title, description: t.description,
                                 assignee: t.assignee, priority: t.priority }),
        });
        ok++;
      } catch (e) { /* 单条失败继续，最后汇总 */ }
    }
    showToast(`已创建 ${ok}/${picked.length} 条任务${ok < picked.length ? '（部分失败）' : ''}`,
              ok ? 'success' : 'error');
    if (ok) {
      // 标记已导出：主持人那条消息上的按钮变成「已导出」，避免重复建任务
      const sid = _todoSid || state.sid;
      try { await api(`/api/sessions/${sid}/todos/created`, { method: 'POST' }); } catch (e) {}
      document.querySelectorAll('.todo-export:not(.done)').forEach(b => {
        b.disabled = true; b.classList.add('done');
        b.textContent = b.textContent.replace('导出待办任务', '已导出');
      });
    }
    closeExtractTasks();
    loadTasks(state.sid);
  } finally { btn.disabled = false; }
}

// 2026-11-10：会话分支功能已按用户要求整体移除（原 N21 forkSession 调用 /api/sessions/{sid}/fork）。
// 后端接口未改动，前端不再渲染入口、不再绑定事件、不再调用函数。

// ══ N24：发起讨论时注入知识库上下文 ══
// 知识库与群聊此前完全孤立（engine/ 不 import knowledge）。这里由前端选一条已生成
// 的总结，发送前 POST 进会话的「预置上下文」，grouprun 开场时一次性拼进开场消息。
// 2026-10-03 用户需求：选择器内新增「管理」模式——多选已生成条目，删除 / 导出。
let kbPickerList = [];     // 最近一次拉取的清单（管理模式选中项按 key 索引）
let kbManageMode = false;  // 管理模式开关（关面板不重置，方便连续操作）
let kbManageSel = new Set();

async function toggleKbPicker() {
  const p = document.getElementById('kbPicker');
  if (!p) return;
  if (p.style.display !== 'none') { p.style.display = 'none'; return; }
  p.style.display = 'flex';
  await renderKbPicker();
}

async function renderKbPicker() {
  const p = document.getElementById('kbPicker');
  if (!p) return;
  p.innerHTML = '<div class="kb-row kb-row-muted">加载中…</div>';
  try {
    const data = await api('/api/knowledge/summaries?limit=50');
    kbPickerList = data.summaries || [];
    if (!kbPickerList.length) {
      kbManageMode = false;
      kbManageSel.clear();
      p.innerHTML = '<div class="kb-row kb-row-muted">还没有已生成的知识库总结 —— 去「知识库」页勾选会话生成一条</div>';
      return;
    }
    // 清单刷新后清理已不存在的选中项（如上一个标签页删掉的条目）
    kbManageSel = new Set([...kbManageSel].filter(k => kbPickerList.some(s => s.session_id === k)));
    const rows = kbPickerList.map(s => {
      const meta = `${((s.summary || '').length / 1000).toFixed(1)}k 字`;
      return kbManageMode ? `
      <label class="kb-row kb-row-manage">
        <input type="checkbox" class="kb-check" data-kbkey="${escapeHtml(s.session_id)}" ${kbManageSel.has(s.session_id) ? 'checked' : ''}>
        <span class="kb-title">${escapeHtml(s.title || '知识库总结')}</span>
        <span class="kb-meta">${meta}</span>
      </label>` : `
      <button type="button" class="kb-row" data-kb="${escapeHtml(s.session_id)}">
        <span class="kb-title">${escapeHtml(s.title || '知识库总结')}</span>
        <span class="kb-meta">${meta}</span>
      </button>`;
    }).join('');
    // 导出按钮跟随双门控：功能清单 kb_export（打包裁剪）+ 后台「知识库导出」运行期开关
    // （2026-10-04 补：此前只查运行期开关，裁剪后的副本仍会亮出点击即 404 的入口）
    const expOk = featOn('kb_export')
      && ((typeof CLIENT_DISPLAY === 'undefined') || CLIENT_DISPLAY['知识库导出'] !== false);
    p.innerHTML = rows + `
      <div class="kb-row kb-foot">
        <button type="button" class="kb-mini" id="kbManageToggle">${kbManageMode ? '返回选择' : '管理'}</button>
        ${kbManageMode ? `
          <span class="kb-sel-count" id="kbSelCount">已选 ${kbManageSel.size} 条</span>
          ${expOk ? `
            <select id="kbExpFmt" class="kb-mini" aria-label="导出格式">
              <option value="docx">Word</option><option value="md">Markdown</option>
            </select>
            <button type="button" class="kb-mini" id="kbExpBtn">导出</button>` : ''}
          <button type="button" class="kb-mini kb-danger" id="kbDelBtn">删除</button>` : ''}
      </div>`;
    if (kbManageMode) {
      p.querySelectorAll('input.kb-check').forEach(cb => cb.addEventListener('change', () => {
        if (cb.checked) kbManageSel.add(cb.dataset.kbkey);
        else kbManageSel.delete(cb.dataset.kbkey);
        const c = document.getElementById('kbSelCount');
        if (c) c.textContent = `已选 ${kbManageSel.size} 条`;
      }));
      const del = document.getElementById('kbDelBtn');
      if (del) del.addEventListener('click', kbDeleteSelected);
      const exp = document.getElementById('kbExpBtn');
      if (exp) exp.addEventListener('click', kbExportSelected);
    } else {
      p.querySelectorAll('[data-kb]').forEach(btn => {
        btn.addEventListener('click', () => selectKbSummary(btn.dataset.kb, kbPickerList));
      });
    }
    const mt = document.getElementById('kbManageToggle');
    if (mt) mt.addEventListener('click', () => { kbManageMode = !kbManageMode; renderKbPicker(); });
  } catch (e) {
    p.innerHTML = `<div class="kb-row kb-row-muted">加载失败：${escapeHtml(e.message)}</div>`;
  }
}

// 删除所选：二次确认；被删条目若正被选作开场上下文则一并清掉
async function kbDeleteSelected() {
  const keys = [...kbManageSel];
  if (!keys.length) { showToast('请先勾选要删除的知识库条目', 'info'); return; }
  if (!confirm(`确定删除所选 ${keys.length} 条知识库总结？删除后不可恢复（需要时可在「知识库」页重新生成）。`)) return;
  try {
    const r = await api('/api/knowledge/summaries', {
      method: 'DELETE', body: JSON.stringify({ keys }),
    });
    if (state.kbRef && keys.includes(state.kbRef.key)) clearKbRef();
    kbManageSel.clear();
    showToast(`已删除 ${r.count || keys.length} 条知识库总结`, 'success');
    await renderKbPicker();
  } catch (e) {
    showToast('删除失败: ' + e.message, 'error');
  }
}

// 导出所选：直接 fetch（响应是文件流）；多条目合并导出为一份文件
async function kbExportSelected() {
  const keys = [...kbManageSel];
  if (!keys.length) { showToast('请先勾选要导出的知识库条目', 'info'); return; }
  const fmtEl = document.getElementById('kbExpFmt');
  const fmt = (fmtEl && fmtEl.value) || 'docx';
  try {
    const token = sessionStorage.getItem('admin_token') || '';
    const res = await fetch(`/api/knowledge/export?fmt=${fmt}&keys=${encodeURIComponent(keys.join(','))}`,
      token ? { headers: { 'X-Admin-Token': token } } : undefined);
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail || `HTTP ${res.status}`);
    }
    const blob = await res.blob();
    const cd = res.headers.get('Content-Disposition') || '';
    const m = /filename\*=UTF-8''([^;]+)/i.exec(cd);
    const filename = m ? decodeURIComponent(m[1]) : `知识库总结.${fmt}`;
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`已导出 ${filename}`, 'success');
  } catch (e) {
    showToast('导出失败: ' + e.message, 'error');
  }
}

function selectKbSummary(key, list) {
  const s = (list || []).find(x => x.session_id === key);
  if (!s) return;
  state.kbRef = { key, title: s.title || '知识库总结', summary: s.summary || '' };
  document.getElementById('kbPicker').style.display = 'none';
  renderKbChip();
  showToast(`已选「${state.kbRef.title}」，发送时作为开场背景注入`, 'success');
}

function renderKbChip() {
  const chip = document.getElementById('kbChip');
  if (!chip) return;
  const r = state.kbRef;
  chip.style.display = r ? 'flex' : 'none';
  if (r) {
    const t = document.getElementById('kbChipText');
    if (t) t.textContent = `基于知识库总结：${r.title}`;
  }
}

function clearKbRef() {
  state.kbRef = null;
  renderKbChip();
}

// D1：与服务端 chat_engine.speaker_alias 同算法——SHA-1(`${sid}:${name}`) 前 8 位。
// agent-health 的 backend 字段现在下发的是这个稳定键（不再泄露 backend 真名），
// 前端用 sid+本地 backend 复算反查。localhost 属 secure context，crypto.subtle 可用。
async function speakerAlias(sid, name) {
  if (!name) return '';
  const buf = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(`${sid}:${name}`));
  return 's_' + Array.from(new Uint8Array(buf).slice(0, 4)).map(b => b.toString(16).padStart(2, '0')).join('');
}

// N19：拉本会话的成员健康度（喂给「参与模型」卡的标灰/角标）。
// 后端按 (agent_name, session_id) 存，且开启落库匿名后 agent_name 是显示名——
// 接口下发的是 speaker_alias 稳定键（D1），这里复算 aliasbackend 反查建索引，显示名作兜底。
async function loadAgentHealth(sid) {
  if (!sid) return;
  try {
    const data = await api(`/api/sessions/${sid}/agent-health`);
    const aliasToBackend = {};
    for (const b of knownBackends()) {
      aliasToBackend[await speakerAlias(sid, b)] = b;
    }
    const map = {};
    (data.health || []).forEach(h => {
      const b = aliasToBackend[h.backend] || '';
      if (b) map[b] = h;
      if (h.agent && !map[h.agent]) map[h.agent] = h;
    });
    state.agentHealth[sid] = map;
    if (state.sid === sid) renderModelCheckList();
  } catch (e) { /* 健康度是增强信息，拉不到不影响主流程 */ }
}

function renderModelCheckList() {
  const allBackends = knownBackends();
  // 右侧面板模型开关行
  const listEl = document.getElementById('modelCheckList');
  if (listEl) {
    if (!allBackends.length) {
      // 空态三分支：加载失败（重试）/ 加载中 / 已加载但无模型（引导去配置）
      listEl.innerHTML = modelLoadFailed
        ? '<div style="color:var(--err);font-size:11px;padding:4px 0">模型配置加载失败' +
          '<button class="model-retry-btn" style="margin-top:6px;display:block;height:24px;padding:0 10px;font-size:11px;background:var(--surface);border:1px solid var(--line);border-radius:6px;color:var(--accent);cursor:pointer;font-family:var(--font-body)">重试</button></div>'
        : (modelLoaded
            ? '<div style="color:var(--text-muted);font-size:11px">暂无已配置模型，请到「后台管理 → 模型管理」添加模型</div>'
            : '<div style="color:var(--text-muted);font-size:11px">加载中...</div>');
    } else {
      listEl.innerHTML = allBackends.map(b => {
        const info = MODEL_IDS[b] || {brand:b, icon:'', color:'#888', specialty:''};
        const active = state.activeModels.includes(b);
        const disabled = active && state.activeModels.length <= 1;
        const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(info.color||'') ? info.color : '#888';
        // N19：模型健康前置提示 —— 连续失败 ≥2 次的成员标灰 + 角标，
        // 直接回答历史上最高频的困惑「为什么没人回答」
        const h = (state.agentHealth[state.sid] || {})[b];
        const bad = h && h.failures >= 2;
        const warn = bad
          ? `<span class="m-warn" title="最近 ${h.failures} 次调用失败（超时 ${h.timeout_count}/错误 ${h.error_count}），可能失声"
                   aria-label="健康告警">!</span>` : '';
        return `<div class="model-row${bad ? ' unhealthy' : ''}" style="--mcolor:${safeColor}">
          <span class="m-icon" aria-hidden="true">${escapeHtml(info.icon||'')}</span>
          <span class="m-name">${escapeHtml(info.brand||b)}</span>
          ${warn}
          <span class="m-spec" title="${escapeHtml(info.specialty||'')}">${escapeHtml((info.specialty||'').slice(0,20))}</span>
          <label class="toggle-switch" style="--mcolor:${safeColor}" role="switch" aria-checked="${active?'true':'false'}" aria-label="切换 ${escapeHtml(info.brand||b)} 参与状态">
            <input type="checkbox" class="model-toggle-input" data-model="${escapeHtml(b)}" ${active?'checked':''} ${disabled?'disabled':''}>
            <span class="toggle-slider"></span>
          </label>
        </div>`;
      }).join('');
    }
  }
  // 主持人下拉：按模式换标签
  const modBlock = document.getElementById('moderatorBlock');
  // P3（2026-12-17）：必须同受 moderator_select 门控——此前无条件 display=''，
  // 而本函数被 setMode/toggleModel/loadAgentHealth/INIT 反复调用，裁剪掉该
  // 功能键后切换模型开关即让下拉重新出现（发布门禁 P3）
  if (modBlock) modBlock.style.display = featOn('moderator_select') ? '' : 'none';
  const modLabel = document.getElementById('moderatorLabel');
  if (modLabel) {
    modLabel.textContent = state.mode === 'dispatch'
      ? '选择主持人（负责任务分解与成本路由）'
      : '选择主持人';
  }
  const sel = document.getElementById('moderatorSelect');
  if (sel) {
    const active = allBackends.filter(b => state.activeModels.includes(b));
    const fallback = _moderatorFallback(active);
    const current = state.moderator && active.includes(state.moderator)
      ? state.moderator : fallback;
    sel.innerHTML = active.map(b => {
      const info = MODEL_IDS[b] || {brand:b, icon:''};
      return `<option value="${escapeHtml(b)}" ${b===current?'selected':''}>${escapeHtml(info.icon||'')} ${escapeHtml(info.brand||b)} 主持</option>`;
    }).join('');
    state.moderator = sel.value || current || fallback;
    if (!sel._bound) { sel.addEventListener('change', function(){ state.moderator = this.value; saveState(); }); sel._bound = true; }
  }
}

// P1-6：双模式切换（自由讨论/任务调派）
function setMode(mode, silent = false) {
  if (!MODES.includes(mode)) mode = 'normal';  // 审计#34：非法模式兜底为自由讨论
  state.mode = mode;
  document.querySelectorAll('#modeSwitch .mode-opt').forEach(el => {
    const active = el.dataset.mode === mode;
    el.classList.toggle('active', active);
    el.setAttribute('aria-selected', String(active));
  });
  // 绑定模式按钮点击事件（首次运行时由 INIT 触发）
  if (!setMode._bound) {
    setMode._bound = true;
    document.querySelectorAll('#modeSwitch .mode-opt').forEach(el => {
      el.addEventListener('click', () => setMode(el.dataset.mode));
    });
  }
  const MSG = {
    normal: '自由讨论模式 — 模型自由协作',
    dispatch: '任务调派模式 — 主持人负责分解与调派',
  };
  if (!silent) showToast(MSG[mode] || MSG.normal, 'info');
  renderModelCheckList();
  const taskCard = document.getElementById('taskCard');
  if (mode !== 'dispatch') taskCard.style.display = 'none';
  else if (state.sid && (state.tasks[state.sid] || []).length) renderTaskBoard(state.sid);
  saveState();
}

function toggleModel(backend) {
  const idx = state.activeModels.indexOf(backend);
  if (idx >= 0) {
    if (state.activeModels.length <= 1) {
      showToast('至少保留一个模型参与群聊', 'info');
      return;
    }
    state.activeModels.splice(idx, 1);
    // 如果关掉的是当前主持人，自动切到第一个活跃模型
    if (state.moderator === backend) {
      state.moderator = _moderatorFallback();
    }
  } else {
    state.activeModels.push(backend);
  }
  saveState();  // F6：移除/添加分支都持久化
  renderModelCheckList();
}

// ══════════════════════════════════════════
// SEND MESSAGE
// ══════════════════════════════════════════
async function sendMessage() {
  // 审计修复#13：同步发送锁——双击/回车连发时并发双 POST 竞态
  // P3（2026-12-17）：锁必须覆盖斜杠命令分支——此前 _sending 在 await
  // trySlashCommand 之后才置位，/总结 等 inner await 期间可双发（发布门禁 P3）
  if (state._sending) return;
  state._sending = true;
  try {
    // N1：通知授权必须在用户手势内申请（浏览器要求），此处仍在同步调用栈内
    ensureNotifyPermission();
    // U8：斜杠命令先行拦截（/结束 /总结 /转派 X /静默）
    const _raw = (document.getElementById('msgInput').value || '').trim();
    if (_raw.startsWith('/')) {
      if (await trySlashCommand(_raw)) {
        document.getElementById('msgInput').value = '';
        return;
      }
    }
    await _doSendMessage();
  } finally {
    state._sending = false;
  }
}

async function _doSendMessage() {
  const input = document.getElementById('msgInput');
  const msg = input.value.trim();
  if (!msg) return;

  // UX-2：上一轮已停止但服务端线程仍在收尾——此时 POST 必 409，
  // 直接拦截并提示，避免"发送报错"的挫败循环
  if (state.running[state.sid] && state.stopped[state.sid]) {
    showToast('上一轮正在终止中，请稍候再发送', 'info');
    return;
  }

  // 审计#37：本次调用新建的会话，发送失败时自动清理，避免残留空会话
  let createdNow = false;
  if (!state.sid) {
    const createdSid = await createSession();
    if (!state.sid) return; // creation failed
    createdNow = true;
    // F8：await 创建期间用户可能已切换到其他会话——当前会话不再是刚创建的
    // 会话时放弃本次发送（消息不得发进错误的会话），并提示用户
    if (state.sid !== createdSid) {
      showToast('已切换到其他会话，本次发送已取消', 'info');
      return;
    }
  }

  // ── 能力3：运行中发送 = 人类插话（主持人收到后下轮转达/响应）──
  // P0-3：暂停期间同样允许插话 排队，resume 后按序注入
  if (state.running[state.sid]) {
    input.value = '';
    input.style.height = 'auto';
    try {
      // L-6：强制指令（directive=true）走最高优先级队列，立即注入执行
      const body = { message: msg, directive: !!state.directiveMode };
      // N9/N20：引用/定向追问 —— 带上锚点，服务端负责把它组合成插话正文
      if (state.replyRef) {
        body.ref_mid = state.replyRef.mid;
        body.target = state.replyRef.speaker;
      }
      const data = await api(`/api/chat/${state.sid}/interject`, {
        method: 'POST',
        body: JSON.stringify(body),
      });
      const wasRef = state.replyRef;
      if (state.directiveMode) {
        state.directiveMode = false;
        const btnDir = document.getElementById('btnDirective');
        if (btnDir) btnDir.classList.remove('active');
        showToast('强制指令已发送，将立即注入执行', 'success');
      } else if (data.paused) {
        showToast('⏸ 会话已暂停，插话已排队，继续后自动注入', 'info');
      } else if (wasRef) {
        showToast(`追问已发送，${wasRef.label || '该成员'}将在主持人转达后回应`, 'success');
      } else {
        showToast('插话已发送，主持人将在下一轮响应', 'success');
      }
      if (wasRef) clearReplyRef();  // 发送成功才清引用态；失败保留便于重试
    } catch (e) {
      input.value = msg;  // UX-1：失败恢复草稿，不丢用户输入
      showToast('插话失败: ' + e.message, 'error');
    }
    return;
  }

  input.value = '';
  input.style.height = 'auto';

  // P3（2026-12-17）：上传未完成即发送——文件文本此前走「中途插话」而非开场消息。
  // 发送前等待在途上传 XHR 落定（上限 10s），保证开场消息带上文件内容
  const _attach = document.getElementById('btnAttach');
  if (_attach && _attach.dataset.uploading === '1') {
    for (let i = 0; i < 100 && _attach.dataset.uploading === '1'; i++) {
      await new Promise(r => setTimeout(r, 100));
    }
    if (_attach.dataset.uploading === '1') {
      input.value = msg;
      input.style.height = 'auto';
      showToast('文件仍在上传，请稍候再发送', 'info');
      return;
    }
  }

  // P2-7（2026-12-17）：捕获发送目标会话——await 期间用户可能切走，后续 UI
  // 更新（气泡/运行态/停止按钮）必须落在**发送时**的会话上，不得挂到新会话
  const sendSid = state.sid;

  // Send to server first, then add to UI on success
  try {
    // N24：勾了知识库总结 先推进会话的预置上下文（grouprun 开场时一次性消费）。
    // 必须在 /api/chat 之前 await 完成，否则群聊线程开场时还取不到它。
    if (state.kbRef && state.kbRef.summary) {
      try {
        await api(`/api/sessions/${sendSid}/pre-context`, {
          method: 'POST',
          body: JSON.stringify({ label: `知识库总结：${state.kbRef.title}`, text: state.kbRef.summary }),
        });
        clearKbRef();
      } catch (e) {
        showToast('知识库上下文注入失败（讨论照常开始）: ' + e.message, 'error');
      }
    }
    const strat = getStrategy();
    const data = await api(`/api/chat/${sendSid}`, {
      method: 'POST',
      body: JSON.stringify({
        message: msg, active_models: state.activeModels, moderator: state.moderator,
        max_rounds: strat.max_rounds || 60, mode: state.mode,
        strategy: strat,
        include_history: true,
      }),
    });

    if (data.status !== 'processing') {
      input.value = msg;  // UX-1：启动失败恢复草稿，不丢用户输入
      showToast('启动失败', 'error');
      // 审计#37：服务端未启动的本次新建会话一并清理
      if (createdNow) await _cleanupEmptySession();
      return;
    }

    // P2-7（2026-12-17）：发送在途切换了会话——本轮已在旧会话真实启动，
    // 侧栏运行态仍要正确（切回可见），但气泡/停止按钮等 UI 更新一律跳过
    // （此前挂到**新会话**窗口：假象消息 + 新会话被标运行中，见发布门禁 P2-7）
    if (state.sid !== sendSid) {
      state.running[sendSid] = true;
      state.paused[sendSid] = false;
      delete state.stopped[sendSid];
      delete state._forceIdle[sendSid];
      state.lastFrameId[sendSid] = 0;
      saveState();
      updateHeader();
      refreshSessions(true);
      return;
    }

    // Add user message to UI（第十轮 UX 修复·乙-2：服务端现在为**每条** user 消息推带
    // id 的 user_message 帧，本地锚点随帧「转正」；下一轮开跑时的旧锚点清理因此不再
    // 误删上一条自己的提问）
    // UX-6：localOnly 标记本地渲染的开场消息——started 帧可能携带
    // 文件注入后的完整消息，用它定位并同步更新
    // 修复（会话结束后聊天框显示重复用户消息）：push 新 localOnly 前先清理
    // 上一轮遗留的 localOnly 锚点（无 id、round=0）——上一轮会话已结束但
    // localOnly 仍在 state.msgs[sid] 末尾，不清理会导致两条 user 气泡
    if (state.msgs[state.sid]) {
      const arr = state.msgs[state.sid];
      for (let i = arr.length - 1; i >= 0; i--) {
        if (arr[i].localOnly && !arr[i].id && arr[i].round === 0) {
          arr.splice(i, 1);
        }
      }
    }
    const entry = { speaker: 'user', content: msg, round: 0, tokens: 0, time: timeNow(), localOnly: true, mode: state.mode };
    if (!state.msgs[state.sid]) state.msgs[state.sid] = [];
    state.msgs[state.sid].push(entry);
    addMsgMeta(state.sid, 0);
    saveState();
    const container = document.getElementById('messages');
    // 清理 DOM 中遗留的旧 localOnly 气泡（id=msg-local-run）避免视觉重复
    const oldLocal = document.getElementById('msg-local-run');
    if (oldLocal) oldLocal.remove();
    // 2026-09-27 第四轮复审（P1-1）：乐观气泡此前只传 6 参——displayName/icon/
    // color 落空，署名显示成英文 user、头像灰底；补上与历史路径同口径的显示信息
    appendMsgToDOM(container, 'user', msg, 0, 0, entry.time, '我', '', '#F472B6');
    const userBubbles = container.querySelectorAll('.msg.user-msg');
    if (userBubbles.length) userBubbles[userBubbles.length - 1].id = 'msg-local-run';

    state.running[state.sid] = true;
    state.paused[state.sid] = false;
    delete state.stopped[state.sid];  // 新一轮对话清除"已终止"标记
    delete state._forceIdle[state.sid];  // 新一轮运行清除强制 idle 标记
    delete state.bannerShown[state.sid]; // 新一轮重置提示横幅
    // 新 run 清空 SSE 续传 id（安全前提：服务端在 run 开始时已清空本会话环形缓冲，
    // 见 routers/chat.py「新 run 清空 SSE 环形缓冲」——否则 last_id=0 会全量回放
    // 上一轮的 done 帧，把本轮连接误杀）
    state.lastFrameId[state.sid] = 0;
    if (!state.es[state.sid]) connectSSE(state.sid);
    updateHeader();
    refreshSessions(true);
    setRunningUI(true);
    // 审计#18：SSE 尚未推流前的过渡反馈，避免用户看不到任何状态变化
    addSysMsg(`正在启动群聊（最多 ${strat.max_rounds || 60} 轮），主持人正在召集成员…`);
  } catch (e) {
    input.value = msg;  // UX-1：发送失败恢复草稿，不丢用户输入
    input.style.height = 'auto';
    // F8：api() 抛出的错误已附带状态码，按 e.status 精确判断 409
    if (e.status === 409) {
      showToast('此会话正在运行中，请等待完成', 'error');
    } else {
      showToast('发送失败: ' + e.message, 'error');
    }
    // 审计#37：新建的空会话在启动失败后自动清理（服务端删除 + 本地状态复位）
    if (createdNow) await _cleanupEmptySession();
  }
}

// 审计#37：发送失败时清理本次新建的空会话（服务端删除 + 本地状态复位）
async function _cleanupEmptySession() {
  if (!state.sid || (state.msgs[state.sid] || []).length) return;
  try { await api(`/api/sessions/${state.sid}`, { method: 'DELETE' }); } catch (err) { /* 尽力清理 */ }
  if (state.es[state.sid]) { try { state.es[state.sid].close(); } catch(err){} delete state.es[state.sid]; }
  delete state.msgs[state.sid];
  state.sid = null;
  showEmptyState();
  document.getElementById('chatTitle').textContent = '选择一个会话开始';
  document.getElementById('chatId').textContent = '';
  refreshSessions(true);
}

// ══════════════════════════════════════════
// EVENT HANDLERS
// ══════════════════════════════════════════
document.getElementById('fileInput').addEventListener('change', function() { uploadFile(this); });
document.getElementById('btnNewSession').addEventListener('click', createSession);
// 批次六：Skill 上传入口（文件选择后立即导入）
document.getElementById('skillFileInput')?.addEventListener('change', function() {
  uploadSkillFile(this);
});
// N23：总结转任务的确认弹窗
document.getElementById('extractTasksSave')?.addEventListener('click', saveExtractedTasks);
document.getElementById('extractTasksModal')?.addEventListener('click', function(e) {
  if (e.target === this) closeExtractTasks();
});
// N10：会话搜索（关键词立即生效，重绘走 250ms debounce）
// 2026-10-13（P1-62）：改前每敲一个字符就 refreshSessions(true)，force 绕过 300ms
// 节流 每个按键一次 GET /api/sessions（中文输入法组字期间更密）。现在输入期间
// 只更新关键词，停顿 250ms 后才重绘一次（仍用 force：此刻必须无条件重建列表，
// 否则会被 300ms 节流吞掉，搜索框里有关键词却看到未过滤列表）。
let _sessionSearchTimer = null;
document.getElementById('sessionSearch').addEventListener('input', function() {
  state.sessionFilter = this.value;
  clearTimeout(_sessionSearchTimer);
  _sessionSearchTimer = setTimeout(() => refreshSessions(true), 250);
});
document.getElementById('btnSend').addEventListener('click', sendMessage);

// U5/U6：编辑与重派弹窗按钮绑定 + 遮罩点击 / Esc 关闭
document.getElementById('editMsgSave').addEventListener('click', saveEditMsg);
document.getElementById('reassignSave').addEventListener('click', saveReassign);
document.getElementById('editMsgModal').addEventListener('click', function(e) { if (e.target === this) closeEditMsgModal(); });
document.getElementById('reassignModal').addEventListener('click', function(e) { if (e.target === this) closeReassignModal(); });
// 内联 onclick 迁移：顶部/输入栏/弹窗按钮统一改用 addEventListener（CSP 'unsafe-inline' 移除）
document.getElementById('btnExport')?.addEventListener('click', exportSessionMd);
document.getElementById('btnPause')?.addEventListener('click', pauseChat);
document.getElementById('btnResume')?.addEventListener('click', resumeChat);
document.getElementById('btnStop')?.addEventListener('click', stopChat);
document.getElementById('btnKb')?.addEventListener('click', toggleKbPicker);
document.getElementById('btnAttach')?.addEventListener('click', function() { document.getElementById('fileInput').click(); });
document.getElementById('btnDirective')?.addEventListener('click', toggleDirective);
document.getElementById('foldStrategy')?.addEventListener('click', toggleStrategy);
document.getElementById('drawerBackdrop')?.addEventListener('click', closeDrawers);
document.getElementById('jumpBottom')?.addEventListener('click', jumpToBottom);
document.getElementById('editMsgCancel')?.addEventListener('click', closeEditMsgModal);
document.getElementById('extractTasksCancel')?.addEventListener('click', closeExtractTasks);
document.getElementById('skillUploadBtn')?.addEventListener('click', function() { document.getElementById('skillFileInput').click(); });
document.getElementById('skillUploadCancel')?.addEventListener('click', closeSkillUploadModal);
document.getElementById('reassignCancel')?.addEventListener('click', closeReassignModal);
document.getElementById('exportCancel')?.addEventListener('click', closeExportModal);
// 引用/知识库/强制指令 chip 关闭按钮
document.querySelector('#quoteChip .qc-close')?.addEventListener('click', clearReplyRef);
document.querySelector('#kbChip .qc-close')?.addEventListener('click', clearKbRef);
document.querySelector('#directiveChip .qc-close')?.addEventListener('click', toggleDirective);
// 消息操作按钮事件委托（编辑/引用）——覆盖动态渲染的消息
document.getElementById('messages')?.addEventListener('click', function(e) {
  const editBtn = e.target.closest('.msg-edit');
  if (editBtn) { editMessage(editBtn.dataset.mid, editBtn); return; }
  const quoteBtn = e.target.closest('.msg-quote');
  if (quoteBtn) { quoteMessage(quoteBtn.dataset.mid, quoteBtn.dataset.speaker, quoteBtn.dataset.label, quoteBtn); }
});
document.addEventListener('keydown', function(e) {
  if (e.key === 'Escape') { closeEditMsgModal(); closeReassignModal(); closeKeysModal(); closeDrawers(); return; }
  // U15：? 呼出快捷键面板（输入框内不拦截，避免打不出问号）
  const tag = (e.target && e.target.tagName) || '';
  const el = e.target || {};
  // 之所以放宽两道：
  //  - 认物理键位 e.code==='Slash'+shift（中文输入法下 e.key 常常不是 '?'，老写法按了没反应）
  //  - 输入框**为空**时也响应（用户焦点平时就在输入框里，原写法等于按不出来）
  const isQ = e.key === '?' || (e.code === 'Slash' && e.shiftKey);
  const inField = (tag === 'INPUT' || tag === 'TEXTAREA');
  const emptyField = !inField || !String(el.value || '').trim();
  if (isQ && emptyField && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    document.getElementById('aboutModal').classList.contains('show') ? closeKeysModal() : openKeysModal();
  }
});

// U7：移动端抽屉遮罩关闭
function closeDrawers() {
  document.body.classList.remove('sidebar-open');
  document.body.classList.remove('panel-open');
}

document.getElementById('msgInput').addEventListener('keydown', function(e) {
  // P2-8：@ 补全菜单键盘导航（Enter 选定补全项属于输入补全，不是提交）
  if (mentionState.open) {
    if (e.key === 'ArrowDown') { e.preventDefault(); moveMention(1); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); moveMention(-1); return; }
    if (e.key === 'Enter' && !e.isComposing && !_inputComposing) { e.preventDefault(); pickMention(); return; }
    if (e.key === 'Escape') { mentionState.open = false; document.getElementById('mentionMenu').style.display = 'none'; return; }
  }
  // B1 · K-03：⌘/Ctrl+Enter 发送（新增键盘路径，不改变 U-Enter 决策）
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && !e.isComposing && !_inputComposing) {
    e.preventDefault();
    if (typeof sendMessage === 'function') sendMessage();
    return;
  }
  // 用户要求（U-Enter）：输入框 Enter 一律换行，发送仅通过点击「发送」按钮
  // 或 ⌘/Ctrl+Enter；不 preventDefault 即保留 textarea 默认换行行为
});

// 修复：跨浏览器中文输入法兼容——用 composition 事件跟踪状态
// （macOS 拼音输入法按回车上屏英文时 keydown 的 isComposing 可能为 false，
//  但 compositionend 在 keydown 之后才触发，需要在 keydown 时拒绝发送）
let _inputComposing = false;
const _msgInputEl = document.getElementById('msgInput');
_msgInputEl.addEventListener('compositionstart', () => { _inputComposing = true; });
_msgInputEl.addEventListener('compositionend', () => {
  // compositionend 之后下一个 keydown 才允许发送（同一帧内仍可能误触发）
  setTimeout(() => { _inputComposing = false; }, 0);
});

const MAX_INPUT_HEIGHT = 280;  // 审计#16：与 CSS max-height 保持一致
let _inputResizePending = false;
document.getElementById('msgInput').addEventListener('input', function() {
  updateMentionMenu();  // P2-8
  if (_inputResizePending) return;
  _inputResizePending = true;
  requestAnimationFrame(() => {
    _inputResizePending = false;
    const el = document.getElementById('msgInput');
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, MAX_INPUT_HEIGHT) + 'px';
  });
});

// 审计#14：回到底部后隐藏「跳转最新」按钮
document.getElementById('messages').addEventListener('scroll', function() {
  if (_nearBottom(this)) document.getElementById('jumpBottom').style.display = 'none';
});

// ══════════════════════════════════════════
// P2-8：@ 输入辅助（下拉补全 + 键盘可选）
// ══════════════════════════════════════════
const mentionState = { open: false, idx: 0, items: [], start: -1 };

function mentionCandidates(prefix) {
  // P1-D-6：activeModels 均为后端 ID，不含 moderator，无需过滤
  const brands = state.activeModels
    .map(b => (MODEL_IDS[b] || { brand: b }).brand)
    .filter(Boolean);
  // P1-5：@All 候选置顶；U8：显示/匹配用中文「全体成员」，插入值仍为 @All（后端协议）
  const all = ['All'];
  return [...all, ...[...new Set(brands)]].filter(b => {
    if (!prefix) return true;
    const label = b === 'All' ? '全体成员' : b;
    return label.toLowerCase().includes(prefix.toLowerCase())
        || b.toLowerCase().includes(prefix.toLowerCase());
  });
}

function updateMentionMenu() {
  const input = document.getElementById('msgInput');
  const menu = document.getElementById('mentionMenu');
  const text = input.value;
  const cursor = input.selectionStart ?? text.length;
  const before = text.slice(0, cursor);
  const m = before.match(/@([^\s，。,.@【】]*)$/);
  if (!m) { menu.style.display = 'none'; mentionState.open = false; return; }
  const items = mentionCandidates(m[1]);
  if (!items.length) { menu.style.display = 'none'; mentionState.open = false; return; }
  mentionState.open = true;
  mentionState.idx = 0;
  mentionState.items = items;
  mentionState.start = cursor - m[0].length;
  menu.innerHTML = items.map((b, i) => {
    const label = b === 'All' ? '全体成员（@All）' : b;  // U8：中文展示
    return `<div class="mention-item ${i === 0 ? 'active' : ''}" data-i="${i}">@${escapeHtml(label)}</div>`;
  }).join('');
  menu.style.display = '';
  menu.style.top = '0px';
  menu.style.bottom = 'auto';
  const rect = input.getBoundingClientRect();
  // 审计#15：先渲染量高再定位——下方放不下时翻转到输入框上方，左右均不越出视口
  const width = Math.min(Math.max(200, rect.width), window.innerWidth - 16);
  const estH = Math.min(items.length * 30 + 4, 180);
  const fitsBelow = rect.bottom + 8 + estH <= window.innerHeight;
  if (fitsBelow) {
    menu.style.top = (rect.bottom + 8) + 'px';
  } else {
    menu.style.top = Math.max(8, rect.top - estH - 8) + 'px';
  }
  menu.style.left = Math.min(Math.max(8, rect.left), window.innerWidth - width - 8) + 'px';
  menu.style.width = width + 'px';
}

function moveMention(delta) {
  if (!mentionState.open) return;
  const n = mentionState.items.length;
  mentionState.idx = (mentionState.idx + delta + n) % n;
  [...document.getElementById('mentionMenu').children].forEach((el, i) =>
    el.classList.toggle('active', i === mentionState.idx));
  // 2026-09-27 第六轮复审（P2-8）：候选超出一屏（默认 6 模型+全体=7 项，
  // 菜单 180px 只装 6 项）时高亮滑出可视区——补滚动跟随
  const _el = document.getElementById('mentionMenu').children[mentionState.idx];
  if (_el) _el.scrollIntoView({ block: 'nearest' });
}

function pickMentionByIndex(i) {
  mentionState.idx = i;
  pickMention();
}

function pickMention() {
  if (!mentionState.open) return;
  const brand = mentionState.items[mentionState.idx];
  const input = document.getElementById('msgInput');
  // 2026-09-27 第六轮复审（P2-7）：此前 start 用旧光标位、end 用新光标位——
  // 光标一动，中间文字被无条件丢弃（「请 @d 帮忙看看」回车后「 帮忙看看」
  // 整段消失）。改用当前光标重算 @token 边界，命中才替换；未命中关菜单
  const cur = input.selectionStart ?? input.value.length;
  const before = input.value.slice(0, cur);
  const m = before.match(/@([^\s，。,.@【】]*)$/);
  if (!m) {
    mentionState.open = false;
    document.getElementById('mentionMenu').style.display = 'none';
    return;
  }
  const start = cur - m[0].length;
  input.value = input.value.slice(0, start) + '@' + brand + ' ' + input.value.slice(cur);
  mentionState.open = false;
  document.getElementById('mentionMenu').style.display = 'none';
  input.focus();
  const pos = start + brand.length + 2;
  input.setSelectionRange(pos, pos);
  input.dispatchEvent(new Event('input'));
}

// 点击输入框/菜单外部关闭 @ 补全菜单
document.addEventListener('click', (e) => {
  if (!mentionState.open) return;
  const menu = document.getElementById('mentionMenu');
  const input = document.getElementById('msgInput');
  if (menu && input && !menu.contains(e.target) && e.target !== input) {
    mentionState.open = false;
    menu.style.display = 'none';
  }
});
// @ 补全菜单 + 模型开关 + 重试按钮：事件委托
document.getElementById('mentionMenu')?.addEventListener('click', (e) => {
  const item = e.target.closest('.mention-item');
  if (!item) return;
  const idx = item.dataset.i;
  if (idx !== undefined) pickMentionByIndex(parseInt(idx, 10));
});
document.getElementById('modelCheckList')?.addEventListener('change', (e) => {
  const input = e.target.closest('.model-toggle-input');
  if (!input) return;
  toggleModel(input.dataset.model);
});
document.getElementById('modelCheckList')?.addEventListener('click', (e) => {
  const btn = e.target.closest('.model-retry-btn');
  if (!btn) return;
  loadModelIdentities();
});
document.getElementById('skillCheckList')?.addEventListener('change', (e) => {
  const input = e.target.closest('.skill-toggle-input');
  if (!input) return;
  toggleSessionSkill(input.dataset.skillId);
});

// UX-3：窄屏（≤700px）下侧栏/右栏为抽屉（body.sidebar-open / panel-open），
// 桌面端保持原有折叠行为
// B11 修复：抽屉阈值拆分——右栏 ≤900px 即为抽屉（701-900px 平板宽度下此前
// display:none 且按钮走桌面分支，右栏完全不可达）；侧栏仅 ≤700px 用抽屉
//（701-900px 仍是可见列，走折叠）
function isPanelDrawerView() {
  return window.matchMedia('(max-width: 900px)').matches;
}
function isSidebarDrawerView() {
  return window.matchMedia('(max-width: 700px)').matches;
}

document.getElementById('togglePanel').addEventListener('click', function() {
  const btn = this;
  if (isPanelDrawerView()) {
    document.body.classList.toggle('panel-open');
    btn.setAttribute('aria-expanded', String(document.body.classList.contains('panel-open')));
  } else {
    const layout = document.getElementById('appLayout');
    layout.classList.toggle('panel-collapsed');
    btn.setAttribute('aria-expanded', String(!layout.classList.contains('panel-collapsed')));
  }
});

// 审计#3：侧边栏收起/展开（桌面端为聊天区腾出空间）
document.getElementById('toggleSidebar').addEventListener('click', function() {
  const btn = this;
  if (isSidebarDrawerView()) {
    document.body.classList.toggle('sidebar-open');
    btn.setAttribute('aria-expanded', String(document.body.classList.contains('sidebar-open')));
  } else {
    const layout = document.getElementById('appLayout');
    layout.classList.toggle('sidebar-collapsed');
    btn.setAttribute('aria-expanded', String(!layout.classList.contains('sidebar-collapsed')));
  }
});

document.addEventListener('keydown', function(e) {
  if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
    e.preventDefault();
    document.getElementById('msgInput').focus();
  }
});

// 客户端显示选项：后台「客户端显示选项」勾选控制客户端可见模块。
// 默认值与后端 engine/strategy.py 的 CLIENT_DISPLAY_OPTIONS 一致；
// 动态卡片（发言决策/告警/任务看板）在各渲染点按 CLIENT_DISPLAY 门控，
// 拉取到服务端配置后统一重对齐一次。
// 注意：声明必须在 INIT 之前（setMode 在 INIT 里同步执行会读取 CLIENT_DISPLAY）。
const CLIENT_DISPLAY_DEFAULTS = {
  '当前消耗': false, '协作策略': false, '参与模型': true,
  '发言决策': false, '告警': false, '任务看板': true,
  '导出': true,
  '知识库入口': true, '知识库上下文': true, '知识库导出': true,
  // 2026-09-27 第四轮复审（疑似-2）：与后端全局开关表对齐——此前缺这两个 key，
  // 两端将来加键容易漂移（「待办生成」是行为开关，值以后端为准）
  '待办生成': false, 'Skill 上传': false,
  '视角差异分歧': false,  // 2026-10-02：行为开关，值以后端为准（后台客户端显示选项）
};
let CLIENT_DISPLAY = { ...CLIENT_DISPLAY_DEFAULTS };

// （2026-10-02 用户拍板）输入栏上的「本场最多 N 轮」chip 及点按常显逻辑已移除——
// 协作策略卡是否可见，统一由后台「客户端显示选项 协作策略」开关控制

async function applyClientDisplayOptions() {
  try {
    const data = await api('/api/client-display');
    const opts = data.options || {};
    for (const k of Object.keys(CLIENT_DISPLAY_DEFAULTS)) {
      if (k in opts) CLIENT_DISPLAY[k] = !!opts[k];
    }
  } catch (e) {
    // 服务不可达/旧服务：保持默认值（不因配置失败破坏主流程）
  }
  const setVis = (id, show) => {
    const el = document.getElementById(id);
    if (el) el.style.display = show ? '' : 'none';
  };
  // 静态卡
  setVis('metricsCard', CLIENT_DISPLAY['当前消耗']);
  setVis('strategyCard', CLIENT_DISPLAY['协作策略']);  // 可见性由后台「客户端显示选项」开关独控
  setVis('modelCard', CLIENT_DISPLAY['参与模型'] && featOn('model_select'));
  // 动态卡按服务端配置重对齐（默认值已在各渲染点生效，此处覆盖差异）
  setVis('selectionCard', CLIENT_DISPLAY['发言决策']
    && (state.selections[state.sid] || []).length > 0);
  setVis('alertCard', CLIENT_DISPLAY['告警']
    && (document.getElementById('alertPanel')?.children.length || 0) > 0);
  setVis('taskCard', CLIENT_DISPLAY['任务看板'] && state.mode === 'dispatch'
    && (state.tasks[state.sid] || []).length > 0);
  // 入口类（导出 / 知识库入口 / 知识库上下文 / 会话分支 / 引用 / 待办）统一收口——
  // 2026-10-04 修复：此前只在 applyFeatures 里设置、本函数不重放，
  // 客户端显示选项晚于功能清单返回时按钮停在默认可见（竞态）
  applyGates();
}

// ══════════════════════════════════════════
// 功能裁剪（按 /api/features 清单）
// features='__all__' = 母平台 master 全量；否则 Set(勾选 key)
// 拉取失败按全量处理——母平台自用场景不能因 /api/features 异常而瘫痪
// ══════════════════════════════════════════
let FEATURES = '__all__';
let BRANDING = {};

function featOn(key) {
  return FEATURES === '__all__' || FEATURES.has(key);
}

async function loadFeatures() {
  try {
    const r = await fetch('/api/features');
    if (!r.ok) return;
    const d = await r.json();
    FEATURES = d.features === '__all__' ? '__all__' : new Set(d.features || []);
    BRANDING = d.branding || {};
    applyFeatures();
    applyBranding();
  } catch (e) { /* 保持全量默认 */ }
}

function applyFeatures() {
  if (FEATURES === '__all__') {
    document.body.classList.remove('no-dispatch','no-knowledge','no-admin_standalone');
  } else {
    const cls = document.body.classList;
    cls.toggle('no-dispatch', !featOn('dispatch'));
    cls.toggle('no-knowledge', !featOn('knowledge'));
    cls.toggle('no-admin_standalone', !featOn('admin_standalone'));
    // 模式防御回退：本地恢复的 mode 被裁剪 回退自由讨论
    if (state.mode === 'dispatch' && !featOn('dispatch')) {
      setMode('normal', true);
    }
  }
  applyGates();
}

// 入口显隐统一收口：功能清单（featOn）× 客户端显示选项（CLIENT_DISPLAY）。
// 2026-10-04 修复（用户实测：后台关掉「导出」，前端仍显示）——此前这套逻辑
// 写在 applyFeatures 内、位于 `FEATURES === '__all__'` 的提前 return 之后：
// 母平台恒为 '__all__'，三个纯 CLIENT_DISPLAY 开关（导出 / 知识库入口 /
// 知识库上下文）在母平台上**从未生效**；副本上还叠加「客户端显示选项晚到不
// 重放」的竞态（按钮停在默认可见）。现在 applyFeatures 与
// applyClientDisplayOptions 两处都调用本函数：两路异步配置谁后到谁收尾，
// 最后一次调用必然同时带着两份最终值。
function applyGates() {
  const setVis = (id, show) => { const el = document.getElementById(id); if (el) el.style.display = show ? '' : 'none'; };
  // 模式条按功能勾选显隐：未勾选即隐藏（连同其前分隔线）；
  // 当前选中模式若被隐藏则回落自由讨论（silent，不弹提示）。
  // P3（2026-12-17）：free_chat 功能键此前前端从未校验——「自由讨论」模式
  // 选项恒显示。两个模式都裁剪掉时回落到仍启用的那个。
  const _modeFeat = { dispatch: 'dispatch', normal: 'free_chat' };
  let _modeFellBack = false;
  document.querySelectorAll('#modeSwitch .mode-opt').forEach(el => {
    const fe = _modeFeat[el.dataset.mode];
    const show = !fe || featOn(fe);
    el.style.display = show ? '' : 'none';
    const prev = el.previousElementSibling;
    if (prev && prev.classList.contains('mode-divider')) prev.style.display = show ? '' : 'none';
    if (!show && state.mode === el.dataset.mode) _modeFellBack = true;
  });
  if (_modeFellBack) setMode(featOn('free_chat') ? 'normal' : 'dispatch', true);
  setVis('btnAttach', featOn('file_upload'));
  setVis('btnExport', CLIENT_DISPLAY['导出'] && featOn('session_export'));
  setVis('topbarKb', CLIENT_DISPLAY['知识库入口'] && featOn('knowledge'));
  // 2026-11-29（WEB-5 修复）：顶栏「监控」入口此前**完全没有门控**——后台裁剪掉
  // backend_monitor 的副本，群聊页仍露出该链接，点击才撞 dashboard 自己的密码门。
  // 与 admin.html 的 data-feat="backend_monitor" 对齐。
  setVis('topbarMonitor', featOn('backend_monitor'));
  setVis('moderatorBlock', featOn('moderator_select'));
  // N10：搜索框随「会话管理」勾选显隐（置顶/重命名入口在 refreshSessions 内同判）
  // P3（2026-12-17）：session_search 功能键此前前端从未校验——搜索框只认
  // session_manage，裁剪掉 session_search 后搜索仍可输入（发布门禁 P3）
  const searchWrap = document.querySelector('.session-search-wrap');
  if (searchWrap) searchWrap.hidden = !featOn('session_search');
  // N24：知识库上下文按钮与运行状态耦合（运行中收起），走共用判定（refreshKbBtn）
  refreshKbBtn(_kbEffRunning());
  // 动态挂载的按钮兜底重放：渲染点已有 featOn 判断，但清单到达前就渲染出来的
  // 存量 DOM 不会自动重绘（会话分支 / 引用追问 / 待办导出）——统一补一次
  const replay = (sel, on) => document.querySelectorAll(sel)
    .forEach(el => { el.style.display = on ? '' : 'none'; });
  // 2026-11-10：分支功能已移除，不再重放 .session-fork
  replay('.msg-quote', featOn('quote_followup'));
  replay('.todo-actions', featOn('todo_extract'));
}

// 当前会话是否处于「有效运行中」（知识库按钮判定用；state 未就绪时视为空闲）
function _kbEffRunning() {
  const sid = state.sid;
  return !!(sid && state.running[sid] && !state.stopped[sid]);
}

function applyBranding() {
  // 产品名 / 界面标题 / logo / 配色（未配置用默认）
  if (!BRANDING || (!BRANDING.title && !BRANDING.name && !BRANDING.logo && !BRANDING.color)) return;
  if (BRANDING.title) document.title = BRANDING.title;
  const logoEl = document.querySelector('.topbar-logo .logo-icon');
  if (BRANDING.logo && logoEl) {
    if (/^(https?:|data:|\/web\/)/.test(BRANDING.logo)) {
      const img = document.createElement('img');
      img.src = BRANDING.logo; img.alt = ''; img.style.cssText = 'height:22px;vertical-align:middle;border-radius:4px';
      logoEl.replaceWith(img);
    } else {
      logoEl.textContent = BRANDING.logo;
    }
  }
  if (BRANDING.name) {
    const nameEl = logoEl ? logoEl.nextElementSibling : null;
    if (nameEl) nameEl.textContent = BRANDING.name;
  }
  // V4：注入 --brand 而非 --accent —— --accent / --accent-hover / --accent-soft
  // 都由 --brand 用 color-mix 派生（common.css），只改 --accent 会让 hover 与
  // 浅底强调块停留在原色（红按钮旁浮淡紫光晕）。
  if (BRANDING.color) document.documentElement.style.setProperty('--brand', BRANDING.color);
}

// 2026-10-24 修复「全局默认协作策略被遮蔽」（UI 实测：后台改全局 9，前端面板仍
// 60，且 getStrategy() 永远把面板值作为显式值发送 全局默认对界面用户永远不生效）。
// 现加载时拉全局默认回填策略面板输入框：用户没动过面板 = 跟随全局默认；后台改
// 全局后新开的页面即生效。失败静默（保持 HTML 默认值，不破坏主流程）。
async function loadGlobalStrategy() {
  try {
    const r = await fetch('/api/global-strategy');
    if (!r.ok) return;
    const s = ((await r.json()) || {}).strategy || {};
    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if (el && v !== undefined && v !== null) el.value = v;
    };
    // None（跟随）/0（自动）在面板语义里 = 留空
    const blankIfEmpty = (v) => (v === undefined || v === null || v === 0) ? '' : v;
    setVal('stMaxRounds', Math.max(2, parseInt(s.max_rounds, 10) || 60));
    setVal('stModInterval', s.moderator_interval);
    setVal('stModMax', s.moderator_max);
    setVal('stTurnsPerAgent', blankIfEmpty(s.max_turns_per_agent));
    setVal('stMaxMsgs', blankIfEmpty(s.max_total_messages));
    setVal('stSummaryChars', s.summary_chars);
    setVal('stHistoryMsgs', s.history_messages);
  } catch (e) { /* 非关键配置，失败保持默认值 */ }
}

// ══════════════════════════════════════════
// INIT
// ══════════════════════════════════════════
try {
  loadFeatures();  // 最先拉取功能清单（异步，不阻塞 INIT 主流程）
  loadState(); renderModelCheckList();
  // 修复：localStorage 恢复的 mode 必须同步到分段控件高亮（此前 UI 显示与
  // 实际发送的模式不一致——用户看着"自由讨论"、实际跑的是上次的"任务调派"）
  setMode(state.mode, true);
  refreshSessions();
  loadSkills();                 // 批次六：可用 Skill 清单 + 上传入口开关
  applyClientDisplayOptions();  // 客户端显示选项：后台勾选控制各模块
  loadGlobalStrategy();         // 全局默认协作策略回填面板（见函数注释的遮蔽修复）
  initDragDrop();               // U10：拖拽上传
  document.getElementById('messages').addEventListener('scroll', _onMessagesScroll, { passive: true });
  loadModelIdentities().then(() => {
    renderModelCheckList();
    refreshSessions();
  });
} catch(e) {
  console.error(e);
}
