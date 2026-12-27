/* ============================================================
   零协会 CDN 优选独立窗口 —— 前端逻辑 (web/cdn_optimizer/app.js)

   交互约定：
     · 首屏调用 api.get_bootstrap() 拉取配置与状态；
     · 后台任务通过 window.__cdnOnEvent(event, payload) 推送状态/
       进度/日志，同时低频轮询 get_status() 兜底同步；
     · hosts 写入/还原调用独立接口，操作完成后刷新状态与条目；
     · 所有动态文本都通过 textContent 写入，避免日志/路径注入 HTML。
   ============================================================ */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var MODES = {
    full: {
      short: '完整',
      start: '开始完整优选',
      hint: '推荐使用完整优选：同时测速 Cloudflare 下载 CDN 与 CloudFront API。'
    },
    quick: {
      short: '快速',
      start: '开始快速优选',
      hint: '快速模式跳过下载测速，仅比较延迟，适合想尽快得到结果时使用。'
    },
    cf: {
      short: '仅 CF',
      start: '开始 Cloudflare 优选',
      hint: '只运行 cfst 测速 Cloudflare 下载 CDN，完成后仅更新 Cloudflare 受管条目。'
    },
    cfront: {
      short: '仅 CFT',
      start: '开始 CloudFront 优选',
      hint: '只探测 CloudFront API（www / notice），完成后仅更新 CloudFront 受管条目。'
    }
  };

  var STATUS_META = {
    idle: { text: '空闲', cls: '' },
    starting: { text: '准备中', cls: 'busy' },
    running: { text: '优选进行中', cls: 'busy' },
    done: { text: '已完成', cls: 'ok' },
    error: { text: '失败', cls: 'err' },
    cancelled: { text: '已取消', cls: 'warn' }
  };

  var STAGE_LABEL = {
    idle: '空闲',
    starting: '准备中',
    cloudflare: 'Cloudflare CDN 测速',
    cloudfront: 'CloudFront API 探测',
    done: '已完成',
    cancelled: '已取消',
    error: '失败'
  };

  var STEP_DESC = {
    cloudflare: 'cfst 延迟与下载测速',
    cloudfront: '多 DNS 聚合 + HTTPS 探针'
  };

  var state = {
    apiReady: false,
    config: null,
    status: null,
    hosts: null,
    selectedMode: 'full',
    logs: [],
    logLines: [],
    renderSigs: {},
    modalAction: null,
    pollTimer: 0,
    pollBusy: false
  };

  // ============================================================
  // 通用 DOM / 格式化工具
  // ============================================================

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    if (node) node.replaceChildren();
  }

  function fmtMs(value) {
    var n = Number(value);
    if (!isFinite(n)) return '—';
    return n.toFixed(1) + ' ms';
  }

  function fmtSpeed(value) {
    var n = Number(value);
    if (!isFinite(n) || n <= 0) return '仅延迟';
    return n.toFixed(2) + ' MB/s';
  }

  function fmtPct(value) {
    var n = Number(value);
    if (!isFinite(n)) return '—';
    return (n * 100).toFixed(2) + '%';
  }

  function errText(err) {
    if (!err) return '未知错误';
    if (typeof err === 'string') return err;
    return String(err.message || err);
  }

  function getApi() {
    var w = window.pywebview;
    return (w && w.api) ? w.api : null;
  }

  async function callApi(name) {
    var api = getApi();
    if (!api || typeof api[name] !== 'function') {
      throw new Error('pywebview 接口尚未就绪: ' + name);
    }
    var args = Array.prototype.slice.call(arguments, 1);
    return await api[name].apply(api, args);
  }

  function isBusy() {
    var s = state.status || {};
    return s.status === 'starting' || s.status === 'running';
  }

  function hasResults() {
    var s = state.status || {};
    var cf = !!s.cf_result;
    var fr = s.cloudfront_results && Object.keys(s.cloudfront_results).length > 0;
    return cf || !!fr;
  }

  function currentMode() {
    var s = state.status || {};
    return (s.mode && MODES[s.mode]) ? s.mode : state.selectedMode;
  }

  // ============================================================
  // Toast / 确认弹窗
  // ============================================================

  function toast(message, type) {
    var box = $('toasts');
    if (!box) return;
    var node = el('div', 'cdn-toast ' + (type || ''), message);
    box.appendChild(node);
    while (box.children.length > 4) box.removeChild(box.firstChild);
    setTimeout(function () {
      if (node.parentNode === box) box.removeChild(node);
    }, 3400);
  }

  function openModal(title, text, okText, action) {
    $('modal-title').textContent = title;
    $('modal-text').textContent = text;
    $('modal-ok').textContent = okText || '确认';
    state.modalAction = action || null;
    $('confirm-modal').hidden = false;
  }

  function closeModal() {
    $('confirm-modal').hidden = true;
    state.modalAction = null;
  }

  // ============================================================
  // 日志渲染（增量追加 + 前缀对齐，避免轮询重绘闪烁）
  // ============================================================

  function classifyLog(msg) {
    if (/失败|错误|异常|超时|无法|缺少|不存在|无效/.test(msg)) return 'error';
    if (/取消|跳过|警告|回退|上限/.test(msg)) return 'warning';
    if (/完成|成功|最优|已创建|已更新|已从备份还原|已获得/.test(msg)) return 'success';
    return 'info';
  }

  function nearLogBottom() {
    var box = $('log-box');
    if (!box) return true;
    return box.scrollHeight - box.scrollTop - box.clientHeight < 42;
  }

  function makeLogLine(line, animate) {
    var text = String(line || '');
    var match = /^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/.exec(text);
    var ts = match ? match[1] : '';
    var msg = match ? match[2] : text;
    var row = el('div', 'cdn-log-line ' + classifyLog(msg) + (animate ? ' is-new' : ''));
    if (ts) row.appendChild(el('span', 'cdn-log-ts', ts));
    row.appendChild(el('span', 'cdn-log-msg', msg));

    var box = $('log-box');
    if (!box) return;
    var placeholder = box.querySelector('.cdn-empty');
    if (placeholder) box.removeChild(placeholder);
    box.appendChild(row);
    while (box.children.length > 300) box.removeChild(box.firstChild);
    updateLogCount();
  }

  function updateLogCount() {
    var count = $('log-count');
    if (count) count.textContent = String(state.logLines.length);
  }

  function scrollLogBottom() {
    var box = $('log-box');
    if (box) box.scrollTop = box.scrollHeight;
  }

  function clearLogBox() {
    var box = $('log-box');
    if (!box) return;
    clear(box);
    box.appendChild(el('div', 'cdn-empty', '等待任务日志…'));
    state.logLines = [];
    updateLogCount();
  }

  function replaceLogs(lines) {
    var box = $('log-box');
    state.logs = (Array.isArray(lines) ? lines : []).slice(-300);
    if (!box) return;
    clear(box);
    state.logLines = [];
    var fragment = document.createDocumentFragment();
    var rows = [];
    state.logs.forEach(function (line) {
      var text = String(line || '');
      var match = /^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/.exec(text);
      var ts = match ? match[1] : '';
      var msg = match ? match[2] : text;
      var row = el('div', 'cdn-log-line ' + classifyLog(msg));
      if (ts) row.appendChild(el('span', 'cdn-log-ts', ts));
      row.appendChild(el('span', 'cdn-log-msg', msg));
      rows.push(row);
    });
    rows.forEach(function (row) { fragment.appendChild(row); });
    box.appendChild(fragment);
    state.logLines = rows;
    updateLogCount();
    scrollLogBottom();
  }

  function syncLogs(lines) {
    var incoming = (Array.isArray(lines) ? lines : []).slice(-300);
    var same = incoming.length === state.logs.length &&
      incoming.every(function (line, i) { return line === state.logs[i]; });
    if (same) return;

    // 新日志只是在旧日志尾部追加：只补新增行，避免整块重绘。
    if (incoming.length >= state.logs.length &&
        state.logs.every(function (line, i) { return line === incoming[i]; })) {
      var start = state.logs.length;
      var stick = nearLogBottom();
      for (var i = start; i < incoming.length; i++) {
        makeLogLine(incoming[i], true);
        state.logLines.push(null);
      }
      state.logs = incoming;
      updateLogCount();
      if (stick) scrollLogBottom();
      return;
    }
    replaceLogs(incoming);
  }

  function appendLogEvent(line) {
    if (!line) return;
    var text = String(line);
    if (state.logs.length && state.logs[state.logs.length - 1] === text) return;
    var stick = nearLogBottom();
    state.logs.push(text);
    if (state.logs.length > 300) state.logs.shift();
    makeLogLine(text, true);
    state.logLines.push(null);
    updateLogCount();
    if (stick) scrollLogBottom();
  }

  // ============================================================
  // 状态应用
  // ============================================================

  function applySnapshot(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return;
    if (snapshot.hosts) state.hosts = snapshot.hosts;
    state.status = Object.assign({}, state.status || {}, snapshot);
    delete state.status.hosts;
    if (Array.isArray(snapshot.logs)) syncLogs(snapshot.logs);
    renderAll();
  }

  function handleProgress(payload) {
    if (!payload) return;
    var cur = state.status || {};
    var progress = cur.progress || {};
    var next = Object.assign({}, cur, {
      status: payload.status || cur.status,
      stage: payload.stage || cur.stage,
      message: payload.message || cur.message,
      progress: {
        current: Number(payload.current) || 0,
        total: Number(payload.total) || 0,
        domain: payload.domain || ''
      }
    });
    state.status = next;
    renderHeader();
    renderModeState();
    renderProgress();
    renderSteps();
    renderButtons();
    renderFoot();
    updateResultChips();
  }

  // ============================================================
  // 渲染：头部 / 模式 / 按钮
  // ============================================================

  function renderModes() {
    var mode = state.selectedMode;
    var meta = MODES[mode] || MODES.full;
    var list = $('cdn-mode-list');
    if (list) {
      Array.prototype.forEach.call(list.querySelectorAll('.cdn-mode'), function (btn) {
        var active = btn.dataset.mode === mode;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
    }
    $('cdn-mode-meta').textContent = meta.short;
    $('cdn-mode-hint').textContent = meta.hint;
    $('btn-start').textContent = meta.start;
  }

  function renderHeader() {
    var s = state.status || {};
    var meta = STATUS_META[s.status] || STATUS_META.idle;
    var has = hasResults();

    if (s.status === 'done' && !has) {
      meta = { text: '无可用节点', cls: 'warn' };
    }
    var chip = $('cdn-status-chip');
    chip.textContent = meta.text;
    chip.className = 'cdn-chip ' + meta.cls;

    var message = s.message || '尚未开始 CDN 优选';
    if (s.error) message += '：' + s.error;
    $('cdn-sub').textContent = message;
    $('cdn-sub').title = message;
  }

  function renderButtons() {
    var busy = isBusy();
    $('btn-start').disabled = busy;
    $('btn-cancel').disabled = !busy;
    $('btn-apply').disabled = busy || !hasResults();
    var hosts = state.hosts || {};
    $('btn-restore').disabled = busy || !hosts.backup_exists;

    var list = $('cdn-mode-list');
    if (list) {
      Array.prototype.forEach.call(list.querySelectorAll('.cdn-mode'), function (btn) {
        btn.disabled = busy;
      });
    }
  }

  function renderModeState() {
    var mode = currentMode();
    if (isBusy()) {
      var list = $('cdn-mode-list');
      if (list) {
        Array.prototype.forEach.call(list.querySelectorAll('.cdn-mode'), function (btn) {
          btn.classList.toggle('active', btn.dataset.mode === mode);
        });
      }
      var meta = MODES[mode] || MODES.full;
      $('cdn-mode-meta').textContent = meta.short;
      $('cdn-mode-hint').textContent = meta.hint;
      $('btn-start').textContent = meta.start;
    } else {
      renderModes();
    }
  }

  // ============================================================
  // 渲染：进度 / 阶段
  // ============================================================

  function renderProgress() {
    var s = state.status || {};
    var busy = isBusy();
    var p = s.progress || {};
    var current = Number(p.current) || 0;
    var total = Number(p.total) || 0;
    var stageKey = s.stage || 'idle';
    var stageText = STAGE_LABEL[stageKey] || stageKey || '空闲';
    var pct = 0;
    var trackCls = 'cdn-progress';
    var pctText = '0%';

    // 标题与消息文案按任务状态切换。
    var title = '等待开始';
    if (s.status === 'starting') title = '正在准备';
    else if (s.status === 'running') title = stageText;
    else if (s.status === 'done') title = '优选完成';
    else if (s.status === 'cancelled') title = '优选已取消';
    else if (s.status === 'error') title = '优选失败';

    // 进度条：有总数时按真实进度，准备阶段用流动动画表示进行中。
    if (busy) {
      if (total > 0) {
        pct = Math.max(0, Math.min(100, current / total * 100));
        pctText = pct.toFixed(0) + '%';
      } else {
        trackCls += ' run';
        pctText = '…';
      }
    } else if (s.status === 'done') {
      pct = 100;
      pctText = '100%';
      trackCls += ' ok';
    } else if (s.status === 'error') {
      pct = 100;
      pctText = '失败';
      trackCls += ' err';
    } else if (s.status === 'cancelled') {
      pct = total > 0 ? Math.max(0, Math.min(100, current / total * 100)) : 0;
      pctText = pct.toFixed(0) + '%';
      trackCls += ' warn';
    }

    $('progress-title').textContent = title;
    $('progress-message').textContent = s.message || '选择优选模式后点击「开始优选」';
    $('progress-pct').textContent = pctText;
    var track = $('progress-track');
    track.className = trackCls;
    $('progress-fill').style.width = pct.toFixed(1) + '%';
    $('progress-stage').textContent = '阶段：' + stageText;
    $('progress-domain').textContent = p.domain ? ('当前：' + p.domain) : '';
  }

  function setStep(node, cls, label, desc) {
    node.classList.remove('active', 'done', 'error', 'skipped');
    if (cls) node.classList.add(cls);
    node.querySelector('.cdn-step-state').textContent = label;
    node.querySelector('.cdn-step-desc').textContent = desc || '';
  }

  function renderSteps() {
    var s = state.status || {};
    var mode = currentMode();
    var busy = isBusy();
    var finished = s.status === 'done' || s.status === 'error' || s.status === 'cancelled';
    var cfDone = !!s.cf_result;
    var frontDone = !!(s.cloudfront_results && Object.keys(s.cloudfront_results).length > 0);
    var nodes = document.querySelectorAll('.cdn-step');

    Array.prototype.forEach.call(nodes, function (node) {
      var step = node.dataset.step;
      var enabled = step === 'cloudflare' ? mode !== 'cfront' : mode !== 'cf';
      var baseDesc = STEP_DESC[step] || '';

      if (!enabled) {
        setStep(node, 'skipped', '已跳过', '当前模式不执行此阶段');
        return;
      }

      var isDone = step === 'cloudflare' ? cfDone : frontDone;
      var cls = '';
      var label = '等待';
      var desc = baseDesc;

      if (busy) {
        if (s.stage === step) {
          cls = 'active';
          label = '进行中';
        } else if (step === 'cloudfront' && s.stage === 'cloudflare') {
          label = '等待';
        } else if (step === 'cloudflare' && s.stage === 'cloudfront') {
          cls = 'done';
          label = '已完成';
        }
      } else if (s.status === 'done') {
        cls = isDone ? 'done' : 'done';
        label = isDone ? '已完成' : '已结束';
        if (!isDone) {
          cls = 'skipped';
          label = '无可用节点';
        }
      } else if (s.status === 'error') {
        if (s.stage === step) {
          cls = 'error';
          label = '失败';
        } else if (isDone) {
          cls = 'done';
          label = '已完成';
        } else if (finished) {
          label = '未完成';
        }
      } else if (s.status === 'cancelled') {
        if (isDone) {
          cls = 'done';
          label = '已完成';
        } else if (s.stage === step) {
          cls = 'error';
          label = '已取消';
        } else {
          label = '未执行';
        }
      }

      setStep(node, cls, label, desc);
    });
  }

  function renderFoot() {
    var s = state.status || {};
    var meta = STATUS_META[s.status] || STATUS_META.idle;
    var text = '状态：' + meta.text;
    if (s.status === 'done' && !hasResults()) text = '状态：已完成（无可用节点）';

    var started = Number(s.started_at) || 0;
    if (started > 0) {
      var end = Number(s.finished_at) || (Date.now() / 1000);
      var elapsed = Math.max(0, end - started);
      text += (isBusy() ? ' · 已用时 ' : ' · 用时 ') + elapsed.toFixed(1) + 's';
    }
    $('foot-status').textContent = text;
  }

  // ============================================================
  // 渲染：hosts / 配置
  // ============================================================

  function renderHosts() {
    var info = state.hosts || {};
    var pathCode = $('hosts-path');
    pathCode.textContent = info.hosts_path || '—';
    pathCode.title = info.hosts_path || '';

    $('hosts-backup-state').textContent = info.backup_exists ? '已存在，可还原' : '尚无备份';

    var adminChip = $('hosts-admin-chip');
    if (info.error) {
      adminChip.textContent = '读取失败';
      adminChip.className = 'cdn-chip small err';
      adminChip.title = info.error;
    } else if (info.is_admin) {
      adminChip.textContent = '管理员权限';
      adminChip.className = 'cdn-chip small ok';
      adminChip.title = '可直接写入系统 hosts';
    } else {
      adminChip.textContent = '非管理员';
      adminChip.className = 'cdn-chip small warn';
      adminChip.title = '写入系统 hosts 可能需要以管理员身份运行启动器';
    }

    var entries = info.entries || {};
    fillHostList($('hosts-cf-list'), entries.cf || []);
    fillHostList($('hosts-amazon-list'), entries.amazon || []);
  }

  function fillHostList(box, entries) {
    if (!box) return;
    clear(box);
    if (!entries.length) {
      box.appendChild(el('span', 'cdn-empty-inline', '暂无受管条目'));
      return;
    }
    entries.forEach(function (entry) {
      var text = String(entry || '').trim();
      if (!text) return;
      var parts = text.split(/\s+/);
      var ip = parts.shift() || '';
      var domain = parts.join(' ');
      var row = el('div', 'cdn-host-entry');
      row.title = text;
      row.appendChild(el('b', '', ip));
      row.appendChild(el('span', '', domain));
      box.appendChild(row);
    });
  }

  function renderConfig() {
    var cfg = state.config || {};
    var box = $('cdn-config-list');
    if (!box) return;
    clear(box);

    var rows = [];
    rows.push(['cfst', (cfg.cfst_dir || '—') + (cfg.cfst_ready ? '' : '（缺少 cfst.exe）')]);
    if (cfg.cf_domains && cfg.cf_domains.length) {
      rows.push(['CF 域名', cfg.cf_domains.join(' / ')]);
    }
    if (cfg.cf_test_urls && cfg.cf_test_urls.length) {
      rows.push(['测速地址', cfg.cf_test_urls.join(' / ')]);
    }
    var doh = cfg.doh_sources || [];
    if (doh.length) {
      rows.push(['DNS 来源', doh.map(function (s) {
        return s.name + (s.url ? ' (' + s.url + ')' : '');
      }).join(' / ')]);
    }
    if (cfg.cloudfront_endpoints) {
      var domains = Object.keys(cfg.cloudfront_endpoints).map(function (name) {
        var ep = cfg.cloudfront_endpoints[name] || {};
        return (ep.domain || name);
      });
      if (domains.length) rows.push(['CFront', domains.join(' / ')]);
    }

    rows.forEach(function (pair) {
      var row = el('div', 'cdn-config-row');
      row.appendChild(el('span', 'k', pair[0]));
      row.appendChild(el('span', 'v', pair[1]));
      box.appendChild(row);
    });

    var chip = $('cfst-ready-chip');
    if (cfg.cfst_ready) {
      chip.textContent = 'cfst 就绪';
      chip.className = 'cdn-chip small ok';
    } else {
      chip.textContent = '缺少 cfst.exe';
      chip.className = 'cdn-chip small err';
    }
  }

  // ============================================================
  // 渲染：结果卡片
  // ============================================================

  function makeIpRow(ip, copyTip) {
    var row = el('div', 'cdn-ip-row');
    var ipNode = el('div', 'cdn-ip', ip || '—');
    ipNode.title = ip || '';
    var copyBtn = el('button', 'cdn-copy-btn', copyTip || '复制');
    copyBtn.type = 'button';
    copyBtn.addEventListener('click', function () { copyText(ip); });
    row.appendChild(ipNode);
    row.appendChild(copyBtn);
    return row;
  }

  async function copyText(text) {
    if (!text) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(String(text));
        toast('已复制: ' + text, 'success');
        return;
      }
    } catch (e) {
      // file:// 环境可能禁用 navigator.clipboard，继续走隐藏 textarea 兜底。
    }
    try {
      var ta = document.createElement('textarea');
      ta.value = String(text);
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      toast('已复制: ' + text, 'success');
    } catch (e) {
      toast('复制失败: ' + errText(e), 'error');
    }
  }

  function makeMetrics(items) {
    var grid = el('div', 'cdn-metrics');
    items.forEach(function (item) {
      var box = el('div', 'cdn-metric');
      box.appendChild(el('span', 'cdn-metric-k', item.k));
      box.appendChild(el('span', 'cdn-metric-v ' + (item.cls || ''), item.v));
      grid.appendChild(box);
    });
    return grid;
  }

  function latencyClass(ms, warnAt) {
    var n = Number(ms);
    if (!isFinite(n)) return 'dim';
    if (n <= 120) return 'good';
    if (n <= (warnAt || 300)) return 'warn';
    return '';
  }

  function makeEmpty(icon, text) {
    var empty = el('div', 'cdn-empty');
    empty.appendChild(el('div', 'cdn-empty-icon', icon));
    empty.appendChild(el('div', '', text));
    return empty;
  }

  function renderCfResult() {
    var s = state.status || {};
    var result = s.cf_result || null;
    var chip = $('cf-result-chip');
    var body = $('cf-result-body');
    var sig = JSON.stringify([result, s.status, s.stage]);

    var chipText = '未优选';
    var chipCls = '';
    if (result) {
      chipText = '已优选';
      chipCls = 'ok';
    } else if (isBusy()) {
      if (s.stage === 'cloudflare') { chipText = '测速中'; chipCls = 'busy'; }
      else if (s.stage === 'cloudfront') { chipText = '未获得节点'; chipCls = 'warn'; }
    } else if (s.status === 'done' && (s.mode === 'full' || s.mode === 'quick' || s.mode === 'cf')) {
      chipText = '无可用节点';
      chipCls = 'warn';
    } else if (s.status === 'error' || s.status === 'cancelled') {
      chipText = '未完成';
      chipCls = 'warn';
    }
    chip.textContent = chipText;
    chip.className = 'cdn-chip small ' + chipCls;

    if (state.renderSigs.cf === sig) return;
    state.renderSigs.cf = sig;
    clear(body);

    if (!result) {
      var text = '运行完整或仅 Cloudflare 优选后显示最优 IP';
      if (isBusy() && s.stage === 'cloudflare') text = '正在测速 Cloudflare CDN，请稍候…';
      body.appendChild(makeEmpty('☁', text));
      return;
    }

    body.appendChild(makeIpRow(result.ip));
    var metrics = [
      { k: '平均延迟', v: fmtMs(result.avg_latency_ms), cls: latencyClass(result.avg_latency_ms) },
      { k: '下载速度', v: fmtSpeed(result.download_mbps), cls: result.download_mbps > 0 ? 'good' : 'dim' },
      { k: '丢包率', v: fmtPct(result.loss_rate), cls: result.loss_rate > 0.1 ? 'warn' : '' }
    ];
    if (result.region && result.region !== 'N/A') {
      metrics.push({ k: '地区', v: result.region });
    }
    if (result.sent || result.received) {
      metrics.push({ k: '发送 / 接收', v: String(result.sent || 0) + ' / ' + String(result.received || 0) });
    }
    body.appendChild(makeMetrics(metrics));
  }

  function endpointLabel(name) {
    if (name === 'www') return '官网 API';
    if (name === 'notice') return '公告 API';
    return name || 'API';
  }

  function renderCloudFrontResults() {
    var s = state.status || {};
    var cfg = state.config || {};
    var endpoints = cfg.cloudfront_endpoints || {};
    var results = s.cloudfront_results || {};
    var box = $('cfront-results');
    if (!box) return;

    // 配置未加载完成时保留占位卡，等 bootstrap 回来再重建。
    var names = Object.keys(endpoints);
    if (!names.length) return;

    var sig = JSON.stringify([endpoints, results, s.status, s.stage, s.mode]);
    if (state.renderSigs.cfront === sig) return;
    state.renderSigs.cfront = sig;
    clear(box);

    names.forEach(function (name) {
      var ep = endpoints[name] || {};
      var result = results[name] || null;
      if (!result && ep.domain) result = results[ep.domain] || null;

      var card = el('article', 'cdn-card cdn-result-card');
      var head = el('div', 'cdn-card-head');
      head.appendChild(el('span', 'cdn-card-title', 'CloudFront API · ' + endpointLabel(name)));
      var chip = el('span', 'cdn-chip small');
      if (result) {
        chip.textContent = '已优选';
        chip.className = 'cdn-chip small ok';
      } else if (isBusy()) {
        if (s.stage === 'cloudfront' && s.progress && s.progress.domain === ep.domain) {
          chip.textContent = '探测中';
          chip.className = 'cdn-chip small busy';
        } else if (s.stage === 'cloudflare') {
          chip.textContent = '等待';
          chip.className = 'cdn-chip small';
        } else {
          chip.textContent = '待探测';
          chip.className = 'cdn-chip small';
        }
      } else if (s.status === 'done' || s.status === 'error' || s.status === 'cancelled') {
        chip.textContent = '无可用节点';
        chip.className = 'cdn-chip small warn';
      } else {
        chip.textContent = '未优选';
        chip.className = 'cdn-chip small';
      }
      head.appendChild(chip);
      card.appendChild(head);

      var body = el('div', 'cdn-result-body');
      if (ep.domain) {
        var domain = el('div', 'cdn-domain', ep.domain);
        domain.title = ep.domain;
        body.appendChild(domain);
      }

      if (!result) {
        var emptyText = '运行完整或仅 CloudFront 优选后显示节点';
        if (isBusy() && s.stage === 'cloudfront') emptyText = '正在探测候选 IP，请稍候…';
        else if (!isBusy() && s.status && s.status !== 'idle') emptyText = '未获得可用 IP，应用 hosts 时将回退系统 DNS';
        body.appendChild(makeEmpty('⚡', emptyText));
      } else {
        body.appendChild(makeIpRow(result.ip));
        var att = Number(result.attempts) || 0;
        var ok = Number(result.success_count) || 0;
        body.appendChild(makeMetrics([
          { k: '中位延迟', v: fmtMs(result.median_latency_ms), cls: latencyClass(result.median_latency_ms) },
          { k: '最差延迟', v: fmtMs(result.worst_latency_ms), cls: latencyClass(result.worst_latency_ms, 450) },
          { k: '成功次数', v: att > 0 ? (ok + ' / ' + att) : String(ok), cls: att > 0 && ok >= Math.min(2, att) ? 'good' : '' }
        ]));
      }
      card.appendChild(body);
      box.appendChild(card);
    });
  }

  function updateResultChips() {
    // 进度推送时只更新卡片状态；结果数据变化仍交给完整渲染。
    renderCfResultChipOnly();
  }

  function renderCfResultChipOnly() {
    var s = state.status || {};
    var chip = $('cf-result-chip');
    if (!chip) return;
    if (s.cf_result) return;
    if (isBusy()) {
      if (s.stage === 'cloudflare') {
        chip.textContent = '测速中';
        chip.className = 'cdn-chip small busy';
      } else if (s.stage === 'cloudfront') {
        chip.textContent = '未获得节点';
        chip.className = 'cdn-chip small warn';
      }
    }
  }

  function renderAll() {
    renderHeader();
    renderModeState();
    renderProgress();
    renderSteps();
    renderHosts();
    renderConfig();
    renderCfResult();
    renderCloudFrontResults();
    renderButtons();
    renderFoot();
  }

  // ============================================================
  // 操作：开始 / 取消 / 写 hosts / 还原 / 刷新
  // ============================================================

  async function refreshStatus(silent) {
    if (!state.apiReady) return;
    try {
      var snap = await callApi('get_status');
      applySnapshot(snap);
    } catch (e) {
      if (!silent) toast('刷新状态失败: ' + errText(e), 'error');
    }
  }

  async function onRefresh() {
    var btn = $('btn-refresh');
    btn.classList.remove('spin');
    // 强制重绘动画
    void btn.offsetWidth;
    btn.classList.add('spin');
    try {
      var data = await callApi('get_bootstrap');
      if (data && data.config) {
        state.config = data.config;
        state.renderSigs = {};
      }
      if (data && data.status) applySnapshot(data.status);
      toast('状态已刷新', 'success');
    } catch (e) {
      toast('刷新失败: ' + errText(e), 'error');
    }
  }

  async function onStart() {
    var mode = state.selectedMode;
    try {
      var res = await callApi('start_optimization', mode);
      if (!res || res.ok === false) {
        toast((res && res.error) || '启动优选失败', 'error');
        return;
      }
      // 乐观更新首屏，随后事件与轮询会补齐真实状态。
      state.status = Object.assign({}, state.status || {}, {
        status: 'starting',
        mode: mode,
        stage: 'starting',
        message: '正在准备 CDN 优选…',
        error: '',
        progress: { current: 0, total: 0, domain: '' },
        cf_result: null,
        cloudfront_results: {},
        started_at: Date.now() / 1000,
        finished_at: null,
        cancelled: false,
        logs: []
      });
      replaceLogs([]);
      state.renderSigs = {};
      renderAll();
      schedulePoll(120);
    } catch (e) {
      toast('启动优选失败: ' + errText(e), 'error');
    }
  }

  async function onCancel() {
    try {
      var res = await callApi('cancel_optimization');
      if (!res || res.ok === false) {
        toast((res && res.error) || '取消失败', 'error');
        return;
      }
      toast((res && res.message) || '已发送取消请求', 'warn');
      if (state.status) state.status.message = (res && res.message) || '正在取消 CDN 优选…';
      renderHeader();
      renderProgress();
    } catch (e) {
      toast('取消失败: ' + errText(e), 'error');
    }
  }

  async function onApply() {
    try {
      var res = await callApi('apply_hosts');
      if (!res || res.ok === false) {
        toast((res && res.error) || '写入 hosts 失败', 'error');
        return;
      }
      var msg = (res && res.message) || '已更新 hosts 文件';
      toast(msg + (res && res.hosts_path ? '：' + res.hosts_path : ''), 'success');
      await refreshStatus(true);
    } catch (e) {
      toast('写入 hosts 失败: ' + errText(e), 'error');
    }
  }

  function onRestoreClick() {
    openModal(
      '从备份还原 hosts',
      '将使用最近一次保存的 hosts 备份覆盖当前系统 hosts 文件，并移除受管区块中的优选映射。确认继续？',
      '确认还原',
      async function () {
        try {
          var res = await callApi('restore_hosts');
          if (!res || res.ok === false) {
            toast((res && res.error) || '还原 hosts 失败', 'error');
            return;
          }
          toast((res && res.message) || '已从备份还原 hosts', 'success');
          await refreshStatus(true);
        } catch (e) {
          toast('还原 hosts 失败: ' + errText(e), 'error');
        }
      }
    );
  }

  // ============================================================
  // 轮询与事件
  // ============================================================

  function schedulePoll(delay) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(pollStatus, delay || (isBusy() ? 700 : 2600));
  }

  async function pollStatus() {
    if (!state.apiReady) {
      schedulePoll(800);
      return;
    }
    if (state.pollBusy) {
      schedulePoll(400);
      return;
    }
    state.pollBusy = true;
    try {
      await refreshStatus(true);
    } finally {
      state.pollBusy = false;
      schedulePoll(isBusy() ? 700 : 2600);
    }
  }

  function startPolling() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    schedulePoll(1200);
    setInterval(function () {
      if (isBusy()) renderFoot();
    }, 500);
  }

  window.__cdnOnEvent = function (event, payload) {
    if (event === 'cdn_optimizer_state') {
      applySnapshot(payload);
      schedulePoll(isBusy() ? 600 : 1800);
      return;
    }
    if (event === 'cdn_optimizer_progress') {
      handleProgress(payload);
      return;
    }
    if (event === 'cdn_optimizer_log') {
      appendLogEvent(payload && payload.line);
      return;
    }
  };

  // ============================================================
  // 绑定事件与启动
  // ============================================================

  function bindEvents() {
    var list = $('cdn-mode-list');
    if (list) {
      list.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('.cdn-mode') : null;
        if (!btn || btn.disabled || isBusy()) return;
        var mode = btn.dataset.mode;
        if (!MODES[mode]) return;
        state.selectedMode = mode;
        renderModes();
        renderSteps();
    });
    }

    $('btn-refresh').addEventListener('click', onRefresh);
    $('btn-start').addEventListener('click', onStart);
    $('btn-cancel').addEventListener('click', onCancel);
    $('btn-apply').addEventListener('click', onApply);
    $('btn-restore').addEventListener('click', onRestoreClick);

    $('modal-cancel').addEventListener('click', closeModal);
    $('modal-ok').addEventListener('click', function () {
      var action = state.modalAction;
      closeModal();
      if (typeof action === 'function') action();
    });
    $('confirm-modal').addEventListener('click', function (ev) {
      if (ev.target === $('confirm-modal')) closeModal();
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !$('confirm-modal').hidden) closeModal();
    });
  }

  function waitForApi() {
    return new Promise(function (resolve) {
      if (getApi()) { resolve(getApi()); return; }
      var done = false;
      function finish() {
        if (done) return;
        done = true;
        resolve(getApi());
      }
      window.addEventListener('pywebviewready', function () {
        // 事件触发时 api 通常已挂载，下一帧再取一次更稳妥。
        setTimeout(finish, 0);
      }, { once: true });
      setTimeout(finish, 6000);
    });
  }

  async function init() {
    bindEvents();
    renderAll();
    var api = await waitForApi();
    if (!api) {
      toast('未检测到 pywebview 接口，请从启动器打开本窗口', 'error');
      return;
    }
    state.apiReady = true;
    try {
      var data = await callApi('get_bootstrap');
      if (data && data.config) state.config = data.config;
      if (data && data.status) {
        var snap = data.status;
        if (snap.mode && MODES[snap.mode]) state.selectedMode = snap.mode;
        applySnapshot(snap);
      }
      state.renderSigs = {};
      renderAll();
      startPolling();
    } catch (e) {
      toast('读取初始状态失败: ' + errText(e), 'error');
      schedulePoll(1200);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
