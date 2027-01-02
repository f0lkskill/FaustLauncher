/* ==============================================================================
 * js/features/home.js — 主页与整体渲染入口
 * ------------------------------------------------------------------------------
 * 职责:
 *   · render(): 依据 BOOT 数据渲染版本号、快捷方式、工具、设置等全部区块
 *   · 更新内容(changelog)的极简 Markdown 渲染 mdToHtml
 *   · 随机推荐: 候选池、抽取、渲染与刷新
 * 本文件提供:
 *  函数: render / mdToHtml / loadHomeExtras / initHeroGreeting / playHeroGreeting / pickRecItem / loadRecommend / refreshRecommend / renderRecommend
 *  状态/常量: recPool
 * 依赖: 依赖 bootstrap/state/utils/theme/features.* (运行时调用)
 * 加载顺序: 19/22    (拆分自原 app.js 行 1771-1971)
 * ============================================================================== */
'use strict';

// ---------------- 渲染 ----------------
function render() {
  const b = BOOT;
  // 版本 (关于页版本号由 get_contributors 提供, 主页版本卡在这里更新)
  const sv = $('#stat-version');
  if (sv) sv.textContent = b.version;
  // 背景色
  applyTheme(b.bg_color);
  applyGlassFactor();
  applyControlOpacity();
  applyHwAccel();
  applyFrameLimit();
  // 项目图标 (后端 data URI, 供下载中心/推荐卡图标回退)
  if (b.icon_uri) {
    PROJECT_ICON = b.icon_uri;
    const heroImg = document.querySelector('.hero-aside .hero-bg-icon');
    if (heroImg) heroImg.src = b.icon_uri;
    const brandImg = document.querySelector('.brand-icon');
    if (brandImg) brandImg.src = b.icon_uri;
    const tbIcon = document.querySelector('#titlebar .tb-icon');
    if (tbIcon) tbIcon.src = b.icon_uri;
  }
  // 状态芯片 (游戏路径实时从后端读取, 自动填充/设置修改都会同步)
  updatePathChip();
  // 主页称呼 (玩家名) + 快捷方式 & 工具
  updateHeroUser();
  // 随机提示: 打字机动画 (文本来自 config/loadingText.json)
  initHeroGreeting();
  playHeroGreeting();
  updateSourceChip();
  // 项目图标: 拿到 bootstrap 的 data URI 后, 把所有标记过的项目图标重挂一遍
  refreshProjectIcons();
  // 游戏路径: 先锁界面 (窗口等 splash 收尾后再弹, 见 app.js 的 showPathGate)
  armPathGate();
  renderFeatures(b.features);
  renderTools(b.tools);
  // 设置
  renderSettings(b.settings_schema);
  // 皮肤: 按 settings.json 里的皮肤设置加载覆盖层样式 (之后可在"玻璃窗"里随时切换)
  if (typeof applyBootSkin === 'function') applyBootSkin(b.active_skin || '');
  // 启动/汉化按钮: 初始化不做游戏进程检测, 直接显示"可以启动游戏"
  // (检测会误报"仍在运行", 首屏被画成"关闭游戏"就点不动了; 之后由后端事件更新)
  if (typeof syncLaunchButtonsOnBoot === 'function') syncLaunchButtonsOnBoot();
  else if (typeof syncLaunchButtons === 'function') syncLaunchButtons();
  // 欢迎音效提示
  if (IS_BROWSER) toast('浏览器预览模式, 部分功能不可用', 'warn', 4000);
}

// ---------------- 主页: 随机提示 (打字机动画) ----------------
// 文本来源: 后端 get_loading_texts() 读取 config/loadingText.json。
// 点击文本随机换一条重播; 切回主页时也会重播。
const HERO_TIP_FALLBACK = '让每一个但丁都解放双手，专心坐牢';
let _heroTipTexts = null;    // 已拉取的提示列表 (null 表示尚未成功拿到)
let _heroTipLoading = null;  // 正在进行的拉取 Promise (去重)
let _heroTipTimer = null;    // 当前逐字定时器
let _heroTipSeq = 0;         // 播放令牌: 新播放/点击打断旧动画
let _heroTipLast = -1;       // 上一条索引, 尽量避免连续重复

