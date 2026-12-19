/* ==============================================================================
 * js/features/player_overview.js — 用户页玩家数据面板（总览 / 背包 / 成就）
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 居中选项卡在「总览」「背包」「成就」之间切换，默认展示总览
 *   · 总览与背包只读后端 get_player_overview（内存快照），不额外联网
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
// 页面切换时一次性消费的渐入标记；普通数据重绘不会重播。
const ovRevealPending = { warehouse: false };
// 总览数字 / 资源视觉上次渲染到的目标值，用于仅在有变化时播放过渡。
let ovNumState = {};
let ovVisualState = null;
let ovWarehouseSignature = '';
let ovCountRaf = null;
let ovCountAnims = [];
const PLAYER_OVERVIEW_RETRY_MS = 2500;
const PLAYER_OVERVIEW_RETRY_MAX = 6;
const PLAYER_OVERVIEW_FOCUS_GAP = 800;
const PLAYER_TABS = ['overview', 'warehouse', 'achievements'];
const OV_COUNT_DURATION_INITIAL = 1200;
const OV_COUNT_DURATION_UPDATE = 1400;
const OV_COUNT_DURATION_SYNC = 1400;
const OV_LIQUID_ANIM_MS = 1000;
const OV_PLATE_ANIM_MS = 600;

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
  if (tab === 'warehouse') ovRevealPending.warehouse = true;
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

function ovLoadingHtml(text) {
  return '<div class="ov-loading" role="status">' +
    '<span class="ov-spinner" aria-hidden="true"></span>' +
    '<span class="ov-loading-text">' + esc(text || '正在读取玩家数据...') + '</span>' +
    '</div>';
}

function ovPrefersReducedMotion() {
  return !!(window.matchMedia &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches);
}

function ovCountableHtml(tag, className, key, value, opts) {
  const options = opts || {};
  const prefix = options.prefix || '';
  const suffix = options.suffix || '';
  const hasValue = value !== null && value !== undefined && value !== '' &&
    isFinite(Number(value));
  const text = hasValue
    ? (prefix + ovFormatNumber(Number(value)) + suffix)
    : (options.unknown || '未知');
  let attrs = className ? ' class="' + className + '"' : '';
  if (hasValue) {
    attrs += ' data-ov-num="' + esc(key) + '" data-ov-value="' + Number(value) +
      '" data-ov-prefix="' + esc(prefix) + '"' +
      (suffix ? ' data-ov-suffix="' + esc(suffix) + '"' : '');
  }
  return '<' + tag + attrs + '>' + esc(text) + '</' + tag + '>';
}

function ovCountFormat(prefix, suffix, value) {
  return prefix + ovFormatNumber(Math.round(value)) + suffix;
}

// 数字 count-up：首次从 0 渐增，数据更新时从上次目标值过渡到新值；
// 手动同步后的强制刷新会完整重播（即使数值没有变化也从 0 渐增）；
// 普通无变化重绘 / 切页仍直接显示最终值，不重播动画。
function ovApplyCountUps(root, options) {
  const force = !!(options && options.force);
  if (ovCountRaf !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(ovCountRaf);
  }
  ovCountRaf = null;
  ovCountAnims = [];
  if (!root) return;
  const reduce = ovPrefersReducedMotion();
  const canRaf = typeof requestAnimationFrame === 'function';
  const now = (typeof performance !== 'undefined' && performance.now)
    ? performance.now() : Date.now();
  root.querySelectorAll('[data-ov-num]').forEach(el => {
    const key = el.dataset.ovNum || '';
    const to = Number(el.dataset.ovValue);
    if (!key || !isFinite(to)) return;
    const prefix = el.dataset.ovPrefix || '';
    const suffix = el.dataset.ovSuffix || '';
    const hadPrev = Object.prototype.hasOwnProperty.call(ovNumState, key);
    let from = hadPrev ? Number(ovNumState[key]) : 0;
    if (force && isFinite(from) && from === to) {
      from = 0;
    }
    ovNumState[key] = to;
    if (!isFinite(from) || from === to || reduce || !canRaf) {
      el.textContent = ovCountFormat(prefix, suffix, to);
      return;
    }
    el.textContent = ovCountFormat(prefix, suffix, from);
    ovCountAnims.push({
      el, from, to, prefix, suffix, start: now,
      duration: force ? OV_COUNT_DURATION_SYNC
        : (hadPrev ? OV_COUNT_DURATION_UPDATE : OV_COUNT_DURATION_INITIAL),
    });
  });
  if (!ovCountAnims.length) return;
  const frame = t => {
    let active = false;
    ovCountAnims.forEach(a => {
      const p = Math.max(0, Math.min(1, (t - a.start) / a.duration));
      const eased = 1 - Math.pow(1 - p, 3);
      a.el.textContent = ovCountFormat(a.prefix, a.suffix,
        a.from + (a.to - a.from) * eased);
      if (p < 1) active = true;
    });
    if (active) {
      ovCountRaf = requestAnimationFrame(frame);
    } else {
      ovCountRaf = null;
      ovCountAnims = [];
    }
  };
  ovCountRaf = requestAnimationFrame(frame);
}

// 资源容量阶段变化：液面高度按帧插值，堆叠板层透明度按旧层数平滑过渡。
function ovApplyResourceAnimations(root, options) {
  const force = !!(options && options.force);
  if (!root || ovPrefersReducedMotion()) return;
  const canRaf = typeof requestAnimationFrame === 'function';
  const now = (typeof performance !== 'undefined' && performance.now)
    ? performance.now() : Date.now();
  root.querySelectorAll('.ov-liquid[data-fill-from]').forEach(el => {
    let from = Number(el.dataset.fillFrom);
    const to = Number(el.dataset.fillTo);
    if (force && isFinite(from) && isFinite(to) && from === to) from = 0;
    if (!canRaf || !isFinite(from) || !isFinite(to) || from === to) return;
    const duration = OV_LIQUID_ANIM_MS;
    const start = now;
    el.style.setProperty('--fill', from.toFixed(1) + '%');
    void el.offsetWidth;
    const frame = t => {
      const p = Math.max(0, Math.min(1, (t - start) / duration));
      const eased = 1 - Math.pow(1 - p, 3);
      el.style.setProperty('--fill',
        (from + (to - from) * eased).toFixed(2) + '%');
      if (p < 1) requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  });
  root.querySelectorAll('.ov-res-plate[data-plate-anim]').forEach(img => {
    let from = Number(img.dataset.fromOp || 0);
    const to = Number(img.dataset.toOp || 0);
    const delay = Number(img.dataset.delay || 0);
    const rot = img.dataset.rot || '0deg';
    if (force && isFinite(from) && isFinite(to) && Math.abs(from - to) < 1e-6) {
      from = 0;
    }
    if (!isFinite(from) || !isFinite(to)) return;
    const entering = from <= 0.001 && to > 0.001;
    img.style.opacity = from.toFixed(3);
    img.style.transform = 'rotate(' + rot + ')' +
      (entering ? ' translateY(6px)' : '');
    img.style.transition = 'opacity ' + (OV_PLATE_ANIM_MS / 1000).toFixed(2) +
      's ease ' + delay + 'ms, transform ' +
      (OV_PLATE_ANIM_MS / 1000).toFixed(2) + 's ease ' + delay + 'ms';
    void img.offsetWidth;
    requestAnimationFrame(() => {
      img.style.opacity = to.toFixed(3);
      img.style.transform = 'rotate(' + rot + ')';
      if (to <= 0.001) {
        setTimeout(() => { img.style.visibility = 'hidden'; },
          OV_PLATE_ANIM_MS + 40 + delay);
      }
    });
  });
}

function ovAchTotal() {
  return (typeof achLoaded !== 'undefined' && achLoaded &&
    typeof achItems !== 'undefined' && Array.isArray(achItems)) ? achItems.length : null;
}

// 成就清单刷新后只更新总览统计卡里的总数文案，不整块重绘总览，
// 避免打断正在播放的数字 / 资源过渡动画。
function updatePlayerOverviewAchievementTotal() {
  const root = $('#player-overview');
  if (!root) return;
  const data = playerOverviewData;
  if (!data || data.ok === false || !data.available) return;
  const sub = root.querySelector('.ov-tone-achievement .ov-stat-sub');
  if (!sub) return;
  const achTotal = ovAchTotal();
  sub.textContent = achTotal ? ('共 ' + ovFormatNumber(achTotal) + ' 项') : '已完成';
}

function ovStatsHtml(data) {
  const p = data.profile || {};
  const achTotal = ovAchTotal();
  const achSub = achTotal ? ('共 ' + ovFormatNumber(achTotal) + ' 项') : '已完成';
  const levelValue = ovCountableHtml('strong', 'ov-stat-value', 'level',
    p.level, { prefix: 'Lv.', unknown: '未知' });
  const expSub = p.exp !== null && p.exp !== undefined && isFinite(Number(p.exp))
    ? ('经验 ' + ovCountableHtml('span', '', 'exp', p.exp))
    : '经验未知';
  const identities = ovCountableHtml('strong', 'ov-stat-value', 'identities',
    data.identities, { unknown: '未知' });
  const egos = ovCountableHtml('strong', 'ov-stat-value', 'egos',
    data.egos, { unknown: '未知' });
  const achievements = ovCountableHtml('strong', 'ov-stat-value', 'achievements',
    p.achievements, { unknown: '未知' });
  return '<div class="ov-stats">' +
    ovStatHtml('等级', levelValue, expSub, 'level') +
    ovStatHtml('人格', identities, '已持有', 'identity') +
    ovStatHtml('E.G.O', egos, '已持有', 'ego') +
    ovStatHtml('成就', achievements, achSub, 'achievement') +
    '</div>';
}

function ovStatHtml(label, valueHtml, subHtml, tone) {
  return '<div class="ov-stat' + (tone ? ' ov-tone-' + tone : '') + '">' +
    '<span class="ov-stat-mark' + (tone ? ' ov-mark-' + tone : '') +
      '" aria-hidden="true"></span>' +
    '<span class="ov-stat-label">' + esc(label) + '</span>' +
    valueHtml +
    '<span class="ov-stat-sub">' + (subHtml || '') + '</span>' +
    '</div>';
}

const OV_LUNACY_CAP = 10000;
const OV_MODULE_CAP = 150;
const OV_RES_STACK_LAYERS = 5;
const OV_STAMINA_CAP_TABLE = [
  [1, 60], [8, 80], [21, 105], [50, 130],
  [86, 145], [100, 150], [300, 216],
];
const OV_RESOURCE_ORDER = ['lunacy', 'stamina', 'modules'];

function ovStaminaCap(level) {
  const lv = Number(level);
  if (!isFinite(lv) || lv <= 0) return 150;
  const table = OV_STAMINA_CAP_TABLE;
  if (lv <= table[0][0]) return table[0][1];
  for (let i = 1; i < table.length; i += 1) {
    const prev = table[i - 1];
    const cur = table[i];
    if (lv <= cur[0]) {
      const ratio = (lv - prev[0]) / (cur[0] - prev[0]);
      return Math.round(prev[1] + (cur[1] - prev[1]) * ratio);
    }
  }
  return table[table.length - 1][1];
}

function ovResourceMax(key, data) {
  if (key === 'lunacy') return OV_LUNACY_CAP;
  if (key === 'modules') return OV_MODULE_CAP;
  if (key === 'stamina') {
    const fromData = data ? Number(data.stamina_max) : NaN;
    if (isFinite(fromData) && fromData > 0) return fromData;
    return ovStaminaCap(data && data.profile ? data.profile.level : null);
  }
  return 0;
}

function ovResourcePercent(count, max) {
  const n = Number(count);
  if (!isFinite(n) || n <= 0 || !isFinite(max) || max <= 0) return 0;
  return Math.max(0, Math.min(100, n / max * 100));
}

function ovHash(i, salt) {
  const v = Math.sin(i * 127.1 + salt * 311.7) * 43758.5453;
  return v - Math.floor(v);
}

// 固定的随手叠放预设：所有资源图片保持相同大小，位置与角度错落但互不遮挡过多，
// 数量相同的资源每次显示完全一致，从右下角向外自然铺开并保留清晰层次。
const OV_PLATE_PRESETS = [
  [-4, -8, -14],
  [30, 22, 16],
  [4, 25, 12],
  [26, -2, -18],
  [13, 11, 18],
  [20, 17, -8],
];

function ovPlateOpacity(index, count) {
  if (count <= 0 || index < 0 || index >= count) return 0;
  const ratio = count <= 1 ? 1 : index / (count - 1);
  return count <= 1 ? 0.94 : 0.22 + 0.73 * ratio;
}

function ovStackPlatesHtml(src, layers, fromLayers, animate) {
  const from = animate ? Math.max(0, fromLayers || 0) : layers;
  const total = animate ? Math.max(layers, from) : layers;
  let html = '<div class="ov-res-plates" aria-hidden="true">';
  for (let i = 0; i < total; i += 1) {
    const preset = OV_PLATE_PRESETS[i % OV_PLATE_PRESETS.length];
    // 越靠上堆叠的图片越不透明（透明度越低），下层图片淡出在后面形成层次。
    const op = ovPlateOpacity(i, layers).toFixed(2);
    const oldOp = ovPlateOpacity(i, from).toFixed(3);
    const rot = preset[2] + 'deg';
    let attrs = ' style="--i:' + i +
      ';--rx:' + preset[0] + '%;--by:' + preset[1] + '%' +
      ';--rot:' + rot + ';--op:' + op + '"';
    if (animate) {
      // 数据变化时从旧层数平滑过渡：新层逐层入场，消失的层淡出。
      attrs += ' data-plate-anim="1" data-from-op="' + oldOp +
        '" data-to-op="' + Number(op).toFixed(3) + '" data-rot="' + rot +
        '" data-delay="' + Math.min(260, i * 40) + '"';
    }
    html += '<img class="ov-res-plate"' + attrs + ' src="' + esc(src) + '" alt="">';
  }
  return html + '</div>';
}

// 随机拟合波形：几组低频率、随机相位/振幅的正弦叠加后采样，再以
// Catmull-Rom 平滑为连续的三次贝塞尔曲线。不同分量以不同速度随时间
// 连续演进，曲线圆润无锯齿，也不会像关键帧/滚动贴图那样周期性重置。
function ovWaveParams(seed) {
  return {
    dir: ovHash(seed, 20) < 0.5 ? 1 : -1,
    comps: [
      [1.0 + ovHash(seed, 11) * 0.5, ovHash(seed, 12) * Math.PI * 2, 0.52,
       0.55 * (0.8 + ovHash(seed, 25) * 0.4)],
      [2.1 + ovHash(seed, 13) * 0.7, ovHash(seed, 14) * Math.PI * 2, 0.30,
       0.85 * (0.8 + ovHash(seed, 26) * 0.4)],
      [3.4 + ovHash(seed, 15) * 0.8, ovHash(seed, 16) * Math.PI * 2, 0.14,
       1.20 * (0.8 + ovHash(seed, 27) * 0.4)],
    ],
  };
}

function ovWavePathAt(seed, intensity, time, ampFactor) {
  const width = 260;
  // SVG 向下多留一段液体填充区，避免卡片底部露出空隙。
  const height = 240;
  const base = 30;
  const amp = (2.2 + intensity * 7.6) * ampFactor;
  const params = ovWaveParams(seed);
  const comps = params.comps;
  const dir = params.dir;
  const steps = 44;
  const pts = [];
  for (let i = 0; i <= steps; i += 1) {
    const x = width * i / steps;
    const t = i / steps * Math.PI * 2;
    let y = 0;
    for (let c = 0; c < comps.length; c += 1) {
      const comp = comps[c];
      y += Math.sin(t * comp[0] + comp[1] + dir * time * comp[3]) * comp[2];
    }
    pts.push([x, Math.max(3, Math.min(76, base + y * amp))]);
  }
  let d = 'M' + pts[0][0].toFixed(1) + ' ' + pts[0][1].toFixed(1);
  for (let i = 0; i < pts.length - 1; i += 1) {
    const p0 = pts[Math.max(0, i - 1)];
    const p1 = pts[i];
    const p2 = pts[i + 1];
    const p3 = pts[Math.min(pts.length - 1, i + 2)];
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = p1[1] + (p2[1] - p0[1]) / 6;
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = p2[1] - (p3[1] - p1[1]) / 6;
    d += ' C' + c1x.toFixed(1) + ' ' + c1y.toFixed(1) + ' ' +
      c2x.toFixed(1) + ' ' + c2y.toFixed(1) + ' ' +
      p2[0].toFixed(1) + ' ' + p2[1].toFixed(1);
  }
  return d + ' V' + height + ' H0 Z';
}

function ovWaveSvg(seed, intensity, layer, ampFactor) {
  const gradId = layer === 'back' ? 'ovLiqBack' : 'ovLiqFront';
  const grad = layer === 'back'
    ? '<stop offset="0" stop-color="#2fba7c"/>' +
      '<stop offset=".45" stop-color="#168a5c"/>' +
      '<stop offset="1" stop-color="#07543a"/>'
    : '<stop offset="0" stop-color="#4fdd97"/>' +
      '<stop offset=".45" stop-color="#26b579"/>' +
      '<stop offset="1" stop-color="#0b6e4b"/>';
  return '<svg class="ov-liquid-wave ov-wave-' + layer + '"' +
    ' viewBox="0 0 260 240" preserveAspectRatio="none" aria-hidden="true"' +
    ' data-seed="' + seed + '" data-amp="' + ampFactor + '">' +
    '<defs><linearGradient id="' + gradId + '" gradientUnits="userSpaceOnUse"' +
    ' x1="0" y1="21" x2="0" y2="130">' +
    grad + '</linearGradient></defs>' +
    '<path d="' + ovWavePathAt(seed, intensity, 0, ampFactor) + '"/></svg>';
}

// 液体越多：气泡数量越多、尺寸越大、上升越快。
function ovBubblesHtml(intensity) {
  const count = Math.max(4, Math.round(4 + intensity * 11));
  let html = '';
  for (let i = 0; i < count; i += 1) {
    const x = Math.round(ovHash(i, 31) * 86 + 5);
    const size = (3.8 + ovHash(i, 32) * 3.4) * (0.85 + intensity * 0.8);
    const dur = (3.4 - intensity * 1.4 + ovHash(i, 33) * 0.9).toFixed(2);
    const phase = ovHash(i, 34).toFixed(3);
    const drift = Math.round(ovHash(i, 35) * 10 - 5);
    html += '<span class="ov-bubble" style="--x:' + x + '%;--size:' +
      size.toFixed(1) + 'px" data-dur="' + dur + '" data-phase="' + phase +
      '" data-drift="' + drift + '"></span>';
  }
  return html;
}

let ovLiquidRaf = null;
let ovLiquidLastNow = 0;

function ovLiquidFrame(now) {
  const liquids = document.querySelectorAll('.ov-liquid');
  if (!liquids.length) {
    ovLiquidRaf = null;
    return;
  }
  // 使用真实时间戳驱动波形；窗口隐藏后恢复时会直接跳到当前相位，
  // 不会从初始状态重新开始。
  const t = now / 1000;
  liquids.forEach(el => {
    const intensity = Number(el.dataset.intensity || 0);
    el.querySelectorAll('.ov-liquid-wave').forEach(svg => {
      const path = svg.querySelector('path');
      if (!path) return;
      const seed = Number(svg.dataset.seed || 1);
      const amp = Number(svg.dataset.amp || 1);
      path.setAttribute('d', ovWavePathAt(seed, intensity, t, amp));
    });
    const rise = Number(el.style.getPropertyValue('--rise').replace('px', '')) || 90;
    el.querySelectorAll('.ov-bubble').forEach(b => {
      const dur = Number(b.dataset.dur || 3);
      const phase = Number(b.dataset.phase || 0);
      const drift = Number(b.dataset.drift || 0);
      const p = ((t / dur + phase) % 1 + 1) % 1;
      let opacity = 0;
      if (p < 0.1) opacity = p / 0.1 * 0.95;
      else if (p < 0.58) opacity = 0.95;
      else if (p < 0.84) opacity = 0.95 - (p - 0.58) / 0.26 * 0.45;
      else opacity = Math.max(0, 0.5 - (p - 0.84) / 0.16 * 0.5);
      const scale = 0.6 + 0.54 * p;
      b.style.opacity = opacity.toFixed(3);
      b.style.transform = 'translate3d(' + (drift * p).toFixed(1) + 'px,' +
        (-rise * p).toFixed(1) + 'px,0) scale(' + scale.toFixed(3) + ')';
    });
  });
  ovLiquidLastNow = now;
  ovLiquidRaf = requestAnimationFrame(ovLiquidFrame);
}

function ovStartLiquidAnim() {
  if (ovLiquidRaf !== null) return;
  if (typeof requestAnimationFrame !== 'function') return;
  if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    return;
  }
  ovLiquidRaf = requestAnimationFrame(ovLiquidFrame);
}

function ovLiquidHtml(percent, opts) {
  const options = opts || {};
  const fill = Math.max(0, Math.min(100, percent));
  const intensity = fill / 100;
  // 液面最高停在卡片顶部下方，满液时仍能看到波浪而不会被卡片裁成一片浅色。
  const visualFill = Math.min(fill, 92);
  // 液体越满波动越柔和，避免满液时波峰越过顶部。
  const calm = fill > 82 ? 1 - (fill - 82) / 18 * 0.45 : 1;
  const rise = Math.max(18, Math.round(108 * fill / 100) + 10);
  let animAttrs = '';
  if (options.animate && options.fromFill !== undefined) {
    animAttrs = ' data-fill-from="' + Number(options.fromFill).toFixed(1) +
      '" data-fill-to="' + visualFill.toFixed(1) + '"';
  }
  return '<div class="ov-liquid" data-intensity="' + intensity.toFixed(3) + '"' +
    animAttrs +
    ' style="--fill:' + visualFill.toFixed(1) + '%;--intensity:' + intensity.toFixed(2) +
    ';--rise:' + rise + 'px" aria-hidden="true">' +
    ovWaveSvg(2, intensity, 'back', 1.08 * calm) +
    ovWaveSvg(1, intensity, 'front', 0.92 * calm) +
    '<div class="ov-liquid-bubbles">' + ovBubblesHtml(intensity) + '</div>' +
    '</div>';
}

const OV_STAMINA_RECOVER_MS = 5 * 60 * 1000;
let ovStaminaTicker = null;
let ovStaminaRendered = null;

// 脑啡肽每 5 分钟恢复 1 点，到等级上限停止。后端已按云端
// last_stamina_recover 推算出基准时间的数量；前端只从 stamina_as_of
// 继续每 5 分钟 +1。旧数据缺少 stamina_as_of 时退回云端恢复时间字段。
function ovStaminaClientCount(res, data, nowMs) {
  const raw = Number(res && res.count);
  if (!isFinite(raw) || raw < 0) return res ? res.count : raw;
  const max = ovResourceMax('stamina', data);
  if (!(max > 0)) return raw;
  if (raw >= max) return max;
  const stamp = data && (data.stamina_as_of || data.stamina_recover_at ||
    data.game_updated_at || data.captured_at);
  const since = stamp ? Date.parse(stamp) : NaN;
  if (!isFinite(since)) return raw;
  const gained = Math.floor(Math.max(0, nowMs - since) / OV_STAMINA_RECOVER_MS);
  return Math.min(max, raw + gained);
}

function ovStaminaCurrentValue() {
  const data = playerOverviewData;
  if (!data || !data.available || !Array.isArray(data.core_resources)) return null;
  const res = data.core_resources.find(r => r && r.key === 'stamina');
  return res ? ovStaminaClientCount(res, data, Date.now()) : null;
}

function ovStaminaTick() {
  if (typeof currentPage !== 'undefined' && currentPage !== 'user') return;
  const value = ovStaminaCurrentValue();
  if (value === null || value === ovStaminaRendered) return;
  renderPlayerOverview();
}

function ovStartStaminaTicker() {
  if (ovStaminaTicker !== null || typeof setInterval !== 'function') return;
  ovStaminaTicker = setInterval(ovStaminaTick, 15000);
}

function ovResourceMeta(res, data, nowMs) {
  const key = res.key || '';
  const isStamina = key === 'stamina';
  const count = isStamina
    ? ovStaminaClientCount(res, data, nowMs)
    : res.count;
  const max = ovResourceMax(key, data);
  const percent = ovResourcePercent(count, max);
  let layers = 0;
  if (Number(count) > 0 && max > 0) {
    layers = Math.max(1, Math.min(OV_RES_STACK_LAYERS,
      Math.ceil(percent / 100 * OV_RES_STACK_LAYERS - 1e-9)));
  }
  return {
    key,
    isStamina,
    count,
    max,
    percent,
    layers,
    fill: isStamina ? Math.max(0, Math.min(92, percent)) : 0,
  };
}

function ovResourceCardHtml(res, data, meta, visualAnim) {
  const info = meta || ovResourceMeta(res, data, Date.now());
  const key = info.key;
  const anim = visualAnim || { animate: false, fromFill: 0, fromLayers: 0 };
  const percent = info.percent;
  const layers = info.layers;
  // 图标统一由后端从项目根 assets/images/items 读取并转为 data URI，
  // 不再拼相对路径（pywebview 本地 HTTP 根目录是 web/app，父目录会 404）。
  const iconMap = data && data.resource_icons ? data.resource_icons : null;
  const src = (iconMap && iconMap[key]) || '';
  let effect = '';
  if (info.isStamina) {
    if (percent > 0 || (anim.animate && anim.fromFill > 0)) {
      effect = ovLiquidHtml(percent, {
        animate: anim.animate,
        fromFill: anim.fromFill,
      });
    }
  } else if (src) {
    effect = ovStackPlatesHtml(src, layers, anim.fromLayers, anim.animate);
  }
  const sub = info.isStamina
    ? '<span class="ov-res-sub">' +
      ovCountableHtml('span', '', 'res-stamina-pct', Math.round(percent),
        { suffix: '%' }) + '</span>'
    : '';
  return '<div class="ov-res-card ov-res-' + esc(key) +
    (info.isStamina ? ' ov-res-liquid-card' : '') +
    '" data-res-key="' + esc(key) + '">' +
    effect +
    '<div class="ov-res-body">' +
      '<span class="ov-res-name">' + esc(res.name || key) + '</span>' +
      ovCountableHtml('strong', 'ov-res-count', 'res-' + key, info.count) +
      sub +
    '</div>' +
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

function renderPlayerOverview(options) {
  const root = $('#player-overview');
  if (!root) return;
  const forceRefresh = !!(options && options.force);
  const data = playerOverviewData;
  if (!data) {
    root.innerHTML = ovLoadingHtml('正在读取玩家数据...');
    return;
  }
  if (data.ok === false) {
    root.innerHTML = ovEmptyHtml('读取玩家数据失败', data.error || '未知错误');
    return;
  }
  if (!data.available) {
    root.innerHTML = data.enabled === false
      ? ovEmptyForData(data,
        '启动器会在初始化、账号切换、游戏启动与退出时按需刷新。')
      : ovLoadingHtml('正在读取玩家数据...');
    return;
  }

  const p = data.profile || {};
  let html = ovStatsHtml(data);

  if (data.has_game_data) {
    const orderIndex = key => {
      const i = OV_RESOURCE_ORDER.indexOf(key);
      return i < 0 ? 99 : i;
    };
    const core = (Array.isArray(data.core_resources) ? data.core_resources.slice() : [])
      .sort((a, b) => orderIndex(a.key) - orderIndex(b.key));
    if (!ovVisualState) ovVisualState = {};
    const reduce = ovPrefersReducedMotion();
    html += '<section class="ov-section">' +
      '<div class="ov-res-grid">';
    core.forEach(res => {
      const key = res && res.key ? String(res.key) : '';
      const info = ovResourceMeta(res, data, Date.now());
      const prev = ovVisualState[key];
      const target = {
        fill: info.isStamina ? info.fill : 0,
        layers: info.layers,
      };
      const sameAsPrev = !!prev &&
        Math.abs((prev.fill || 0) - target.fill) <= 1e-6 &&
        (prev.layers || 0) === target.layers;
      const changed = !prev || !sameAsPrev;
      const shouldAnimate = !reduce && (changed || forceRefresh);
      const resetForSync = forceRefresh && !changed;
      const visualAnim = shouldAnimate
        ? {
            animate: true,
            fromFill: resetForSync ? 0 : (prev ? (prev.fill || 0) : 0),
            fromLayers: resetForSync ? 0 : (prev ? (prev.layers || 0) : 0),
          }
        : null;
      ovVisualState[key] = target;
      html += ovResourceCardHtml(res, data, info, visualAnim);
    });
    html += '</div></section>';
  }

  const story = data.story_progress;
  const storyText = story && story.label
    ? story.label
    : (data.current_story_node !== null && data.current_story_node !== undefined
      ? ('节点 #' + data.current_story_node) : '未知');
  const friendCode = p.friend_code ? String(p.friend_code) : '';
  const mailCount = data.mail_count;
  const mailHtml = ovCountableHtml('span', 'ov-info-value', 'mail_count',
    mailCount, { suffix: ' 封', unknown: '未知' });
  const launchesHtml = ovCountableHtml('span', 'ov-info-value',
    'game_launches', p.game_launches, { suffix: ' 次', unknown: '未知' });
  const infoRows = [
    ['好友码', friendCode || '未知', !!friendCode, null],
    ['未领取邮件', '', false, mailHtml],
    ['主线进度', storyText, false, null],
    ['游戏时长', ovFormatDuration(p.steam_seconds), false, null],
    ['数据更新', ovFormatDateTime(data.game_updated_at || data.captured_at),
      false, null],
    ['启动游戏次数', '', false, launchesHtml],
  ];
  html += '<section class="ov-section ov-info-section">' +
    '<div class="ov-info-grid">';
  infoRows.forEach(row => {
    let valueHtml;
    if (row[3]) {
      valueHtml = row[3];
    } else if (row[2]) {
      valueHtml = '<button type="button" class="ov-friend-code" data-copy="' +
        esc(row[1]) + '" title="点击复制好友码">' + esc(row[1]) + '</button>';
    } else {
      valueHtml = '<span class="ov-info-value">' + esc(row[1]) + '</span>';
    }
    html += '<div class="ov-info-item">' +
      '<span class="ov-info-label">' + esc(row[0]) + '</span>' +
      valueHtml +
      '</div>';
  });
  html += '</div></section>';

  if (!data.has_game_data) {
    html += '<div class="ov-sub-empty">尚未获取到官方游戏数据，启动器刷新后会显示资源与进度。</div>';
  }
  root.innerHTML = html;
  ovApplyCountUps(root, { force: forceRefresh });
  ovApplyResourceAnimations(root, { force: forceRefresh });
  ovStaminaRendered = ovStaminaCurrentValue();
  ovStartStaminaTicker();
  ovStartLiquidAnim();
}

function renderPlayerWarehouse() {
  const root = $('#player-warehouse');
  if (!root) return;
  const data = playerOverviewData;
  if (!data) {
    root.innerHTML = ovLoadingHtml('正在读取玩家数据...');
    return;
  }
  if (data.ok === false) {
    ovRevealPending.warehouse = false;
    root.innerHTML = ovEmptyHtml('读取玩家数据失败', data.error || '未知错误');
    return;
  }
  if (!data.available) {
    if (data.enabled === false) ovRevealPending.warehouse = false;
    root.innerHTML = data.enabled === false
      ? ovEmptyForData(data,
        '启动器会在初始化、账号切换、游戏启动与退出时按需刷新。')
      : ovLoadingHtml('正在读取玩家数据...');
    return;
  }
  const allItems = Array.isArray(data.items) ? data.items : [];
  if (!data.has_game_data) {
    ovRevealPending.warehouse = false;
    ovWarehouseSignature = '';
    root.innerHTML = '<div class="ov-sub-empty">尚未获取到官方游戏数据。</div>';
    return;
  }
  // 背包展示全部有对应图片的物品（包含狂气与脑啡肽模块），无图物品直接隐藏。
  const items = allItems.filter(item => item && item.icon);
  if (!items.length) {
    ovRevealPending.warehouse = false;
    ovWarehouseSignature = '';
    root.innerHTML = '<div class="ov-sub-empty">背包中暂无可展示道具。</div>';
    return;
  }
  const signature = items.map(item => [item.id, item.count, item.icon].join(':'))
    .join('|');
  const grid = root.querySelector('.ov-items-grid');
  const changed = signature !== ovWarehouseSignature;
  const reveal = !!ovRevealPending.warehouse;
  ovRevealPending.warehouse = false;
  if (grid && !changed) {
    // 数据没变就不重建 DOM：重建会让旧内容先闪一帧轮廓，再被渐入动画盖掉。
    // 只有切回背包页需要“重播”时，原地重启动画即可。
    ovWarehouseSignature = signature;
    if (reveal && !ovPrefersReducedMotion()) {
      grid.classList.remove('ov-stagger');
      void grid.offsetWidth;
      grid.classList.add('ov-stagger');
    }
    return;
  }
  const shouldStagger = (reveal || changed || !ovWarehouseSignature) &&
    !ovPrefersReducedMotion();
  ovWarehouseSignature = signature;
  let html = '<div class="ov-items-grid' +
    (shouldStagger ? ' ov-stagger' : '') + '">';
  items.forEach((item, index) => {
    const label = esc(item.name) + '，持有 ' + esc(ovFormatNumber(item.count));
    html += '<button class="ov-item" type="button" data-item-id="' + esc(item.id) +
      '" aria-label="' + label + '"' +
      (shouldStagger ? ' style="--d:' + Math.min(index * 22, 300) + 'ms"' : '') +
      '>' +
      ovItemHexSvg() +
      '<span class="ov-item-icon-wrap"><img class="ov-item-icon" src="' +
        esc(item.icon) + '" alt=""></span>' +
      '<strong class="ov-item-count">' + esc(ovFormatNumber(item.count)) + '</strong>' +
      '</button>';
  });
  html += '</div>';
  root.innerHTML = html;
}

// 等边正六边形：半径为 60，六条边长度全部为 60；纯色底板 + 细描边。
const OV_ITEM_HEX_POINTS = '0,-60 51.9615,-30 51.9615,30 0,60 -51.9615,30 -51.9615,-30';
const OV_ITEM_HEX_INNER = '0,-51.6 44.687,-25.8 44.687,25.8 0,51.6 -44.687,25.8 -44.687,-25.8';

function ovItemHexSvg(extraClass) {
  // viewBox 与 118x132 徽章容器同比例，保证 SVG 不被拉伸，六边形六边等长。
  return '<svg class="ov-item-shape' + (extraClass ? ' ' + extraClass : '') +
    '" viewBox="-59 -66 118 132" preserveAspectRatio="xMidYMid meet" aria-hidden="true">' +
    '<polygon class="ov-item-hex" points="' + OV_ITEM_HEX_POINTS + '"/>' +
    '<polygon class="ov-item-hex-inner" points="' + OV_ITEM_HEX_INNER + '"/>' +
    '</svg>';
}

function ovFindWarehouseItem(id) {
  const data = playerOverviewData;
  const items = data && Array.isArray(data.items) ? data.items : [];
  const key = String(id);
  return items.find(item => item && String(item.id) === key && item.icon) || null;
}

function ovItemModalHtml(item) {
  const desc = String(item.desc || '').trim();
  const flavor = String(item.flavor || '').trim();
  let descHtml = '';
  if (desc) descHtml += '<p class="ov-item-modal-effect">' + esc(desc) + '</p>';
  if (flavor) descHtml += '<p class="ov-item-modal-flavor">' + esc(flavor) + '</p>';
  if (!descHtml) descHtml = '<p class="ov-item-modal-effect">暂无描述。</p>';
  return '<div class="panel-card ov-item-modal-card">' +
    '<div class="panel-body ov-item-modal-body">' +
      '<div class="ov-item-modal-head">' +
        '<div class="ov-item-modal-badge">' + ovItemHexSvg('ov-item-modal-shape') +
          '<img src="' + esc(item.icon) + '" alt=""></div>' +
        '<div class="ov-item-modal-title">' +
          '<h3>' + esc(item.name) + '</h3>' +
          '<p class="ov-item-modal-own">持有数 <strong>' +
            esc(ovFormatNumber(item.count)) + '</strong></p>' +
        '</div>' +
      '</div>' +
      '<div class="ov-item-modal-desc">' + descHtml + '</div>' +
    '</div>' +
    '</div>';
}

function openPlayerItemModal(item) {
  if (!item) return;
  const old = document.getElementById('ov-item-modal');
  if (old) old.remove();
  const panel = document.createElement('div');
  panel.id = 'ov-item-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML = ovItemModalHtml(item);
  document.body.appendChild(panel);
  document.body.classList.add('modal-open');
  const close = () => closePanel(panel);
  panel.addEventListener('click', e => { if (e.target === panel) close(); });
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

async function loadPlayerOverview(force) {
  if (playerOverviewLoading) {
    if (!force) return playerOverviewLoading;
    // 同步完成后的强制重载不能被之前仍在途的旧请求合并掉。
    try { await playerOverviewLoading; } catch (_) { /* 忽略旧请求错误 */ }
  }
  if (typeof api === 'undefined' || !api ||
      typeof api.get_player_overview !== 'function') {
    playerOverviewData = { ok: true, available: false, enabled: true };
    renderPlayerOverview({ force: !!force });
    renderPlayerWarehouse();
    return playerOverviewData;
  }
  const task = (async () => {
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
      renderPlayerOverview({ force: !!force });
      renderPlayerWarehouse();
      schedulePlayerOverviewRetry();
    }
    return playerOverviewData;
  })();
  playerOverviewLoading = task;
  return task;
}

