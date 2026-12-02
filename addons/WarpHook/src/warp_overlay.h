/* warp_overlay.h —— 游戏内 Dear ImGui 外绘模块（C 接口）
 *
 * overlay 完全可选：初始化失败、遇到不支持的渲染后端、或任何绘制异常时，
 * 都只会把自身禁用并记录日志，绝不影响 WarpHook 的钩子与游戏主流程。
 */
#pragma once

#ifdef __cplusplus
extern "C" {
#endif

/* 启动 overlay 工作线程：延迟到游戏渲染管线就绪后 hook Present。
 * 可重复调用，只生效一次。 */
void warp_overlay_start(void);

/* 请求停止（进程退出时调用；不等待渲染线程）。 */
void warp_overlay_stop(void);

/* 运行状态，供宿主/诊断读取：
 * 0 = 未启动, 1 = 等待渲染管线, 2 = 已挂载, 3 = 已禁用（失败或后端不支持） */
int warp_overlay_state(void);

#ifdef __cplusplus
}
#endif
