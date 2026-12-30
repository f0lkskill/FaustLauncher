"""YisangMirrorFlow 创意工坊包。

打包工作流与扩展工具后端，统一通过 ``python -m functions.workflow.main``
或启动器原生入口 ``--yisang-workflow`` / ``--yisang-worker`` 启动。

模块职责：
- ``core``：包管理、游戏路径、任务状态、启动 worker
- ``worker``：单个包的打包子进程与进度窗口
- ``overview_api``：合并前端的 pywebview API
- ``extension_api``：扩展工具后端（包装 Mod / 插件模板 / 发布）
- ``package_publish``：Mod/插件发布信息提取与上传
- ``main``：命令行 / 独立窗口入口
"""
