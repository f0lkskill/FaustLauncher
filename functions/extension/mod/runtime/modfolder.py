import os


# 运行期目录覆盖: 由 main.py 的 --work-dir 参数设置, 或由调用方通过环境变量
# LIMBUS_MODS_DIR 注入。打包模式(yisangmirrorflow)必须能把工作目录指到任意位置,
# 不能再写死 %APPDATA%/LimbusCompanyMods。
_override = None


def set_mod_folder(path):
    """覆盖 mod 工作目录; path 为空时恢复默认(APPDATA)。"""
    global _override
    if path:
        _override = os.path.abspath(os.path.expanduser(str(path)))
        os.makedirs(_override, exist_ok=True)
    else:
        _override = None
    return _override


def get_mod_folder():
    if _override:
        return _override
    if env_dir := os.getenv("LIMBUS_MODS_DIR"):
        return os.path.abspath(os.path.expanduser(env_dir))
    if appdata := os.getenv("APPDATA"):
        return os.path.join(appdata, "LimbusCompanyMods")
    else:
        raise Exception("APPDATA not found")
