"""回归检查: 前后端 JS 推送与主窗口显示/隐藏的安全性。

核心断言:
  * 后端所有推送主窗口 JS 的路径均走 `_push_js_to` 队列，不再直接调用
    pywebview `evaluate_js` (后者是同步 Invoke + 无超时信号量，卡死即拖死
    整条推送泵与主界面);
  * `_js_pump` 给每条任务加超时，单条卡死不会让泵永久冻住;
  * 主窗口显示/隐藏不再对承载 WebView2 的顶层窗口加 WS_EX_LAYERED / 做 alpha
    淡入淡出 (WebView2 官方不支持分层窗口，部分显卡状态下会整窗黑屏);
  * `_on_closing` 不在 UI 线程做 sleep/淡出;
  * 前端 showPathGate() 调用带 .catch，避免未捕获 rejection 触发 [ASYNC] 红蒙版;
  * bootstrap 向后端上报 JS 异常 (report_js_error);
  * 红色蒙版提供关闭/隐藏按钮与 window.__hideJSError() 程序化隐藏;
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP_WEB = ROOT / "functions/pages/app/app_web.py"
BOOTSTRAP = ROOT / "web/app/js/core/bootstrap.js"
APP_JS = ROOT / "web/app/js/app.js"


def read(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def main() -> int:
    errors = []
    web = read(APP_WEB)
    boot = read(BOOTSTRAP)
    app = read(APP_JS)

    def check(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    # 1. 推送函数内部不直接调用 win.evaluate_js (统一走 _push_js_to)
    for name in ("_notify_path_synced", "_notify_res_changed", "_push_event",
                 "push_version_modal"):
        m = re.search(r"def %s\b.*?(?=\n    def |\nclass |\Z)" % name, web,
                      flags=re.S)
        check(m is not None, f"找不到函数 {name}")
        if m:
            body = m.group(0)
            check("win.evaluate_js(" not in body,
                  f"{name} 内部仍直接调用 win.evaluate_js")
            check("_push_js_to" in body,
                  f"{name} 未通过 _push_js_to 推送")

    # 2. 泵加超时与每任务独立线程
    m = re.search(r"def _js_pump\b.*?(?=\n    def |\nclass |\Z)", web, flags=re.S)
    check(m is not None, "找不到 _js_pump")
    if m:
        body = m.group(0)
        check("done.wait(_JS_TASK_TIMEOUT)" in body,
              "_js_pump 未对单任务等待加 _JS_TASK_TIMEOUT 超时")
        check("_JS_TASK_TIMEOUT" in body, "_js_pump 未使用 _JS_TASK_TIMEOUT")

    check("_JS_TASK_TIMEOUT" in web, "缺少 _JS_TASK_TIMEOUT 常量")
    check("_plain_show_window" in web, "缺少 _plain_show_window")
    check("_fade_window(" not in web, "_fade_window 未移除 (主窗口不应再做 alpha 淡出)")

    # 3. _on_closing 不在 UI 线程睡眠/淡出
    m = re.search(r"def _on_closing\b.*?(?=\n    def |\nclass |\Z)", web, flags=re.S)
    check(m is not None, "找不到 _on_closing")
    if m:
        body = m.group(0)
        check("_fade_window(" not in body, "_on_closing 仍调用 _fade_window")
        check("time.sleep" not in body, "_on_closing 仍在 UI 线程 sleep")

    # 4. 后端开放 JS 错误上报
    check("def report_js_error" in web, "缺少 AppApi.report_js_error")
    check("report_js_error(" in boot, "bootstrap 未上报 JS 错误到后端")

    # 5. 前端 showPathGate 带 .catch
    check(re.search(r"showPathGate\(\)\.catch", app) is not None,
          "app.js 中 showPathGate() 未加 .catch")

    # 6. 红色蒙版有关闭按钮与程序化隐藏
    check("__hideJSError" in boot,
          "bootstrap 缺少 window.__hideJSError() 隐藏入口")
    check("js-err-content" in boot,
          "bootstrap 缺少错误浮层内容容器 (按钮应单独存在)")
    check('btn.onclick = function () { box.style.display = \'none\'; }' in boot,
          "bootstrap 缺少关闭按钮的隐藏行为")

    if errors:
        print("FAIL:")
        for e in errors:
            print("  -", e)
        return 1
    print("OK: 前后端 JS 推送与主窗口显示/隐藏安全性检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