async function loadHeroGreetingTexts() {
  if (Array.isArray(_heroTipTexts)) return _heroTipTexts;
  if (_heroTipLoading) return _heroTipLoading;
  if (typeof api === 'undefined' || !api || typeof api.get_loading_texts !== 'function') {
    return [];
  }
  _heroTipLoading = withTimeout(api.get_loading_texts(), 6000, null)
    .then(list => {
      if (!Array.isArray(list)) return [];
      // 过滤空串/非字符串, 保留原始文本内容 (包括零宽字符)
      _heroTipTexts = list.filter(t => typeof t === 'string' && t.trim());
      return _heroTipTexts;
    })
    .catch(() => [])
    .finally(() => { _heroTipLoading = null; });
  return _heroTipLoading;
}

function pickHeroTip(list) {
  if (!list || !list.length) return '';
  let idx = Math.floor(Math.random() * list.length);
  // 多条时避开上一条, 避免点击后看起来"没换"
  if (list.length > 1 && idx === _heroTipLast) {
    idx = (idx + 1 + Math.floor(Math.random() * (list.length - 1))) % list.length;
  }
  _heroTipLast = idx;
  return list[idx];
}

// 逐字停顿: 整体节奏偏快, 标点处稍作停顿, 其余带轻微随机抖动, 模拟自然书写
function heroTipDelay(ch) {
  if (/[，。！？；：、,.!?;:…]/.test(ch)) return 60 + Math.random() * 55;
  if (/[—～~]/.test(ch)) return 36 + Math.random() * 28;
  if (/[“”"'‘’《》「」『』（）()【】]/.test(ch)) return 22 + Math.random() * 20;
  if (/\s/.test(ch)) return 10 + Math.random() * 12;
  return 16 + Math.random() * 22;
}

function typeHeroGreeting(text, seq) {
  const box = document.getElementById('greetings');
  const textEl = document.getElementById('greetings-text');
  if (!box || !textEl) return;
  box.classList.remove('wave');
  textEl.textContent = '';
  box.setAttribute('aria-label', text);
  const chars = Array.from(text);
  let i = 0;
  const step = () => {
    if (seq !== _heroTipSeq) return;
    if (i >= chars.length) {
      _heroTipTimer = null;
      // 整句打完后进入循环波浪弹跳, 每个字按索引错开延迟依次起跳
      box.classList.add('wave');
      return;
    }
    // 每个字符独立成 span, 进入时播位移 + 淡入; --i 供波浪动画错峰
    const idx = i++;
    const span = document.createElement('span');
    span.className = 'greet-ch';
    span.style.setProperty('--i', String(idx));
    span.textContent = chars[idx];
    textEl.appendChild(span);
    _heroTipTimer = setTimeout(step, heroTipDelay(chars[idx]));
  };
  _heroTipTimer = setTimeout(step, 120 + Math.random() * 80);
}

async function playHeroGreeting() {
  const box = document.getElementById('greetings');
  const textEl = document.getElementById('greetings-text');
  if (!box || !textEl) return;
  // 递增令牌: 旧的逐字定时器或未完成的拉取立即失效
  const seq = ++_heroTipSeq;
  if (_heroTipTimer) { clearTimeout(_heroTipTimer); _heroTipTimer = null; }
  box.classList.remove('wave');
  textEl.textContent = '';
  const list = await loadHeroGreetingTexts();
  if (seq !== _heroTipSeq) return;
  // 没有可用配置时退回原主页标语, 不让英雄区空着
  const text = (list && list.length) ? pickHeroTip(list) : HERO_TIP_FALLBACK;
  typeHeroGreeting(text, seq);
}

function initHeroGreeting() {
  const box = document.getElementById('greetings');
  if (!box || box.dataset.greetBound === '1') return;
  box.dataset.greetBound = '1';
  box.addEventListener('click', () => { playHeroGreeting(); });
  box.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      playHeroGreeting();
    }
  });
  // 提前拉取, 首次播放时无需等待
  loadHeroGreetingTexts();
}

