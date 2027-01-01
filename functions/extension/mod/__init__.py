"""统一 Mod 扩展：Mod 发现、元数据、文件投放/卸载与 pack 皮肤资源加载。"""

from .mod_info import (
    ModInfo,
    discover_mods,
    has_enabled_pack_skins,
    load_mod_info,
    mod_manifest_path,
    update_mod_settings,
)

__all__ = [
    "ModInfo",
    "discover_mods",
    "has_enabled_pack_skins",
    "load_mod_info",
    "mod_manifest_path",
    "update_mod_settings",
]

# Pack route modules are imported lazily by callers because they pull in
# optional Unity/Pillow dependencies at runtime.
