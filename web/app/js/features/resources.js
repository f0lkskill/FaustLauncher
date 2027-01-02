/* ==============================================================================
 * js/features/resources.js — 资源管理页(本地插件 / Mod)
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 分区切换、搜索、分页, 列表与卡片渲染(hover 渐变描边 + 3D 跟随)
 *   · 重装、打开目录、独立管理器入口, 卡片上的启用/禁用设置项
 *   · 资源详情模态窗口(设置表单自动保存 + 卸载等操作)
 *   · 进入本页的加载态: 立刻清空旧列表 + 转圈, 直到本次刷新结束再渲染
 * 本文件提供:
 *  函数: normalizeResKind / syncResTabs / syncResActions / bindResReinstallButtons / refreshMods / renderResFromCache / resNeedsFetch /
 *        setResLoading / enterResourcePage / confirmReinstall / resAvailableFilterTags / syncResFilterButton / toggleResFilterMenu /
 *        renderResList / renderResPagination / authorLinksHtml / buildResCard / renderSettingsFields / collectSettingsFields / openResModal
 *  状态/常量: resKind / resPage / RES_PAGE_SIZE / resSearch / resAddons / resMods / resAddonTagsStyle / resModTagsStyle / resHiddenTags /
 *            resRefreshing / resRefreshedAt / RES_REFRESH_GAP / SETTING_LABELS /
 *            resIconCache / resIconInflight
 *  函数(图标): resIconKey / resIconFor / hydrateResIcons —— 图标按当前页按需向后端要, 不随列表一起传
 * 依赖: bootstrap($/api) / state / utils; 卡片的 3D 跟随效果由 ui/tilt.js 的 addCardTilt 提供
 * 加载顺序: 16/22    (拆分自原 app.js 行 760-1104)
 * ============================================================================== */
'use strict';

// ---------------- 资源管理 (插件/Mod) ----------------
let resKind = 'addon';          // 当前分区: addon | mod
let resPage = 1;                // 当前页
const RES_PAGE_SIZE = 5;        // 每页最多 5 个
let resSearch = '';             // 资源管理搜索词
let resAddons = [];             // 插件列表
const seenAddonLoadErrors = new Map();   // 已提示过的插件载入错误，避免每次刷新重复弹
let resMods = [];               // Mod 列表
let resAddonTagsStyle = {};     // 云端插件目录 tags_style
let resModTagsStyle = {};       // 云端 Mod 目录 tags_style
const resHiddenTags = { addon: new Set(), mod: new Set() };   // 按分区关闭显示的标签

function resTagsStyle(kind) {
  return (kind || resKind) === 'addon' ? resAddonTagsStyle : resModTagsStyle;
}

// ---- 图标按需加载 ----
// 后端 get_mods_data 只回 has_icon, 不再把图标 base64 塞进列表: 48 个资源的
// 图标合计 3.7MB, 而每页只显示 5 个。这里维护 kind|dir -> data-uri 的缓存,
// 每次渲染只向 get_res_icons 要当前页缺的那几张(典型 5 张, 几十 KB)。
const resIconCache = new Map();     // 'addon|WarpHook' -> data-uri
const resIconInflight = new Set();  // 正在请求中的 key, 防重复并发
const RES_ICON_EMPTY = '';          // 后端也返回空串 = 该资源没有图标, 不再重试

function resIconKey(kind, dir) { return kind + '|' + dir; }

// 取已缓存的图标; 没有就返回占位图(渲染先出骨架, 图到了再补)
function resIconFor(item) {
  const dir = (item && (item.dir || item.name)) || '';
  const kind = (item && item.kind) || resKind;
  const hit = resIconCache.get(resIconKey(kind, dir));
  return hit || PROJECT_ICON;
}

// 给列表里当前可见的卡片补图: 只请求缓存里没有的, 回来后就地换 src(不重绘列表)
function hydrateResIcons(items, root) {
  if (!api || !items || !items.length) return;
  const need = [];
  const seen = new Set();
  items.forEach(it => {
    if (!it || !it.has_icon) return;
    const dir = it.dir || it.name;
    if (!dir) return;
    const kind = it.kind || resKind;
    const key = resIconKey(kind, dir);
    if (resIconCache.has(key) || resIconInflight.has(key) || seen.has(key)) return;
    seen.add(key);
    need.push({ kind: kind, dir: dir, key: key });
  });
  if (!need.length) return;
  need.forEach(n => resIconInflight.add(n.key));
  Promise.resolve(api.get_res_icons(need.map(n => ({ kind: n.kind, dir: n.dir }))))
    .then(map => {
      const got = (map && typeof map === 'object') ? map : {};
      need.forEach(n => {
        resIconInflight.delete(n.key);
        const uri = got[n.key];
        if (!uri) return;                     // 后端没有这张图: 保持占位
        resIconCache.set(n.key, uri);
        // 就地替换所有引用这张图的 img(卡片 58px / 详情 72px 共用同一份缓存)
        const scope = root || document;
        scope.querySelectorAll('[data-res-icon="' + n.key.replace(/"/g, '\\"') + '"]').forEach(img => {
          img.src = uri;
        });
      });
    })
    .catch(() => { need.forEach(n => resIconInflight.delete(n.key)); });
}

// 分区取值兜底: 只认 addon / mod, 其余 (undefined / 未知值) 一律当插件分区。
// 否则 syncResActions 会把两组按钮同时隐藏 —— 资源页右上角直接变成空白。
function normalizeResKind() {
  if (resKind !== 'addon' && resKind !== 'mod') resKind = 'addon';
  return resKind;
}

// 按当前分区同步 tab 高亮与右上角按钮组 (限定 [data-kind], 不碰下载中心的 [data-dc])
function syncResTabs() {
  const kind = normalizeResKind();
  $$('.res-tab[data-kind]').forEach(x => x.classList.toggle('active', x.dataset.kind === kind));
  // tab 与按钮组必须一起动: 只切 tab 的话会出现"tab 亮着 Mod、右上角还是插件按钮组"
  syncResActions();
}

