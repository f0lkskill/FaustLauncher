/* ==============================================================================
 * js/core/utils.js — 通用工具函数
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 转义/提示条(esc / toast / toastTop)、异步兜底超时 withTimeout
 *   · 远程图标统一走后端 get_icon(带磁盘缓存)批量补水 hydrateIcons
 *   · 字节/速率格式化, 以及路径显示缩写 shortPath
 * 本文件提供:
 *  函数: esc / normalizeTags / normalizeTagsStyle / tagsBadgesHtml / toast / toastTop / withTimeout / hydrateIcons / fmtBytes / fmtSpeed / shortPath /
 *        itemFilterTags / collectFilterTags / itemBlockedByTags / syncTagFilterButton / closeTagFilterMenu / openTagFilterMenu
 * 依赖: 依赖 bootstrap.js(api)
 * 加载顺序: 3/22    (拆分自原 app.js 行 242-313 + 1972-1988)
 * ============================================================================== */
'use strict';

// ---------------- 工具函数 ----------------
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// 外部链接白名单: 只接受 http/https/mailto (裸 www. 补 http://)。
// 空值、#、相对路径、javascript: 等一律返回空串, 避免点击后跳回启动器自身页面。
function normalizeExternalUrl(url) {
  let raw = String(url == null ? '' : url).trim();
  if (!raw) return '';
  if (/^www\./i.test(raw)) raw = 'http://' + raw;
  try {
    const parsed = new URL(raw);
    if (!/^(https?:|mailto:)$/i.test(parsed.protocol)) return '';
    return parsed.href;
  } catch (e) {
    return '';
  }
}

// 交给系统默认浏览器打开; 不在 pywebview 窗口内导航。
function openExternalUrl(url) {
  const target = normalizeExternalUrl(url);
  if (!target) return false;
  if (typeof api !== 'undefined' && api && typeof api.open_url === 'function') {
    Promise.resolve(api.open_url(target)).catch(e => {
      if (typeof toast === 'function') toast('打开链接失败: ' + String(e), 'error');
    });
  } else {
    window.open(target, '_blank', 'noopener,noreferrer');
  }
  return true;
}

const TAG_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/;

function normalizeTags(tags) {
  let values = tags;
  if (typeof values === 'string') values = values.split(/[,，\n\r]+/);
  if (!Array.isArray(values)) return [];
  const seen = new Set();
  const result = [];
  values.forEach(raw => {
    if (typeof raw !== 'string') return;
    const tag = raw.trim();
    if (!tag || tag.length > 32 || seen.has(tag) || result.length >= 8) return;
    seen.add(tag);
    result.push(tag);
  });
  return result;
}

function normalizeTagsStyle(styles) {
  if (!styles || typeof styles !== 'object' || Array.isArray(styles)) return {};
  const result = {};
  Object.entries(styles).forEach(([rawTag, rawColor]) => {
    if (Object.keys(result).length >= 64) return;
    const tags = normalizeTags([rawTag]);
    const color = String(rawColor == null ? '' : rawColor).trim();
    if (tags.length && TAG_COLOR_RE.test(color)) result[tags[0]] = color;
  });
  return result;
}

function _tagHexRgba(color, alpha) {
  let hex = color.slice(1);
  if (hex.length === 3) hex = hex.split('').map(c => c + c).join('');
  const n = parseInt(hex, 16);
  return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + alpha + ')';
}

function tagsBadgesHtml(tags, styles) {
  const styleMap = normalizeTagsStyle(styles);
  return normalizeTags(tags).map(tag => {
    const color = styleMap[tag] || (tag === TAG_FILTER_NEW ? TAG_FILTER_NEW_COLOR : '');
    const inline = color
      ? ' style="--tag-color:' + color + ';--tag-bg:' + _tagHexRgba(color, 0.14) +
        ';--tag-border:' + _tagHexRgba(color, 0.55) + '"'
      : '';
    return '<span class="res-tag-badge"' + inline + '>' + esc(tag) + '</span>';
  }).join('');
}

