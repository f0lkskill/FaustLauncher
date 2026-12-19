/* ============================================================================
 * js/features/user.js — 用户信息、云端同步与用户 ID 登录
 * ============================================================================ */
'use strict';

let userPageReady = false;
let userPageData = null;
let userIdVisible = false;   // 用户 ID 默认打码, 点"显示"才明文
let userAvatarUrl = '';      // 当前展示的头像 URL (完整 URL, 带 ?v=)
const userAvatarCache = new Map();      // 完整 URL -> data-uri
const userAvatarInflight = new Map();   // URL -> 正在请求的 Promise

function userNameFallback() {
  try {
    if (typeof getSettingValue === 'function' && typeof BOOT !== 'undefined' && BOOT && BOOT.settings_schema) {
      return String(getSettingValue('user_name') || 'Player');
    }
  } catch (e) { /* BOOT 未就绪时退回默认名 */ }
  return 'Player';
}

function userDataValues(data) {
  const user = (data && data.user) || {};
  const profile = (data && data.profile) || {};
  const get = (key, fallback) => {
    const item = user[key];
    if (item === undefined || item === null) return fallback;
    // 新版本后端直接返回扁平值；保留旧版 {value: ...} 兼容。
    if (typeof item === 'object' && !Array.isArray(item) && 'value' in item) {
      return item.value;
    }
    return item;
  };
  return {
    id: String(get('user_id', '')),
    skins: Array.isArray(get('unlocked_skins', [])) ? get('unlocked_skins', []) : [],
    name: String((data && data.user_name) || userNameFallback()),
    avatar: String((data && data.avatar) || profile.avatar || '').trim(),
  };
}

// ---------------- 用户头像 (AppData 持久缓存 + 远端条件更新) ----------------
// 进入用户页先读 user_data_dir()/avatar_cache 下的本地图；随后后台用
// ETag/Last-Modified 检查远端。断网或 304 时继续显示本地图，新图下载后原子落盘。
const USER_AVATAR_REFRESH_TIMEOUT_MS = 15000;

function userAvatarInitial() {
  const name = String(($('#user-page-name') || {}).textContent || '').trim();
  return (name ? Array.from(name)[0] : '?').toUpperCase();
}

function setUserAvatarFallback() {
  const img = $('#user-avatar-img');
  const initial = $('#user-avatar-initial');
  userAvatarUrl = '';
  if (img) {
    img.hidden = true;
    img.removeAttribute('src');
    img.dataset.avatarUrl = '';
  }
  if (initial) {
    initial.textContent = userAvatarInitial();
    initial.hidden = false;
  }
}

function setUserAvatarSrc(url, src) {
  const img = $('#user-avatar-img');
  const initial = $('#user-avatar-initial');
  if (!img) return;
  img.src = src;
  img.dataset.avatarUrl = url;
  img.hidden = false;
  if (initial) initial.hidden = true;
}

function applyFetchedUserAvatar(url, src) {
  if (!src || userAvatarUrl !== url) return false;
  userAvatarCache.set(url, src);
  setUserAvatarSrc(url, src);
  return true;
}

async function renderUserAvatar(url) {
  const clean = String(url || '').trim();
  if (!clean) { setUserAvatarFallback(); return; }
  userAvatarUrl = clean;
  const hit = userAvatarCache.get(clean);
  if (hit) {
    setUserAvatarSrc(clean, hit);
  } else {
    setUserAvatarFallback();
    userAvatarUrl = clean;   // 清占位时保留当前 URL，异步结果仍可安全回填
  }
  if (!api) {
    if (!hit) setUserAvatarSrc(clean, clean);
    return;
  }

  let task = userAvatarInflight.get(clean);
  if (!task) {
    task = (async () => {
      let src = '';
      if (typeof api.get_user_avatar === 'function') {
        src = await api.get_user_avatar(clean).catch(() => '') || '';
      }
      applyFetchedUserAvatar(clean, src);
      if (typeof api.refresh_user_avatar !== 'function') return src;

      const refresh = api.refresh_user_avatar(clean).catch(() => '');
      const latest = await (typeof withTimeout === 'function'
        ? withTimeout(refresh, USER_AVATAR_REFRESH_TIMEOUT_MS, '')
        : refresh);
      applyFetchedUserAvatar(clean, latest || '');
      return latest || src || '';
    })();
    userAvatarInflight.set(clean, task);
    task.finally(() => userAvatarInflight.delete(clean)).catch(() => {});
  }
  await task;
}