// 按当前分区同步右上角按钮组显示
function syncResActions() {
  const kind = normalizeResKind();
  const a = $('#res-actions-addon'), m = $('#res-actions-mod');
  if (a) a.hidden = kind !== 'addon';
  if (m) m.hidden = kind !== 'mod';
  // 强卸载全部 Mod 只与 Mod 分区相关, 插件分区下不显示该入口
  const forceBtn = $('#btn-force-uninstall-mods');
  if (forceBtn) forceBtn.hidden = kind !== 'mod';
}

// 绝对依赖库由启动器维护，不允许用户手动重装（例如 WarpHook）。
// permanent 是 addon_info.json 的权威标记；
function isDependencyAddon(item) {
  if (!item) return false;
  if (item.permanent === true) return true;
  return false;
}

function bindResReinstallButtons() {
  const addonBtn = $('#btn-reinstall-addon');
  const modBtn = $('#btn-reinstall-mod');
  if (addonBtn) addonBtn.onclick = () => {
    const dirs = resAddons.filter(x => x.reinstall_available && !isDependencyAddon(x)).map(x => x.dir || x.name);
    if (dirs.length) confirmReinstall('addon', dirs, '插件');
    else toast('没有可重装的插件（依赖库由启动器维护）', 'warn');
  };
  if (modBtn) modBtn.onclick = () => {
    const dirs = resMods.filter(x => x.reinstall_available).map(x => x.dir || x.name);
    if (dirs.length) confirmReinstall('mod', dirs, 'Mod');
    else toast('缓存中没有可精确匹配的 Mod', 'warn');
  };
}

// 刷新去重: 同一次操作 (如删除插件) 会同时触发前端直接刷新与后端 __onResChanged 钩子,
// 两次都真正执行时列表会连续渲染两次 (看起来"重复刷新了两遍")。
// 这里: 进行中的刷新直接复用同一 Promise; 刚刷完的重复请求直接忽略, 保证只刷一次。
let resRefreshing = null;
let resRefreshedAt = 0;
let resLoaded = false;   // 本地资源已初始化：前端持有数据，不随页面切换重复请求
let resDirty = false;    // 资源安装/卸载/删除后由后端事件标记，触发一次刷新
const RES_REFRESH_GAP = 400;   // ms, 同一次操作的重复刷新合并窗口
const RES_SKELETON_COUNT = 5;  // 首次加载骨架卡数量（与每页条数一致）
let resTagsStyleInFlight = false;

function renderResSkeleton() {
  const list = $('#res-list');
  if (!list || list.children.length) return;
  let html = '';
  for (let i = 0; i < RES_SKELETON_COUNT; i++) {
    html += '<div class="res-card res-skeleton" aria-hidden="true">' +
      '<div class="res-card-main">' +
        '<span class="res-skel-icon"></span>' +
        '<div class="res-info">' +
          '<span class="res-skel-line w40"></span>' +
          '<span class="res-skel-line w80"></span>' +
        '</div>' +
      '</div>' +
    '</div>';
  }
  list.innerHTML = html;
}

// 云端标签样式只用于标签着色：本地列表首屏先渲染，样式异步补齐后再重绘。
function hydrateResTagsStyle() {
  if (!api || resTagsStyleInFlight) return;
  if (Object.keys(resAddonTagsStyle).length && Object.keys(resModTagsStyle).length) return;
  if (typeof api.get_res_tags_style !== 'function') return;
  resTagsStyleInFlight = true;
  Promise.resolve(api.get_res_tags_style()).then(d => {
    const data = (d && typeof d === 'object') ? d : {};
    const nextAddon = normalizeTagsStyle(data.addon);
    const nextMod = normalizeTagsStyle(data.mod);
    const changed =
      JSON.stringify(nextAddon) !== JSON.stringify(resAddonTagsStyle) ||
      JSON.stringify(nextMod) !== JSON.stringify(resModTagsStyle);
    resAddonTagsStyle = nextAddon;
    resModTagsStyle = nextMod;
    if (changed) {
      const list = $('#res-list');
      const scrollTop = list ? list.scrollTop : 0;
      renderResList();
      if (list) list.scrollTop = scrollTop;
    }
  }).catch(() => {}).finally(() => { resTagsStyleInFlight = false; });
}

// 插件载入失败用 toast 提示，不要把异常文字塞进资源卡片的说明行。
function notifyAddonLoadErrors() {
  const current = new Map();
  const fresh = [];
  resAddons.forEach(item => {
    const key = item.dir || item.name || '';
    const error = String(item.load_error || '');
    if (!error) return;
    current.set(key, error);
    if (seenAddonLoadErrors.get(key) === error) return;
    seenAddonLoadErrors.set(key, error);
    fresh.push({
      name: item.name || key,
      error: error.length > 120 ? error.slice(0, 117) + '...' : error,
    });
  });
  for (const key of Array.from(seenAddonLoadErrors.keys())) {
    if (!current.has(key)) seenAddonLoadErrors.delete(key);
  }
  if (!fresh.length || typeof toast !== 'function') return;
  const text = fresh.length === 1
    ? '插件 ' + fresh[0].name + ' 载入失败：' + fresh[0].error
    : fresh.length + ' 个插件载入失败：' + fresh.map(x => x.name).join('、') +
      '（' + fresh[0].error + '）';
  toast(text, 'error', 7000);
}

