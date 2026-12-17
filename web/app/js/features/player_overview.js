/* ==============================================================================
 * js/features/player_overview.js — 用户页玩家数据面板（总览 / 仓库 / 成就）
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 居中选项卡在「总览」「仓库」「成就」之间切换，默认展示总览
 *   · 总览与仓库只读后端 get_player_overview（内存快照），不额外联网
 *   · 未拿到快照时按短间隔重读内存快照
 * 本文件提供:
 *  状态: playerTab / playerOverviewData
 *  函数: enterPlayerPanel / switchPlayerTab / loadPlayerOverview /
 *        renderPlayerOverview / renderPlayerWarehouse / bindPlayerPanelEvents
 * 加载顺序: 位于 user.js 之后、achievements.js 之前
 * ============================================================================== */
'use strict';

let playerTab = 'overview';
let playerOverviewData = null;
let playerOverviewLoading = null;
let playerOverviewRetryTimer = null;
let playerOverviewRetryCount = 0;
let _lastOverviewFocusSync = 0;
const PLAYER_OVERVIEW_RETRY_MS = 2500;
const PLAYER_OVERVIEW_RETRY_MAX = 6;
const PLAYER_OVERVIEW_FOCUS_GAP = 800;
const PLAYER_TABS = ['overview', 'warehouse', 'achievements'];

