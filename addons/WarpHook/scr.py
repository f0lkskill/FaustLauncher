"""WarpHook：插件底层能力（il2cpp 导出 / 注入 / 共享内存 / 共享宿主 / 日志）。

真正的实现在同目录的 ``warphook/`` 包里；这个文件只是入口：

1. 把自己所在目录放进 ``sys.path``，让包能被 import；
2. 接住启动器给的 ``ADDON_ARG``，交给 :func:`warphook.bind`
   （包内模块是正常 import 的，读不到 exec 的那份 globals）；
3. 把能力注册成 ``warp`` 命名空间，别的插件按名字取用。

插件不需要自己的 C 代码：等游戏、注入、挂钩、弹窗、杀进程全由同目录的
``warp_host.dll`` 完成，本包只负责往那块共享内存里写配置。
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 插件重载时启动器会重新 exec 本文件。warphook 包若还留在 sys.modules 里，
# 子模块不会重新执行、模块级单例还是上一份的，重载就变成了空操作 ——
# 所以先把它整个摘掉，让下面的 import 重新走一遍。
for _stale in [n for n in list(sys.modules)
               if n == "warphook" or n.startswith("warphook.")]:
    del sys.modules[_stale]

import warphook  # noqa: E402

warphook.bind(
    addon_name=ADDON_ARG['AddonName'],            # type: ignore[name-defined]
    addon_manager=ADDON_ARG.get('AddonManager'),  # type: ignore[name-defined]
    addon_arg=ADDON_ARG,                          # type: ignore[name-defined]
)

#: 命名空间是否注册成功；失败通常意味着启动器版本太旧（没有 Namespaces 容器）。
REGISTERED = warphook.register()

# WarpHook 是 permanent 插件，不会被启动器重载/卸载。在这里先创建共享映射
# 并持续写心跳，游戏启动时 DLL 才会认为启动器仍在（standalone=0），
# 运行期也才能从启动器侧更新钩子表。
_PRELOAD_HOST = None
try:
    import threading as _threading
    import time as _time
    from warphook import host as _host_mod

    _PRELOAD_HOST = _host_mod.Host(ADDON_ARG['AddonName'], enabled=False)  # type: ignore[name-defined]
    _PRELOAD_HOST.block()

    def _preload_heartbeat():
        while True:
            try:
                _PRELOAD_HOST.beat()
            except Exception:
                pass
            _time.sleep(0.5)

    _threading.Thread(target=_preload_heartbeat,
                      name='WarpHook-preload-heartbeat', daemon=True).start()
except Exception:
    pass

# UI 本地化热重载已归档：能力保留在 warphook/langreload.py，但默认**不自动启用**。
# 需要时由使用者显式调用：
#
#   warphook.langreload.start(host, log=...)
#
# 或者设置下面的开关为 True 后重载插件。这样 WarpHook 不会在后台自动修改
# 游戏语言/文本，也不会注册 TMP 文本改写钩子。
ENABLE_AUTO_UI_LOCALIZATION = False

if ENABLE_AUTO_UI_LOCALIZATION:
    try:
        if _PRELOAD_HOST is not None:
            warphook.langreload.start(
                _PRELOAD_HOST, log=lambda text: print(text, flush=True))
    except Exception as _exc:
        try:
            import traceback as _tb
            warphook.langreload._filelog(
                f'scr.py: langreload.start 失败 {_exc!r}\n{_tb.format_exc()}')
        except Exception:
            pass

#: 插件卸载入口，启动器在卸载时按名字调用。
on_unload = warphook.on_unload
