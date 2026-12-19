/* ==============================================================================
 * js/features/downloads.js — 下载中心 + 下载任务抽屉
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 已下载标记(downloadedSeen)与随机推荐的状态联动
 *   · 下载任务列表模型、进度/失败/移除、FAB 与抽屉开合
 *   · 云端插件/Mod 列表(资源管理式布局): 搜索、分页、安装、详情模态
 * 本文件提供:
 *  函数: applyDownloadedStyle / markItemDownloaded / addDownloadTask / updateDownloadTask / failDownloadTask / removeDownloadTask / updateFabVisibility / maybeCloseDrawer / toggleDrawer / renderDownloadDrawer / startDownloadItem / updateDownloadCountDisplay / initDownloadCenter / loadDCDisplay / dcAvailableFilterTags / syncDCFilterButton / toggleDCFilterMenu / renderDCList / renderDCPagination / markCardInstalled / markCardIsNew / buildDCCard / dcAuthorLinks / openDcModal
 *  状态/常量: downloadedSeen / _currentRec / downloadTasks / dcKind / dcPage / dcSearch / dcAddonItems / dcModItems / dcAddonTagsStyle / dcModTagsStyle / dcHiddenTags
 * 依赖: 依赖 bootstrap/state/utils/ui.tilt
 * 加载顺序: 17/22    (拆分自原 app.js 行 1105-1518)
 * ============================================================================== */
'use strict';

// ---------------- 已下载标记(资源管理页 / 下载中心 / 随机推荐共享) ----------------
// 本次会话内已确认下载完成的项 (kind:name), 下载完成即时生效; 刷新列表仍会以后端检测为准
const downloadedSeen = new Set();
let _currentRec = null;   // 当前渲染的随机推荐 {kind, item}

function applyDownloadedStyle(btn) {
  btn.className = 'btn btn-downloaded';
  btn.innerHTML = icoText('fileSuccess', '已下载');
  btn.disabled = true;
  btn.onclick = null;
}

// 下载完成/检测到已安装时: 即时把对应按钮换成绿色"已下载"
function markItemDownloaded(kind, name) {
  downloadedSeen.add(kind + ':' + name);
  // 更新下载中心卡片: 标题旁显示"已安装" (按 data-name 精确匹配, 不受徽章文字干扰)
  document.querySelectorAll('#dc-list .res-card[data-name]').forEach(card => {
    if (card.dataset.kind === kind && card.dataset.name === name) markCardInstalled(card);
  });
  if (_currentRec && _currentRec.item && _currentRec.item.name === name &&
      (!kind || _currentRec.kind === kind)) {
    const dl = $('#rec-dl');
    if (dl) applyDownloadedStyle(dl);
  }
}

// ---------------- 下载任务抽屉 ----------------
let downloadTasks = [];