function syncPlayerTabs() {
  $$('.player-tab').forEach(btn => {
    const active = (btn.dataset.playerTab || 'overview') === playerTab;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  $$('.player-pane').forEach(pane => {
    const active = pane.id === 'player-pane-' + playerTab;
    pane.classList.toggle('active', active);
  });
}

function switchPlayerTab(tab) {
  if (PLAYER_TABS.indexOf(tab) < 0 || tab === playerTab) return;
  playerTab = tab;
  syncPlayerTabs();
  if (tab === 'achievements') renderAchAll();
  else loadPlayerOverview();
}

function ovFormatNumber(value) {
  if (value === null || value === undefined || value === '') return '—';
  const n = Number(value);
  if (!isFinite(n)) return String(value);
  return n.toLocaleString('zh-CN');
}

function ovFormatDuration(seconds) {
  if (seconds === null || seconds === undefined) return '未知';
  const total = Number(seconds);
  if (!isFinite(total) || total < 0) return '未知';
  if (total >= 3600) return (Math.round(total / 360) / 10) + ' 小时';
  if (total >= 60) return Math.round(total / 60) + ' 分钟';
  return Math.round(total) + ' 秒';
}

function ovFormatDateTime(iso) {
  if (!iso) return '未知';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const pad = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}

function ovEmptyHtml(title, desc) {
  return '<div class="ov-empty">' +
    '<div class="ov-empty-title">' + esc(title) + '</div>' +
    (desc ? '<div class="ov-empty-desc">' + esc(desc) + '</div>' : '') +
    '</div>';
}

function ovStatsHtml(data) {
  const p = data.profile || {};
  const achTotal = (typeof achLoaded !== 'undefined' && achLoaded &&
    typeof achItems !== 'undefined' && Array.isArray(achItems)) ? achItems.length : null;
  const achSub = achTotal ? ('共 ' + ovFormatNumber(achTotal) + ' 项') : '已完成';
  const levelValue = p.level !== null && p.level !== undefined ? ('Lv.' + p.level) : '—';
  const expSub = p.exp !== null && p.exp !== undefined
    ? ('经验 ' + ovFormatNumber(p.exp)) : '经验未知';
  const identities = data.identities === null || data.identities === undefined
    ? '—' : ovFormatNumber(data.identities);
  const egos = data.egos === null || data.egos === undefined
    ? '—' : ovFormatNumber(data.egos);
  return '<div class="ov-stats">' +
    ovStatHtml('等级', levelValue, expSub, 'level') +
    ovStatHtml('人格', identities, '已持有', 'identity') +
    ovStatHtml('E.G.O', egos, '已持有', 'ego') +
    ovStatHtml('成就', ovFormatNumber(p.achievements), achSub, 'achievement') +
    '</div>';
}

function ovStatHtml(label, value, sub, tone) {
  return '<div class="ov-stat' + (tone ? ' ov-tone-' + tone : '') + '">' +
    '<span class="ov-stat-label">' + esc(label) + '</span>' +
    '<strong class="ov-stat-value">' + esc(value) + '</strong>' +
    '<span class="ov-stat-sub">' + esc(sub || '') + '</span>' +
    '</div>';
}

function ovEmptyForData(data, titleWhenEmpty) {
  if (!data.available) {
    if (data.enabled === false) {
      return ovEmptyHtml('玩家数据已关闭', '可在「设置 → 云端」中开启本地玩家数据。');
    }
    return ovEmptyHtml('暂未获取到官方游玩数据', titleWhenEmpty);
  }
  return '';
}

function renderPlayerOverview() {
  const root = $('#player-overview');
  if (!root) return;
  const data = playerOverviewData;
  if (!data) {
    root.innerHTML = ovEmptyHtml('正在读取玩家数据...', '');
    return;
  }
  if (data.ok === false) {
    root.innerHTML = ovEmptyHtml('读取玩家数据失败', data.error || '未知错误');
    return;
  }
  if (!data.available) {
    root.innerHTML = ovEmptyForData(data,
      '启动器会在初始化、账号切换、游戏启动与退出时按需刷新。');
    return;
  }

  const p = data.profile || {};
  let html = ovStatsHtml(data);

  if (data.has_game_data) {
    const core = Array.isArray(data.core_resources) ? data.core_resources : [];
    html += '<section class="ov-section">' +
      '<div class="ov-section-head"><h3>资源</h3>' +
      '<span class="ov-section-meta">' +
        (data.stamina_recover_at
          ? ('体力恢复 ' + esc(ovFormatDateTime(data.stamina_recover_at)))
          : '') +
      '</span></div>' +
      '<div class="ov-res-grid">';
    core.forEach(res => {
      const sub = res.key === 'stamina' ? '当前体力' : '当前持有';
      html += '<div class="ov-res-card ov-res-' + esc(res.key || '') + '">' +
        '<span class="ov-res-name">' + esc(res.name || res.key) + '</span>' +
        '<strong class="ov-res-count">' + esc(ovFormatNumber(res.count)) + '</strong>' +
        '<span class="ov-res-sub">' + esc(sub) + '</span>' +
        '</div>';
    });
    html += '</div></section>';
  }

  const story = data.story_progress;
  const storyText = story && story.label
    ? story.label
    : (data.current_story_node !== null && data.current_story_node !== undefined
      ? ('节点 #' + data.current_story_node) : '未知');
  const infoRows = [
    ['游戏 UID', p.game_uid !== null && p.game_uid !== undefined ? String(p.game_uid) : '未知'],
    ['主线进度', storyText],
    ['游戏时长', ovFormatDuration(p.steam_seconds)],
    ['数据更新', ovFormatDateTime(data.game_updated_at || data.captured_at)],
  ];
  html += '<section class="ov-section">' +
    '<div class="ov-section-head"><h3>账号与进度</h3></div>' +
    '<div class="ov-info-grid">';
  infoRows.forEach(row => {
    html += '<div class="ov-info-item">' +
      '<span class="ov-info-label">' + esc(row[0]) + '</span>' +
      '<span class="ov-info-value">' + esc(row[1]) + '</span>' +
      '</div>';
  });
  html += '</div></section>';

  if (!data.has_game_data) {
    html += '<div class="ov-sub-empty">尚未获取到官方游戏数据，启动器刷新后会显示资源与进度。</div>';
  }
  root.innerHTML = html;
}

function renderPlayerWarehouse() {
  const root = $('#player-warehouse');
  if (!root) return;
  const data = playerOverviewData;
  if (!data) {
    root.innerHTML = ovEmptyHtml('正在读取玩家数据...', '');
    return;
  }
  if (data.ok === false) {
    root.innerHTML = ovEmptyHtml('读取玩家数据失败', data.error || '未知错误');
    return;
  }
  if (!data.available) {
    root.innerHTML = ovEmptyForData(data,
      '启动器会在初始化、账号切换、游戏启动与退出时按需刷新。');
    return;
  }
  const items = Array.isArray(data.items) ? data.items : [];
  if (!data.has_game_data) {
    root.innerHTML = '<div class="ov-sub-empty">尚未获取到官方游戏数据。</div>';
    return;
  }
  if (!items.length) {
    root.innerHTML = '<div class="ov-sub-empty">仓库中暂无道具。</div>';
    return;
  }
  let html = '<div class="ov-wh-meta">共 ' + ovFormatNumber(items.length) + ' 种持有道具</div>' +
    '<div class="ov-items-grid">';
  items.forEach(item => {
    html += '<div class="ov-item" title="ID ' + esc(item.id) + '">' +
      '<span class="ov-item-name">' + esc(item.name) + '</span>' +
      '<strong class="ov-item-count">' + esc(ovFormatNumber(item.count)) + '</strong>' +
      '</div>';
  });
  html += '</div>';
  root.innerHTML = html;
}

function schedulePlayerOverviewRetry() {
  if (playerOverviewRetryTimer) return;
  if (playerOverviewRetryCount >= PLAYER_OVERVIEW_RETRY_MAX) return;
  const data = playerOverviewData;
  if (!data || data.available || data.enabled === false) return;
  playerOverviewRetryTimer = setTimeout(() => {
    playerOverviewRetryTimer = null;
    if (typeof currentPage === 'undefined' || currentPage !== 'user') return;
    playerOverviewRetryCount += 1;
    loadPlayerOverview();
  }, PLAYER_OVERVIEW_RETRY_MS);
}

async function loadPlayerOverview() {
  if (playerOverviewLoading) return playerOverviewLoading;
  if (typeof api === 'undefined' || !api ||
      typeof api.get_player_overview !== 'function') {
    playerOverviewData = { ok: true, available: false, enabled: true };
    renderPlayerOverview();
    renderPlayerWarehouse();
    return playerOverviewData;
  }
  playerOverviewLoading = (async () => {
    try {
      const r = await api.get_player_overview();
      if (r && typeof r === 'object') playerOverviewData = r;
      else if (!playerOverviewData || !playerOverviewData.available) {
        playerOverviewData = { ok: false, available: false, enabled: true,
          error: '后端未返回玩家数据' };
      }
    } catch (e) {
      if (!playerOverviewData || !playerOverviewData.available) {
        playerOverviewData = { ok: false, available: false, enabled: true,
          error: String(e) };
      }
    } finally {
      playerOverviewLoading = null;
      renderPlayerOverview();
      renderPlayerWarehouse();
      schedulePlayerOverviewRetry();
    }
    return playerOverviewData;
  })();
  return playerOverviewLoading;
}

function syncPlayerOverviewOnFocus() {
  if (typeof currentPage === 'undefined' || currentPage !== 'user') return;
  const now = Date.now();
  if (now - _lastOverviewFocusSync < PLAYER_OVERVIEW_FOCUS_GAP) return;
  _lastOverviewFocusSync = now;
  loadPlayerOverview();
}

function enterPlayerPanel() {
  playerOverviewRetryCount = 0;
  if (playerOverviewRetryTimer) {
    clearTimeout(playerOverviewRetryTimer);
    playerOverviewRetryTimer = null;
  }
  syncPlayerTabs();
  loadPlayerOverview();
  if (typeof enterAchievementPage === 'function') enterAchievementPage();
}

function bindPlayerPanelEvents() {
  $$('.player-tab').forEach(btn => {
    btn.addEventListener('click', () => switchPlayerTab(btn.dataset.playerTab || 'overview'));
  });
  window.addEventListener('focus', syncPlayerOverviewOnFocus);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncPlayerOverviewOnFocus();
  });
  syncPlayerTabs();
}