async function loadUserPage() {
  if (!api) return;
  const data = await api.get_user_info().catch(() => null);
  if (!data) return;
  userPageData = data;
  renderUserPage();
  if (typeof renderSkinList === 'function' && skinList.length) renderSkinList();
}

// 用户 ID 打码: 默认只露首尾, 避免在共享屏幕/截图时直接暴露完整凭据
function maskUserId(id) {
  const s = String(id || '');
  if (!s) return '未初始化';
  if (userIdVisible) return s;
  if (s.length <= 6) return '•'.repeat(s.length);
  return s.slice(0, 3) + '•'.repeat(s.length - 5) + s.slice(-2);
}

// 确认框里的简短打码: 不跟随"显示 ID"开关, 旧 ID 始终不全量暴露
function maskIdBrief(id) {
  const s = String(id || '');
  if (!s) return '—';
  if (s.length <= 6) return s;
  return s.slice(0, 3) + '••••' + s.slice(-2);
}

function renderUserId() {
  const el = $('#user-page-id');
  const btn = $('#user-id-toggle');
  const values = userDataValues(userPageData);
  if (el) {
    el.textContent = maskUserId(values.id);
    el.classList.toggle('user-id-masked', !userIdVisible && !!values.id);
  }
  // 按钮用图标表达"点击后会发生什么":
  //   打码中 -> 睁眼 (点击显示); 明文 -> 划掉的眼睛 (点击隐藏)
  if (btn) {
    const file = userIdVisible ? 'preview-close-one.svg' : 'eye.svg';
    if (btn.dataset.iconState !== file) {
      btn.dataset.iconState = file;
      // 占位由 icons.js 的自动水合补全, 无需手动调用
      btn.innerHTML = '<svg class="ico" data-icon="' + file + '" viewBox="0 0 48 48" fill="none" aria-hidden="true"></svg>';
    }
  }
}

// 打开官网页面: 主页必须用服务端给的 profile_token 拼（拿用户 ID 拼会 404）。
// 拿不到链接时只提示，不打开坏链接。
function openSitePage(field, label) {
  const url = String((userPageData && userPageData[field]) || '').trim();
  if (!url) {
    toast('拿不到' + label + '链接：请先登录并同步一次云端', 'warn');
    return;
  }
  if (typeof window.__openUrl === 'function') { window.__openUrl(url); return; }
  if (api && api.open_url) { api.open_url(url).catch(e => toast(String(e), 'error')); return; }
  toast('浏览器预览模式：' + url, 'info', 4000);
}

function renderUserPage() {
  const values = userDataValues(userPageData);
  const name = $('#user-page-name');
  if (name) name.textContent = values.name;
  renderUserId();
  renderUserAvatar(values.avatar);
}

// ---------------- 名称编辑 (二级模态) ----------------
// 写入 settings.json 的 user_name, 后端会顺手把昵称推回云端账号。
async function submitUserName(value, current) {
  if (!api) { toast('浏览器预览模式', 'warn'); return false; }
  if (!value) { toast('名称不能为空', 'warn'); return false; }
  if (value === current) { toast('名称没有变化', 'warn'); return false; }
  const result = await api.set_setting('user_name', value).catch(e => ({ error: String(e) }));
  if (result && result.error) { toast(result.error, 'warn', 5000); return false; }
  // 同步前端缓存与其它页面 (主页问候语 / 设置页输入框)
  if (typeof updateBootSetting === 'function') updateBootSetting('user_name', value);
  if (typeof updateHeroUser === 'function') updateHeroUser();
  if (userPageData) userPageData.user_name = value;
  renderUserPage();
  toast('名称已保存', 'success');
  return true;
}