// icon: 可选, icons.js 里的图标名 (为兼容原有调用, 放在末尾)
function toast(msg, type = 'info', ms = 3200, icon = '') {
  const box = $('#toasts');
  // 正在淡出的旧提示已经不可见却仍占着布局，会把新提示往下顶；
  // 新提示出现时直接摘掉它们，保证最新一条贴着顶部。
  box.querySelectorAll('.toast.out').forEach(old => old.remove());
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.innerHTML = (icon ? iconSvg(icon) : '') + esc(msg);
  box.appendChild(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 320); }, ms);
}

function toastTop(msg, type = 'info', ms = 3200, icon = '') {
  let box = document.getElementById('toasts-top');
  if (!box) {
    box = document.createElement('div');
    box.id = 'toasts-top';
    document.body.appendChild(box);
  }
  // 同 toast(): 清掉占位但已不可见的旧提示。
  box.querySelectorAll('.toast.out').forEach(old => old.remove());
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.innerHTML = (icon ? iconSvg(icon) : '') + esc(msg);
  box.appendChild(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 320); }, ms);
}

function withTimeout(p, ms, fallback) {
  // 网络请求兜底超时: 防止云端慢/断网导致页面卡死
  return Promise.race([
    Promise.resolve(p),
    new Promise(res => setTimeout(() => res(fallback), ms)),
  ]);
}

// 1x1 透明图: 图标加载期间拿它占位, 配合 .icon-loading 显示转圈动画
const ICON_BLANK = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

// 图标进入"加载中": 转圈动画 (避免先显示占位图再跳变)
function setIconLoading(img) {
  if (!img) return;
  img.classList.remove('icon-fade');
  img.classList.add('icon-loading');
  img.src = ICON_BLANK;
}

// 图标到手: 落图 + 淡入; uri 为空则回退项目图标
function setIconReady(img, uri) {
  if (!img) return;
  img.classList.remove('icon-loading');
  img.src = uri || PROJECT_ICON;
  img.classList.remove('icon-fade');
  void img.offsetWidth;              // 强制重排, 让淡入动画能重播
  img.classList.add('icon-fade');
}

// 项目图标统一刷新: PROJECT_ICON 拿到 (或变化) 之后, 把页面上所有标了 data-project-icon 的
// 图标重挂一遍 —— 万一某窗口/面板在 bootstrap 之前就渲染了 (那时还是默认路径), 也不会停在坏图上。
function refreshProjectIcons() {
  try {
    document.querySelectorAll('img[data-project-icon]').forEach(img => {
      if (img.getAttribute('src') !== PROJECT_ICON) img.src = PROJECT_ICON;
    });
  } catch (e) {}
}

// ---------------- 远程图标水合 ----------------
// 启动时序保护 (2026-09-25 修「首次进入图标初始化错误」):
//   ① 闸门: 先等 app 就绪 (BOOT 拿到 = 后端 js_api 真的能用) 再等 HYDRATE_GATE_DELAY_MS。
//      启动瞬间后端还在忙 (加载插件/查更新), 这时候几十个图标一起砸过去 -> 蓝奏云限流或
//      超时 -> 失败结果被后端负缓存 60 秒 -> 首次进入图标全成兜底图, 要等一会儿或重进页面
//      才恢复。所以第一次水合整体延后, 并限制并发, 给后端留出喘息时间。
//   ② 限并发 + 错开: 同时最多 ICON_MAX_CONCURRENT 个 get_icon, 其余排队, 每次开始前错开
//      ICON_QUEUE_STAGGER_MS, 避免"46 个图标 ≈ 200+ 请求"的冷启动集中打击。
//   ③ 失败自愈: 单次失败**不卡住 spinner** (立刻回退兜底图), 之后按 ICON_RETRY_DELAYS
//      后台重试; 重试成功就把它写回当前 DOM 里所有同 url 的图标 (后端负缓存只有 60 秒,
//      最后一次重试能兜住), 不需要用户重进页面。
let APP_READY = false;                       // app.js 的 startupFinish 里置 true
const HYDRATE_GATE_DELAY_MS = 900;           // app 就绪后再等一会儿才开始拉图标
const ICON_GATE_MAX_WAIT_MS = 8000;          // 就绪信号一直没来也要放行 (避免图标永不加载)
const ICON_MAX_CONCURRENT = 6;               // 并发上限（后端已改多连接并发下载，可放宽）
const ICON_QUEUE_STAGGER_MS = 60;            // 排队任务开始前错开的时间
const ICON_TIMEOUT_MS = 20000;               // 单个图标请求超时（冷 CDN 首包可能很慢）
const ICON_RETRY_DELAYS = [5000, 20000, 65000];  // 失败后的后台重试退避
//   最后一次 65s 是刻意跨过后端的图标负缓存 (NEGATIVE_TTL=60s), 否则重试必然瞬时失败

