/* ==============================================================================
 * js/features/pipeline.js — 启动/汉化更新流水线
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 步骤条渲染与状态推进(准备→下载→资源→气泡→安装→更新插件Mod→启动)
 *   · 关键字兜底解析(日志关键字 → 步骤推进)
 *   · 流水线卡显隐的 FLIP 布局过渡
 * 本文件提供:
 *  函数: flipGridBelow / pipelineReset / setStep / setPipelineStepDone / pipelineAdvance / pipelineError / pipelineDone / pipelineAborted / finishPipelineUI / pipelineIdle / applyPipeTextHints / handlePipelineLog
 *  状态/常量: KEYWORD_MAP / PIPE_TEXT_HINTS
 * 依赖: 依赖 bootstrap/state/utils/ui.terminal
 * 加载顺序: 15/22    (拆分自原 app.js 行 576-723)
 * ============================================================================== */
'use strict';

// ---------------- 流水线 ----------------
function flipGridBelow(applyLayoutChange) {
  // FLIP: 流水线卡显隐引起的布局位移, 让下方 grid-2 平滑移动
  const grid = document.querySelector('.grid-2');
  if (!grid) return;
  const before = grid.getBoundingClientRect().top;
  applyLayoutChange();
  const after = grid.getBoundingClientRect().top;
  const dy = before - after;
  if (!dy) return;
  grid.style.transition = 'none';
  grid.style.transform = 'translateY(' + dy + 'px)';
  void grid.offsetWidth;
  grid.style.transition = '';
  grid.style.transform = '';
}

function pipelineReset(withLaunch) {
  clearTimeout(pipeline._hideTimer);
  pipeline._hideTimer = null;
  pipeline.running = true;
  pipeline.currentIdx = -1;
  pipeline.steps = withLaunch ? STEPS_FULL.slice() : STEPS_TRANSLATE.slice();
  const card = $('#pipeline-card');
  flipGridBelow(() => { card.hidden = false; });
  card.classList.remove('visible');
  card.classList.add('running');
  void card.offsetWidth; // 强制 reflow, 保证过渡动画生效
  requestAnimationFrame(() => card.classList.add('visible'));
  const wrap = $('#pipe-steps');
  wrap.innerHTML = '';
  pipeline.steps.forEach((s, i) => {
    const el = document.createElement('div');
    el.className = 'pipe-step';
    el.id = 'pstep-' + i;
    el.innerHTML = '<span class="st-ico">' + iconSvg(s.icon) + '</span><span>' + esc(s.label) + '</span>';
    wrap.appendChild(el);
  });
  // 第一步立即高亮 (修复: 此前 prepare 永远不会被点亮, 看起来第一/二步顺序反了)
  pipeline.currentIdx = 0;
  setStep(0, 'active');
  updatePipeDetail(pipeline.steps[0].key);
  hidePipeDownloadProgress();
}

function setStep(i, state) {
  const el = document.getElementById('pstep-' + i);
  if (!el) return;
  el.className = 'pipe-step ' + state;
}

function setPipelineStepDone(i, isDone) {
  if (i < 0) return;
  for (let j = 0; j <= i; j++) setStep(j, isDone ? 'done' : 'active');
  pipeline.currentIdx = Math.max(pipeline.currentIdx, i);
}

function pipelineAdvance() {
  const idx = pipeline.currentIdx + 1;
  if (idx >= pipeline.steps.length) return;
  pipeline.currentIdx = idx;
  setStep(idx, 'active');
  updatePipeDetail(pipeline.steps[idx].key);
}

function pipelineError(detail) {
  // 状态统一由右侧详情面板显示
  const icoEl = $('#pipe-detail-ico'), txtEl = $('#pipe-detail-text');
  if (icoEl) { icoEl.innerHTML = iconSvg('harm'); icoEl.dataset.task = ''; }
  if (txtEl) {
    txtEl.textContent = detail
      ? ('启动过程中出现错误: ' + String(detail))
      : '启动过程中出现错误, 详见终端';
  }
  hidePipeDownloadProgress();
  const i = pipeline.currentIdx;
  if (i >= 0) setStep(i, 'error'); // 标记出错步骤并停止旋转动画
  finishPipelineUI();
  // 错误展示片刻后自动收尾，避免流程卡在错误面板无法回到初始状态
  clearTimeout(pipeline._hideTimer);
  pipeline._hideTimer = setTimeout(() => pipelineIdle(), 4000);
}

// 流程收尾统一入口: 复位运行标志 + 恢复按钮形态。
// 用 syncLaunchButtons 而不是直接置 disabled=false, 这样"游戏仍在运行"时
// 启动按钮会正确回到"关闭游戏"而不是"启动游戏"。
function finishPipelineUI() {
  pipeline.running = false;
  const card = $('#pipeline-card');
  if (card) card.classList.remove('running');
  // 已收尾: 停掉状态收敛轮询, 避免定时器空转
  if (typeof stopPipelineWatch === 'function') stopPipelineWatch();
  if (typeof launchBtnState !== 'undefined') {
    launchBtnState.pipeline = false;
    launchBtnState.pipelineKind = null;
  }
  // 先用当前状态立即渲染一次: 按钮马上恢复, 不必等 syncLaunchButtons 那次异步回读
  // (回读要等一个后端往返, 期间按钮会一直停在中止态)
  if (typeof renderLaunchButtons === 'function') renderLaunchButtons();
  if (typeof syncLaunchButtons === 'function') syncLaunchButtons();
  else setPipelineButtonsDisabled(false);
}