function openUserNameModal() {
  const old = document.getElementById('user-name-modal');
  if (old) old.remove();
  const current = userDataValues(userPageData).name;
  const panel = document.createElement('div');
  panel.id = 'user-name-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card user-modal-card">' +
    '<div class="panel-head"><h3>修改名称</h3>' + panelCloseBtn('user-name-close') + '</div>' +
    '<div class="panel-body user-modal-body">' +
      '<p class="user-modal-tip">名称会写入设置，并同步到你的云端账号。</p>' +
      '<input class="user-modal-input is-text" id="user-name-input" type="text" maxlength="24" ' +
        'placeholder="输入你的名称" autocomplete="off" spellcheck="false" value="' + esc(current) + '">' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" id="user-name-cancel">取消</button>' +
      '<button class="btn btn-primary" id="user-name-submit">保存</button></div>' +
    '</div>';
  document.body.appendChild(panel);
  document.body.classList.add('modal-open');
  // 关闭统一走 closePanel: 它会加 .closing 播完淡出动画再摘除节点,
  // 直接 panel.remove() 会跳过动画, 与其它模态窗口不一致。
  const close = () => closePanel(panel);
  $('#user-name-close').onclick = close;
  $('#user-name-cancel').onclick = close;
  panel.addEventListener('click', (e) => { if (e.target === panel) close(); });
  const input = $('#user-name-input');
  const submit = async () => {
    const btn = $('#user-name-submit');
    const value = input ? input.value.trim() : '';
    // 先做本地校验, 避免"名称没变"这类无效请求也去禁用按钮
    if (!value) { toast('名称不能为空', 'warn'); return; }
    if (value === current) { toast('名称没有变化', 'warn'); return; }
    if (btn) btn.disabled = true;
    const ok = await submitUserName(value, current);
    if (btn) btn.disabled = false;
    if (ok) close();
  };
  $('#user-name-submit').onclick = submit;
  if (input) {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
    });
  }
  setTimeout(() => { if (input) { input.focus(); input.select(); } }, 0);
}

function enterUserPage() {
  // 每次进入都刷新: 昵称可能在设置页改过, 解锁列表也可能刚变化
  userPageReady = true;
  loadUserPage();
  // 玩家数据面板: 进入用户页时一并刷新总览与本地成就记录
  if (typeof enterPlayerPanel === 'function') enterPlayerPanel();
  else if (typeof enterAchievementPage === 'function') enterAchievementPage();
}

async function syncUserFromPage() {
  if (!api) return;
  const btn = $('#user-sync');
  if (btn) { btn.disabled = true; btn.classList.add('is-syncing'); }
  let result;
  try {
    result = await api.sync_user().catch(e => ({ ok: false, error: String(e) }));
  } finally {
    if (btn) { btn.disabled = false; btn.classList.remove('is-syncing'); }
  }
  if (!result || !result.ok) toast((result && result.error) || '同步失败', 'error');
  else {
    // 同步成功后**重新拉一次完整资料**再渲染。
    // 以前这里用 `{ user, user_name }` 这个两键残片整体覆盖 userPageData，把
    // profile / playtime / profile_url / leaderboard_url 一起丢了 —— 于是刚点完"同步云端"，
    // 服务端资料面板、游玩时长、主页/排行榜按钮立刻全变"读不到"，切页重新 loadUserPage 才恢复。
    // 后端 sync_user 返回的字段名是 `cloud`，跟 get_user_info 的 `profile` 并不一致，
    // 所以别再手动拼一遍，直接复用 loadUserPage（顺带拿到刚上报后的游玩时长与冷却状态）。
    await loadUserPage();
    if (typeof loadSkins === 'function') await loadSkins();
    // 同步完成后强制重新拉取玩家快照并重播玩家面板 / 数据更新动画。
    if (typeof enterPlayerPanel === 'function') enterPlayerPanel(true);
    else if (typeof enterAchievementPage === 'function') enterAchievementPage();
    toast('用户信息已同步', 'success');
    // 本地已并集成功、但写回服务端失败: 皮肤会一直留在本地, 下次同步再补传
    if (result.push_error) toast('云端写入未完成：' + result.push_error, 'warn', 6000);
  }
}

function showUserLoginError(msg) {
  const box = $('#user-login-error');
  if (!box) return false;
  box.textContent = msg || '';
  box.classList.toggle('show', !!msg);
  const input = $('#user-login-input');
  if (input) input.classList.toggle('has-error', !!msg);
  return true;
}