// ---- 任务图标: 远程 URL 不能直接当 <img src> ----
// 云端给的是蓝奏云分享/解析链接, 浏览器直接加载必然失败(要么不是图片, 要么解析服务没开)。
// 统一交给后端 get_icon (带磁盘缓存) 换成 data URI, 并把结果缓存在任务对象上。
function isRemoteIcon(u) { return /^https?:\/\//i.test(String(u || '')); }

// ---- 任务模型: 新增 / 更新进度 / 失败 / 移除 ----
const downloadSession = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
let nextDownloadId = 0;

function isActiveDownload(t) {
  return t.status === 'waiting' || t.status === 'downloading';
}

// 同一个任务可能被依赖链重复请求（A 和 B 都依赖 C），用同一个 Promise 等它结束。
const downloadWaiters = new Map();

function downloadWaiter(kind, key) {
  const k = kind + ':' + key;
  let waiter = downloadWaiters.get(k);
  if (!waiter) {
    let resolve;
    const promise = new Promise(r => { resolve = r; });
    waiter = { promise, resolve };
    downloadWaiters.set(k, waiter);
  }
  return waiter;
}

function settleDownloadWaiter(task, ok) {
  const k = task.kind + ':' + task.key;
  const waiter = downloadWaiters.get(k);
  if (!waiter) return;
  downloadWaiters.delete(k);
  waiter.resolve(!!ok);
}

function addDownloadTask({ name, kind, icon, key = name, dependency = false }) {
  const idx = downloadTasks.findIndex(t => t.kind === kind && t.key === key);
  if (idx >= 0 && isActiveDownload(downloadTasks[idx])) return null;
  const task = { id: downloadSession + '-' + (++nextDownloadId), name, kind, key, icon: icon || PROJECT_ICON,
    dependency, iconUri: null, status: 'waiting', percent: 0, downloaded: 0, total: 0, speed: 0 };
  if (idx >= 0) downloadTasks.splice(idx, 1, task);
  else downloadTasks.push(task);
  renderDownloadDrawer();
  updateFabVisibility();
  return task;
}

function downloadTaskRow(id) {
  return document.querySelector('.dl-task[data-download-id="' + CSS.escape(id) + '"]');
}

function downloadTaskProgressText(t) {
  if (t.cancelling) return '正在取消…';
  if (t.message) return t.message;
  if (t.status === 'waiting') return '等待中…';
  if (t.percent >= 100) return '正在安装…';
  return fmtBytes(t.downloaded) + ' / ' + fmtBytes(t.total) +
    (t.speed ? ' · ' + fmtSpeed(t.speed) : '');
}

function updateDownloadTask(t, data) {
  if (!isActiveDownload(t)) return;
  if (data.percent !== undefined) {
    t.percent = Math.max(0, Math.min(100, Number(data.percent) || 0));
    if (data.downloaded !== undefined) t.downloaded = data.downloaded;
    if (data.total !== undefined) t.total = data.total;
    if (data.speed !== undefined) t.speed = data.speed;
    t.status = 'downloading';
    t.message = '';
  } else if (data.text) {
    t.message = String(data.text);
  }
  // 原位更新进度, 保留进度条过渡。
  const row = downloadTaskRow(t.id);
  if (!row) return;
  row.classList.toggle('waiting', t.status === 'waiting');
  row.classList.toggle('downloading', t.status === 'downloading');
  row.querySelector('.dl-fill').style.width = Math.round(t.percent) + '%';
  row.querySelector('.dl-meta').textContent = downloadTaskProgressText(t);
}

function failDownloadTask(t, text) {
  if (!isActiveDownload(t)) return;
  t.status = 'error';
  t.error = text;
  settleDownloadWaiter(t, false);
  renderDownloadDrawer();
  updateFabVisibility();
}

function completeDownloadTask(t) {
  if (!isActiveDownload(t)) return;
  t.status = 'done';
  t.percent = 100;
  if (t.kind !== 'skin') markItemDownloaded(t.kind, t.name);
  toastTop((t.dependency ? '依赖 ' : '') + t.name + ' 下载完成', 'success');
  settleDownloadWaiter(t, true);
  renderDownloadDrawer();
  updateFabVisibility();
  setTimeout(() => removeDownloadTask(t.id, true), 300);
}

function handleDownloadEvent(event, data) {
  const t = downloadTasks.find(task => task.id === data.download_id &&
    task.kind === data.download_kind &&
    (task.kind === 'skin' ? task.key === data.skin_id : task.name === data.task));
  if (!t || !isActiveDownload(t)) return;
  if (event === 'progress') {
    updateDownloadTask(t, data);
    if (t.kind === 'skin' && typeof setSkinProgress === 'function') {
      setSkinProgress(t.key, t.percent, data.text || '');
    }
  } else if (event === 'status') updateDownloadTask(t, { text: data.text });
  else if (event === 'failed') failDownloadTask(t, String(data.text || '下载失败'));
  else if (event === 'completed') completeDownloadTask(t);
  else if (event === 'cancelled') {
    settleDownloadWaiter(t, false);
    removeDownloadTask(t.id, false);
    toastTop('已取消下载：' + t.name, 'info');
  }
}

async function cancelDownload(id) {
  const t = downloadTasks.find(task => task.id === id);
  if (!t) return;
  if (!isActiveDownload(t)) {
    removeDownloadTask(id, true);
    return;
  }
  if (t.cancelling || t.kind === 'skin') return;
  try {
    if (await api.cancel_download(t.kind, t.name, t.id)) {
      t.cancelling = true;
      updateDownloadTask(t, {});
    }
  } catch (e) {
    toast('取消下载失败: ' + e, 'error');
  }
}

function removeDownloadTask(id, animate) {
  const idx = downloadTasks.findIndex(t => t.id === id);
  if (idx < 0) return;
  if (animate && isActiveDownload(downloadTasks[idx])) {
    settleDownloadWaiter(downloadTasks[idx], false);
  }
  const row = downloadTaskRow(id);
  if (animate && row) {
    row.classList.add('leaving');
    setTimeout(() => removeDownloadTask(id, false), 300);
    return;
  }
  downloadTasks.splice(idx, 1);
  renderDownloadDrawer();
  updateFabVisibility();
  maybeCloseDrawer();
}

function updateFabVisibility() {
  $('#dl-fab').classList.toggle('visible', downloadTasks.length > 0);
}

function maybeCloseDrawer() {
  if (!downloadTasks.length && $('#dl-drawer').classList.contains('open')) {
    setTimeout(() => { if (!downloadTasks.length) toggleDrawer(false); }, 200);
  }
}

function toggleDrawer(open) {
  $('#dl-drawer').classList.toggle('open', open);
  $('#dl-overlay').classList.toggle('show', open);
}

function renderDownloadDrawer() {
  const list = $('#dl-list');
  if (!list) return;
  const prevPos = new Map();
  [...list.children].forEach(c => prevPos.set(c.dataset.downloadId, c.getBoundingClientRect().top));
  if (!downloadTasks.length) {
    list.innerHTML = '<div class="dl-empty">暂无下载任务</div>';
    return;
  }
  list.innerHTML = '';
  downloadTasks.forEach(t => {
    const row = document.createElement('div');
    row.className = 'dl-task ' + t.status;
    row.dataset.downloadId = t.id;
    const pct = Math.round(t.percent || 0);
    const info = t.status === 'done' ? icoText('fileSuccess', '已完成')
      : t.status === 'error' ? icoText('caution', t.error || '下载失败')
      : esc(downloadTaskProgressText(t));
    // 图标: 优先用已解析好的 data URI; 远程链接先占位, 渲染后交给后端解析
    const needResolve = !t.iconUri && isRemoteIcon(t.icon);
    const iconSrc = t.iconUri || (needResolve ? PROJECT_ICON : (t.icon || PROJECT_ICON));
    const iconAttrs = needResolve
      ? ' data-icon-url="' + esc(t.icon) + '" data-icon-name="' + esc(t.name) + '" data-icon-task="' + esc(t.id) + '"'
      : '';
    // 皮肤任务运行期间不能取消；依赖是父任务自动排队的，也不单独取消。
    const canCancel = !t.dependency && (t.kind !== 'skin' || !isActiveDownload(t));
    row.innerHTML =
      '<img class="dl-icon" src="' + esc(iconSrc) + '"' + iconAttrs +
        ' onerror="this.src=\'' + PROJECT_ICON + '\'">' +
      '<div class="dl-info">' +
        '<div class="dl-name">' + esc(t.name) +
          '<span class="dl-kind">' + (t.kind === 'addon' ? '插件' : t.kind === 'skin' ? '皮肤' : 'Mod') + '</span></div>' +
        '<div class="dl-track"><div class="dl-fill" style="width:' + pct + '%"></div></div>' +
        '<div class="dl-meta">' + info + '</div>' +
      '</div>' +
      (canCancel
        ? '<button class="dl-cancel" type="button">' +
            '<svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button>'
        : '');
    list.appendChild(row);
  });
  hydrateIcons(list);   // 统一入口: 加载中转圈 + 完成后淡入
  // FLIP: 保留下来的任务从旧位置平滑滑上去
  requestAnimationFrame(() => {
    [...list.children].forEach(c => {
      const old = prevPos.get(c.dataset.downloadId);
      if (old == null) return;
      const dy = old - c.getBoundingClientRect().top;
      if (dy) {
        c.animate([
          { transform: 'translateY(' + dy + 'px)' },
          { transform: 'translateY(0)' },
        ], { duration: 300, easing: 'ease' });
      }
    });
  });
}

function itemRequires(item) {
  let raw = item && item.requires;
  if (!raw) return [];
  if (typeof raw === 'string') raw = raw.split(',');
  if (!Array.isArray(raw)) return [];
  return [...new Set(raw.map(x => String(x || '').trim()).filter(Boolean))];
}

function itemDownloadUrl(item) {
  return item && (item.dowload_url || item.download_url || item.url);
}

// 依赖条目也来自云端列表；资源页直接点下载时下载中心列表可能还没加载。
async function ensureCloudLists() {
  if (!api) return;
  const jobs = [];
  if (!dcAddonItems.length) jobs.push(api.get_addon_list().then(r => {
    dcAddonItems = (r.pages || []).flat().filter(Boolean);
  }).catch(() => {}));
  if (!dcModItems.length) jobs.push(api.get_mod_list().then(r => {
    dcModItems = (r.pages || []).flat().filter(Boolean);
  }).catch(() => {}));
  if (jobs.length) await Promise.all(jobs);
}

function findDependencyItem(kind, name) {
  const same = (kind === 'addon' ? dcAddonItems : dcModItems)
    .find(x => x && String(x.name || '') === name);
  if (same) return { kind, item: same };
  const otherKind = kind === 'addon' ? 'mod' : 'addon';
  const other = (otherKind === 'addon' ? dcAddonItems : dcModItems)
    .find(x => x && String(x.name || '') === name);
  return other ? { kind: otherKind, item: other } : null;
}

// 依赖走和普通下载完全相同的入口：先挂一条 waiting 任务，下载依赖后再下本体。
async function startItemDependencies(kind, item, task, chain) {
  const deps = itemRequires(item);
  if (!deps.length) return true;
  await ensureCloudLists();
  for (const dep of deps) {
    const depKey = kind + ':' + dep;
    if (chain.includes(depKey)) continue;   // 循环依赖交给后端日志处理
    const found = findDependencyItem(kind, dep);
    if (!found || !itemDownloadUrl(found.item)) {
      // 云端暂时取不到条目时交给后端现有递归逻辑兜底。
      continue;
    }
    let installed = false;
    try {
      installed = !!(await api.check_item_downloaded(found.kind, dep)).downloaded;
    } catch (e) { /* 查不到就当没装，后端还会再判断一次 */ }
    if (installed) continue;
    if (task) updateDownloadTask(task, { text: '等待依赖 ' + dep + '…' });
    const ok = await startDownloadItem(found.kind, found.item, {
      dependency: true, chain,
    });
    if (!ok) return false;
  }
  return true;
}

async function startDownloadItem(kind, item, opts = {}) {
  const url = itemDownloadUrl(item);
  if (!url) { toast('下载链接无效', 'error'); return false; }
  if (!api) { toast('浏览器预览模式', 'warn'); return false; }
  const name = item.name || 'unknown';
  const chain = Array.isArray(opts.chain) ? opts.chain : [];
  const waiter = downloadWaiter(kind, name);
  const task = addDownloadTask({ name, kind, icon: item.icon_url,
    dependency: !!opts.dependency });
  if (!task) return waiter.promise;
  item.download_count = (Number(item.download_count) || 0) + 1;
  updateDownloadCountDisplay(kind, name, item.download_count);
  toggleDrawer(true);
  // 依赖和本体都算一次真实下载，复用同一个计数接口。
  api.increase_download_count(kind, name).catch(() => {});
  try {
    if (!await startItemDependencies(kind, item, task,
                                     [...chain, kind + ':' + name])) {
      failDownloadTask(task, '依赖安装失败');
      return false;
    }
    if (!isActiveDownload(task)) return false;   // 等依赖期间被取消/移除
    const download = kind === 'addon' ? api.download_addon : api.download_mod;
    const accepted = await download.call(api, name, url, item.local_dir || null, task.id);
    if (!accepted) failDownloadTask(task, '无法启动下载');
  } catch (e) {
    toast('下载失败: ' + e, 'error');
    failDownloadTask(task, String(e));
  }
  return waiter.promise;
}

function startSkinDownload(skin) {
  const task = addDownloadTask({
    name: skin.name || skin.id, key: skin.id, kind: 'skin',
    icon: skin.profile_uri || skin.icon_url,
  });
  toggleDrawer(true);
  return task;
}

function endSkinDownload(task, ok, text) {
  if (ok) completeDownloadTask(task);
  else failDownloadTask(task, text || '下载失败');
}

function updateDownloadCountDisplay(kind, name, count) {
  document.querySelectorAll('#dc-list .res-card[data-name]').forEach(card => {
    if (card.dataset.kind !== kind || card.dataset.name !== name) return;
    const el = card.querySelector('.dc-count');
    if (el) el.innerHTML = icoText('downloadTwo', String(count));
  });
}

// ---------------- 下载中心 (资源管理式) ----------------
let dcKind = 'addon';
let dcPage = 1;
let dcSearch = '';             // 下载中心搜索词
let dcAddonItems = [];
let dcModItems = [];
let dcAddonTagsStyle = {};
let dcModTagsStyle = {};
const dcHiddenTags = { addon: new Set(), mod: new Set() };   // 按分区关闭显示的标签

function dcTagsStyle(kind) {
  return kind === 'addon' ? dcAddonTagsStyle : dcModTagsStyle;
}

// ---- 标签筛选: 收集当前分区标签并控制筛选按钮状态 ----
function dcAvailableFilterTags() {
  return collectFilterTags(dcKind === 'addon' ? dcAddonItems : dcModItems);
}

function syncDCFilterButton() {
  syncTagFilterButton($('#dc-filter-btn'), dcHiddenTags[dcKind], dcAvailableFilterTags());
}

function toggleDCFilterMenu() {
  openTagFilterMenu(
    $('#dc-filter-btn'),
    dcAvailableFilterTags(),
    dcTagsStyle(dcKind),
    dcHiddenTags[dcKind],
    () => {
      dcPage = 1;
      renderDCList();
    }
  );
}

// ---- 云端列表: 状态与初始化(首次进入才拉取) ----
function initDownloadCenter() {
  if (!api) return;
  $$('.res-tab[data-dc]').forEach(t => t.addEventListener('click', () => {
    closeTagFilterMenu();
    $$('.res-tab[data-dc]').forEach(x => x.classList.remove('active'));
    t.classList.add('active');
    dcKind = t.dataset.dc;
    dcPage = 1;
    renderDCList();
  }));
  loadDCDisplay();
}

function loadDCDisplay() {
  const cardEl = $('#page-download_center .card');
  const list = $('#dc-list');
  if (list) list.innerHTML = '';
  showFrameLoading(cardEl);   // 圆圈加载动画, 不显示文字
  Promise.all([
    api.get_addon_list().catch(d => ({ pages: [], error: String(d) })),
    api.get_mod_list().catch(d => ({ pages: [], error: String(d) })),
  ]).then(([addonRes, modRes]) => {
    hideFrameLoading(cardEl);
    dcAddonItems = (addonRes.pages || []).flat().filter(Boolean);
    dcModItems = (modRes.pages || []).flat().filter(Boolean);
    dcAddonTagsStyle = normalizeTagsStyle(addonRes.tags_style);
    dcModTagsStyle = normalizeTagsStyle(modRes.tags_style);
    dcPage = 1;
    renderDCList();
  }).catch(e => {
    hideFrameLoading(cardEl);
    if (list) list.innerHTML = '<div class="res-empty">' + icoText('caution', String(e)) + '</div>';
  });
}

// ---- 云端列表渲染: 分区 / 搜索 / 分页 ----
function renderDCList() {
  const list = $('#dc-list');
  if (!list) return;
  list.innerHTML = '';
  let items = dcKind === 'addon' ? dcAddonItems : dcModItems;
  if (dcHiddenTags[dcKind] && dcHiddenTags[dcKind].size) {
    items = items.filter(it => !itemBlockedByTags(it, dcHiddenTags[dcKind]));
  }
  if (dcSearch) {
    const kw = dcSearch.toLowerCase();
    items = items.filter(it =>
      (it.name || '').toLowerCase().includes(kw) ||
      (it.desc || '').toLowerCase().includes(kw) ||
      itemFilterTags(it).some(tag => tag.toLowerCase().includes(kw)));
  }
  const totalPages = Math.max(1, Math.ceil(items.length / RES_PAGE_SIZE));
  if (dcPage > totalPages) dcPage = totalPages;
  const pageItems = items.slice((dcPage - 1) * RES_PAGE_SIZE, dcPage * RES_PAGE_SIZE);
  if (!pageItems.length) {
    list.innerHTML = '';
  } else {
    pageItems.forEach((item, i) => { const c = buildDCCard(item, dcKind); if (c) { c.style.animationDelay = (i * 0.05) + 's'; list.appendChild(c); } });
    hydrateIcons(list);
  }
  syncDCFilterButton();
  renderDCPagination($('#dc-pagination'), items.length, totalPages);
}

function renderDCPagination(pagination, totalItems, totalPages) {
  renderPager(pagination, {
    page: dcPage,
    totalPages: totalPages,
    onChange: function (p) { dcPage = p; renderDCList(); }
  });
}

// 卡片标记"已安装"
function markCardInstalled(card) {
  const title = card.querySelector('.res-title');
  if (title && !title.querySelector('.res-state-badge.installed')) {
    title.insertAdjacentHTML('beforeend', '<span class="res-state-badge installed">已安装</span>');
  }
  // 快捷下载按钮同步进入"已安装"态: 换成对勾图标 + 压暗, 一眼看出不能再下
  const btn = card.querySelector('.dc-dl-btn');
  if (btn) {
    btn.classList.add('installed');
    btn.disabled = true;
    btn.innerHTML = iconSvg('fileSuccess');
  }
}

function markCardIsNew(card) {
  const title = card.querySelector('.res-title');
  if (title && !title.querySelector('.res-state-badge.is-new')) {
    title.insertAdjacentHTML('beforeend', '<span class="res-state-badge is-new">新发布</span>');
  }
}

// 下载中心卡片: 资源管理卡片样式, 右侧快捷下载按钮 + 省略号模态, 已安装检测
function buildDCCard(item, kind) {
  const disabled = item.disabled;
  const card = document.createElement('div');
  card.className = 'res-card' + (disabled ? ' disabled' : '');
  card.dataset.kind = kind;
  card.dataset.name = item.name || '';   // 供"下载数 +1 / 已安装"精确回写
  card.innerHTML =
    '<div class="res-card-main">' +
      '<img class="res-icon" src="' + PROJECT_ICON + '" alt="" ' +
        'data-icon-url="' + esc(item.icon_url || '') + '" data-icon-name="' + esc(item.name || '') + '" ' +
        'onerror="this.src=\'' + PROJECT_ICON + '\'">' +
      '<div class="res-info">' +
        '<div class="res-title-row">' +
          '<span class="res-title">' + esc(item.name || '未知') + (disabled ? ' (暂不可用)' : '') + '</span>' +
          tagsBadgesHtml(item.tags, dcTagsStyle(kind)) +
          (item.version ? '<span class="res-ver-inline">v' + esc(item.version) + '</span>' : '') +
        '</div>' +
        '<div class="res-desc">' + esc(item.desc || '无描述') + '</div>' +
        '<div class="res-desc res-authors"><span class="dc-count">' + icoText('downloadTwo', String(item.download_count || 0)) + '</span>' +
          (authorLinksHtml(dcAuthorLinks(item.authors)) ? ' · ' + authorLinksHtml(dcAuthorLinks(item.authors)) : '') + '</div>' +
      '</div>' +
    '</div>' +
    '<div class="res-card-ops">' +
      '<button class="res-menu-btn" type="button">' +
        '<svg class="ico" data-icon="more-one.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg>' +
      '</button>' +
      '<button class="dc-dl-btn" type="button"' + (disabled ? ' disabled' : '') + '>' +
        '<svg class="ico" data-icon="download-two.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg>' +
      '</button>' +
    '</div>';
  card.querySelector('.res-menu-btn').onclick = () => openDcModal(kind, item);
  // 快捷下载: 不必进详情模态, 一键直接开始下载 (与资源管理的禁用按钮同一布局)
  const dlBtn = card.querySelector('.dc-dl-btn');
  dlBtn.onclick = (e) => {
    stopClick(e);   // 阻止冒泡(别打开详情模态) 并补一次点击音效
    if (disabled) return;
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    startDownloadItem(kind, item);
  };
  addCardTilt(card);
  // 已安装检测: 实时钩子 (下载完成即时更新) + 每次渲染检测
  if (api && !disabled) {
    const key = kind + ':' + item.name;
    if (downloadedSeen.has(key)) {
      markCardInstalled(card);
    } else {
      withTimeout(api.check_item_downloaded(kind, item.name), 5000, { downloaded: false })
        .then(r => { if (r && r.downloaded) { markCardInstalled(card); downloadedSeen.add(key); } })
        .catch(() => {});
    }
  }
  if (item.is_new) {
    markCardIsNew(card);
  }
  return card;
}

function dcAuthorLinks(authors) {
  if (authors && typeof authors === 'object' && !Array.isArray(authors)) {
    return Object.entries(authors).map(([n, u]) => ({ name: n, url: u }));
  }
  return [];
}

// 下载中心模态: 详情 + 下载按钮
function openDcModal(kind, item) {
  const existing = document.getElementById('dc-modal');
  if (existing) { closePanel(existing); return; }
  document.body.classList.add('modal-open');
  const disabled = item.disabled;
  // 云端插件/Mod 条目都可能声明 requires（字符串或数组）；和本地资源页一样在详情里展示依赖卡片。
  let deps = item.requires || [];
  if (typeof deps === 'string') deps = [deps];
  deps = deps.filter(Boolean);
  const panel = document.createElement('div');
  panel.id = 'dc-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML =
    '<div class="panel-card res-modal-card">' +
      '<div class="res-modal-scroll">' +
      '<div class="res-detail-head">' +
        '<img class="res-detail-icon" src="' + PROJECT_ICON + '" alt="" ' +
          'data-icon-url="' + esc(item.icon_url || '') + '" data-icon-name="' + esc(item.name || '') + '" ' +
          'onerror="this.src=\'' + PROJECT_ICON + '\'">' +
        '<div class="res-detail-main">' +
          '<div class="res-detail-title-row">' +
            '<span class="res-detail-name">' + esc(item.name || '未知') + '</span>' +
            '<button class="panel-close" id="dc-modal-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button>' +
          '</div>' +
          '<div class="res-detail-sub">' +
            tagsBadgesHtml(item.tags, dcTagsStyle(kind)) +
            (item.version ? '<span class="res-ver-inline">v' + esc(item.version) + '</span>' : '') +
            (authorLinksHtml(dcAuthorLinks(item.authors)) || '') +
          '</div>' +
          '<div class="res-detail-state off">' + icoText('downloadTwo', String(item.download_count || 0) + ' 次下载') + '</div>' +
        '</div>' +
      '</div>' +
      '<div class="res-detail-desc">' + esc(item.desc || '无描述') + '</div>' +
      (deps.length ? '<div class="res-dep-list" id="res-dep-list"></div>' : '') +
      '</div>' +
      '<div class="res-detail-ops">' +
        '<button class="btn btn-primary" id="dc-modal-dl" ' + (disabled ? 'disabled' : '') + '>' +
          '<svg class="ico" data-icon="download-two.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg> 下载' +
        '</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(panel);
  hydrateIcons(panel);
  // 依赖卡片直接复用资源页的渲染实现，避免两处样式/状态口径不一致
  // （app.js 已把 fillDepList 挂到 window.Faust）。
  if (deps.length && window.Faust && typeof window.Faust.fillDepList === 'function') {
    window.Faust.fillDepList(panel, Object.assign({}, item, { requires: deps, kind: kind }));
  }
  panel.addEventListener('click', (e) => { if (e.target === panel) closePanel(panel); });
  $('#dc-modal-close').onclick = () => closePanel(panel);
  if (!disabled) {
    const dlBtn = $('#dc-modal-dl');
    dlBtn.onclick = () => {
      startDownloadItem(kind, item);
      closePanel(panel);
    };
    // 已安装检测: 已安装则禁止再次下载
    const key = kind + ':' + item.name;
    const markDlInstalled = () => {
      dlBtn.disabled = true;
      dlBtn.innerHTML = icoText('fileSuccess', '已安装');
    };
    if (downloadedSeen.has(key)) {
      markDlInstalled();
    } else {
      withTimeout(api.check_item_downloaded(kind, item.name), 5000, { downloaded: false })
        .then(r => { if (r && r.downloaded) markDlInstalled(); })
        .catch(() => {});
    }
  }
}

// 抽屉行上的 X: 行是动态重建的, 用事件委托绑定一次即可
document.addEventListener('click', (e) => {
  const btn = e.target && e.target.closest ? e.target.closest('.dl-cancel') : null;
  if (!btn) return;
  const row = btn.closest('.dl-task');
  if (!row || !row.dataset.downloadId) return;
  cancelDownload(row.dataset.downloadId);
});