function pipelineDone() {
  pipeline.running = false;
  pipeline.steps.forEach((_, i) => setStep(i, 'done'));
  const icoEl = $('#pipe-detail-ico'), txtEl = $('#pipe-detail-text');
  if (icoEl) { icoEl.innerHTML = iconSvg('fileSuccess'); icoEl.dataset.task = ''; }
  // 区分流程: 含"启动游戏"步骤的是完整启动流程, 否则是汉化更新流程
  const isLaunchFlow = pipeline.steps.some(s => s.key === 'launch');
  if (txtEl) txtEl.textContent = isLaunchFlow ? '启动流程全部完成' : '汉化更新完成';
  hidePipeDownloadProgress();
  finishPipelineUI();
  clearTimeout(pipeline._hideTimer);
  pipeline._hideTimer = setTimeout(() => pipelineIdle(), 1500);
}

// 流程被用户中止: 不显示"完成", 也不显示"错误", 只标明已中止
function pipelineAborted() {
  pipeline.running = false;
  const icoEl = $('#pipe-detail-ico'), txtEl = $('#pipe-detail-text');
  if (icoEl) { icoEl.innerHTML = iconSvg('close'); icoEl.dataset.task = ''; }
  if (txtEl) txtEl.textContent = '流程已中止';
  hidePipeDownloadProgress();
  finishPipelineUI();
  clearTimeout(pipeline._hideTimer);
  pipeline._hideTimer = setTimeout(() => pipelineIdle(), 1500);
}

function pipelineIdle() {
  // 流程回归初始状态: 流水线卡滑出消失, 复位进度
  clearTimeout(pipeline._hideTimer);
  const card = $('#pipeline-card');
  card.classList.remove('visible', 'running');
  pipeline.running = false;
  pipeline.currentIdx = -1;
  const wrap = $('#pipe-steps');
  if (wrap) wrap.innerHTML = '';
  const icoEl = $('#pipe-detail-ico');
  if (icoEl) icoEl.dataset.task = '';
  hidePipeDownloadProgress();
  setTimeout(() => {
    flipGridBelow(() => { card.hidden = true; });
  }, 350);
}

const KEYWORD_MAP = [
  { k: 'download', re: /开始下载汉化包|下载翻译资源/ },
  { k: 'resource', re: /汉化包下载完成|检查资源/ },
  { k: 'install', re: /气泡文本载入完成|检测到新的汉化版本|安装到|复制汉化文件|最新版本/ },
  { k: 'mods', re: /汉化下载及处理全部完成|重载插件|加载.*[Mm]od/ },
  { k: 'launch', re: /启动游戏|正在启动|launch/ },
];

// 轻量细节提示: 匹配日志更新右侧文本, 但绝不推进步骤 (步骤完全由后端 _push_step 驱动)
const PIPE_TEXT_HINTS = [
  { re: /转码/, text: 'OurPlay 汉化包转码中, 请稍候...' },
  { re: /核对汉化版本/, text: '正在核对汉化版本...' },
  { re: /检测到新的汉化版本/, text: '发现新版汉化, 正在应用更新...' },
  { re: /已是最新版本，无需更新|已是最新版本, 无需更新/, text: '汉化已是最新, 正在校验文件...' },
  { re: /解压/, text: '正在解压文件...' },
  { re: /合并汉化文件|安装到|写入汉化文件|复制汉化文件/, text: '正在将汉化文件合并到游戏目录...' },
  { re: /写回本地版本信息/, text: '正在登记汉化版本信息...' },
  { re: /更新字体资源|ChineseFont/, text: '正在更新字体资源...' },
  { re: /清理下载缓存|清理中间产物/, text: '正在清理下载缓存...' },
  { re: /对比云端插件与 Mod 版本|均为最新版本/, text: '插件与 Mod 均为最新版本' },
  { re: /重载插件/, text: '正在重载插件...' },
];

function applyPipeTextHints(line) {
  const txtEl = $('#pipe-detail-text');
  if (!txtEl) return;
  for (const h of PIPE_TEXT_HINTS) {
    if (h.re.test(line)) { txtEl.textContent = h.text; return; }
  }
}

function handlePipelineLog(line) {
  if (!pipeline.running) return;
  // 这里**只**做文本细节提示, 不再按"失败/错误"字样杀流水线。
  // 原因: 日志里带这些字样的多半是可重试的中间状态 —— 蓝奏云直链解析失败后会自动
  // 回退原链接(业务上照样成功)、气泡文件转移失败后还有资源包补下载等。早期按文本
  // 判定失败会执行 pipelineError() → pipeline.running=false, 而 finishPipelineUI()
  // 里的 syncLaunchButtons() 又会从后端读回 running:true, 按钮弹回"中止启动";
  // 紧接着下一个 step 事件走进 bridge.js 的"未启动就自动建流水线"分支, 把面板重建成
  // 汉化更新的 5 步表 —— 表现就是"点了启动游戏, 面板却在装汉化"。
  // 现在失败一律由后端显式事件驱动: pipeline_done / pipeline_aborted / pipeline_error。
  applyPipeTextHints(line);
}