let _iconGatePromise = null;
let _iconRunning = 0;
const _iconQueue = [];
const _iconUriCache = new Map();     // url -> data URI
const _iconPending = new Map();      // url -> Promise<data URI>

// 闸门: 等 app 就绪 + 再等一会儿; 超时兜底放行
function iconGate() {
  if (!_iconGatePromise) {
    _iconGatePromise = new Promise(res => {
      const t0 = Date.now();
      const wait = () => {
        if (APP_READY) { setTimeout(res, HYDRATE_GATE_DELAY_MS); return; }
        if (Date.now() - t0 >= ICON_GATE_MAX_WAIT_MS) { APP_READY = true; res(); return; }
        setTimeout(wait, 200);
      };
      wait();
    });
  }
  return _iconGatePromise;
}

// 队列: 限并发 + 错开开始时间
function _iconEnqueue(task) {
  return new Promise((resolve, reject) => {
    _iconQueue.push({ task, resolve, reject });
    _iconPump();
  });
}

function _iconPump() {
  if (_iconRunning >= ICON_MAX_CONCURRENT || !_iconQueue.length) return;
  const job = _iconQueue.shift();
  _iconRunning++;
  setTimeout(() => {
    Promise.resolve()
      .then(job.task)
      .then(v => { _iconRunning--; job.resolve(v); _iconPump(); },
            e => { _iconRunning--; job.reject(e); _iconPump(); });
  }, ICON_QUEUE_STAGGER_MS);
}

// 重试成功后写回 DOM: 页面上所有还挂着同一 url 的图标一起补上
function _applyIconToDom(url, uri) {
  if (!uri) return;
  try {
    document.querySelectorAll('img[data-icon-url]').forEach(img => {
      if (img.getAttribute('data-icon-url') === url) setIconReady(img, uri);
    });
  } catch (e) {}
}

// 单次请求 (+ 失败后按退避后台重试; 重试不占用 spinner/不阻塞调用方)
function _iconFetch(url, name, attempt) {
  return withTimeout(api.get_icon(url, name), ICON_TIMEOUT_MS, '')
    .catch(() => '')
    .then(uri => {
      if (uri) return uri;
      const delay = ICON_RETRY_DELAYS[attempt];
      if (delay != null) {
        setTimeout(() => {
          _iconEnqueue(() => _iconFetch(url, name, attempt + 1))
            .then(again => {
              if (again) { _iconUriCache.set(url, again); _applyIconToDom(url, again); }
            })
            .catch(() => {});
        }, delay);
      }
      return '';
    });
}

