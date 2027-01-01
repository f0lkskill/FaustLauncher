/* ==============================================================================
 * js/core/bootstrap.js — 启动基座: 环境探测 / 全局错误兜底 / 选择器与诊断工具
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 前端全局错误浮层(捕获 error + unhandledrejection, 无需 DevTools 即可看到报错)
 *   · 主页两张卡片的 loading 圆圈兜底定时器(内容感知 800ms + 硬超时 30s)
 *   · pywebview 桥接对象探测(api / IS_BROWSER), 浏览器直开时 api 为 null
 *   · 窗口内诊断工具 window.__diag / __hideCircles 与 $ / $$ 选择器别名
 * 本文件提供:
 *  状态/常量: api / IS_BROWSER / $ / $$
 *  全局入口: window.__diag / window.__hideCircles
 * 依赖: 必须最先加载(其它所有文件都依赖 $ / $$ / api / IS_BROWSER)
 * 加载顺序: 1/22    (拆分自原 app.js 行 9-104)
 * ============================================================================== */
'use strict';

(function _errOverlay() {
  // 重复的同一条错误会刷屏/刷后端日志: 5 秒内同类只保留一条
  let _lastMsg = '';
  let _lastAt = 0;
  function sendDiag(tag, msg) {
    try {
      const now = Date.now();
      if (msg === _lastMsg && now - _lastAt < 5000) return;
      _lastMsg = msg;
      _lastAt = now;
      const a = (window.pywebview && window.pywebview.api) || null;
      if (a && typeof a.report_js_error === 'function') {
        try { a.report_js_error(tag, msg); } catch (_) {}
      }
    } catch (_) {}
  }
  // 程序化隐藏错误浮层(供外部/控制台调用, 如 window.__hideJSError())
  window.__hideJSError = function () {
    var box = document.getElementById('js-err');
    if (box) box.style.display = 'none';
    return box ? box.style.display === 'none' : true;
  };

  function show(tag, msg) {
    try {
      let box = document.getElementById('js-err');
      let content;
      if (!box) {
        box = document.createElement('div');
        box.id = 'js-err';
        box.style.cssText = 'position:fixed;bottom:6px;left:6px;right:6px;z-index:99999;' +
          'background:rgba(140,20,20,.96);color:#ffd;font:12px/1.45 monospace;' +
          'padding:6px 10px;border-radius:6px;white-space:pre-wrap;max-height:38vh;overflow:auto;' +
          'display:none;';
        // 关闭/隐藏按钮
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = '×';
        btn.style.cssText = 'float:right;margin-left:8px;background:transparent;border:none;' +
          'color:#ffd;font-size:16px;line-height:1;cursor:pointer;padding:0 4px;' +
          'opacity:.8;';
        btn.title = '隐藏错误';
        btn.onclick = function () { box.style.display = 'none'; };
        box.appendChild(btn);
        content = document.createElement('div');
        content.id = 'js-err-content';
        content.style.cssText = 'white-space:pre-wrap;';
        box.appendChild(content);
        document.body.appendChild(box);
      } else {
        content = document.getElementById('js-err-content') || box;
      }
      box.style.display = 'block';
      content.textContent = (content.textContent ? content.textContent + '\n---\n' : '') +
        '[' + tag + '] ' + msg;
    } catch (_) {}
  }
  window.addEventListener('error', function (e) {
    const msg = (e.message || '') + (e.filename ? '\n@ ' + e.filename + ':' + (e.lineno || '') : '');
    show('JS', msg);
    sendDiag('JS', msg);
  });
  window.addEventListener('unhandledrejection', function (e) {
    const r = e && e.reason;
    const msg = (r && r.message) || String(r);
    const st = (r && r.stack) ? '\n' + r.stack.split('\n').slice(0, 6).join('\n') : '';
    show('ASYNC', msg + st);
    sendDiag('ASYNC', msg + st);
  });
})();

// 兜底: 业务加载正常时由 home.js 显式切换卡片状态；只有极端卡死到 30 秒仍处于
// loading 时，才按初始化失败展示占位文本，并保持不可点击（不再按文本内容猜状态）。
setTimeout(function () {
  var cards = {
    'stat-version-card': ['changelog-body', '更新内容加载超时'],
    'rec-card': ['rec-body', '推荐加载超时'],
  };
  Object.keys(cards).forEach(function (id) {
    var f = document.getElementById(id);
    if (!f || !f.classList.contains('loading')) return;
    f.classList.remove('loading', 'clickable');
    f.dataset.state = 'failed';
    f.setAttribute('aria-busy', 'false');
    f.setAttribute('aria-disabled', 'true');
    var sp = f.querySelector('.frame-spinner');
    if (sp) {
      sp.style.opacity = '0';
      setTimeout(function () { sp.style.display = 'none'; }, 420);
    }
    var body = document.getElementById(cards[id][0]);
    if (body) body.innerHTML = '<span class="changelog-empty">' + cards[id][1] + '</span>';
  });
}, 65000);

let api = (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;

// 诊断: 在 DevTools Console 敲 window.__diag() 查看圆圈元素详情
window.__diag = function () {
  var out = [];
  ['stat-version-card', 'rec-card'].forEach(function (id) {
    var f = document.getElementById(id);
    if (!f) { out.push(id + ': 不存在'); return; }
    var sp = f.querySelector('.frame-spinner');
    var cs = sp ? getComputedStyle(sp) : null;
    out.push(id + ': class=[' + f.className + '] state=' + (f.dataset.state || '') +
      (sp ? (' spinner=[display:' + cs.display + ';position:' + cs.position + '] html=' + sp.outerHTML.slice(0, 60)) : ' spinner=无'));
  });
  var spins = document.querySelectorAll('.frame-spinner');
  out.push('页面 .frame-spinner 总数=' + spins.length);
  spins.forEach(function (s) {
    var cs = getComputedStyle(s);
    out.push('  el: display=' + cs.display + ' parent=' + (s.parentElement ? s.parentElement.id || s.parentElement.className : '?'));
  });
  var rot = document.querySelectorAll('.frame-spinner span, .pipe-step.active .st-ico, [class*=spin]');
  out.push('旋转元素数=' + rot.length);
  var cb = document.getElementById('changelog-body');
  var rb = document.getElementById('rec-body');
  out.push('changelog-body text=[' + (cb ? cb.textContent.trim().slice(0, 60) : '?') + ']');
  out.push('rec-body text=[' + (rb ? rb.textContent.trim().slice(0, 60) : '?') + ']');
  return out.join('\n');
};

// 诊断: 强制隐藏所有圆圈 (测试用)
window.__hideCircles = function () {
  var n = 0;
  document.querySelectorAll('.frame-spinner').forEach(function (s) {
    s.style.display = 'none'; n++;
  });
  ['stat-version-card', 'rec-card'].forEach(function (id) {
    var f = document.getElementById(id);
    if (f) {
      f.classList.remove('loading', 'clickable');
      f.dataset.state = 'failed';
      f.setAttribute('aria-busy', 'false');
      f.setAttribute('aria-disabled', 'true');
    }
  });
  return '已隐藏 ' + n + ' 个圆圈';
};
let IS_BROWSER = !api;

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => [...(r || document).querySelectorAll(s)];