// ---- 数据: 拉取本地插件/Mod 列表 (带重复刷新合并窗口, 避免一次操作触发多次请求) ----
async function refreshMods(keepPage, force, onlyIfChanged) {
  if (!api) { toast('浏览器预览模式', 'warn'); return; }
  if (resRefreshing) return resRefreshing;                     // 刷新中: 复用同一次请求
  if (!force && Date.now() - resRefreshedAt < RES_REFRESH_GAP) return;    // 刚刷完: 忽略重复请求(调用方自行决定怎么显示)
  resRefreshing = (async () => {
    try {
      const d = await api.get_mods_data();
      const nextAddonStyle = normalizeTagsStyle(d.addon_tags_style);
      const nextModStyle = normalizeTagsStyle(d.mod_tags_style);
      const styleChanged =
        JSON.stringify(nextAddonStyle) !== JSON.stringify(resAddonTagsStyle) ||
        JSON.stringify(nextModStyle) !== JSON.stringify(resModTagsStyle);
      // 页面每次打开都做一次静态目录清单校验：后端签名未变时直接跳过重绘，
      // 避免无变化时卡片闪烁与顺序重建；只有本地目录/清单变化才更新列表。
      if (onlyIfChanged && d && d.changed === false && !styleChanged) return;
      resAddons = d.addons || [];
      resMods = d.dir_mods || [];
      resLoaded = true;
      resDirty = false;
      notifyAddonLoadErrors();
      // 标签颜色是冷配置：后端这次没返回时保留前端已持有的样式，不覆盖成空。
      if (Object.keys(nextAddonStyle).length) resAddonTagsStyle = nextAddonStyle;
      if (Object.keys(nextModStyle).length) resModTagsStyle = nextModStyle;
      if (!keepPage) resPage = 1;
      renderResFromCache();
      hydrateResTagsStyle();
    } catch (e) {
      const list = $('#res-list');
      if (resAddons.length || resMods.length) {
        // 已有列表时后台刷新失败不覆盖旧内容，只提示一次错误。
        if (typeof toast === 'function') toast('刷新本地资源失败: ' + String(e), 'error', 4000);
      } else {
        if (list) list.innerHTML = '<div class="res-empty">读取失败: ' + esc(String(e)) + '</div>';
        const pg = $('#res-pagination');
        if (pg) pg.innerHTML = '';
      }
    } finally {
      resRefreshedAt = Date.now();
      resRefreshing = null;
    }
  })();
  return resRefreshing;
}

// 用内存里已有的数据重画列表(不发请求): 三个渲染步骤固定成一组, 避免各处漏同步按钮组
function renderResFromCache() {
  renderResList();
  syncResActions();              // 保持按钮组与当前分区一致
  bindResReinstallButtons();
  bindResForceUninstall();       // 强卸载按钮常驻, 与分区无关
}

// 后端资源变更通知：标记脏状态，当前正在资源页时立即刷新一次
function onResourceDataChanged() {
  resDirty = true;
  if (typeof currentPage !== 'undefined' && currentPage === 'mod_addon'
      && typeof refreshMods === 'function') {
    Promise.resolve(refreshMods(true, true)).then(() => {
      if (typeof syncResActions === 'function') syncResActions();
    }).catch(() => {});
  }
}

// 首次加载显示骨架并转圈；已有数据时不清空列表，保持容器高度稳定
function setResLoading(on) {
  const card = $('#page-mod_addon .card');
  if (on) {
    const list = $('#res-list');
    if (list && !list.children.length) renderResSkeleton();
    showFrameLoading(card);
  } else {
    hideFrameLoading(card);
  }
}

// 页面入口(switchPage 调用)：首次才加载骨架；已拿到数据后由前端持有直接渲染，
// 同时每次进入都做一次静态本地资源清单检查，目录/清单有变化才静默重扫。
// 每次进入都回到第一页：否则上次停在最后一页时，重进仍保留旧页码，
// 列表只剩末尾几条（例如 28 个插件按每页 5 个分页时最后一页只有 3 个），
// 看起来像资源加载不全。
function enterResourcePage() {
  resPage = 1;
  const list = $('#res-list');
  if (list) list.scrollTop = 0;
  const hasData = resAddons.length || resMods.length;
  if (resLoaded || hasData) {
    renderResFromCache();
    const onlyIfChanged = !resDirty;
    Promise.resolve(refreshMods(true, true, onlyIfChanged)).then(() => {
      if (typeof syncResActions === 'function') syncResActions();
    }).catch(() => {});
    return;
  }
  const finishLoading = () => {
    const list = $('#res-list');
    if (list && (!list.children.length || list.querySelector('.res-skeleton'))) {
      renderResFromCache();
    }
    setResLoading(false);
  };
  if (resRefreshing) {
    setResLoading(true);
    Promise.resolve(resRefreshing).catch(() => {}).finally(finishLoading);
    return;
  }
  setResLoading(true);
  Promise.resolve(refreshMods()).catch(() => {}).finally(finishLoading);
}

// ---- 强卸载全部 Mod ----
// carra2 改的是 Unity 缓存目录里的资源副本, rebank 改的是游戏目录里的 *.bank。
// 强卸载 = 把这些改写全部抹掉, 无法自行还原成被 Mod 改过的样子,
// 只能靠 Steam 完整性验证 + 游戏重新下载补回原版资源, 所以必须先确认。
function bindResForceUninstall() {
  const btn = $('#btn-force-uninstall-mods');
  if (!btn) return;
  btn.onclick = confirmForceUninstall;
}

// 点遮罩空白处关闭面板: 面板铺满整个窗口, 只有点到遮罩本身(而不是里面的
// .panel-card)才算"点空白", 否则在卡片里拖选文字也会被误关。
function bindOverlayClose(panel) {
  panel.addEventListener('click', (e) => { if (e.target === panel) closePanel(panel); });
}

function confirmForceUninstall() {
  if (!api) { toast('浏览器预览模式', 'warn'); return; }
  const panel = document.createElement('div');
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card"><div class="panel-head"><h3>全部 Mod 强卸载</h3><button class="panel-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button></div>' +
    '<div class="panel-body rich">' +
    '<p>将要进行全部 Mod 强卸载。</p>' +
    '<p>执行强卸载之后，将<b>完全去除您下载的 Mod 视觉效果</b>，并需要您在 Steam 进行<b>完整性验证</b>和游戏内少部分资源重新下载。</p>' +
    '<p style="color:var(--danger)">注意：执行本操作之后使用启动器启动并不能成功进行 Mod 加载，必须先按上述操作恢复资源才行。</p>' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" data-no>取消</button><button class="btn btn-danger" data-yes>确认强卸载</button></div></div>';
  document.body.appendChild(panel);
  bindOverlayClose(panel);
  const close = () => closePanel(panel);
  panel.querySelector('.panel-close').onclick = close;
  panel.querySelector('[data-no]').onclick = close;
  panel.querySelector('[data-yes]').onclick = async () => {
    const btn = panel.querySelector('[data-yes]');
    btn.disabled = true;
    btn.textContent = '正在卸载...';
    const r = await api.force_uninstall_all_mods().catch(e => ({ ok: false, error: String(e) }));
    close();
    if (!r || !r.ok) {
      toast('强卸载失败: ' + ((r && (r.error || r.message)) || '未知错误'), 'error', 5000);
      return;
    }
    showForceUninstallDone(r);
    refreshMods(false, true);
  };
}