// 图标解析统一入口: 同一个 url 并发只请求一次, 成功结果缓存在内存
// (解析完成 = 第一次尝试结束; 失败的重试在后台跑, 不拖着调用方)
function resolveIconUri(url, name) {
  if (!url) return Promise.resolve('');
  if (_iconUriCache.has(url)) return Promise.resolve(_iconUriCache.get(url));
  if (_iconPending.has(url)) return _iconPending.get(url);
  const p = iconGate()
    .then(() => _iconEnqueue(() => _iconFetch(url, name, 0)))
    .then(uri => {
      _iconPending.delete(url);
      if (uri) _iconUriCache.set(url, uri);
      return uri || '';
    })
    .catch(() => { _iconPending.delete(url); return ''; });
  _iconPending.set(url, p);
  return p;
}

// 图标走后端 get_icon (带磁盘缓存), 避免每次渲染都重新下载远程图标
// 加载期间先播转圈动画; 返回 Promise 数组, 便于调用方在图标全部加载完成后才结束 loading
function hydrateIcons(root) {
  const promises = [];
  if (!api) return promises;
  const imgs = (root || document).querySelectorAll('img[data-icon-url]');
  imgs.forEach(img => {
    const url = img.getAttribute('data-icon-url');
    const name = img.getAttribute('data-icon-name') || '';
    if (!url) return;
    setIconLoading(img);
    promises.push(resolveIconUri(url, name).then(uri => {
      setIconReady(img, uri);
      // 下载任务抽屉: 顺带把结果记到任务上, 下次渲染直接用
      const taskId = img.getAttribute('data-icon-task');
      if (taskId && typeof downloadTasks !== 'undefined') {
        const task = downloadTasks.find(x => x.id === taskId);
        if (task) task.iconUri = uri || '';
      }
    }));
  });
  return promises;
}

function fmtBytes(n) {
  if (n == null) return '-';
  n = Number(n);
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
}

// 后端 speed 单位是 KB/s (非字节)
function fmtSpeed(kbps) {
  kbps = Number(kbps) || 0;
  if (kbps >= 1024) return (kbps / 1024).toFixed(2) + ' MB/s';
  if (kbps >= 1) return kbps.toFixed(1) + ' KB/s';
  return Math.round(kbps * 1024) + ' B/s';
}

// ---- 路径显示缩写(过长路径中间省略) ----
function shortPath(p) {
    p = String(p || '');
    const parts = p.split(/[\\/]/);
    const fileName = parts.slice(-1)[0]; // 获取最后一级
    
    // 如果整个路径长度小于等于10，直接返回
    if (p.length <= 10) return p;
    
    // 获取路径部分（不含文件名）
    const pathPart = parts.slice(0, -1).join('/');
    // 路径部分取前10个字符，加上文件名
    if (pathPart.length > 10) {
        return pathPart.substring(0, 10) + '.../' + fileName.substring(0, 5) + '...';
    }
    return p;
}

// ---- 悬浮提示 (data-tip) ----
// 任何元素加 data-tip="文字" 就能有提示。用 body 下的 fixed 图层而不是 CSS 伪元素,
// 因为工具栏、面板、列表容器都带 overflow 裁切, 伪元素的提示会被切掉。
// 事件委托挂在 document 上, 后动态插入的按钮同样生效, 不需要重新绑定。
(function () {
  let layer = null;
  let timer = null;
  let current = null;

  function ensureLayer() {
    if (!layer) {
      layer = document.createElement('div');
      layer.className = 'tip-layer';
      document.body.appendChild(layer);
    }
    return layer;
  }

  function place(el) {
    const l = ensureLayer();
    const r = el.getBoundingClientRect();
    const lr = l.getBoundingClientRect();
    let left = r.left + r.width / 2 - lr.width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - lr.width - 8));
    // 默认在下方; 贴底了就翻到上方
    let top = r.bottom + 8;
    if (top + lr.height > window.innerHeight - 8) top = r.top - lr.height - 8;
    l.style.left = left + 'px';
    l.style.top = Math.max(8, top) + 'px';
  }

  function show(el) {
    const text = el.getAttribute('data-tip');
    if (!text) return;
    const l = ensureLayer();
    l.textContent = text;
    l.classList.add('on');
    place(el);            // 先上屏才能量出宽度, 再校正一次位置
    place(el);
  }

  function hide() {
    clearTimeout(timer);
    timer = null;
    current = null;
    if (layer) layer.classList.remove('on');
  }

  document.addEventListener('mouseover', function (e) {
    const el = e.target && e.target.closest && e.target.closest('[data-tip]');
    if (!el || el === current) return;
    current = el;
    clearTimeout(timer);
    timer = setTimeout(function () { if (current === el) show(el); }, 240);
  });

  document.addEventListener('mouseout', function (e) {
    const el = e.target && e.target.closest && e.target.closest('[data-tip]');
    if (!el) return;
    // 在提示元素内部挪动时不闪烁
    if (e.relatedTarget && el.contains(e.relatedTarget)) return;
    hide();
  });

  document.addEventListener('mousedown', hide, true);
  window.addEventListener('blur', hide);
})();