// ---------------- 主页: 更新内容 / 随机推荐 ----------------

function mdToHtml(md) {
  if (!md) return '<span class="changelog-empty">啊呀，看起来这里什么都没有呢...</span>';
  const lines = String(md).replace(/\r/g, '').split('\n');
  let html = '';
  let inList = false;
  const closeList = () => { if (inList) { html += '</ul>'; inList = false; } };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { closeList(); continue; }
    const h = /^(#{1,3})\s+(.*)/.exec(line);
    if (h) { closeList(); const lv = h[1].length + 2; html += '<h' + lv + '>' + esc(h[2]) + '</h' + lv + '>'; continue; }
    const li = /^[-*]\s+(.*)/.exec(line);
    if (li) { if (!inList) { html += '<ul>'; inList = true; } html += '<li>' + esc(li[1]) + '</li>'; continue; }
    closeList();
    html += '<p>' + esc(line) + '</p>';
  }
  closeList();
  return html;
}

let _homeChangelogSeq = 0;

// 主页业务卡片状态: loading 只显示蒙层转圈且不可点击，ready 后才展示内容并允许交互，
// failed 才展示初始化失败占位文本（同样不允许点击）。
function setHomeCardState(id, state) {
  const frame = document.getElementById(id);
  if (!frame) return;
  frame.dataset.state = state;
  const loading = state === 'loading';
  frame.setAttribute('aria-busy', loading ? 'true' : 'false');
  if (state === 'ready') {
    frame.setAttribute('aria-disabled', 'false');
    frame.classList.toggle('clickable', id === 'stat-version-card');
    hideFrameLoading(frame);
    return;
  }
  frame.setAttribute('aria-disabled', 'true');
  frame.classList.remove('clickable');
  if (loading) showFrameLoading(frame);
  else hideFrameLoading(frame);
}

async function loadHomeExtras() {
  const body = $('#changelog-body');
  const seq = ++_homeChangelogSeq;
  setHomeCardState('stat-version-card', 'loading');
  if (!api) {
    if (body) body.innerHTML = '<span class="changelog-empty">浏览器预览模式</span>';
    setHomeCardState('stat-version-card', 'failed');
    return;
  }
  try {
    const md = await withTimeout(api.get_changelog(), 60000, null);
    if (seq !== _homeChangelogSeq) return;
    const text = typeof md === 'string' ? md.trim() : '';
    if (!text) {
      if (body) body.innerHTML = '<span class="changelog-empty">' + icoText('caution', md == null ? '更新内容加载超时' : '更新内容加载失败') + '</span>';
      setHomeCardState('stat-version-card', 'failed');
      return;
    }
    if (body) body.innerHTML = mdToHtml(text);
    setHomeCardState('stat-version-card', 'ready');
  } catch (e) {
    if (seq !== _homeChangelogSeq) return;
    if (body) body.innerHTML = '<span class="changelog-empty">' + icoText('caution', '更新内容加载失败: ' + esc(String(e))) + '</span>';
    setHomeCardState('stat-version-card', 'failed');
  }
}

function pickRecItem(x) {
  return {
    name: x.name || '未知',
    desc: x.desc || '',
    icon_url: x.icon_url || '',
    version: x.version || '',
    download_count: x.download_count || 0,
    authors: x.authors || {},
    url: x.dowload_url || x.download_url || '',
  };
}

let recPool = [];
let _recWatermarkSeq = 0;

// 清掉推荐卡右下角水印 (出错/空推荐时)
function clearRecommendWatermark() {
  _recWatermarkSeq++;
  const wm = $('#rec-watermark');
  if (wm) wm.classList.remove('show');
  const img = $('#rec-watermark-img');
  if (img) img.removeAttribute('src');
}