// 单 Mod 强卸载: 只还原这一个 Mod 改写的资源 (carra2 缓存目录 / rebank-bank),
// 并清掉启动器投放到 mod loader 目录里的包副本, 其它 Mod 完全不受影响。
function confirmForceUninstallMod(dir, name) {
  if (!api) { toast('浏览器预览模式', 'warn'); return; }
  const label = name || dir;
  const panel = document.createElement('div');
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card"><div class="panel-head"><h3>强卸载此 Mod</h3><button class="panel-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button></div>' +
    '<div class="panel-body rich">' +
    '<p>将要强卸载 Mod：<b>' + esc(label) + '</b>（只影响这一个 Mod，其它 Mod 不受影响）。</p>' +
    '<p>执行强卸载之后，将<b>完全去除您下载的 Mod 视觉效果</b>，并需要您在 Steam 进行<b>完整性验证</b>和游戏内少部分资源重新下载。</p>' +
    '<p style="color:var(--danger)">注意：执行本操作之后使用启动器启动并不能成功进行 Mod 加载，必须先按上述操作恢复资源才行。</p>' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" data-no>取消</button><button class="btn btn-danger" data-yes>确认强卸载</button></div></div>';
  document.body.appendChild(panel);
  bindOverlayClose(panel);
  const close = () => closePanel(panel);
  panel.querySelector('.panel-close').onclick = close;
  panel.querySelector('[data-no]').onclick = close;
  panel.querySelector('[data-yes]').onclick = async () => {
    const btn = panel.querySelector('[data-yes]');
    btn.disabled = true;
    btn.textContent = '正在卸载...';
    const r = await api.force_uninstall_mod(dir).catch(e => ({ ok: false, error: String(e) }));
    close();
    if (!r || !r.ok) {
      toast('强卸载失败: ' + ((r && (r.error || r.message)) || '未知错误'), 'error', 5000);
      refreshMods(false, true);
      return;
    }
    showForceUninstallDone(r, label);
    refreshMods(false, true);
  };
}

function showForceUninstallDone(r, scopeName) {
  const done = (r.uninstalled || []).length;
  const fail = (r.errors || []).length;
  const removed = r.removed || [];
  const head = removed.slice(0, 12);
  const more = removed.length - head.length;
  const removedHtml = removed.length
    ? '<p>已清理的缓存目录：</p><ul class="force-removed">' +
      head.map(x => '<li><code>' + esc(String(x.path || '').split(/[\\/]/).pop()) + '</code>' +
        (x.name ? ' <span class="muted">' + esc(x.name) + '</span>' : '') + '</li>').join('') +
      (more > 0 ? '<li class="muted">…另有 ' + more + ' 个</li>' : '') +
      '</ul>'
    : '';
  const panel = document.createElement('div');
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card"><div class="panel-head"><h3>强卸载完成' + (scopeName ? '：' + esc(scopeName) : '') + '</h3><button class="panel-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button></div>' +
    '<div class="panel-body rich">' +
    '<p>已还原 <b>' + done + '</b> 处 Mod 资源改写' + (fail ? '，另有 <b>' + fail + '</b> 处失败' : '') + '。</p>' +
    removedHtml +
    '<p>现在游戏资源是不完整的原版状态，请务必按下面步骤恢复，否则启动游戏会缺资源：</p>' +
    '<ol>' +
    '<li>Steam → 库 → 右键《边狱公司》→ <b>属性</b></li>' +
    '<li>切到「已安装文件」，点<b>验证游戏文件完整性</b>，等它跑完</li>' +
    '<li>启动一次游戏，让它重新下载缺失的少量资源</li>' +
    '</ol>' +
    '<p>完成之后再用启动器启动，即可正常加载 Mod。</p>' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-primary" data-ok>知道了</button></div></div>';
  document.body.appendChild(panel);
  bindOverlayClose(panel);
  const close = () => closePanel(panel);
  panel.querySelector('.panel-close').onclick = close;
  panel.querySelector('[data-ok]').onclick = close;
  toast('已强卸载 ' + done + ' 处 Mod 资源改写', fail ? 'warn' : 'success', 4200);
}

function confirmReinstall(kind, dirs, label) {
  if (kind === 'addon') {
    const dependencyDirs = new Set(resAddons.filter(isDependencyAddon).map(x => x.dir || x.name));
    const filtered = dirs.filter(d => !dependencyDirs.has(d));
    if (filtered.length !== dirs.length) {
      toast('依赖库由启动器维护，已跳过手动重装', 'warn', 3000);
      dirs = filtered;
    }
    if (!dirs.length) return;
  }
  // 详情窗口只传入一个资源，不需要重复弹确认层；仍走同一套
  // prepare_reinstall -> startDownloadItem 流程，确保下载抽屉和进度一致。
  if (dirs.length === 1) {
    (async () => {
      const r = await api.prepare_reinstall(kind, dirs[0]).catch(e => ({ error: String(e) }));
      if (r && r.ok && r.item) {
        startDownloadItem(kind, {...r.item, local_dir: r.local_dir});
        toast('已开始重装' + label, 'info', 3000);
      } else if (r && r.error) {
        toast('准备重装失败: ' + r.error, 'error');
      }
    })();
    return;
  }
  const panel = document.createElement('div');
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card"><div class="panel-head"><h3>重装所有' + label + '</h3><button class="panel-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button></div>' +
    '<div class="panel-body"><p>下载包通过检查后，将在原目录重装并保留本地用户文件。是否继续？</p></div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" data-no>取消</button><button class="btn btn-primary" data-yes>确认重装</button></div></div>';
  document.body.appendChild(panel);
  bindOverlayClose(panel);
  const close = () => closePanel(panel);
  panel.querySelector('.panel-close').onclick = close;
  panel.querySelector('[data-no]').onclick = close;
  panel.querySelector('[data-yes]').onclick = async () => {
    const btn = panel.querySelector('[data-yes]');
    btn.disabled = true;
    close();
    const prepared = [];
    for (const dir of dirs) {
      const r = await api.prepare_reinstall(kind, dir).catch(e => ({ error: String(e) }));
      if (r && r.ok && r.item) prepared.push({...r.item, local_dir: r.local_dir});
      else if (r && r.error) toast('准备重装失败: ' + r.error, 'error');
    }
    prepared.forEach(item => startDownloadItem(kind, item));
    if (prepared.length) toast('已开始重装' + label, 'info', 3000);
  };
}

