"""回归：删除 Mod 与无 Mod 时的资源还原、孤儿缓存/音效备份清理。"""

import json
import os
import shutil
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from functions.base.game import mod_force_uninstall as mfu
from functions.extension.mod import mod_utils


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)


def _write_zip(path, entries):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


class _FakeSettings:
    def __init__(self, game_path):
        self.game_path = game_path

    def get_setting(self, key):
        return self.game_path if key == "game_path" else None


def _desktop(game):
    return os.path.join(
        game, "LimbusCompany_Data", "StreamingAssets", "Assets",
        "Sound", "FMODBuilds", "Desktop",
    )


def _cache_file(root, hash1, hash2, name):
    return os.path.join(
        root, "LocalLow", "Unity", "ProjectMoon_LimbusCompany",
        hash1, hash2, name,
    )


def main():
    root = tempfile.mkdtemp(prefix="fl_mod_resource_")
    old_appdata = os.environ.get("APPDATA")
    old_cwd = os.getcwd()
    old_settings = mod_utils.SettingsManager
    old_mfu_settings = mfu.get_settings_manager
    old_launcher_mods = mfu.launcher_mods_dir
    try:
        appdata = os.path.join(root, "appdata")
        target_root = os.path.join(appdata, "LimbusCompanyMods")
        launcher = os.path.join(root, "launcher")
        launcher_mods = os.path.join(launcher, "mods")
        game = os.path.join(root, "game")
        desktop = _desktop(game)
        os.makedirs(target_root, exist_ok=True)
        os.makedirs(desktop, exist_ok=True)
        os.makedirs(launcher, exist_ok=True)
        os.environ["APPDATA"] = appdata
        os.chdir(launcher)

        fake = _FakeSettings(game)
        mod_utils.SettingsManager = lambda: fake
        mfu.get_settings_manager = lambda: fake
        mfu.launcher_mods_dir = lambda: launcher_mods

        # Mod A / B 都投放 carra2 与共享同一个音效 bank，测试单独删除时互不影响。
        for mod_name, hash1 in (("A", "hashA1"), ("B", "hashB1")):
            mod_path = os.path.join(launcher_mods, mod_name)
            _write_json(os.path.join(mod_path, "mod_info.json"), {
                "name": mod_name,
                "settings": {"enable": True},
                "file_names": [f"{mod_name}_bundle.carra2", "Vo_shared.rebank"],
            })
            _write_zip(
                os.path.join(mod_path, f"{mod_name}_bundle.carra2"),
                {f"{hash1}/{hash1}2/0.1": b"x"},
            )
            _write_zip(
                os.path.join(mod_path, "Vo_shared.rebank"),
                {"rebank.json": json.dumps({"base_bank": "Shared"}).encode()},
            )
            _write_zip(
                os.path.join(target_root, f"{mod_name}_{mod_name}_bundle.carra2"),
                {f"{hash1}/{hash1}2/0.1": b"x"},
            )
            _write_zip(
                os.path.join(target_root, f"{mod_name}_Vo_shared.rebank"),
                {"rebank.json": json.dumps({"base_bank": "Shared"}).encode()},
            )
            _write(_cache_file(root, hash1, f"{hash1}2", "__data"), b"MOD_" + mod_name.encode())
            _write(_cache_file(root, hash1, f"{hash1}2", "__original"), b"ORIG_" + mod_name.encode())

        shared_bank = os.path.join(desktop, "Shared.bank")
        shared_orig = os.path.join(target_root, "Shared.bank.orig")
        _write(shared_bank, b"MODDED_SHARED")
        _write(shared_orig, b"ORIG_SHARED")

        # 删除 A：还原 A 的 carra2；共享 bank 也还原原版，但因 B 仍启用而
        # 保留 `.bank.orig`，避免之后卸载 B 时失去原版备份。
        result = mfu.force_uninstall_mod("A", log=lambda *_: None)
        assert result["ok"], result
        assert _read(_cache_file(root, "hashA1", "hashA12", "__data")) == b"ORIG_A"
        assert not os.path.exists(_cache_file(root, "hashA1", "hashA12", "__original"))
        assert _read(_cache_file(root, "hashB1", "hashB12", "__data")) == b"MOD_B"
        assert os.path.exists(_cache_file(root, "hashB1", "hashB12", "__original"))
        assert _read(shared_bank) == b"ORIG_SHARED"
        assert os.path.exists(shared_orig)
        assert not os.path.exists(os.path.join(target_root, "A_A_bundle.carra2"))
        assert not os.path.exists(os.path.join(target_root, "A_Vo_shared.rebank"))
        assert os.path.exists(os.path.join(target_root, "B_B_bundle.carra2"))
        assert os.path.exists(os.path.join(target_root, "B_Vo_shared.rebank"))
        shutil.rmtree(os.path.join(launcher_mods, "A"))

        # 删除 B：B 的 carra2 与共享 bank 都应还原，.bank.orig 用完删除。
        result = mfu.force_uninstall_mod("B", log=lambda *_: None)
        assert result["ok"], result
        assert _read(_cache_file(root, "hashB1", "hashB12", "__data")) == b"ORIG_B"
        assert not os.path.exists(_cache_file(root, "hashB1", "hashB12", "__original"))
        assert _read(shared_bank) == b"ORIG_SHARED"
        assert not os.path.exists(shared_orig)
        assert not os.path.exists(os.path.join(target_root, "B_B_bundle.carra2"))
        assert not os.path.exists(os.path.join(target_root, "B_Vo_shared.rebank"))
        shutil.rmtree(os.path.join(launcher_mods, "B"))

        # 无 Mod 时 load_all_mods：清掉清单里遗留的陈旧投放包，并还原孤儿缓存与备份。
        _write_zip(
            os.path.join(target_root, "Ghost_old.carra2"),
            {"ghosthash/ghost2/0.1": b"x"},
        )
        _write_json(os.path.join(target_root, "launcher_manifest.json"), {
            "Ghost_old.carra2": {
                "kind": "package", "source": "Ghost", "origin": "old.carra2",
            },
            "__meta__": {"version": 2},
        })
        _write(_cache_file(root, "hashC1", "hashC12", "__data"), b"MOD_ORPHAN")
        _write(_cache_file(root, "hashC1", "hashC12", "__original"), b"ORIG_ORPHAN")
        orphan_bank = os.path.join(desktop, "Orphan.bank")
        orphan_orig = os.path.join(target_root, "Orphan.bank.orig")
        _write(orphan_bank, b"MODDED_ORPHAN")
        _write(orphan_orig, b"ORIG_ORPHAN_BANK")

        loaded = mod_utils.ModManager().load_all_mods()
        assert loaded == [], loaded
        assert not os.path.exists(os.path.join(target_root, "Ghost_old.carra2"))
        manifest = json.loads(open(
            os.path.join(target_root, "launcher_manifest.json"),
            "r", encoding="utf-8",
        ).read())
        assert "Ghost_old.carra2" not in manifest, manifest
        assert _read(_cache_file(root, "hashC1", "hashC12", "__data")) == b"ORIG_ORPHAN"
        assert not os.path.exists(_cache_file(root, "hashC1", "hashC12", "__original"))
        assert _read(orphan_bank) == b"ORIG_ORPHAN_BANK"
        assert not os.path.exists(orphan_orig)

        print("Passed mod delete resource cleanup and orphan recovery")
    finally:
        os.chdir(old_cwd)
        if old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = old_appdata
        mod_utils.SettingsManager = old_settings
        mfu.get_settings_manager = old_mfu_settings
        mfu.launcher_mods_dir = old_launcher_mods
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
