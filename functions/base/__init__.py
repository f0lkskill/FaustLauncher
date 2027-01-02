"""启动器基础设施包。

集中放设置管理、路径解析、日志、主题/配色、Steam 定位与绑定、窗口外观、
游戏启动等被各层复用的公共模块。这里只作为包声明，不主动导入子模块，
避免循环依赖和不必要的启动开销。
"""

from os.path import dirname, join

# 旧插件仍使用 functions.base.<模块>，按需加载兼容入口。
__path__.append(join(dirname(__file__), "compat"))