function replayActivePlayerPaneIn() {
  if (ovPrefersReducedMotion()) return;
  const pane = document.querySelector('.player-pane.active');
  if (!pane) return;
  pane.style.animation = 'none';
  void pane.offsetWidth;
  pane.style.animation = '';
}

function syncPlayerOverviewOnFocus() {
  if (typeof currentPage === 'undefined' || currentPage !== 'user') return;
  const now = Date.now();
  if (now - _lastOverviewFocusSync < PLAYER_OVERVIEW_FOCUS_GAP) return;
  _lastOverviewFocusSync = now;
  loadPlayerOverview();
}

function enterPlayerPanel(forceReload) {
  playerOverviewRetryCount = 0;
  if (playerOverviewRetryTimer) {
    clearTimeout(playerOverviewRetryTimer);
    playerOverviewRetryTimer = null;
  }
  if (forceReload || playerTab === 'warehouse') ovRevealPending.warehouse = true;
  syncPlayerTabs();
  const task = loadPlayerOverview(!!forceReload);
  if (forceReload && task && typeof task.finally === 'function') {
    task.finally(() => replayActivePlayerPaneIn()).catch(() => {});
  }
  if (typeof enterAchievementPage === 'function') enterAchievementPage();
}

async function ovCopyFriendCode(text) {
  const value = String(text || '');
  if (!value) return;
  let copied = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(value);
      copied = true;
    }
  } catch (_) { copied = false; }
  if (!copied) {
    try {
      const ta = document.createElement('textarea');
      ta.value = value;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      copied = document.execCommand('copy');
      ta.remove();
    } catch (_) { copied = false; }
  }
  if (copied) toast('好友码已复制', 'success');
  else toast('复制失败', 'error');
}