// ---- 标签筛选 ----
// 标签默认全部开启 (hiddenTags 为空), 用户关闭某个标签后隐藏带该标签的资源;
// "新发布" 同时兼容云端标签和条目上的 is_new 徽标。
const TAG_FILTER_NEW = '新发布';
const TAG_FILTER_NEW_COLOR = '#22c55e';   // "新发布" 默认绿色标签
let _tagFilterMenu = null;

function itemFilterTags(item) {
  const tags = normalizeTags(item && item.tags);
  if (item && item.is_new && tags.indexOf(TAG_FILTER_NEW) === -1) tags.push(TAG_FILTER_NEW);
  return tags;
}

function collectFilterTags(items) {
  const result = [];
  const seen = new Set();
  (items || []).forEach(item => {
    itemFilterTags(item).forEach(tag => {
      if (!tag || seen.has(tag)) return;
      seen.add(tag);
      result.push(tag);
    });
  });
  return result;
}

function itemBlockedByTags(item, hiddenTags) {
  if (!hiddenTags || !hiddenTags.size) return false;
  return itemFilterTags(item).some(tag => hiddenTags.has(tag));
}

function syncTagFilterButton(btn, hiddenTags, availableTags) {
  if (!btn) return;
  const hiddenCount = (availableTags || []).filter(tag => hiddenTags && hiddenTags.has(tag)).length;
  btn.classList.toggle('has-filter', hiddenCount > 0);
  btn.classList.toggle('menu-open', !!(_tagFilterMenu && _tagFilterMenu.anchor === btn));
  btn.setAttribute('aria-expanded', (_tagFilterMenu && _tagFilterMenu.anchor === btn) ? 'true' : 'false');
}

function closeTagFilterMenu(immediate) {
  if (!_tagFilterMenu) return;
  const menu = _tagFilterMenu;
  _tagFilterMenu = null;
  document.removeEventListener('mousedown', menu.onOutside, true);
  document.removeEventListener('keydown', menu.onKey, true);
  document.removeEventListener('scroll', menu.onScroll, true);
  window.removeEventListener('resize', menu.onClose);
  window.removeEventListener('blur', menu.onClose);
  if (menu.anchor) {
    menu.anchor.classList.remove('menu-open');
    menu.anchor.setAttribute('aria-expanded', 'false');
  }
  const el = menu.el;
  if (!el || !el.parentNode) return;
  const remove = () => {
    if (el.parentNode) el.parentNode.removeChild(el);
  };
  // 重新打开另一个菜单时直接移除旧节点, 避免两个菜单重叠; 正常关闭播放淡出动画
  if (immediate) {
    remove();
    return;
  }
  el.classList.add('closing');
  el.addEventListener('animationend', remove, { once: true });
  setTimeout(remove, 200);
}

