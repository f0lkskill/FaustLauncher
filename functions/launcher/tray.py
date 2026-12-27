"""系统托盘图标按需创建；创建成功前不要隐藏主窗口，避免应用失去入口。"""

from pathlib import Path
from threading import Event


class Tray:
    """封装 pystray 托盘图标，并把菜单点击转成桌面端动作回调。"""

    def __init__(self, callback):
        self.callback = callback
        self.icon = None

    def show(self):
        """显示或首次创建托盘图标。"""
        if self.icon is not None:
            self.icon.visible = True
            return

        import pystray
        from PIL import Image

        from functions.base.common.path_utils import get_web_root

        def select(action):
            """生成菜单项点击回调：先隐藏图标，再通知桌面端。"""
            def clicked(icon, _item):
                icon.visible = False
                self.callback(action)

            return clicked

        ready = Event()
        menu = pystray.Menu(
            pystray.MenuItem("打开 FaustLauncher", select("restore"), default=True),
            pystray.MenuItem("退出", select("quit")),
        )
        with Image.open(Path(get_web_root("app", "assets", "icon", "icon.png"))) as source:
            icon = pystray.Icon("FaustLauncher", source.copy(), "FaustLauncher", menu)

        def setup(tray):
            """托盘线程启动完成时触发，并唤醒等待中的创建流程。"""
            try:
                tray.visible = True
            finally:
                ready.set()

        icon.run_detached(setup)
        if not ready.wait(3) or not icon.visible:
            icon.stop()
            raise OSError("无法创建托盘图标。")
        self.icon = icon

    def close(self):
        """停止并释放托盘图标。"""
        if self.icon is not None:
            self.icon.stop()
            self.icon = None