function openUserLoginModal() {
  const old = document.getElementById('user-login-modal');
  if (old) old.remove();
  const panel = document.createElement('div');
  panel.id = 'user-login-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card user-modal-card">' +
    '<div class="panel-head"><h3>使用用户 ID 登录</h3>' + panelCloseBtn('user-login-close') + '</div>' +
    '<div class="panel-body user-modal-body"><p class="user-modal-tip">输入你的用户 ID 进行登录。</p><input class="user-modal-input" id="user-login-input" type="text" placeholder="" autocomplete="off"><div class="user-modal-error" id="user-login-error" role="alert"></div></div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" id="user-login-cancel">取消</button><button class="btn btn-primary" id="user-login-submit">登录</button></div>' +
    '</div>';
  document.body.appendChild(panel);
  document.body.classList.add('modal-open');
  // 关闭统一走 closePanel: 它会加 .closing 播完淡出动画再摘除节点,
  // 直接 panel.remove() 会跳过动画, 与其它模态窗口不一致。
  const close = () => closePanel(panel);
  $('#user-login-close').onclick = close;
  $('#user-login-cancel').onclick = close;
  panel.addEventListener('click', e => { if (e.target === panel) close(); });
  const input = $('#user-login-input');
  if (input) input.addEventListener('input', () => showUserLoginError(''));
  $('#user-login-submit').onclick = () => {
    const field = $('#user-login-input');
    const id = field ? field.value.trim() : '';
    if (!id) { showUserLoginError('请输入用户 ID'); return; }
    if (id === userDataValues(userPageData).id) { showUserLoginError('当前已经是该账号'); return; }
    // 切换账号会替换本地身份, 先让用户确认一次
    openLoginConfirmModal(id, () => doUserLogin(id, close));
  };
  setTimeout(() => $('#user-login-input')?.focus(), 0);
}

// 账号切换确认: 告知当前账号将被替换
function openLoginConfirmModal(userId, onConfirm) {
  const old = document.getElementById('user-login-confirm');
  if (old) old.remove();
  const cur = userDataValues(userPageData);
  const panel = document.createElement('div');
  panel.id = 'user-login-confirm';
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card user-modal-card">' +
    '<div class="panel-head"><h3>确认切换账号</h3>' + panelCloseBtn('user-login-confirm-close') + '</div>' +
    '<div class="panel-body user-modal-body">' +
      '<div class="login-switch">' +
        '<div class="login-switch-row"><span class="user-label">当前账号</span>' +
          '<code>' + esc(maskIdBrief(cur.id)) + '</code>' +
        '</div>' +
        '<div class="login-switch-arrow">↓</div>' +
        '<div class="login-switch-row"><span class="user-label">切换为</span><code>' + esc(userId) + '</code></div>' +
      '</div>' +
      '<p class="unlock-hint">切换后，本地的已解锁皮肤以该账号的云端记录为准。</p>' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" id="user-login-confirm-cancel">取消</button>' +
      '<button class="btn btn-primary" id="user-login-confirm-ok">确认切换</button></div>' +
    '</div>';
  document.body.appendChild(panel);
  document.body.classList.add('modal-open');
  const close = () => closePanel(panel);
  $('#user-login-confirm-close').onclick = close;
  $('#user-login-confirm-cancel').onclick = close;
  panel.addEventListener('click', (e) => { if (e.target === panel) close(); });
  $('#user-login-confirm-ok').onclick = () => { close(); onConfirm(); };
}

// 确认后真正执行登录 (只切换本地身份, 不动云端其它账号的记录)
async function doUserLogin(id, closeLoginModal) {
  const result = await api.login_user(id).catch(e => ({ ok: false, error: String(e) }));
  if (!result || !result.ok) {
    const message = (result && result.error) || '登录失败';
    // 模态窗口里优先就地提示（全局 toast 在模态打开时会让位给遮罩）。
    if (!showUserLoginError(message)) toast(message, 'error');
    return;
  }
  if (typeof closeLoginModal === 'function') closeLoginModal();
  // 昵称跟随新账号 (后端已写入设置项, 这里同步前端缓存与主页问候语)
  const newName = (result.cloud && result.cloud.user_name) || '';
  if (newName) {
    if (typeof updateBootSetting === 'function') updateBootSetting('user_name', newName);
    if (typeof updateHeroUser === 'function') updateHeroUser();
  }
  await loadUserPage();
  if (typeof loadSkins === 'function') await loadSkins();
  if (typeof enterPlayerPanel === 'function') enterPlayerPanel();
  else if (typeof enterAchievementPage === 'function') enterAchievementPage();
  toast('已切换账号', 'success');
}