// ---- 标签筛选: 收集当前分区标签并控制筛选按钮状态 ----
function resAvailableFilterTags() {
  const kind = normalizeResKind();
  return collectFilterTags(kind === 'addon' ? resAddons : resMods);
}

function syncResFilterButton() {
  const kind = normalizeResKind();
  syncTagFilterButton($('#res-filter-btn'), resHiddenTags[kind], resAvailableFilterTags());
}

function toggleResFilterMenu() {
  const kind = normalizeResKind();
  openTagFilterMenu(
    $('#res-filter-btn'),
    resAvailableFilterTags(),
    resTagsStyle(kind),
    resHiddenTags[kind],
    () => {
      resPage = 1;
      renderResList();
    }
  );
}

// ---- 列表渲染: 分区 / 搜索 / 分页 ----
function renderResList() {
  const list = $('#res-list');
  if (!list) return;
  list.innerHTML = '';
  let items = resKind === 'addon' ? resAddons : resMods;
  if (resHiddenTags[resKind] && resHiddenTags[resKind].size) {
    items = items.filter(it => !itemBlockedByTags(it, resHiddenTags[resKind]));
  }
  if (resSearch) {
    const kw = resSearch.toLowerCase();
    items = items.filter(it =>
      (it.name || '').toLowerCase().includes(kw) ||
      (it.description || '').toLowerCase().includes(kw) ||
      itemFilterTags(it).some(tag => tag.toLowerCase().includes(kw)));
  }
  // 显示顺序: 已启用的排前面, 已禁用的一律沉到后面 (组内保持后端给的顺序)。
  // 重排只发生在"整页刷新"时 (切换页面 / 换分区 / 搜索 / 翻页 / 后端通知刷新);
  // 卡片上的启用/禁用按钮走 applyCardEnabledState 就地更新, 不会当场把卡片挪走。
  items = items.slice().sort((a, b) => Number(!!b.enabled) - Number(!!a.enabled));
  const totalPages = Math.max(1, Math.ceil(items.length / RES_PAGE_SIZE));
  if (resPage > totalPages) resPage = totalPages;
  const pageItems = items.slice((resPage - 1) * RES_PAGE_SIZE, resPage * RES_PAGE_SIZE);
  if (!pageItems.length) {
    list.innerHTML = '<div class="res-empty">' + (resKind === 'addon' ? '暂无插件 (addons/ 目录)' : '暂无 Mod (mods/ 目录)') + '</div>';
  } else {
    pageItems.forEach((item, i) => { const c = buildResCard(item); if (c) { c.style.animationDelay = (i * 0.05) + 's'; list.appendChild(c); } });
    // 图标按需补: 只拉当前页这几张, 不阻塞首屏渲染
    hydrateResIcons(pageItems, list);
  }
  syncResFilterButton();
  renderResPagination($('#res-pagination'), items.length, totalPages);
}

function renderResPagination(pagination, totalItems, totalPages) {
  renderPager(pagination, {
    page: resPage,
    totalPages: totalPages,
    onChange: function (p) { resPage = p; renderResList(); }
  });
}

// 作者链接渲染: 没有有效链接时只显示纯文本, 不生成 href="#" 空链接
function authorLinksHtml(links) {
  if (!links || !links.length) return '';
  return links.map(l => {
    const url = normalizeExternalUrl(l.url);
    const name = esc(l.name || '');
    if (!url) return '<span class="res-author-link is-plain" onclick="stopClick(event)">' + name + '</span>';
    return '<a class="res-author-link" href="' + esc(url) + '" target="_blank" rel="noreferrer" onclick="stopClick(event)">' + name + '</a>';
  }).join(' · ');
}

// 卡片启用开关的图标: 已禁用 -> 对勾 (点击即启用); 已启用 -> 圆圈减号 (点击即禁用)
function resToggleIcon(enabled) {
  return iconSvg(enabled ? 'reduceOne' : 'checkOne');
}

// 就地刷新一张卡片的启用/禁用外观 (不改列表顺序):
// 只改这一张卡的 class / 状态徽章 / 按钮态, 因此点击禁用后卡片停在原地。
function applyCardEnabledState(card, item) {
  if (!card || !item) return;
  const enabled = !!item.enabled;
  // live-toggle: 关掉入场动画, 让 opacity/filter 平滑过渡 (否则切 class 会重播 cardPopIn)
  card.classList.add('live-toggle');
  card.classList.toggle('disabled', !enabled);
  const badge = card.querySelector('.res-state-badge');
  if (badge) {
    badge.className = 'res-state-badge ' + (enabled ? 'on' : 'off');
    badge.textContent = enabled ? '已启用' : '已禁用';
  }
  const btn = card.querySelector('.res-toggle-btn');
  if (btn) {
    btn.classList.toggle('on', enabled);
    btn.setAttribute('aria-pressed', enabled ? 'true' : 'false');
    // 图标跟着状态走 (禁用态换成对勾, 提示"点击启用");
    // 换进去的是 data-icon 占位, 由 icons.js 的自动水合补全
    btn.innerHTML = resToggleIcon(enabled);
  }
}