function openTagFilterMenu(anchor, tags, styles, hiddenTags, onChange) {
  if (!anchor) return;
  if (_tagFilterMenu && _tagFilterMenu.anchor === anchor) {
    closeTagFilterMenu();
    return;
  }
  closeTagFilterMenu(true);

  const styleMap = normalizeTagsStyle(styles);
  const menu = document.createElement('div');
  menu.className = 'tag-filter-menu';
  menu.setAttribute('role', 'menu');
  menu.innerHTML =
    '<div class="tag-filter-head">' +
      '<span>标签筛选</span>' +
      '<button class="tag-filter-reset" type="button">全部显示</button>' +
    '</div>' +
    '<div class="tag-filter-items"></div>';

  const itemsBox = menu.querySelector('.tag-filter-items');
  const resetBtn = menu.querySelector('.tag-filter-reset');

  function renderRows() {
    if (!tags.length) {
      itemsBox.innerHTML = '<div class="tag-filter-empty">当前没有可筛选的标签</div>';
      resetBtn.hidden = true;
      return;
    }
    itemsBox.innerHTML = tags.map(tag => {
      const on = !hiddenTags.has(tag);
      const color = styleMap[tag] || (tag === TAG_FILTER_NEW ? TAG_FILTER_NEW_COLOR : '');
      return '<button class="tag-filter-item' + (on ? '' : ' off') + '" type="button"' +
          ' role="menuitemcheckbox" aria-checked="' + on + '" data-tag="' + esc(tag) + '">' +
        '<span class="tag-filter-check">' + (on ? iconSvg('checkOne') : '') + '</span>' +
        '<span class="tag-filter-dot"' +
          (color ? ' style="--tag-filter-color:' + esc(color) + '"' : '') + '></span>' +
        '<span class="tag-filter-label">' + esc(tag) + '</span>' +
      '</button>';
    }).join('');
    resetBtn.hidden = !tags.some(tag => hiddenTags.has(tag));
  }

  function notifyChange() {
    if (typeof onChange === 'function') onChange();
  }

  itemsBox.addEventListener('click', (e) => {
    const row = e.target && e.target.closest ? e.target.closest('.tag-filter-item') : null;
    if (!row) return;
    const tag = row.dataset.tag;
    if (hiddenTags.has(tag)) hiddenTags.delete(tag);
    else hiddenTags.add(tag);
    renderRows();
    notifyChange();
  });

  resetBtn.addEventListener('click', () => {
    hiddenTags.clear();
    renderRows();
    notifyChange();
  });

  renderRows();
  document.body.appendChild(menu);

  const rect = anchor.getBoundingClientRect();
  const menuRect = menu.getBoundingClientRect();
  let left = rect.left;
  if (left + menuRect.width > window.innerWidth - 8) left = window.innerWidth - menuRect.width - 8;
  let top = rect.bottom + 6;
  if (top + menuRect.height > window.innerHeight - 8) top = rect.top - menuRect.height - 6;
  menu.style.left = Math.max(8, left) + 'px';
  menu.style.top = Math.max(8, top) + 'px';

  const onOutside = (e) => {
    if (menu.contains(e.target) || anchor.contains(e.target)) return;
    closeTagFilterMenu();
  };
  const onKey = (e) => {
    if (e.key === 'Escape') {
      closeTagFilterMenu();
      anchor.focus();
    }
  };
  const onScroll = (e) => {
    if (menu.contains(e.target)) return;
    closeTagFilterMenu();
  };
  const onClose = () => closeTagFilterMenu();

  _tagFilterMenu = { el: menu, anchor, onOutside, onKey, onScroll, onClose };
  anchor.classList.add('menu-open');
  anchor.setAttribute('aria-expanded', 'true');
  document.addEventListener('mousedown', onOutside, true);
  document.addEventListener('keydown', onKey, true);
  document.addEventListener('scroll', onScroll, true);
  window.addEventListener('resize', onClose);
  window.addEventListener('blur', onClose);
}
// ---------------- 分页器（页数多时折叠中间页码） ----------------
/* 固定尺寸的方形页码按钮: 数字位数不同也不改变按钮大小; 页数多时首页/末页 +
   当前页前后各一个, 中间折成 …。opts: { page, totalPages, onChange(page) } */
