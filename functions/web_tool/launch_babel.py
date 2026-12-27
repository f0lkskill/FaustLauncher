"""web_tool 子模块：兼容旧的 launch_babel 入口，改为打开独立 CDN 优选窗口。"""

from typing import Any


def launch_babel(mode: str = "full") -> dict[str, Any]:
    """打开零协会 CDN 优选独立窗口；打不开时回退后台任务。

    保留 ``mode`` 参数是为了兼容旧调用方；独立窗口内可自由切换模式。
    """
    try:
        from functions.pages.tools.cdn_optimizer_window import open_cdn_optimizer_window

        if open_cdn_optimizer_window():
            print("零协会 CDN 优选窗口已启动")
            return {"ok": True, "mode": mode, "window": True}
    except (ImportError, OSError, RuntimeError) as exc:
        print(f"打开 CDN 优选窗口失败，回退后台任务: {type(exc).__name__}: {exc}")

    from functions.web_tool.cdn_optimizer import start_cdn_optimization

    try:
        result = start_cdn_optimization(mode)
        if result.get("ok"):
            print(f"CDN 优选任务已启动（模式: {mode}）")
        else:
            print(f"启动 CDN 优选失败: {result.get('error')}")
        return {**result, "window": False}
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"启动 BABEL 工具失败: {type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


if __name__ == "__main__":
    launch_babel()
