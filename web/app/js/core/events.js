/* ==============================================================================
 * js/core/events.js — 应用外壳: 页面切换 + 全局事件绑定
 * ------------------------------------------------------------------------------
 * 职责:
 *   · switchPage: 侧栏导航与各页面懒初始化(资源管理/下载中心/收件箱/设置/关于)
 *   · bindEvents: 窗口标题栏、启动/汉化按钮、资源管理页、下载中心、设置页、终端、下载抽屉等全部（绑定集中一处便于排查）
 * 本文件提供:
 *  函数: switchPage / bindEvents
 *  状态/常量: resInited
 * 依赖: 依赖 bootstrap/state/utils; 页面模块的函数在运行时调用
 * 加载顺序: 5/22    (拆分自原 app.js 行 724-759 + 3066-3241)
 * ============================================================================== */
'use strict';

// 全局接管页面内所有 <a> 点击: 外部链接交给系统浏览器, 空链接/锚点直接拦截,
// 防止更新日志/公告等富文本里的链接把 pywebview 窗口本身导航走。
document.addEventListener('click', (e) => {
  const a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
  if (!a) return;
  e.preventDefault();
  openExternalUrl(a.getAttribute('href') || '');
}, true);

// ---------------- 页面导航 ----------------
let resInited = false;   // 资源管理页首次进入标记 (默认插件模式)

