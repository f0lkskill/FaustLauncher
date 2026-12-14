/* ==============================================================================
 * js/ui/scrollbar.js — #main 的覆盖式滚动条
 * ------------------------------------------------------------------------------
 * 职责:
 *   · 隐藏 #main 原生滚动条后, 在内容右侧画一条悬浮胶囊缩略条;
 *   · 鼠标滚轮/键盘滚动照旧, 缩略条只负责"显示位置"和可用鼠标拖动;
 *   · 出现/消失都不参与布局, 内容宽度在有无滚动条时完全一致 —— 设置页这类
 *     右侧带按钮的页面不会再被挤窄或被滚动条盖住。
 * 本文件提供:
 *   initOverlayScrollbars / mountOverlayScrollbar
 * 依赖: 无 (纯 DOM/CSS)
 * 加载顺序: 21/22 (在 UI 组件之后、features 之前, DOM 已就绪时自初始化)
 * ============================================================================== */
'use strict';

// 覆盖式滚动条缩略部分只由 CSS 负责外观, 这里只算位置/尺寸。
function mountOverlayScrollbar(target) {
  if (!target || target.dataset.overlayScrollbar === '1') return target && target._overlayScrollbar || null;
  target.dataset.overlayScrollbar = '1';

  const bar = document.createElement('div');
  bar.className = 'overlay-scrollbar';
  const thumb = document.createElement('div');
  thumb.className = 'overlay-scrollbar-thumb';
  bar.appendChild(thumb);
  document.body.appendChild(bar);

  const EDGE = 4;               // 上下留白, 缩略条不贴边
  const MIN_THUMB = 40;         // 缩略条最短像素
  let hideTimer = 0;
  let dragging = false;
  let dragY = 0;
  let dragScroll = 0;

  function maxScroll() {
    return Math.max(0, target.scrollHeight - target.clientHeight);
  }

  // 只重算几何, 不主动显示 (供 resize / 内容变化 / 页面切换后调用)
  function refresh() {
    const rect = target.getBoundingClientRect();
    const max = maxScroll();
    const trackH = Math.max(0, target.clientHeight - EDGE * 2);
    if (!max || trackH <= 0 || rect.height <= 0) {
      bar.classList.remove('on');
      return;
    }
    const ratio = Math.min(1, target.clientHeight / target.scrollHeight);
    const thumbH = Math.min(trackH, Math.max(MIN_THUMB, Math.round(trackH * ratio)));
    const travel = trackH - thumbH;
    const offset = max ? (target.scrollTop / max) * travel : 0;
    bar.style.top = (rect.top + EDGE) + 'px';
    bar.style.left = (rect.right - 12) + 'px';
    bar.style.height = trackH + 'px';
    thumb.style.height = thumbH + 'px';
    thumb.style.top = offset + 'px';
  }

  // 滚动/悬停/拖拽时显示, 静下来 900ms 后淡出
  function reveal() {
    refresh();
    if (!maxScroll()) return;
    bar.classList.add('on');
    clearTimeout(hideTimer);
    hideTimer = setTimeout(function () {
      if (!dragging && !bar.matches(':hover')) bar.classList.remove('on');
    }, 900);
  }

  function stopDrag() {
    if (!dragging) return;
    dragging = false;
    bar.classList.remove('dragging');
    reveal();
  }

  target.addEventListener('scroll', reveal, { passive: true });
  window.addEventListener('resize', reveal);
  bar.addEventListener('mouseenter', function () {
    clearTimeout(hideTimer);
    if (maxScroll()) bar.classList.add('on');
  });
  bar.addEventListener('mouseleave', reveal);
  thumb.addEventListener('pointerdown', function (e) {
    if (!maxScroll()) return;
    e.preventDefault();
    dragging = true;
    dragY = e.clientY;
    dragScroll = target.scrollTop;
    bar.classList.add('dragging', 'on');
    clearTimeout(hideTimer);
    try { thumb.setPointerCapture(e.pointerId); } catch (err) { /* 忽略 */ }
  });
  thumb.addEventListener('pointermove', function (e) {
    if (!dragging) return;
    const max = maxScroll();
    const travel = Math.max(0, target.clientHeight - EDGE * 2 - thumb.offsetHeight);
    if (!max || !travel) return;
    target.scrollTop = dragScroll + (e.clientY - dragY) * (max / travel);
    refresh();
  });
  thumb.addEventListener('pointerup', stopDrag);
  thumb.addEventListener('pointercancel', stopDrag);

  // 内容高度/页面显隐变化后重算 (只刷新几何, 不把滚动条顶出来)
  if (window.ResizeObserver) new ResizeObserver(refresh).observe(target);
  if (window.MutationObserver) {
    let queued = false;
    new MutationObserver(function () {
      if (queued) return;
      queued = true;
      requestAnimationFrame(function () { queued = false; refresh(); });
    }).observe(target, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
  }
  refresh();

  target._overlayScrollbar = { bar: bar, thumb: thumb, refresh: refresh, reveal: reveal };
  return target._overlayScrollbar;
}

function initOverlayScrollbars() {
  const main = document.querySelector('#main');
  if (!main) return;
  mountOverlayScrollbar(main);
  const api = window.Faust = window.Faust || {};
  api.mainScrollbar = main._overlayScrollbar || null;
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initOverlayScrollbars);
} else {
  initOverlayScrollbars();
}
