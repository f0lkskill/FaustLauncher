"""web_tool 子模块：兼容旧的 launch_babel 入口，改为调用独立 CDN 优选实现。"""

from typing import Any, Optional


def launch_babel(mode: str = "full") -> dict[str, Any]:
    """启动 CDN 优选后台任务（兼容旧入口，不再拉起外部 LLC_BABEL.exe）。"""
    from functions.web_tool.cdn_optimizer import start_cdn_optimization

    try:
        result = start_cdn_optimization(mode)
        if result.get("ok"):
            print(f"CDN 优选任务已启动（模式: {mode}）")
        else:
            print(f"启动 CDN 优选失败: {result.get('error')}")
        return result
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"启动 BABEL 工具失败: {type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


if __name__ == "__main__":
    launch_babel()