// 资源卡片: 下载中心样式, 图标用目录下图片, 名字旁启用/禁用标识, hover 渐变描边 + 3D 跟随
// 依赖徽标: addon_info.json 里声明了几个 requires 就显示几个;
// 本地没装的标红, 提示用户要么自动下载依赖, 要么手动补装。
function depBadgesHtml(item) {
  const req = item.requires || [];
  if (!req.length) return '';
  const missing = item.missing_requires || [];
  return '<div class="res-deps">' +
    req.map(function (dep) {
      const lack = missing.indexOf(dep) >= 0;
      return '<span class="res-dep-badge' + (lack ? ' missing' : '') + '">' +
        (lack ? '缺少依赖：' : '依赖 ') + esc(dep) + (lack ? '' : ' ✓') +
      '</span>';
    }).join('') +
  '</div>';
}

function buildResCard(item) {
  const name = item.name || '未知';
  const enabled = !!item.enabled;
  const desc = item.description || '（无描述）';
  const ver = item.version || '';
  const card = document.createElement('div');
  card.className = 'res-card' + (enabled ? '' : ' disabled');
  card.innerHTML =
    '<div class="res-card-main">' +
      '<span class="res-icon-wrap">' +
        '<img class="res-icon" src="' + resIconFor(item) + '" data-res-icon="' +
          esc(((item.kind || resKind) + '|' + (item.dir || item.name))) + '" alt="" onerror="this.src=\'' + PROJECT_ICON + '\'">' +
        // 右下角"已禁用"角标 (白色圆圈蒙版 + 禁用图标): 显隐交给 CSS 的
        // .res-card.disabled 控制, 就地切换时不必再动 DOM
        '<span class="res-off-badge">' + iconSvg('reduceOne') + '</span>' +
      '</span>' +
      '<div class="res-info">' +
        '<div class="res-title-row">' +
          '<span class="res-title">' + esc(name) +
            '<span class="res-state-badge ' + (item.permanent ? 'permanent' : (enabled ? 'on' : 'off')) + '">' +
              (item.permanent ? '依赖库' : (enabled ? '已启用' : '已禁用')) +
            '</span>' +
          '</span>' +
          tagsBadgesHtml(item.tags, resTagsStyle(item.kind || resKind)) +
          (ver ? '<span class="res-ver-inline">v' + esc(ver) + '</span>' : '') +
        '</div>' +
        '<div class="res-desc">' + esc(desc) + '</div>' +
        (authorLinksHtml(item.author_links) ? '<div class="res-desc res-authors">' + authorLinksHtml(item.author_links) + '</div>' : '') +
      '</div>' +
    '</div>' +
    '<div class="res-card-ops">' +
      // 独立运行入口: 只有插件载入时注册过才由后端下发 runnable=true,
      // 没注册的插件这张按钮根本不会渲染。外观/尺寸与右侧其它图标按钮一致。
      ((item.kind || resKind) === 'addon' && item.runnable
        ? '<button class="res-menu-btn res-run-btn" type="button">' +
            iconSvg('play') +
          '</button>'
        : '') +
      '<button class="res-menu-btn res-more-btn" type="button">' +
        '<svg class="ico" data-icon="more-one.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg>' +
      '</button>' +
      (item.permanent
        ? '<button class="res-toggle-btn on" type="button" disabled' +
            ' aria-pressed="true"' +
            '>' + resToggleIcon(true) + '</button>'
        : '<button class="res-toggle-btn' + (enabled ? ' on' : '') + '" type="button"' +
            ' aria-pressed="' + (enabled ? 'true' : 'false') + '"' +
            '>' +
            resToggleIcon(enabled) +
          '</button>') +
    '</div>';
  const toggleBtn = card.querySelector('.res-toggle-btn');
  if (toggleBtn) toggleBtn.onclick = async (e) => {
    stopClick(e);   // 阻止冒泡(别触发卡片自身) 并补一次点击音效
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    const btn = e.currentTarget;
    if (btn.disabled) return;
    btn.disabled = true;
    const kind = resKind;
    const fn = kind === 'addon' ? api.set_addon_enabled : api.set_mod_enabled;
    const next = !item.enabled;
    try {
      const r = await fn(item.dir || item.name, next);
      if (r && r.error) { toast('操作失败: ' + r.error, 'error'); return; }
      item.enabled = next;
      // 同步内存 settings.enable, 保证详细界面(设置开关)一致
      if (item.settings) item.settings.enable = next;
      // 关键: 只就地更新这张卡片, **不** 调用 renderResList()。
      // renderResList 会把已禁用的条目排到列表末尾, 若在点击瞬间重排, 卡片会当场
      // 跳到后面去 —— 用户就觉得"点一下东西就飞走了"。
      // 这里让顺序保持不变, 等下一次整页刷新(切换页面 / 换分区 / 搜索 / 翻页)时
      // 再统一按启用优先重排。
      applyCardEnabledState(card, item);
    } catch (err) {
      toast('操作失败: ' + err, 'error');
    } finally {
      btn.disabled = false;
    }
  };
  card.querySelector('.res-more-btn').onclick = () => openResModal(resKind, item);
  const runBtn = card.querySelector('.res-run-btn');
  if (runBtn) runBtn.onclick = async (e) => {
    stopClick(e);
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    runBtn.disabled = true;
    try {
      const r = await Promise.resolve(api.run_addon_entry(item.dir || item.name))
        .catch(err => ({ ok: false, error: String(err) }));
      if (!r || !r.ok) {
        toast('运行失败: ' + ((r && r.error) || '未知错误'), 'error', 5000);
      } else {
        toast('已运行 ' + name, 'success', 2200);
      }
    } finally {
      runBtn.disabled = false;
    }
  };
  addCardTilt(card);
  return card;
}

// 设置项名称翻译 (目前仅 enable)
const SETTING_LABELS = { enable: '启用' };

// 模态内的启用状态标识 (电源图标 + 文案)
function resStateHtml(enabled) {
  return '<svg class="ico" data-icon="reduce-one.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg> ' +
    (enabled ? '已启用' : '已禁用');
}