// 推荐卡右下角资源图标水印: 缩放 + 透明度渐入 (与 Hero 图标蒙版同一思路)
function setRecommendWatermark(rec) {
  const wm = $('#rec-watermark');
  const img = $('#rec-watermark-img');
  if (!wm || !img) return Promise.resolve();
  const it = rec && rec.item;
  const url = it && it.icon_url;
  if (!url) { clearRecommendWatermark(); return Promise.resolve(); }
  // 令牌: 快速刷新推荐时丢弃过期的图标解析结果
  const token = ++_recWatermarkSeq;
  const apply = (src) => {
    if (token !== _recWatermarkSeq) return;
    // 同一张图只更新地址, 不重播淡入, 避免点击换推荐时水印闪烁
    const changed = img.getAttribute('src') !== src;
    if (changed) img.src = src;
    if (wm.classList.contains('show') && !changed) return;
    wm.classList.remove('show');
    void wm.offsetWidth;    // 重排, 让动画每次都能从缩放状态重播
    wm.classList.add('show');
  };
  return resolveIconUri(url, it.name || '')
    .then(uri => apply(uri || PROJECT_ICON))
    .catch(() => apply(PROJECT_ICON));
}

let _recRenderSeq = 0;

function setRecFailure(message) {
  _recRenderSeq++;
  clearRecommendWatermark();
  const body = $('#rec-body');
  if (body) {
    body.innerHTML = '<span class="changelog-empty">' + message + '</span>';
    body.onclick = null;
  }
  const foot = $('#rec-foot');
  if (foot) foot.innerHTML = '';
  setHomeCardState('rec-card', 'failed');
}

function _recKey(rec) {
  return rec && rec.item ? rec.kind + ':' + rec.item.name : '';
}

function pickRecommend() {
  if (!recPool.length) return null;
  let idx = Math.floor(Math.random() * recPool.length);
  if (recPool.length > 1) {
    const current = _recKey(typeof _currentRec !== 'undefined' ? _currentRec : null);
    let tries = 0;
    while (tries++ < recPool.length && _recKey(recPool[idx]) === current) {
      idx = (idx + 1) % recPool.length;
    }
  }
  return recPool[idx];
}

async function loadRecommend() {
  const seq = ++_recRenderSeq;
  const body = $('#rec-body');
  if (body) body.onclick = null;
  const foot = $('#rec-foot');
  if (foot) foot.innerHTML = '';
  clearRecommendWatermark();
  setHomeCardState('rec-card', 'loading');
  recPool = [];
  if (!api) {
    setRecFailure('浏览器预览模式');
    return;
  }
  let recErr = '';
  try {
    const [a, m] = await withTimeout(Promise.all([
      api.get_addon_list(), api.get_mod_list(),
    ]), 20000, { pages: [], error: 'timeout' });
    if (seq !== _recRenderSeq) return;
    if (a && a.error) recErr = '插件列表: ' + a.error + '；';
    if (m && m.error) recErr += 'Mod列表: ' + m.error + '；';
    const addons = ((a && a.pages) || []).flat()
      .filter(x => x && !x.disabled).map(x => ({ item: pickRecItem(x), kind: 'addon' }));
    const mods = ((m && m.pages) || []).flat()
      .filter(x => x && !x.disabled).map(x => ({ item: pickRecItem(x), kind: 'mod' }));
    recPool = addons.concat(mods);
  } catch (e) {
    if (seq !== _recRenderSeq) return;
    recErr = String(e && e.message || e);
  }
  if (seq !== _recRenderSeq) return;
  if (recPool.length) {
    try {
      renderRecommend(pickRecommend(), { loading: true });
    } catch (e) {
      setRecFailure(icoText('caution', '渲染失败: ' + esc(String(e && e.message || e))));
    }
  } else {
    setRecFailure(icoText('caution', recErr || '暂无推荐 (网络异常或加载超时)'));
  }
}

function refreshRecommend() {
  if (!recPool.length) {
    loadRecommend();
    return;
  }
  const next = pickRecommend();
  if (!next) return;
  // 候选只有当前这一条时不重画, 点击不应触发整卡刷新或图标闪烁
  if (recPool.length === 1 && _recKey(next) === _recKey(_currentRec)) return;
  renderRecommend(next);
}

