/* ==============================================================================
 * js/features/achievements.js — 用户页「成就」选项卡
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 列出全部成就与**本地**完成状态 (后端 get_achievements: 只读本地用户文件)
 *   · 搜索 + 分页, 卡片排列沿用下载中心/资源管理的 res-* 样式
 *   · 刷新时机: 切入用户页时 / 窗口重新聚焦且停在用户页时 / 点右上角"云端同步刷新"。
 * 本文件提供:
 *  状态: achPage / achItems
 *  函数: enterAchievementPage / bindAchievementEvents / refreshAchievements /
 *        syncAchievementsOnFocus / renderAchList / renderAchAll
 * 依赖: core/* (api / $ / esc / iconSvg / currentPage); 样式复用 resources 的 res-*
 * 加载顺序: 位于 player_overview.js 之后、app.js 之前
 * ============================================================================== */
'use strict';

let achPage = 1;                // 当前页
const ACH_PAGE_SIZE = 5;        // 每页条数 (与资源管理/下载中心一致)
let achSearch = '';             // 搜索词
let achItems = [];              // 后端返回的完整列表 (未过滤)
let achLoaded = false;          // 是否已经拿到过一次数据
let achRefreshing = null;       // 正在进行的刷新 Promise (合并重复请求)
let achRefreshedAt = 0;         // 上次刷新完成时间
const ACH_REFRESH_GAP = 400;    // ms, 同一次操作的重复刷新合并窗口
const ACH_FOCUS_GAP = 800;      // ms, 聚焦刷新的合并窗口 (alt-tab 来回切时不刷接口)
let _lastAchFocusSync = 0;

// 稀有度中文名 (与成就系统 RARITY_NAMES_ZH 对应)
const ACH_RARITY_ZH = {
  common: '普通', uncommon: '优秀', rare: '稀有',
  epic: '史诗', legendary: '传说', mythic: '神话',
};
// 排列顺序: **稀有的靠前** (神话 → 普通), 同类保持后端给的顺序
const ACH_RARITY_ORDER = ['mythic', 'legendary', 'epic', 'rare', 'uncommon', 'common'];

function achRarityKey(item) {
  return String((item && item.rarity) || '').toLowerCase();
}

function achRarityRank(item) {
  const i = ACH_RARITY_ORDER.indexOf(achRarityKey(item));
  return i < 0 ? ACH_RARITY_ORDER.length : i;   // 没标稀有度的排最后
}

function renderAchSummary() {
  const el = $('#ach-summary');
  if (!el) return;
  const done = achItems.filter(it => !!it.completed).length;
  el.textContent = achLoaded
    ? ('已完成 ' + done + ' / ' + achItems.length)
    : '';
}

// ---------------- 数据 ---------------- */

// 拉一次本地成就清单。并发调用共用同一个 Promise; 失败只提示、保留旧数据。
async function refreshAchievements() {
  if (achRefreshing) return achRefreshing;
  if (!api) {                       // 浏览器预览模式: 没有后端, 直接给空列表
    achItems = [];
    achLoaded = true;
    achRefreshedAt = Date.now();
    renderAchAll();
    return [];
  }
  achRefreshing = (async () => {
    try {
      const r = await api.get_achievements();
      if (r && r.ok === false) {
        toast(r.error || '读取成就失败', 'error');
      } else if (r && Array.isArray(r.items)) {
        achItems = r.items;
        achLoaded = true;
      }
    } catch (e) {
      toast('读取成就失败: ' + e, 'error');
    } finally {
      achRefreshing = null;
      achRefreshedAt = Date.now();
      renderAchAll();
    }
    return achItems;
  })();
  return achRefreshing;
}

function achNeedsFetch() {
  return !achLoaded || (Date.now() - achRefreshedAt >= ACH_REFRESH_GAP);
}

// ---------------- 渲染 ---------------- */

function renderAchAll() {
  renderAchSummary();
  renderAchList();
  // 总览里的成就总数依赖这份清单：只做局部文案更新，保留总览正在播放的过渡动画。
  if (typeof updatePlayerOverviewAchievementTotal === 'function') {
    updatePlayerOverviewAchievementTotal();
  } else if (typeof renderPlayerOverview === 'function') {
    renderPlayerOverview();
  }
}

// 搜索 → 按稀有度排列
function achVisibleItems() {
  let items = achItems.slice();
  if (achSearch) {
    const kw = achSearch.toLowerCase();
    items = items.filter(it =>
      (it.name || '').toLowerCase().includes(kw) ||
      (it.description || '').toLowerCase().includes(kw) ||
      (it.id || '').toLowerCase().includes(kw));
  }
  // 稀有度排列 (神话 → 普通); 同稀有度保持后端给的顺序 → 带下标做稳定排序
  return items.map((it, i) => ({ it, i }))
    .sort((a, b) => (achRarityRank(a.it) - achRarityRank(b.it)) || (a.i - b.i))
    .map(p => p.it);
}

function renderAchList() {
  const list = $('#ach-list');
  if (!list) return;
  list.innerHTML = '';
  const items = achVisibleItems();
  const totalPages = Math.max(1, Math.ceil(items.length / ACH_PAGE_SIZE));
  if (achPage > totalPages) achPage = totalPages;
  const pageItems = items.slice((achPage - 1) * ACH_PAGE_SIZE, achPage * ACH_PAGE_SIZE);
  if (!pageItems.length) {
    list.innerHTML = '<div class="res-empty">' +
      esc(achSearch ? '没有匹配的成就' : '还没有成就数据') + '</div>';
  } else {
    pageItems.forEach((item, i) => {
      const card = buildAchCard(item);
      // 与下载中心一致: 逐张轻微错开, 形成自上而下的渐入
      card.style.animationDelay = (i * 0.05) + 's';
      list.appendChild(card);
    });
  }
  renderAchPagination($('#ach-pagination'), items.length, totalPages);
}