function bindPlayerPanelEvents() {
  $$('.player-tab').forEach(btn => {
    btn.addEventListener('click', () => switchPlayerTab(btn.dataset.playerTab || 'overview'));
  });
  const overviewRoot = $('#player-overview');
  if (overviewRoot && !overviewRoot.dataset.copyBound) {
    overviewRoot.dataset.copyBound = '1';
    overviewRoot.addEventListener('click', e => {
      const target = e.target.closest ? e.target.closest('.ov-friend-code') : null;
      if (!target) return;
      ovCopyFriendCode(target.dataset.copy || '');
    });
  }
  const warehouseRoot = $('#player-warehouse');
  if (warehouseRoot && !warehouseRoot.dataset.itemBound) {
    warehouseRoot.dataset.itemBound = '1';
    warehouseRoot.addEventListener('click', e => {
      const card = e.target.closest ? e.target.closest('.ov-item') : null;
      if (!card) return;
      const item = ovFindWarehouseItem(card.dataset.itemId);
      if (item) openPlayerItemModal(item);
    });
  }
  if (overviewRoot && !overviewRoot.dataset.tiltBound) {
    overviewRoot.dataset.tiltBound = '1';
    const reduceMotion = () => window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    overviewRoot.addEventListener('pointermove', e => {
      if (e.pointerType === 'touch' || reduceMotion()) return;
      const card = e.target.closest ? e.target.closest('.ov-stat') : null;
      if (!card) return;
      const rect = card.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const px = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const py = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
      const max = 4.5;
      card.style.setProperty('--rx', ((0.5 - py) * 2 * max).toFixed(2) + 'deg');
      card.style.setProperty('--ry', ((px - 0.5) * 2 * max).toFixed(2) + 'deg');
      card.classList.add('is-tilting');
    });
    const clearTilt = e => {
      const card = e.target.closest ? e.target.closest('.ov-stat') : null;
      if (!card) return;
      if (e.relatedTarget && card.contains(e.relatedTarget)) return;
      card.classList.remove('is-tilting');
      card.style.removeProperty('--rx');
      card.style.removeProperty('--ry');
    };
    overviewRoot.addEventListener('pointerout', clearTilt);
    overviewRoot.addEventListener('pointercancel', clearTilt);
  }
  window.addEventListener('focus', syncPlayerOverviewOnFocus);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncPlayerOverviewOnFocus();
  });
  syncPlayerTabs();
}