function switchPage(name) {
  if (typeof closeTagFilterMenu === 'function') closeTagFilterMenu();
  currentPage = name;
  document.body.classList.toggle('user-page-active', name === 'user');
  document.body.classList.toggle('inbox-page-active', name === 'inbox');
  // addLog('[页面] 切换到 ' + name);
  $$('.page').forEach(p => p.classList.remove('active'));
  const target = document.getElementById('page-' + name);
  if (target) target.classList.add('active');
  $$('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.page === name));
  $('#main').scrollTop = 0;
  if (name === 'home') {
    // 回到主页: 重新问一次后端状态 (用户可能在这期间自己开关了游戏 / 流程已结束)
    if (typeof syncLaunchButtons === 'function') syncLaunchButtons();
    // 切回主页: 重新播放随机提示打字机动画 (启动阶段的首次切换由 render 播放)
    if (typeof playHeroGreeting === 'function' && (typeof APP_READY === 'undefined' || APP_READY)) {
      playHeroGreeting();
    }
  }
  if (name === 'mod_addon') {
    // 首次进入: 强制插件模式 (之后保持用户选择)
    if (!resInited) {
      resInited = true;
      resKind = 'addon';
    }
    // 每次进入都按当前分区校正 tab 高亮与右上角按钮组 ——
    // 只在首次校正的话, 状态一旦被写脏就再也回不来了 (表现为右上角没有按钮组)
    syncResTabs();
    // 进入即清空旧列表 + 转圈, 等本次刷新结束再整屏渲染
    // (避免"旧列表先显示 -> 拉回数据又重画一遍"看起来像刷新两次)
    enterResourcePage();
  }
  if (name === 'download_center') {
    // 无条件清空已安装缓存并重测本地 (资源中心删除插件/Mod 后进入立即同步)
    downloadedSeen.clear();
    if (dcAddonItems.length || dcModItems.length) {
      renderDCList();
    } else {
      initDownloadCenter();
    }
  }
  if (name === 'skins') {
    // 玻璃窗: 首次进入才拉取皮肤列表 (之后保持, 切换都在页内完成)
    enterSkinsPage();
  }
  if (name === 'inbox') {
    // 收件箱复用启动公告的数据、选择状态与 Markdown 渲染。
    enterInboxPage();
  }
  if (name === 'user') {
    // 用户页: 用户资料 + 下方成就一起刷新
    enterUserPage();
  }
  if (name === 'about') {
    if (!aboutData) loadAbout();
    else setAboutIndex(aboutIdx);
  }
  // 修复 WebView2 下切换页面时毛玻璃面板偶发不重绘 (画面残留/撕裂,
  // 要拖一下窗口才恢复): 让新页面成为独立合成层并立即失效一次。
  forceRepaint(target);
}

// 事件绑定助手: 元素不存在时只记一条 console 警告并跳过, 绝不抛异常。
// 背景: 以前直接写 on('#xx', ...), 一旦某个元素被改名/移走(比如设置页
// 的"恢复默认"按钮改成 renderSettings 动态创建), $() 拿到 null 就会抛错, 把 bindEvents
// 后面的所有绑定一起中断 —— 表现为"资源管理按钮点不动 / 3D 聚焦失效 / 下载抽屉打不开"
// 这类看似无关的集体失灵, 而且只能在 devtools 里看到一行报错。
function on(selector, event, handler, opts) {
  const el = typeof selector === 'string' ? $(selector) : selector;
  if (!el) { console.warn('[UI] 绑定跳过, 未找到元素:', selector); return null; }
  el.addEventListener(event, handler, opts);
  return el;
}

// 自动守护: 任何重动画(卡片入场 / 模态弹出 / 页面切换) 进行期间,
// 统一给 body 挂 .animating, 临时摘掉毛玻璃, 避免与 backdrop-filter 打架造成撕裂。
// 用计数是因为同一时刻可能有多个元素在各自播放入场动画。
function watchHeavyAnimations() {
  const HEAVY = /^(pageIn|cardPopIn|cardPopInDim|panelIn|verCardIn|verCardOut|setRowIn|toastIn|toastTopIn)$/;
  let active = 0;
  // 只在开启毛玻璃时才需要这套保护; 没开毛玻璃时做了也是纯开销
  const needGuard = () => !document.body.classList.contains('no-hw');
  const on = (e) => {
    if (!HEAVY.test((e && e.animationName) || '')) return;
    if (!needGuard()) return;
    active++;
    document.body.classList.add('animating');
  };
  const off = (e) => {
    if (!HEAVY.test((e && e.animationName) || '')) return;
    active = Math.max(0, active - 1);
    if (!active) document.body.classList.remove('animating');
  };
  document.addEventListener('animationstart', on, true);
  document.addEventListener('animationend', off, true);
  document.addEventListener('animationcancel', off, true);
}

// 强制重绘: will-change 会把元素提升为独立合成层并触发一次完整重绘,
// 且无视觉副作用 (临时设完就清掉)。用于修 WebView2 的"切页不刷新"。
function forceRepaint(el) {
  // 动画期间临时关闭毛玻璃: 撕裂主要来自"transform 动画 + backdrop-filter"同时进行。
  // 动画一结束就恢复, 平时不受影响。
  if (!document.body.classList.contains('no-hw')) {
    document.body.classList.add('animating');
  }
  clearTimeout(forceRepaint._t);
  forceRepaint._t = setTimeout(() => document.body.classList.remove('animating'), 400);
  const node = el || document.getElementById('main');
  if (!node || !node.style) return;
  node.style.willChange = 'transform';
  void node.offsetWidth;                 // 触发同步 reflow
  requestAnimationFrame(() => { node.style.willChange = ''; });
}

// ---------------- 事件绑定 ----------------
function bindEvents() {
  // 自定义标题栏: 拖动窗口 + 最小化/关闭
  const tb = document.getElementById('titlebar');
  if (tb) {
    const tbMin = document.getElementById('tb-min');
    const tbClose = document.getElementById('tb-close');
    if (tbMin) tbMin.addEventListener('click', () => { if (api) api.minimize_window().catch(() => {}); });
    if (tbClose) tbClose.addEventListener('click', () => { if (api) api.close_window().catch(() => {}); });
    // 拖动使用绝对屏幕坐标, 后端按拖动起点算窗口位置。
    // 关键约束: 同一时刻只能有一个 move_window 在路上。pywebview 每次调用都会
    // 新起一个 Python 线程, 如果每帧都发, 线程会越堆越多、回包顺序也会乱, 窗口
    // 就会跟不上鼠标(顿一下再跳过去)。这里把中间点全部丢掉, 只在上一帧回包后
    // 补发最新的那个坐标。
    tb.addEventListener('mousedown', (e) => {
      if (e.button !== 0 || e.target.closest('.tb-btn') || !e.target.closest('.tb-drag') || !api) return;
      e.preventDefault();
      e.stopPropagation();

      const startX = e.screenX, startY = e.screenY;
      let pendingX = startX, pendingY = startY;   // 鼠标最新位置
      let sentX = NaN, sentY = NaN;               // 已经发出去的位置
      let ready = false;                          // begin 是否已经带到后端
      let active = true;
      let raf = null;
      // flight 始终指向"当前最后一个还没回来的请求"; 松手时先等它回来再落点,
      // 不然旧坐标可能后到, 把窗口又挪回去。
      let flight = api.begin_move_window(startX, startY).catch(() => {});

      const pump = () => {
        raf = null;
        if (!active || !ready) return;
        if (pendingX === sentX && pendingY === sentY) return;
        sentX = pendingX; sentY = pendingY;
        flight = api.move_window(sentX, sentY).catch(() => {});
        flight.then(() => { if (active) schedule(); });
      };
      const schedule = () => {
        if (!raf) raf = requestAnimationFrame(pump);
      };
      const onMove = (ev) => {
        pendingX = ev.screenX;
        pendingY = ev.screenY;
        schedule();
      };
      const onUp = () => {
        active = false;
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
        if (raf) { cancelAnimationFrame(raf); raf = null; }
        const x = pendingX, y = pendingY;
        // 落点用松手时的鼠标位置 (绝对坐标, 与拖动起点相加即最终位置)
        flight
          .then(() => api.move_window(x, y))
          .catch(() => {})
          .then(() => api.end_move_window())
          .catch(() => {});
      };

      flight.then(() => { ready = true; schedule(); });
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
  }
  // 一键刷新前端页面 (Ctrl+F5): 走 location.reload，避免 WebView2 原生刷新导致断联
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'F5') {
      e.preventDefault();
      window.location.reload();
    }
  });
  $$('.nav-item').forEach(b => b.addEventListener('click', () => switchPage(b.dataset.page)));
  if (typeof bindUserEvents === 'function') bindUserEvents();
  if (typeof bindPlayerPanelEvents === 'function') bindPlayerPanelEvents();
  if (typeof bindAchievementEvents === 'function') bindAchievementEvents();
  // 主页按钮
  on('#btn-launch', 'click', onLaunch);
  on('#btn-translate', 'click', onTranslate);
  // 关于外链
  $$('[data-link]').forEach(b => b.addEventListener('click', () => {
    openExternalUrl(b.dataset.link);
  }));
  // 设置页"恢复默认"按钮由 renderSettings 动态创建, 点击逻辑写在 features/settings.js 的
  // resetAllSettings() 里, 并在创建处直接绑定(不能再放在这里按 id 找 —— 这时按钮还不存在)
  // 终端
  const term = $('#terminal');
  on('.term-head', 'click', () => {
    if (!term) return;
    const wasOpen = term.classList.contains('open');
    const open = term.classList.toggle('open');
    document.body.classList.toggle('term-open', open);
    if (!wasOpen && open) retractCharIfBottom();
  });
  on('#btn-copy-term', 'click', e => {
    stopClick(e);   // 阻止冒泡(别开合终端) 并补一次点击音效
    const text = $$('.term-line', termBody).map(l => l.textContent).join('\n');
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(() => toast('已复制到剪贴板', 'success')).catch(() => toast('复制失败', 'error'));
    else toast('复制失败: 当前环境不支持剪贴板', 'error');
  });
  on('#btn-clear-term', 'click', e => {
    stopClick(e);   // 阻止冒泡(别开合终端) 并补一次点击音效
    termBody.innerHTML = '';
    if (api) api.clear_terminal().catch(() => {});
  });
  // 资源管理页: Mod 分区按钮
  on('#btn-open-mod-dir', 'click', async () => {
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    const r = await api.open_mods_dir('dir').catch(e => ({ error: String(e) }));
    if (r && r.error) toast(r.error, 'error');
  });
  on('#btn-open-mod-window', 'click', async () => {
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    const ok = await api.open_mod_manager_window().catch(() => false);
    toast(ok ? '独立 Mod 管理器已打开' : '打开失败, 详见终端', ok ? 'success' : 'error');
  });
  // 资源管理页: 插件分区按钮
  on('#btn-open-addon-dir', 'click', async () => {
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    const r = await api.open_mods_dir('addon').catch(e => ({ error: String(e) }));
    if (r && r.error) toast(r.error, 'error');
  });
  on('#btn-install-addon', 'click', async () => {
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    const r = await api.install_addon_dialog().catch(e => ({ error: String(e) }));
    if (r && r.error) toast('安装失败: ' + r.error, 'error');
    else if (r && r.ok) { toast('插件已安装', 'success'); refreshMods(false, true); }
  });
  // 资源管理/下载中心搜索框
  const resSearchEl = $('#res-search');
  if (resSearchEl) resSearchEl.addEventListener('input', () => { resSearch = resSearchEl.value.trim(); resPage = 1; renderResList(); });
  const dcSearchEl = $('#dc-search');
  if (dcSearchEl) dcSearchEl.addEventListener('input', () => { dcSearch = dcSearchEl.value.trim(); dcPage = 1; renderDCList(); });
  // 资源管理/下载中心标签筛选菜单
  on('#res-filter-btn', 'click', () => { if (typeof toggleResFilterMenu === 'function') toggleResFilterMenu(); });
  on('#dc-filter-btn', 'click', () => { if (typeof toggleDCFilterMenu === 'function') toggleDCFilterMenu(); });
  // 手动刷新云端列表: 忽略本次启动的已获取内容, 强制重新从云端拉取
  // 该按钮是纯图标按钮, "刷新中"用图标旋转表达, 不再替换成文字
  const dcRefreshEl = $('#dc-refresh');
  if (dcRefreshEl) dcRefreshEl.addEventListener('click', async () => {
    if (!api) { toast('浏览器预览模式', 'warn'); return; }
    if (dcRefreshEl.disabled) return;
    dcRefreshEl.disabled = true;
    dcRefreshEl.classList.add('spinning');
    try {
      const r = await api.refresh_cloud_list('both');
      if (r && r.error) {
        toast('云端刷新失败: ' + r.error, 'error');
      } else {
        const c = (r && r.counts) || {};
        toast('已从云端刷新: ' + (c.addon || 0) + ' 插件 / ' + (c.mod || 0) + ' Mod', 'success');
      }
      loadDCDisplay();
    } catch (e) {
      toast('云端刷新失败: ' + e, 'error');
    } finally {
      dcRefreshEl.disabled = false;
      dcRefreshEl.classList.remove('spinning');
    }
  });
  // 资源管理页: 插件/Mod 切换 (按钮组随之切换)
  // 选择器必须限定 [data-kind]: 下载中心的 tab 用的是 [data-dc], 之前混在一起,
  // 点下载中心的 tab 会把 resKind 写成 undefined, 于是资源页右上角两组按钮全隐藏。
  $$('.res-tab[data-kind]').forEach(t => t.addEventListener('click', () => {
    closeTagFilterMenu();
    const kind = t.dataset.kind;
    if (kind !== 'addon' && kind !== 'mod') return;
    resKind = kind;
    resPage = 1;
    syncResTabs();
    renderResList();
  }));
  // 初始化按钮组状态 (默认插件分区)
  syncResTabs();
  on(termBody, 'scroll', () => {
    termAutoScroll = (termBody.scrollTop + termBody.clientHeight >= termBody.scrollHeight - 4);
  });
  // 下载任务抽屉
  on('#dl-fab', 'click', () => toggleDrawer(!$('#dl-drawer').classList.contains('open')));
  on('#dl-close', 'click', () => toggleDrawer(false));
  on('#dl-overlay', 'click', () => toggleDrawer(false));
  // 主页版本卡: 点击查看版本信息 (有更新时可从这里手动下载)
  const verCard = $('#stat-version-card');
  if (verCard) {
    verCard.addEventListener('click', async () => {
      // 初始化完成前（含加载失败）不允许打开版本信息
      if (verCard.dataset.state !== 'ready' || verCard.classList.contains('loading')) return;
      if (!api) { toast('浏览器预览模式', 'warn'); return; }
      const cached = typeof cachedVersionModalForManual === 'function'
        ? cachedVersionModalForManual() : null;
      if (cached) { openVersionModal(cached); return; }
      try {
        const d = await api.get_version_modal();
        if (d && d.error) { toast('读取版本信息失败: ' + d.error, 'error'); return; }
        if (typeof rememberVersionModal === 'function') rememberVersionModal(d);
        openVersionModal(d);
      } catch (e) {
        toast('读取版本信息失败: ' + e, 'error');
      }
    });
  }
  // 玻璃窗 (皮肤): 背景欣赏区的上一张/下一张/自动轮播
  bindSkinEvents();
  // 重动画期间自动摘掉毛玻璃 (防撕裂)
  watchHeavyAnimations();
  // 背景点击预览用
  window.addEventListener('resize', () => {});

  // 从游戏切回启动器时立刻回读一次真实状态: 用户基本都是在游戏里退出后再切回来,
  // 这时按钮应当马上从"关闭游戏"变回"启动游戏" (后端每 10 秒还有一次补推兜底)
  window.addEventListener('focus', () => {
    if (typeof syncLaunchButtons === 'function') syncLaunchButtons();
  });
}