function renderAchPagination(pagination, totalItems, totalPages) {
  renderPager(pagination, {
    page: achPage,
    totalPages: totalPages,
    onChange: function (p) { achPage = p; renderAchList(); }
  });
}

// 卡片: 与资源卡片同构 (左侧图标块 + 标题/状态徽章/稀有度 + 描述)
// 图标块: 有徽标图 (`item.icon`, 见 assets/achievement/) 就用它, 否则退回内联占位图标
function buildAchCard(item) {
  const done = !!item.completed;
  const rarity = ACH_RARITY_ZH[item.rarity] || '';
  const card = document.createElement('div');
  card.className = 'res-card ach-card' + (done ? '' : ' disabled');
  card.innerHTML =
    '<div class="res-card-main">' +
      // 稀有度只给一个 class, 边框颜色由 CSS 决定（素材里不含边框）
      '<span class="ach-icon r-' + esc(achRarityKey(item) || 'common') +
        (item.icon ? ' has-art' : '') + '">' +
        (item.icon
          ? '<img class="ach-art" src="' + esc(item.icon) + '" alt="">'
          : iconSvg(done ? 'checkOne' : 'unlock')) +
      '</span>' +
      '<div class="res-info">' +
        '<div class="res-title-row">' +
          '<span class="res-title">' + esc(item.name || item.id) +
            '<span class="res-state-badge ' + (done ? 'on' : 'off') + '">' +
              (done ? '已完成' : '未完成') + '</span>' +
          '</span>' +
          (item.plugin
            ? '<span class="ach-plugin-badge">插件</span>'
            : '') +
          (rarity ? '<span class="ach-rarity ach-rarity-' + esc(item.rarity || '') + '">' +
                    esc(rarity) + '</span>' : '') +
        '</div>' +
        '<div class="res-desc">' +
          esc(item.description || '（无描述）') + '</div>' +
      '</div>' +
    '</div>';
  addCardTilt(card);
  return card;
}

// 页面级加载态: 清空列表 + 转圈 (与资源管理页一致, 避免旧列表先闪一下)
function setAchLoading(on) {
  const pane = $('#player-pane-achievements');
  if (!pane) return;
  if (on) {
    const list = $('#ach-list');
    const pg = $('#ach-pagination');
    if (list) list.innerHTML = '';
    if (pg) pg.innerHTML = '';
    showFrameLoading(pane);
  } else {
    hideFrameLoading(pane);
  }
}

// ---------------- 入口 / 刷新时机 ---------------- */

// 切入本页: 每次都重新读一遍本地记录 (完成状态可能刚在别处变化)
function enterAchievementPage() {
  if (!achNeedsFetch()) { renderAchAll(); return; }
  setAchLoading(true);
  Promise.resolve(refreshAchievements()).catch(() => {}).finally(() => {
    const list = $('#ach-list');
    if (list && !list.children.length) renderAchAll();   // 兜底: 没数据也画出空态
    setAchLoading(false);
  });
}

// 窗口重新聚焦: **只在用户页时才刷新** (其它页面不该为它发请求)
function syncAchievementsOnFocus() {
  if (typeof currentPage === 'undefined' || currentPage !== 'user') return;
  const now = Date.now();
  if (now - _lastAchFocusSync < ACH_FOCUS_GAP) return;
  _lastAchFocusSync = now;
  Promise.resolve(refreshAchievements()).catch(() => {});
}

// 右上角唯一的按钮: 云端同步刷新
// 真实流程: 拉云端成就 → 覆盖本地 → 再把本地全量推回云端（插件成就不参与）
async function cloudSyncAchievements() {
  const btn = $('#ach-cloud-sync');
  if (btn) btn.disabled = true;
  try {
    if (typeof api === 'undefined' || !api ||
        typeof api.cloud_sync_achievements !== 'function') {
      await refreshAchievements();
      toast('浏览器预览模式：已刷新本地记录', 'info', 3000);
      return;
    }
    const r = await api.cloud_sync_achievements();
    await refreshAchievements();
    if (r && r.ok && r.pull_ok && r.push_ok) {
      toast('云端同步完成：云端 ' + (r.pull_count || 0) + ' 条 · 本地新增 ' +
            (r.local_added || 0) + ' 条 → 合计 ' + (r.local_count || 0) + ' 条，' +
            '已上传 ' + (r.push_count || 0) + ' 条' +
            (r.push_method === 'overwrite' ? '（方式②覆盖）' : ''), 'success', 3600);
    } else {
      toast('云端同步失败: ' + ((r && r.error) || '未知错误'), 'error', 4000);
    }
  } catch (e) {
    toast('刷新失败: ' + e, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---------------- 事件绑定 ---------------- */

function bindAchievementEvents() {
  const search = $('#ach-search');
  if (search) {
    search.addEventListener('input', () => {
      achSearch = search.value.trim();
      achPage = 1;
      renderAchList();
    });
  }

  const cloud = $('#ach-cloud-sync');
  if (cloud) cloud.addEventListener('click', cloudSyncAchievements);

  window.addEventListener('focus', syncAchievementsOnFocus);
  // 最小化/恢复时 focus 不一定来, 用 visibilitychange 补一次
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncAchievementsOnFocus();
  });

  renderAchSummary();
}