function renderPager(container, opts) {
  if (!container) return;
  const o = opts || {};
  const total = Math.max(1, Math.floor(o.totalPages || 1));
  const page = Math.min(Math.max(1, Math.floor(o.page || 1)), total);
  const onChange = typeof o.onChange === 'function' ? o.onChange : function () {};

  // 翻页时高亮块要从旧位置平滑滑到新位置: 先记住旧块相对容器的位置
  let prevThumb = null;
  (function () {
    const t = container.querySelector('.pg-thumb');
    if (!t) return;
    const cr = container.getBoundingClientRect();
    const tr = t.getBoundingClientRect();
    if (tr.width > 0) prevThumb = { x: tr.left - cr.left, y: tr.top - cr.top, w: tr.width, h: tr.height };
  })();
  container.innerHTML = '';

  function btn(text, disabled, onClick, extraClass) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = text;
    if (disabled) b.disabled = true;
    if (onClick) b.onclick = onClick;
    if (extraClass) b.className = extraClass;
    container.appendChild(b);
    return b;
  }
  function arrow(dir, disabled, onClick) {
    const b = btn('', disabled, onClick, 'pg-arrow ' + dir);
    return b;
  }
  function gap() {
    const s = document.createElement('span');
    s.className = 'pg-gap';
    s.textContent = '…';
    container.appendChild(s);
  }

  arrow('prev', page <= 1, function () { if (page > 1) onChange(page - 1); });

  let start, end;
  if (total <= 7) { start = 1; end = total; }
  else if (page <= 4) { start = 1; end = 5; }
  else if (page >= total - 3) { start = total - 4; end = total; }
  else { start = page - 1; end = page + 1; }

  if (start > 1) {
    btn('1', false, function () { onChange(1); });
    if (start > 2) gap();
  }
  for (let i = Math.max(start, 1); i <= Math.min(end, total); i++) {
    const b = btn(String(i), false, function (n) { return function () { onChange(n); }; }(i));
    if (i === page) b.classList.add('active');
  }
  if (end < total) {
    if (end < total - 1) gap();
    btn(String(total), false, function () { onChange(total); });
  }

  arrow('next', page >= total, function () { if (page < total) onChange(page + 1); });

  const activeBtn = container.querySelector('button.active');
  if (activeBtn) {
    const thumb = document.createElement('span');
    thumb.className = 'pg-thumb';
    thumb.setAttribute('aria-hidden', 'true');
    container.insertBefore(thumb, container.firstChild);

    function place(btn, withTransition) {
      const cr = container.getBoundingClientRect();
      const r = btn.getBoundingClientRect();
      // 容器不可见时(rect 全 0)别乱放, 等下次渲染再定位
      if (!cr.width || !r.width) return;
      thumb.style.transition = withTransition ? '' : 'none';
      thumb.style.width = r.width + 'px';
      thumb.style.height = r.height + 'px';
      thumb.style.transform = 'translate(' + (r.left - cr.left) + 'px,' + (r.top - cr.top) + 'px)';
    }

    if (prevThumb) {
      // 先把块放回上一次的位置(无动画), 下一帧再挪到新位置(有动画)
      thumb.style.transition = 'none';
      thumb.style.width = prevThumb.w + 'px';
      thumb.style.height = prevThumb.h + 'px';
      thumb.style.transform = 'translate(' + prevThumb.x + 'px,' + prevThumb.y + 'px)';
      void thumb.offsetWidth;
      requestAnimationFrame(function () { place(activeBtn, true); });
    } else {
      place(activeBtn, false);
      requestAnimationFrame(function () { thumb.style.transition = ''; });
    }
  }
}