function renderRecommend(rec, opts) {
  const fullLoading = !!(opts && opts.loading);
  const seq = ++_recRenderSeq;
  const frame = $('#rec-card');
  const body = $('#rec-body');
  const foot = $('#rec-foot');
  if (fullLoading) {
    clearRecommendWatermark();
    if (body) body.onclick = null;
    if (foot) foot.innerHTML = '';
    setHomeCardState('rec-card', 'loading');
  }
  if (!rec || !rec.item) {
    if (seq !== _recRenderSeq) return Promise.resolve();
    if (body) body.innerHTML = '<span class="changelog-empty">' + esc((rec && rec.error) || '暂无推荐') + '</span>';
    setHomeCardState('rec-card', 'failed');
    return Promise.resolve();
  }
  const it = rec.item;
  const iconUrl = it.icon_url || '';
  const rawAuthors = it.authors;
  const authors = (rawAuthors && typeof rawAuthors === 'object' && !Array.isArray(rawAuthors)) ? rawAuthors : {};
  const authorHtml = Object.entries(authors).map(([n, u]) => {
    const url = normalizeExternalUrl(u);
    const name = esc(n);
    if (!url) return '<span class="dc-author is-plain">' + name + '</span>';
    return '<a class="dc-author" href="' + esc(url) + '" target="_blank" rel="noreferrer">' + name + '</a>';
  }).join(' ');
  body.innerHTML =
    '<div class="rec-main">' +
      '<img class="rec-icon" src="' + PROJECT_ICON + '" alt="" ' +
        'data-icon-url="' + esc(iconUrl) + '" data-icon-name="' + esc(it.name) + '" ' +
        'onerror="this.src=\'' + PROJECT_ICON + '\'">' +
      '<div class="rec-info">' +
        '<div class="rec-badge">' + icoText(rec.kind === 'addon' ? 'boltOne' : 'moreApp', rec.kind === 'addon' ? '插件' : 'Mod') + '</div>' +
        '<div class="rec-title">' + esc(it.name) +
          (it.version ? ' <span class="rec-ver">v' + esc(it.version) + '</span>' : '') + '</div>' +
        '<div class="rec-count">' + icoText('downloadTwo', String(it.download_count || 0) + ' 次下载') + '</div>' +
      '</div>' +
    '</div>' +
    '<div class="rec-desc">' + esc(it.desc || '暂无描述') + '</div>' +
    (authorHtml ? '<div class="rec-authors">' + authorHtml + '</div>' : '');
  const iconDone = Promise.all(hydrateIcons(body)).catch(() => {});
  const watermarkDone = setRecommendWatermark(rec);
  foot.innerHTML = it.url
    ? '<button class="btn btn-primary btn-mini" id="rec-dl"' + (fullLoading ? ' disabled' : '') + '><svg class="ico" data-icon="download-two.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg> 下载</button>'
    : '';
  _currentRec = rec;
  body.onclick = (e) => {
    if (e.target.closest('#rec-dl') || e.target.closest('a') || e.target.closest('.dc-author')) return;
    if (frame.dataset.state !== 'ready') return;
    refreshRecommend();
  };
  const dl = $('#rec-dl');
  if (dl) {
    dl.onclick = (e) => {
      stopClick(e);   // 阻止冒泡(别换推荐) 并补一次点击音效
      if (!api) { toast('浏览器预览模式', 'warn'); return; }
      startDownloadItem(rec.kind, it);
    };
    // 已下载检测 (每次渲染都重新检测)
    if (api) {
      const key = rec.kind + ':' + it.name;
      if (downloadedSeen.has(key)) {
        applyDownloadedStyle(dl);
      } else {
        withTimeout(api.check_item_downloaded(rec.kind, it.name), 5000, { downloaded: false })
          .then(r => { if (r && r.downloaded) applyDownloadedStyle(dl); }).catch(() => {});
      }
    }
  }
  return Promise.all([iconDone, watermarkDone]).then(() => {
    if (seq !== _recRenderSeq) return;
    if (dl) dl.disabled = false;
    if (fullLoading) setHomeCardState('rec-card', 'ready');
  });
}