// 设置字段渲染 (bool→开关, number→数字框, 其余→文本框)。
// 启用/禁用是例外项：完全由外部资源卡片/标题状态控制，详情里不渲染。
function renderSettingsFields(settings, opts) {
  const keys = (settings ? Object.keys(settings) : []).filter(k => k !== 'enable');
  if (!keys.length) return '';
  let html = '<div class="res-settings">';
  keys.forEach(k => {
    const v = settings[k];
    const label = SETTING_LABELS[k] || k;
    if (typeof v === 'boolean') {
      html += '<label class="res-set-row"><span class="res-set-name">' + esc(label) + '</span>' +
        '<span class="switch"><input type="checkbox" data-set="' + esc(k) + '"' + (v ? ' checked' : '') + '><span class="slider"></span></span></label>';
    } else if (typeof v === 'number') {
      const numberAttrs = k === '注入延时(秒)'
        ? ' min="0" max="300" step="0.1"'
        : ' step="any"';
      html += '<label class="res-set-row"><span class="res-set-name">' + esc(label) + '</span>' +
        '<input type="number"' + numberAttrs + ' data-set="' + esc(k) + '" value="' + esc(v) + '"></label>';
    } else {
      html += '<label class="res-set-row"><span class="res-set-name">' + esc(label) + '</span>' +
        '<input type="text" data-set="' + esc(k) + '" value="' + esc(v) + '"></label>';
    }
  });
  html += '</div>';
  return html;
}

function collectSettingsFields(panel) {
  const s = {};
  panel.querySelectorAll('[data-set]').forEach(el => {
    const k = el.dataset.set;
    if (el.type === 'checkbox') s[k] = el.checked;
    else if (el.type === 'number') s[k] = Number(el.value);
    else s[k] = el.value;
  });
  return s;
}

/**
 * 渲染详情面板里的依赖卡片（资源管理与下载中心共用同一实现）。
 *
 * 每个 requires 条目拉一份简介/版本/图标：数据优先走云端缓存，云端没有时
 * 后端降级读本地 addon_info.json 与 icon.png，所以离线也能看清依赖是什么。
 * 下载中心的云端条目没有 missing_requires，这时先显示“读取中”，等接口返回
 * 真实 installed 状态后再更新，避免把未安装的依赖误标成已安装。
 *
 * @param {Element} panel 详情面板根节点（内含 #res-dep-list）
 * @param {object} item 资源条目，至少含 requires/kind；可含 missing_requires
 */
function fillDepList(panel, item) {
  const box = panel.querySelector('#res-dep-list');
  if (!box) return;
  const deps = item.requires || [];
  const known = Array.isArray(item.missing_requires);
  const missing = item.missing_requires || [];
  box.innerHTML = deps.map(function (d) {
      const lack = known && missing.indexOf(d) >= 0;
      const cls = known ? (lack ? 'missing' : 'ok') : 'loading';
      const label = known ? (lack ? '未安装' : '已安装') : '读取中…';
      // 加载中: 整卡流光动画 + 复用全局 frame-spinner 圆环 + 文本骨架;
      // 未加载完成的状态/版本/描述文本全部隐藏 (不显示"读取中")
      return '<div class="res-card dep-loading" data-dep-name="' + esc(d) + '">' +
        '<div class="res-card-main">' +
        '<div class="res-icon dep-icon-slot" aria-hidden="true"><div class="frame-spinner"><span></span></div></div>' +
        '<div class="res-info">' +
          '<div class="res-title-row">' +
            '<span class="res-title">' + esc(d) + '</span>' +
            '<span class="res-ver-inline res-dep-ver"></span>' +
            '<span class="res-dep-state"></span>' +
          '</div>' +
          '<div class="res-desc res-dep-desc"></div>' +
        '</div>' +
        '</div>' +
      '</div>';
    }).join('');

  const rows = box.querySelectorAll('.res-card');
  deps.forEach(function (dep, i) {
    const row = rows[i];
    if (!row) return;
    const fill = function (info) {
      // 加载态图标槽是 frame-spinner 圆环容器: 数据回来后替换成真正的 <img>,
      // 随后由 .dep-enter 驱动图标弹入动画
      const slot = row.querySelector('.dep-icon-slot');
      let img = row.querySelector('.res-icon');
      if (slot) {
        const real = document.createElement('img');
        real.className = 'res-icon';
        real.alt = '';
        real.src = (info && info.icon) ? info.icon : PROJECT_ICON;
        slot.replaceWith(real);
        img = real;
      } else if (img) {
        img.src = (info && info.icon) ? info.icon : PROJECT_ICON;
      }
      const ver = row.querySelector('.res-dep-ver');
      if (ver) ver.textContent = (info && info.version) ? 'v' + info.version : '';
      const desc = row.querySelector('.res-dep-desc');
      if (desc) {
        const text = (info && info.desc) ? info.desc : '（云端与本地都没有这个依赖的介绍）';
        desc.textContent = text;
      }
      const state = row.querySelector('.res-dep-state');
      if (state) {
        // 本地已安装 + 云端有发布信息 = 正常；没读到就明确显示“状态未知”。
        if (info) {
          const lack = !info.installed;
          state.className = 'res-dep-state ' + (lack ? 'missing' : 'ok');
          state.textContent = lack ? '未安装' : '已安装';
          row.classList.toggle('disabled', lack);
        } else {
          state.className = 'res-dep-state loading';
          state.textContent = '状态未知';
        }
      }
      // 加载态 -> 完成态过渡: 先摘掉流光/骨架类, 强制重排后再挂入场类,
      // 让图标弹入、版本/状态徽章与描述文字在同一帧依次显现。
      row.classList.remove('dep-loading');
      void row.offsetWidth;
      row.classList.add('dep-enter');
    };
    if (!api) { fill(null); return; }
    // 插件和 Mod 的本地清单/云端目录不同，走各自后端接口。
    const getter = (item.kind === 'mod' && typeof api.get_mod_dep === 'function')
      ? api.get_mod_dep(dep)
      : api.get_addon_dep(dep);
    getter.then(function (r) {
      if (!r || !r.ok) { fill(null); return; }
      fill(r);
    }).catch(function () { fill(null); });
  });
}

