/**
 * 公共工具函数（§七 前端收敛，2026-09-26）
 *
 * 此前 escapeHtml / jsStr 在四个页面各有一份内联实现，已实质分叉：
 *   - admin.html 的 jsStr 漏 & 转义（onclick 属性里 & 开启实体解析，
 *     可被构造出属性注入）
 * 现在统一收敛到这里，四页删除本地定义、共用一份；改函数只改这一处。
 *
 * renderMarkdown 暂不收敛（两页实现已有行为分叉，盲目合一风险大于收益）。
 */

// HTML 文本转义：六类特殊字符全转
// 2026-11-15（P1-13）：性能优化——单次正则 + 映射查找，替代原 6 次链式 replace。
// 行为保持不变（输出与旧实现逐字节一致），仅减少扫描遍数与中间字符串分配。
// 优化点：① 快速路径——不含特殊字符时原样返回，避免正则扫描 + 新字符串分配；
//         ② 一次 replace 扫描替代 6 次独立 replace（每次 replace 都要重扫+新建字符串）。
// 注：不采用 DOM textContent 方案，因 common.js 在非 DOM 环境（Node 测试）中也被引用，
//     且 DOM 实体转义（如 &apos;）与本站约定（&#39;）不一致，会破坏 renderMarkdown 的
//     /&#96;…&#96;/ 行内代码约定。
const ESCAPE_HTML_MAP = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
  '`': '&#96;'
};
const ESCAPE_HTML_RE = /[&<>"'`]/g;
const ESCAPE_HTML_TEST_RE = /[&<>"'`]/;
const ESCAPE_HTML_FN = (ch) => ESCAPE_HTML_MAP[ch];

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  // 快速路径：不含任何特殊字符时原样返回（多数调用为普通文本，避免扫描+复制）
  const s = String(str);
  if (!ESCAPE_HTML_TEST_RE.test(s)) return s;
  return s.replace(ESCAPE_HTML_RE, ESCAPE_HTML_FN);
}

// 内联 JS 字符串上下文转义（onclick="fn('...')"）：
// & 必须先转（HTML 属性解析把 & 当实体开始），再转反斜杠/单引号/换行/双引号。
// 审计#32 延续：escapeHtml 的实体在属性解析后会被还原，' 可闭合单引号注入 JS。
// 2026-10-13（P1-65）：仅限「HTML 属性内联 JS 单引号字符串」上下文使用，不要当
// 通用 JSON/JS 转义用。改前漏了 \r / U+2028 / U+2029——CR 写进 onclick 属性会
// 让整段处理器解析失败（点击静默无反应），U+2028/2029 在旧引擎里是 JS 换行符，
// 同样可截断字符串。
function jsStr(v) {
  return String(v ?? '')
    .replace(/&/g, '&amp;')
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029')
    .replace(/"/g, '&quot;');
}

/* ══════════════════════════════════════════════════════════════
   设计系统 V2 · 运行时（2026-11-07）
   主题 / 水墨晕染流式输出 / 网格时序展开 / 反馈 Q 弹
   四页面共用，改这里等于改四处。
   ══════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  /* ── 1. 亮暗主题 ──────────────────────────────────────────────
     本脚本在 <head> 中执行，必须**立即**落 data-theme，避免暗色用户
     先看到一帧浅色（FOUC）。按钮注入等 DOM 就绪后再做。 */
  var KEY = 'wb-ui-theme';
  var root = document.documentElement;
  var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var toggleBtn = null;

  function readMode() {
    try { return localStorage.getItem(KEY) || 'auto'; } catch (e) { return 'auto'; }
  }
  function saveMode(m) {
    try { localStorage.setItem(KEY, m); } catch (e) { /* 隐私模式忽略 */ }
  }
  function describe(mode, dark) {
    return '外观：' + (dark ? '深色' : '浅色') + (mode === 'auto' ? '（跟随系统）' : '') + ' · 点击切换';
  }
  function applyTheme(mode) {
    var dark = mode === 'dark' || (mode === 'auto' && mq && mq.matches);
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    root.style.colorScheme = dark ? 'dark' : 'light';
    if (toggleBtn) {
      var label = describe(mode, dark);
      toggleBtn.setAttribute('aria-label', label);
      toggleBtn.setAttribute('title', label);
    }
  }

  applyTheme(readMode());                       /* 立即执行，防闪白 */
  if (mq && mq.addEventListener) {
    mq.addEventListener('change', function () {
      if (readMode() === 'auto') applyTheme('auto');
    });
  }

  var ICON_MOON = '<svg class="icon-moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z"/></svg>';
  var ICON_SUN = '<svg class="icon-sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4"/></svg>';

  function injectToggle() {
    if (document.querySelector('.theme-toggle')) return;
    var host = document.querySelector('.topbar-actions, .top .links, .header');
    if (!host) return;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'theme-toggle';
    btn.innerHTML = ICON_MOON + ICON_SUN;
    btn.setAttribute('aria-label', '切换深浅主题');
    btn.addEventListener('click', function () {
      var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      saveMode(next);
      applyTheme(next);                       /* 瞬时落位，不做回弹 */
    });
    host.appendChild(btn);
    toggleBtn = btn;
    applyTheme(readMode());
  }

  /* ── 2. 流式文本：水墨晕染式渐显 ────────────────────────────
     逐 token 包一层 inline span，透明度 + 墨晕平滑过渡（CSS ink-bloom）。
     · inline span 参与中文自动换行，不改变盒模型、不触发重排
     · 多个 token 的动画在时间上重叠 连续晕开，而非逐字硬闪
     · 动画结束摊平为文本节点，DOM 不膨胀；收尾帧 innerHTML 重写会整体清理 */
  window.inkAppend = function (body, token) {
    if (!body || !token) return;
    var span = document.createElement('span');
    span.className = 'ink-run';
    span.textContent = token;
    body.appendChild(span);
    function flatten() {
      if (span.parentNode === body) body.replaceChild(document.createTextNode(token), span);
    }
    span.addEventListener('animationend', flatten, { once: true });
    setTimeout(flatten, 1400);               /* reduced-motion / 事件丢失兜底 */
  };

  /* ── 3. 网格时序平滑展开 ──────────────────────────────────────
     容器首次填充时给子项依次打 .layer-enter + --stagger-i。
     只动 opacity / translateY（合成层，不触发重排），布局恒定；
     动画结束即摘类，避免留下 transform 生成的多余层叠上下文；
     之后动态新增的节点不重播，列表刷新不闪。 */
  var GRID_SELECTOR = '.stats-row, .grid, .main, .kb-main, .kb-detail, [data-stagger]';

  function markChildren(container) {
    var kids = container.children;
    for (var i = 0; i < kids.length; i++) {
      var kid = kids[i];
      if (kid.classList.contains('layer-enter') || kid.dataset.staggerDone) continue;
      var step = Math.min(i, 10);
      kid.dataset.staggerDone = '1';
      kid.style.setProperty('--stagger-i', String(step));
      kid.classList.add('layer-enter');
      function cleanup() {
        kid.classList.remove('layer-enter');
        kid.style.removeProperty('--stagger-i');
      }
      kid.addEventListener('animationend', cleanup, { once: true });
      /* 兜底：动画未播放（后台标签页、display:none 祖先、reduced-motion 或
         无头浏览器虚拟时间）时 animationend 不会触发，若只等事件，元素会
         永久停在 opacity:0。定时器到点强制恢复可见。 */
      setTimeout(cleanup, step * 55 + 850);
    }
  }

  function initStagger() {
    var grids;
    try { grids = document.querySelectorAll(GRID_SELECTOR); } catch (e) { return; }
    Array.prototype.forEach.call(grids, function (grid) {
      if (grid.children.length) { markChildren(grid); return; }
      if (!window.MutationObserver) return;
      var mo = new MutationObserver(function () {
        if (!grid.children.length) return;
        mo.disconnect();
        requestAnimationFrame(function () { markChildren(grid); });
      });
      mo.observe(grid, { childList: true });
    });
  }

  /* ── 4. 反馈类柔和 Q 弹 ──────────────────────────────────────
     给标记 data-feedback 的元素（点赞 / 确认 / 成功）一次性脉冲；
     toast 的入场 Q 弹由 CSS 直接负责。 */
  function pulse(el) {
    if (!el) return;
    el.classList.remove('feedback-pulse');
    void el.offsetWidth;                     /* 强制重排以重启动画 */
    el.classList.add('feedback-pulse');
    el.addEventListener('animationend', function () {
      el.classList.remove('feedback-pulse');
    }, { once: true });
  }
  window.uiPulse = pulse;

  function bindFeedback() {
    document.addEventListener('click', function (e) {
      var el = e.target && e.target.closest ? e.target.closest('[data-feedback]') : null;
      if (el) pulse(el);
    }, true);
  }

  function boot() {
    injectToggle();
    initStagger();
    bindFeedback();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  } else {
    boot();
  }
})();
