"""回归：Assets 缓存元数据清理与孤儿 .bank.orig 处理。"""

import json
import os
import shutil
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from functions.base.common.asset_info import clean_asset_info_files
from functions.extension.mod import mod_utils


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def check_asset_info(root):
    pkg = os.path.join(root, "pkg")
    _write(os.path.join(pkg, "Assets", "a", "__info"))
    _write(os.path.join(pkg, "Assets", "b", "bundle_info"))
    _write(os.path.join(pkg, "Assets", "b", "bundle_info.bak"))
    _write(os.path.join(pkg, "Assets", "c", "__data"))
    _write(os.path.join(pkg, "Assets", "c", "x_info.keep"))
    removed = clean_asset_info_files(pkg)
    assert removed == 2, removed
    assert not os.path.exists(os.path.join(pkg, "Assets", "a", "__info"))
    assert not os.path.exists(os.path.join(pkg, "Assets", "b", "bundle_info"))
    assert os.path.exists(os.path.join(pkg, "Assets", "b", "bundle_info.bak"))
    assert os.path.exists(os.path.join(pkg, "Assets", "c", "__data"))
    assert os.path.exists(os.path.join(pkg, "Assets", "c", "x_info.keep"))


def check_orphan_bank(root):
    target_root = os.path.join(root, "mods")
    desktop = os.path.join(root, "game", "LimbusCompany_Data", "StreamingAssets",
                           "Assets", "Sound", "FMODBuilds", "Desktop")
    os.makedirs(target_root)
    os.makedirs(desktop)

    def bank(name, data):
        _write(os.path.join(desktop, name + ".bank"), data)
        _write(os.path.join(target_root, name + ".bank.orig"), data)

    bank("same", b"AAA")                  # 目标已是原版 -> 删备份
    bank("diff", b"ORIG")                 # 目标被改写 -> 还原后删备份
    _write(os.path.join(desktop, "diff.bank"), b"MODDED")
    bank("active", b"AAA")                # 清单仍引用 -> 保留
    bank("manual", b"AAA")                # 有效 .rebank 的 base_bank -> 保留
    manual_rebank = os.path.join(target_root, "某个Mod_manual.rebank")
    os.makedirs(target_root, exist_ok=True)
    with zipfile.ZipFile(manual_rebank, "w") as zf:
        zf.writestr("rebank.json", json.dumps({"base_bank": "manual"}))
    bank("missing", b"AAA")               # 目标不存在 -> 删备份
    os.remove(os.path.join(desktop, "missing.bank"))

    class _FakeSettings:
        def get_setting(self, key):
            return os.path.join(root, "game")

    old_settings = mod_utils.SettingsManager
    mod_utils.SettingsManager = _FakeSettings
    try:
        mgr = mod_utils.ModManager()
        mgr.get_mod_directory = lambda: target_root
        cleaned = mgr._cleanup_orphan_bank_backups({"active.bank"})
    finally:
        mod_utils.SettingsManager = old_settings

    assert cleaned == 3, cleaned
    assert not os.path.exists(os.path.join(target_root, "same.bank.orig"))
    assert not os.path.exists(os.path.join(target_root, "diff.bank.orig"))
    assert open(os.path.join(desktop, "diff.bank"), "rb").read() == b"ORIG"
    assert os.path.exists(os.path.join(target_root, "active.bank.orig"))
    assert os.path.exists(os.path.join(target_root, "manual.bank.orig"))
    assert not os.path.exists(os.path.join(target_root, "missing.bank.orig"))

    # 存在无法解析的 .rebank 时必须跳过整轮孤儿清理，避免误还原仍可能
    # 被该包引用的 bank。
    _write(os.path.join(target_root, "broken.rebank"), b"not a zip")
    _write(os.path.join(desktop, "orphan2.bank"), b"MODDED")
    _write(os.path.join(target_root, "orphan2.bank.orig"), b"ORIG")
    cleaned = mgr._cleanup_orphan_bank_backups({"active.bank"})
    assert cleaned == 0, cleaned
    assert os.path.exists(os.path.join(target_root, "orphan2.bank.orig"))
    assert open(os.path.join(desktop, "orphan2.bank"), "rb").read() == b"MODDED"


def main():
    root = tempfile.mkdtemp(prefix="fl_asset_clean_")
    try:
        check_asset_info(root)
        check_orphan_bank(root)
        print("Passed asset info cleanup and orphan bank backups")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