// 模态窗口 (插件/Mod 统一): 无标题栏, X 与名字同排; 设置表单自动保存; 操作按钮
function openResModal(kind, item) {
  const existing = document.getElementById('res-modal');
  if (existing) { closePanel(existing); return; }
  document.body.classList.add('modal-open');
  const isAddon = kind === 'addon';
  const dir = item.dir || item.name;   // 文件夹名 (后端操作用)
  const name = item.name || '';
  const enabled = !!item.enabled;
  const author = item.author || '';
  const ver = item.version || '';
  const canReinstall = !!item.reinstall_available && !(isAddon && isDependencyAddon(item));
  const settingsHtml = renderSettingsFields(item.settings, { permanent: item.permanent });
  const settingsBlock = settingsHtml
    ? '<div class="res-settings-scroll">' + settingsHtml + '</div>'
    : '';
  const panel = document.createElement('div');
  panel.id = 'res-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML =
    '<div class="panel-card res-modal-card">' +
      '<div class="res-modal-scroll">' +
      '<div class="res-detail-head">' +
        '<img class="res-detail-icon" src="' + resIconFor(item) + '" data-res-icon="' +
          esc((kind + '|' + dir)) + '" onerror="this.src=\'' + PROJECT_ICON + '\'">' +
        '<div class="res-detail-main">' +
          '<div class="res-detail-title-row">' +
            '<span class="res-detail-name">' + esc(name) + '</span>' +
            '<button class="panel-close" id="res-modal-close"><svg class="ico" data-icon="close.svg" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg></button>' +
          '</div>' +
          '<div class="res-detail-sub">' +
            tagsBadgesHtml(item.tags, resTagsStyle(kind)) +
            (ver ? '<span class="res-ver-inline">v' + esc(ver) + '</span>' : '') +
            (authorLinksHtml(item.author_links) || '') +
          '</div>' +
          '<div class="res-detail-state ' + (enabled ? 'on' : 'off') + '">' + resStateHtml(enabled) + '</div>' +
        '</div>' +
      '</div>' +
      '<div class="res-detail-desc">' + esc(item.description || '（无描述）') + '</div>' +
      settingsBlock +
      ((item.requires || []).length ? '<div class="res-dep-list" id="res-dep-list"></div>' : '') +
      '</div>' +
      '<div class="res-detail-ops">' +
         '<button class="btn btn-ghost" id="res-open-dir">打开目录</button>' +
         (canReinstall ? '<button class="btn btn-primary" id="res-reinstall">重装</button>' : '') +
         (isAddon ? '' : '<button class="btn btn-danger" id="res-force-uninstall">卸载残留</button>') +
         '<button class="btn btn-danger" id="res-delete">删除</button>' +
      '</div>' +
    '</div>';
  document.body.appendChild(panel);
  bindOverlayClose(panel);
  $('#res-modal-close').onclick = () => closePanel(panel);
  fillDepList(panel, Object.assign({}, item, { kind: kind }));
  // 详情页图标与列表共用一份缓存: 列表已取过就直接命中, 没取过才补一次请求
  hydrateResIcons([item], panel);

  $('#res-open-dir').onclick = async () => {
    const r = await api.open_mod_item_dir(kind, dir).catch(e => ({ error: String(e) }));
    if (r && r.error) toast(r.error, 'error');
  };
  if (canReinstall) {
    $('#res-reinstall').onclick = () => {
      closePanel(panel);
      confirmReinstall(kind, [dir], isAddon ? '插件' : 'Mod');
    };
  }
  if (!isAddon) {
    $('#res-force-uninstall').onclick = () => {
      panel._beforeClose = null;
      closePanel(panel);
      confirmForceUninstallMod(dir, name);
    };
  }
  $('#res-delete').onclick = async () => {
    try {
      // 删除前不要写回设置，避免保存请求和删目录互相覆盖。
      panel._beforeClose = null;
      if (isAddon) {
        const r = await api.delete_addon(dir);
        if (r && r.error) { toast('删除失败: ' + r.error, 'error'); return; }
        toast('已删除 ' + name, 'success');
        closePanel(panel);
        refreshMods(true, true);
      } else {
        // Mod 删除在后台线程执行 (可能清理游戏目录副本), 立即反馈, 结果由钩子通知
        await api.delete_mod(dir).catch(() => {});
        toast('正在卸载 ' + name + '...', 'info', 2500);
        closePanel(panel);
      }
    } catch (err) { toast('卸载失败: ' + err, 'error'); }
  };
  // 设置改完先留在面板里，关闭详情窗口时统一写回并重载一次。
  // 每改一个字段就写盘/重载会打断插件运行，体验很差。
  let dirty = false;
  const saveIfDirty = () => {
    if (!dirty) return;
    dirty = false;
    const settings = collectSettingsFields(panel);
    const fn = isAddon ? api.set_addon_settings : api.set_mod_settings;
    fn(dir, settings).then(r => {
      if (r && r.error) { toast('保存失败: ' + r.error, 'error'); return; }
      const st = panel.querySelector('.res-detail-state');
      if (st) {
        const en = settings.enable !== undefined ? !!settings.enable : enabled;
        st.className = 'res-detail-state ' + (en ? 'on' : 'off');
        st.innerHTML = resStateHtml(en);
      }
      refreshMods(true, true);
    }).catch(err => { toast('保存失败: ' + err, 'error'); });
  };
  panel.querySelectorAll('[data-set]').forEach(el => {
    const ev = el.type === 'text' || el.type === 'number' ? 'input' : 'change';
    el.addEventListener(ev, () => {
      dirty = true;
      // 启用状态在标题区即时反映；真正的写盘仍在关闭时进行。
      if (el.dataset.set === 'enable') {
        const en = !!el.checked;
        const st = panel.querySelector('.res-detail-state');
        if (st) {
          st.className = 'res-detail-state ' + (en ? 'on' : 'off');
          st.innerHTML = resStateHtml(en);
        }
      }
    });
  });
  panel._beforeClose = saveIfDirty;
}