function bindUserEvents() {
  const avatarImg = $('#user-avatar-img');
  if (avatarImg) {
    avatarImg.addEventListener('error', () => {
      if (avatarImg.dataset.avatarUrl === userAvatarUrl) setUserAvatarFallback();
    });
  }
  on('#user-copy-id', 'click', async () => {
    const values = userDataValues(userPageData);
    if (!values.id) return;
    // 即使处于打码状态, 复制的也是完整 ID
    try { await navigator.clipboard.writeText(values.id); toast('用户 ID 已复制', 'success'); }
    catch (_) { toast('复制失败', 'error'); }
  });
  on('#user-id-toggle', 'click', () => { userIdVisible = !userIdVisible; renderUserId(); });
  on('#user-name-open', 'click', openUserNameModal);
  on('#user-sync', 'click', syncUserFromPage);
  on('#user-open-profile', 'click', () => openSitePage('profile_url', '我的主页'));
  on('#user-open-leaderboard', 'click', () => openSitePage('leaderboard_url', '排行榜'));
  on('#user-login-open', 'click', openUserLoginModal);
}

function openSkinUnlockModal(skin) {
  const old = document.getElementById('skin-unlock-modal');
  if (old) old.remove();
  const condition = skin.unlock || {};
  const text = condition.description || '完成皮肤配置中的解锁条件后验证。';
  const panel = document.createElement('div');
  panel.id = 'skin-unlock-modal';
  panel.className = 'panel-overlay';
  panel.innerHTML = '<div class="panel-card user-modal-card unlock-modal-card">' +
    '<div class="panel-head"><h3>解锁 ' + esc(skin.name || skin.id) + '</h3>' + panelCloseBtn('skin-unlock-close') + '</div>' +
    '<div class="panel-body user-modal-body">' +
      '<div class="unlock-state"><span class="unlock-state-dot"></span>待解锁</div>' +
      '<p class="unlock-condition">' + esc(text) + '</p>' +
      '<p class="unlock-hint">点击验证后，启动器会检查当前条件是否满足。</p>' +
    '</div>' +
    '<div class="panel-foot"><button class="btn btn-ghost" id="skin-unlock-cancel">取消</button><button class="btn btn-primary" id="skin-unlock-check">验证并解锁</button></div>' +
    '</div>';
  document.body.appendChild(panel);
  document.body.classList.add('modal-open');
  // 关闭统一走 closePanel: 它会加 .closing 播完淡出动画再摘除节点,
  // 直接 panel.remove() 会跳过动画, 与其它模态窗口不一致。
  const close = () => closePanel(panel);
  $('#skin-unlock-close').onclick = close;
  $('#skin-unlock-cancel').onclick = close;
  panel.addEventListener('click', e => { if (e.target === panel) close(); });
  $('#skin-unlock-check').onclick = async () => {
    const btn = $('#skin-unlock-check');
    btn.disabled = true;
    const check = await api.verify_skin_unlock(skin.id).catch(e => ({ ok: false, error: String(e) }));
    if (!check || !check.ok || !check.unlocked) {
      btn.disabled = false;
      toast((check && check.error) || '解锁条件未满足', 'warn');
      return;
    }
    const result = await api.unlock_skin(skin.id).catch(e => ({ ok: false, error: String(e) }));
    if (!result || !result.ok) { btn.disabled = false; toast((result && result.error) || '解锁失败', 'error'); return; }
    close();
    await loadSkins();
    await loadUserPage();
    // 解锁即立刻用上: 未解锁期间后端把"当前皮肤"回退成了默认皮肤,
    // 这里重新应用一次, 玻璃窗的"使用中"标记与实际外观才一致。
    const target = (skinList || []).find(s => s.id === skin.id);
    if (target) await applySkin(target);
    toast('皮肤已解锁并同步云端', 'success');
  };
}
