/* ============================================================
   零协会 CDN 优选独立窗口 —— 前端逻辑 (web/cdn_optimizer/app.js)

   约定：
     · 首屏调用 api.get_bootstrap() 拉取配置与状态；
     · 后台事件通过 window.__cdnOnEvent(event, payload) 推送，同时
       低频轮询 get_status() 兜底；
     · 非管理员写入/还原 hosts 时由后端触发 UAC 提权；
     · 动态文本使用 textContent 写入，避免日志/路径注入 HTML。
   ============================================================ */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var COPY_ICON_SVG =
    '<svg viewBox="0 0 48 48" fill="none" aria-hidden="true">' +
    '<path d="M39.3 6H8.7C7.20883 6 6 7.20883 6 8.7V39.3C6 40.7912 7.20883 42 8.7 42H39.3C40.7912 42 42 40.7912 42 39.3V8.7C42 7.20883 40.7912 6 39.3 6Z" fill="none" stroke="currentColor" stroke-width="4" stroke-linejoin="round"/>' +
    '<path d="M32 6V24H15V6H32Z" fill="none" stroke="currentColor" stroke-width="4" stroke-linejoin="round"/>' +
    '<path d="M26 13V17" stroke="currentColor" stroke-width="4" stroke-linecap="round"/>' +
    '<path d="M10.9971 6H35.9986" stroke="currentColor" stroke-width="4" stroke-linecap="round"/>' +
    '</svg>';

  var MODES = {
    full: { short: '完整', start: '开始完整优选' },
    quick: { short: '快速', start: '开始快速优选' },
    cf: { short: '仅 CF', start: '开始 Cloudflare' },
    cfront: { short: '仅 CFT', start: '开始 CloudFront' }
  };

  var STATUS_META = {
    idle: { text: '空闲', cls: '' },
    starting: { text: '准备中', cls: 'busy' },
    running: { text: '进行中', cls: 'busy' },
    done: { text: '已完成', cls: 'ok' },
    error: { text: '失败', cls: 'err' },
    cancelled: { text: '已取消', cls: 'warn' }
  };

  var STAGE_LABEL = {
    idle: '空闲',
    starting: '准备',
    cloudflare: 'Cloudflare 测速',
    cloudfront: 'CloudFront 探测',
    done: '完成',
    cancelled: '已取消',
    error: '失败'
  };

  var STEP_DESC = {
    cloudflare: 'cfst 延迟 / 下载测速',
    cloudfront: 'DNS 聚合 / HTTPS 探测'
  };

  var state = {
    apiReady: false,
    config: null,
    status: null,
    hosts: null,
    selectedMode: 'full',
    logs: [],
    renderSigs: {},
    modalAction: null,
    modalTimer: 0,
    pollTimer: 0,
    pollBusy: false,
    pendingHosts: false
  };

  // ============================================================
  // 通用工具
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

  function fmtSpeed(value, quickMode) {
    if (quickMode) return '未测试';
    if (value === null || value === undefined || value === '') return '—';
    var n = Number(value);
    if (!isFinite(n)) return '—';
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
      throw new Error('pywebview 接口未就绪: ' + name);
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
    clearTimeout(state.modalTimer);
    state.modalAction = action || null;
    $('modal-title').textContent = title;
    $('modal-text').textContent = text;
    $('modal-ok').textContent = okText || '确认';
    var modal = $('confirm-modal');
    modal.setAttribute('aria-hidden', 'false');
    requestAnimationFrame(function () { modal.classList.add('open'); });
  }

  function closeModal(runAction) {
    var modal = $('confirm-modal');
    if (!modal || !modal.classList.contains('open')) return;
    var action = state.modalAction;
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');
    clearTimeout(state.modalTimer);
    state.modalTimer = setTimeout(function () {
      state.modalAction = null;
      if (runAction && typeof action === 'function') action();
    }, 200);
  }

  function setElevationModal(open) {
    var modal = $('elevation-modal');
    if (!modal) return;
    modal.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (open) requestAnimationFrame(function () { modal.classList.add('open'); });
    else modal.classList.remove('open');
  }

  // ============================================================
  // 日志渲染
  // ============================================================

  function classifyLog(msg) {
    if (/失败|错误|异常|超时|无法/.test(msg)) return 'error';
    if (/取消|跳过|警告|回退/.test(msg)) return 'warning';
    if (/完成|最优|已更新|已还原|已写入|成功/.test(msg)) return 'success';
    return 'info';
  }

  function nearLogBottom() {
    var box = $('log-box');
    if (!box) return true;
    return box.scrollHeight - box.scrollTop - box.clientHeight < 42;
  }

  function makeLogRow(text, animate) {
    var raw = String(text || '');
    var match = /^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/.exec(raw);
    var ts = match ? match[1] : '';
    var msg = match ? match[2] : raw;
    var row = el('div', 'cdn-log-line ' + classifyLog(msg) + (animate ? ' is-new' : ''));
    if (ts) row.appendChild(el('span', 'cdn-log-ts', ts));
    row.appendChild(el('span', 'cdn-log-msg', msg));
    return row;
  }

  function updateLogCount() {
    var count = $('log-count');
    if (count) count.textContent = String(state.logs.length);
  }

  function scrollLogBottom() {
    var box = $('log-box');
    if (box) box.scrollTop = box.scrollHeight;
  }

  function replaceLogs(lines) {
    var box = $('log-box');
    state.logs = (Array.isArray(lines) ? lines : []).slice(-300);
    if (!box) return;
    clear(box);
    if (!state.logs.length) {
      box.appendChild(el('div', 'cdn-empty', '等待日志'));
      updateLogCount();
      return;
    }
    var fragment = document.createDocumentFragment();
    state.logs.forEach(function (line) {
      fragment.appendChild(makeLogRow(line, false));
    });
    box.appendChild(fragment);
    updateLogCount();
    scrollLogBottom();
  }

  function syncLogs(lines) {
    var incoming = (Array.isArray(lines) ? lines : []).slice(-300);
    var same = incoming.length === state.logs.length &&
      incoming.every(function (line, i) { return line === state.logs[i]; });
    if (same) return;

    if (incoming.length >= state.logs.length &&
        state.logs.every(function (line, i) { return line === incoming[i]; })) {
      var box = $('log-box');
      var stick = nearLogBottom();
      if (box) {
        var placeholder = box.querySelector('.cdn-empty');
        if (placeholder && incoming.length > state.logs.length) box.removeChild(placeholder);
        for (var i = state.logs.length; i < incoming.length; i++) {
          box.appendChild(makeLogRow(incoming[i], true));
        }
        while (box.children.length > 300) box.removeChild(box.firstChild);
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
    var box = $('log-box');
    if (box) {
      var placeholder = box.querySelector('.cdn-empty');
      if (placeholder) box.removeChild(placeholder);
      box.appendChild(makeLogRow(text, true));
      while (box.children.length > 300) box.removeChild(box.firstChild);
    }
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
    var next = Object.assign({}, cur, {
      status: payload.status || cur.status,
      stage: payload.stage || cur.stage,
      message: payload.message || cur.message,
      progress: {
        current: Number(payload.current) || 0,
        total: Number(payload.total) || 0,
        domain: payload.domain || '',
        phase: payload.phase || '',
        stage_progress: Number(payload.stage_progress),
        overall: Number(payload.overall)
      }
    });
    state.status = next;
    renderModes();
    renderProgress();
    renderSteps();
    renderButtons();
    updateResultChips();
  }

  // ============================================================
  // 渲染：模式 / 按钮
  // ============================================================

  function renderModes() {
    var mode = isBusy() ? currentMode() : state.selectedMode;
    var meta = MODES[mode] || MODES.full;
    var list = $('cdn-mode-list');
    if (list) {
      Array.prototype.forEach.call(list.querySelectorAll('.cdn-mode'), function (btn) {
        var active = btn.dataset.mode === mode;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.disabled = isBusy() || state.pendingHosts;
      });
    }
    $('cdn-mode-meta').textContent = meta.short;
    $('btn-start').textContent = meta.start;
  }

  function renderButtons() {
    var busy = isBusy();
    $('btn-start').disabled = busy || state.pendingHosts;
    $('btn-cancel').disabled = !busy;
    $('btn-apply').disabled = busy || state.pendingHosts || !hasResults();
    var hosts = state.hosts || {};
    $('btn-restore').disabled = busy || state.pendingHosts || !hosts.backup_exists;
    renderModes();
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
    var overall = Number(p.overall);
    if (!isFinite(overall)) overall = 0;

    if (s.status === 'done') overall = 100;
    else if (s.status === 'idle') overall = 0;
    overall = Math.max(0, Math.min(100, overall));

    var stageKey = s.stage || 'idle';
    var phase = p.phase || '';
    var stageText = STAGE_LABEL[stageKey] || stageKey || '空闲';
    if (stageKey === 'cloudflare' && phase === 'latency') stageText = 'Cloudflare 延迟测速';
    else if (stageKey === 'cloudflare' && phase === 'download') stageText = 'Cloudflare 下载测速';
    var title = '空闲';
    if (s.status === 'starting') title = '准备';
    else if (s.status === 'running') title = stageText;
    else if (s.status === 'done') title = '优选完成';
    else if (s.status === 'cancelled') title = '已取消';
    else if (s.status === 'error') title = '优选失败';

    var trackCls = 'cdn-progress';
    if (s.status === 'done') trackCls += ' ok';
    else if (s.status === 'error') trackCls += ' err';
    else if (s.status === 'cancelled') trackCls += ' warn';

    var message = s.message || '选择模式后开始';
    if (s.status === 'done') {
      message = hasResults()
        ? ('模式: ' + ((MODES[s.mode] || MODES.full).short))
        : '无可用节点';
    }
    if (s.status === 'error' && s.error) message += ': ' + s.error;

    $('progress-title').textContent = title;
    $('progress-message').textContent = message;
    $('progress-pct').textContent = Math.round(overall) + '%';
    $('progress-track').className = trackCls;
    $('progress-fill').style.width = overall.toFixed(1) + '%';
    $('progress-stage').textContent = '阶段：' + stageText;
    $('progress-domain').textContent = (busy && p.domain) ? ('当前 ' + p.domain) : '';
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
    var cfDone = !!s.cf_result;
    var frontDone = Object.keys(s.cloudfront_results || {}).length > 0;
    var nodes = document.querySelectorAll('.cdn-step');

    Array.prototype.forEach.call(nodes, function (node) {
      var step = node.dataset.step;
      var enabled = step === 'cloudflare' ? mode !== 'cfront' : mode !== 'cf';
      var baseDesc = STEP_DESC[step] || '';

      if (!enabled) {
        setStep(node, 'skipped', '跳过', '当前模式不执行');
        return;
      }

      var isDone = step === 'cloudflare' ? cfDone : frontDone;
      var cls = '';
      var label = '待处理';

      if (busy) {
        if (s.stage === step) {
          cls = 'active';
          label = '进行中';
          var p = s.progress || {};
          var stagePct = Number(p.stage_progress);
          if (isFinite(stagePct)) {
            label = Math.round(stagePct) + '%';
          } else if (Number(p.total) > 0) {
            label = Math.round(Number(p.current) / Number(p.total) * 100) + '%';
          }
        } else if (isDone) {
          cls = 'done';
          label = '已完成';
        } else if (step === 'cloudflare' && s.stage === 'cloudfront') {
          cls = 'skipped';
          label = '无结果';
        }
      } else if (s.status === 'done') {
        if (isDone) {
          cls = 'done';
          label = '已完成';
        } else {
          cls = 'skipped';
          label = '无结果';
        }
      } else if (s.status === 'error' || s.status === 'cancelled') {
        if (isDone) {
          cls = 'done';
          label = '已完成';
        } else if (s.stage === step) {
          cls = 'error';
          label = s.status === 'cancelled' ? '已取消' : '失败';
        } else {
          cls = 'skipped';
          label = '未执行';
        }
      }

      setStep(node, cls, label, baseDesc);
    });
  }

  // ============================================================
  // 渲染：hosts
  // ============================================================

  function renderHosts() {
    var info = state.hosts || {};
    var pathCode = $('hosts-path');
    pathCode.textContent = info.hosts_path || '—';
    pathCode.title = info.hosts_path || '';
    $('hosts-backup-state').textContent = info.backup_exists ? '可还原' : '无备份';

    var adminChip = $('hosts-admin-chip');
    if (info.error) {
      adminChip.textContent = '读取失败';
      adminChip.className = 'cdn-chip small err';
      adminChip.title = info.error;
    } else if (info.is_admin) {
      adminChip.textContent = '管理员';
      adminChip.className = 'cdn-chip small ok';
      adminChip.title = '当前具备管理员权限';
    } else {
      adminChip.textContent = '自动提权';
      adminChip.className = 'cdn-chip small warn';
      adminChip.title = '写入或还原 hosts 时自动请求管理员权限';
    }

    var entries = info.entries || {};
    fillHostList($('hosts-cf-list'), entries.cf || []);
    fillHostList($('hosts-amazon-list'), entries.amazon || []);
  }

  function fillHostList(box, entries) {
    if (!box) return;
    clear(box);
    if (!entries.length) {
      box.appendChild(el('span', 'cdn-empty-inline', '暂无条目'));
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

  // ============================================================
  // 渲染：结果卡片
  // ============================================================

  async function copyText(text) {
    if (!text) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(String(text));
        toast('已复制 ' + text, 'success');
        return;
      }
    } catch (e) {
      // file:// 环境可能禁用 navigator.clipboard，走隐藏 textarea 兜底。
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
      toast('已复制 ' + text, 'success');
    } catch (e) {
      toast('复制失败: ' + errText(e), 'error');
    }
  }

  function makeIpRow(ip) {
    var row = el('div', 'cdn-ip-row');
    var ipNode = el('div', 'cdn-ip', ip || '—');
    ipNode.title = ip || '';
    var copyBtn = el('button', 'cdn-copy-btn');
    copyBtn.type = 'button';
    copyBtn.title = '复制 IP';
    copyBtn.setAttribute('aria-label', '复制 IP');
    copyBtn.innerHTML = COPY_ICON_SVG;
    copyBtn.addEventListener('click', function () { copyText(ip); });
    row.appendChild(ipNode);
    row.appendChild(copyBtn);
    return row;
  }

  function makeMetrics(items) {
    var grid = el('div', 'cdn-metrics');
    items.forEach(function (item) {
      var box = el('div', 'cdn-metric' + (item.highlight ? ' highlight' : ''));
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

  function makeEmpty(text) {
    return el('div', 'cdn-empty', text);
  }

  function makeBusy(text) {
    var box = el('div', 'cdn-empty cdn-busy');
    var spinner = el('span', 'cdn-spinner');
    spinner.setAttribute('aria-hidden', 'true');
    box.appendChild(spinner);
    box.appendChild(el('span', '', text));
    return box;
  }

  function renderCfResult() {
    var s = state.status || {};
    var result = s.cf_result || null;
    var chip = $('cf-result-chip');
    var body = $('cf-result-body');
    var sig = JSON.stringify([result, s.status, s.stage, s.mode]);

    var chipText = '未优选';
    var chipCls = '';
    if (result) {
      chipText = '已优选';
      chipCls = 'ok';
    } else if (isBusy()) {
      if (s.stage === 'cloudflare') { chipText = '测速中'; chipCls = 'busy'; }
      else if (s.stage === 'cloudfront') { chipText = '无结果'; chipCls = 'warn'; }
    } else if (s.status === 'done' && (s.mode === 'full' || s.mode === 'quick' || s.mode === 'cf')) {
      chipText = '无结果';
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
      if (isBusy() && s.stage === 'cloudflare') {
        body.appendChild(makeBusy('正在测速'));
      } else {
        body.appendChild(makeEmpty('暂无结果'));
      }
      return;
    }

    body.appendChild(makeIpRow(result.ip));
    var quickMode = s.mode === 'quick';
    var metrics = [
      {
        k: '平均延迟',
        v: fmtMs(result.avg_latency_ms),
        cls: latencyClass(result.avg_latency_ms)
      },
      {
        k: '下载速度',
        v: fmtSpeed(result.download_mbps, quickMode),
        cls: quickMode ? 'dim' : 'good',
        highlight: true
      },
      {
        k: '丢包率',
        v: fmtPct(result.loss_rate),
        cls: result.loss_rate > 0.1 ? 'warn' : ''
      }
    ];
    if (result.region && result.region !== 'N/A') {
      metrics.push({ k: '地区', v: result.region });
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

    var names = Object.keys(endpoints);
    if (!names.length) return;

    var sig = JSON.stringify([
      endpoints, results, s.status, s.stage, s.mode,
      s.progress && s.progress.domain
    ]);
    if (state.renderSigs.cfront === sig) return;
    state.renderSigs.cfront = sig;
    clear(box);

    names.forEach(function (name) {
      var ep = endpoints[name] || {};
      var result = results[name] || null;
      if (!result && ep.domain) result = results[ep.domain] || null;

      var card = el('article', 'cdn-card cdn-result-card');
      var head = el('div', 'cdn-card-head');
      head.appendChild(el('span', 'cdn-card-title', 'CloudFront · ' + endpointLabel(name)));
      var chip = el('span', 'cdn-chip small');
      if (result) {
        chip.textContent = '已优选';
        chip.className = 'cdn-chip small ok';
      } else if (isBusy()) {
        if (s.stage === 'cloudfront' && s.progress && s.progress.domain === ep.domain) {
          chip.textContent = '探测中';
          chip.className = 'cdn-chip small busy';
        } else {
          chip.textContent = '待处理';
        }
      } else if (s.status === 'done' || s.status === 'error' || s.status === 'cancelled') {
        chip.textContent = '无结果';
        chip.className = 'cdn-chip small warn';
      } else {
        chip.textContent = '未优选';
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
        var activeProbe = isBusy() && s.stage === 'cloudfront' &&
          s.progress && s.progress.domain === ep.domain;
        var waitProbe = isBusy() && s.stage === 'cloudfront' && !activeProbe;
        if (activeProbe) {
          body.appendChild(makeBusy('正在检测'));
        } else if (waitProbe) {
          body.appendChild(makeEmpty('等待探测'));
        } else {
          var emptyText = '暂无结果';
          if (!isBusy() && s.status && s.status !== 'idle') {
            emptyText = '无可用节点';
          }
          body.appendChild(makeEmpty(emptyText));
        }
      } else {
        body.appendChild(makeIpRow(result.ip));
        var attempts = Number(result.attempts) || 0;
        var success = Number(result.success_count) || 0;
        body.appendChild(makeMetrics([
          {
            k: '中位延迟',
            v: fmtMs(result.median_latency_ms),
            cls: latencyClass(result.median_latency_ms),
            highlight: true
          },
          {
            k: '最差延迟',
            v: fmtMs(result.worst_latency_ms),
            cls: latencyClass(result.worst_latency_ms, 450)
          },
          {
            k: '成功次数',
            v: attempts > 0 ? (success + ' / ' + attempts) : String(success),
            cls: attempts > 0 && success >= Math.min(2, attempts) ? 'good' : ''
          }
        ]));
      }
      card.appendChild(body);
      box.appendChild(card);
    });
  }

  function updateResultChips() {
    var s = state.status || {};
    var chip = $('cf-result-chip');
    if (!chip || s.cf_result) return;
    if (isBusy()) {
      if (s.stage === 'cloudflare') {
        chip.textContent = '测速中';
        chip.className = 'cdn-chip small busy';
      } else if (s.stage === 'cloudfront') {
        chip.textContent = '无结果';
        chip.className = 'cdn-chip small warn';
      }
    }
  }

  function renderAll() {
    renderModes();
    renderProgress();
    renderSteps();
    renderHosts();
    renderCfResult();
    renderCloudFrontResults();
    renderButtons();
  }

  // ============================================================
  // 操作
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

  async function onStart() {
    var mode = state.selectedMode;
    try {
      var res = await callApi('start_optimization', mode);
      if (!res || res.ok === false) {
        toast((res && res.error) || '启动失败', 'error');
        return;
      }
      state.status = Object.assign({}, state.status || {}, {
        status: 'starting',
        mode: mode,
        stage: 'starting',
        message: '准备',
        error: '',
        progress: {
          current: 0,
          total: 0,
          domain: '',
          phase: '',
          stage_progress: 0,
          overall: 0
        },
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
      schedulePoll(100);
    } catch (e) {
      toast('启动失败: ' + errText(e), 'error');
    }
  }

  async function onCancel() {
    try {
      var res = await callApi('cancel_optimization');
      if (!res || res.ok === false) {
        toast((res && res.error) || '取消失败', 'error');
        return;
      }
      if (state.status) state.status.message = '正在取消任务';
      renderProgress();
    } catch (e) {
      toast('取消失败: ' + errText(e), 'error');
    }
  }

  async function onApply() {
    if (state.pendingHosts) return;
    state.pendingHosts = true;
    renderButtons();
    var needElevation = (state.hosts || {}).is_admin === false;
    if (needElevation) setElevationModal(true);
    try {
      var res = await callApi('apply_hosts');
      if (!res || res.ok === false) {
        toast((res && res.error) || '写入 hosts 失败', 'error');
        return;
      }
      toast((res && res.message) || '已写入 hosts', 'success');
      await refreshStatus(true);
    } catch (e) {
      toast('写入 hosts 失败: ' + errText(e), 'error');
    } finally {
      if (needElevation) setElevationModal(false);
      state.pendingHosts = false;
      renderButtons();
    }
  }

  async function doRestore() {
    if (state.pendingHosts) return;
    state.pendingHosts = true;
    renderButtons();
    var needElevation = (state.hosts || {}).is_admin === false;
    if (needElevation) setElevationModal(true);
    try {
      var res = await callApi('restore_hosts');
      if (!res || res.ok === false) {
        toast((res && res.error) || '还原 hosts 失败', 'error');
        return;
      }
      toast((res && res.message) || '已还原 hosts', 'success');
      await refreshStatus(true);
    } catch (e) {
      toast('还原 hosts 失败: ' + errText(e), 'error');
    } finally {
      if (needElevation) setElevationModal(false);
      state.pendingHosts = false;
      renderButtons();
    }
  }

  function onRestoreClick() {
    openModal(
      '还原 hosts',
      '使用 hosts 备份覆盖当前文件并移除受管映射。',
      '确认还原',
      doRestore
    );
  }

  // ============================================================
  // 轮询与事件
  // ============================================================

  function schedulePoll(delay) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(pollStatus, delay || (isBusy() ? 500 : 1500));
  }

  async function pollStatus() {
    if (!state.apiReady) {
      schedulePoll(800);
      return;
    }
    if (state.pollBusy) {
      schedulePoll(300);
      return;
    }
    state.pollBusy = true;
    try {
      await refreshStatus(true);
    } finally {
      state.pollBusy = false;
      schedulePoll(isBusy() ? 500 : 1500);
    }
  }

  function startPolling() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    schedulePoll(800);
  }

  window.__cdnOnEvent = function (event, payload) {
    if (event === 'cdn_optimizer_state') {
      applySnapshot(payload);
      schedulePoll(isBusy() ? 400 : 1200);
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
  // 事件绑定与启动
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

    $('btn-start').addEventListener('click', onStart);
    $('btn-cancel').addEventListener('click', onCancel);
    $('btn-apply').addEventListener('click', onApply);
    $('btn-restore').addEventListener('click', onRestoreClick);

    $('modal-cancel').addEventListener('click', function () { closeModal(false); });
    $('modal-ok').addEventListener('click', function () { closeModal(true); });
    $('confirm-modal').addEventListener('click', function (ev) {
      if (ev.target === $('confirm-modal')) closeModal(false);
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && $('confirm-modal').classList.contains('open')) {
        closeModal(false);
      }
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
      toast('pywebview 接口未就绪', 'error');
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
      toast('读取状态失败: ' + errText(e), 'error');
      schedulePoll(1200);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
