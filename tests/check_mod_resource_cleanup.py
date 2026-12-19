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

        # 未启用且从未投放的 Mod：删除时不得删除原版 bank 或 Unity 缓存。
        u_path = os.path.join(launcher_mods, "U")
        _write_json(os.path.join(u_path, "mod_info.json"), {
            "name": "U",
            "settings": {"enable": False},
            "file_names": ["Orig.bank", "U_bundle.carra2"],
        })
        _write(os.path.join(u_path, "Orig.bank"), b"MOD_ORIG_BANK")
        _write_zip(
            os.path.join(u_path, "U_bundle.carra2"),
            {"hashU1/hashU12/0.1": b"x"},
        )
        orig_bank = os.path.join(desktop, "Orig.bank")
        _write(orig_bank, b"ORIGINAL_BANK")
        _write(_cache_file(root, "hashU1", "hashU12", "__data"), b"ORIGINAL_CACHE")

        result = mfu.force_uninstall_mod("U", log=lambda *_: None)
        assert result["ok"], result
        assert result["uninstalled"] == [], result
        assert _read(orig_bank) == b"ORIGINAL_BANK"
        assert _read(_cache_file(root, "hashU1", "hashU12", "__data")) == b"ORIGINAL_CACHE"
        shutil.rmtree(u_path)

        # 已投放但从未应用（无任何原版备份）：只清投放包，不得删原版资源。
        v_path = os.path.join(launcher_mods, "V")
        _write_json(os.path.join(v_path, "mod_info.json"), {
            "name": "V",
            "settings": {"enable": True},
            "file_names": ["V_bundle.carra2", "V_bank.bank"],
        })
        _write_zip(
            os.path.join(v_path, "V_bundle.carra2"),
            {"hashV1/hashV12/0.1": b"x"},
        )
        _write(os.path.join(v_path, "V_bank.bank"), b"MOD_V_BANK")
        _write_json(os.path.join(target_root, "launcher_manifest.json"), {
            "V_V_bundle.carra2": {
                "kind": "package", "source": "V", "origin": "V_bundle.carra2",
            },
            "V_V_bank.bank": {
                "kind": "package", "source": "V", "origin": "V_bank.bank",
            },
        })
        _write_zip(
            os.path.join(target_root, "V_V_bundle.carra2"),
            {"hashV1/hashV12/0.1": b"x"},
        )
        _write(os.path.join(target_root, "V_V_bank.bank"), b"MOD_V_BANK")
        v_bank = os.path.join(desktop, "V_bank.bank")
        _write(v_bank, b"ORIGINAL_V_BANK")
        _write(_cache_file(root, "hashV1", "hashV12", "__data"), b"ORIGINAL_V_CACHE")

        result = mfu.force_uninstall_mod("V", log=lambda *_: None)
        assert result["ok"], result
        assert not os.path.exists(os.path.join(target_root, "V_V_bundle.carra2"))
        assert not os.path.exists(os.path.join(target_root, "V_V_bank.bank"))
        assert _read(v_bank) == b"ORIGINAL_V_BANK"
        assert _read(_cache_file(root, "hashV1", "hashV12", "__data")) == b"ORIGINAL_V_CACHE"
        shutil.rmtree(v_path)

        # 资源还原失败时返回 ok=False 并保留投放包，供调用方保留 Mod 源目录重试。
        x_path = os.path.join(launcher_mods, "X")
        _write_json(os.path.join(x_path, "mod_info.json"), {
            "name": "X",
            "settings": {"enable": True},
            "file_names": ["X_bundle.carra2"],
        })
        _write_zip(
            os.path.join(x_path, "X_bundle.carra2"),
            {"hashX1/hashX12/0.1": b"x"},
        )
        _write_json(os.path.join(target_root, "launcher_manifest.json"), {
            "X_X_bundle.carra2": {
                "kind": "package", "source": "X", "origin": "X_bundle.carra2",
            },
        })
        _write_zip(
            os.path.join(target_root, "X_X_bundle.carra2"),
            {"hashX1/hashX12/0.1": b"x"},
        )
        _write(_cache_file(root, "hashX1", "hashX12", "__data"), b"MOD_X")
        _write(_cache_file(root, "hashX1", "hashX12", "__original"), b"ORIG_X")

        original_uninstall_resource = mfu._uninstall_resource

        def _locked(*args, **kwargs):
            raise OSError("locked for test")

        mfu._uninstall_resource = _locked
        try:
            result = mfu.force_uninstall_mod("X", log=lambda *_: None)
        finally:
            mfu._uninstall_resource = original_uninstall_resource

        assert not result["ok"] and result["errors"], result
        assert os.path.exists(os.path.join(target_root, "X_X_bundle.carra2"))
        assert _read(_cache_file(root, "hashX1", "hashX12", "__data")) == b"MOD_X"
        assert os.path.exists(_cache_file(root, "hashX1", "hashX12", "__original"))

        result = mfu.force_uninstall_mod("X", log=lambda *_: None)
        assert result["ok"], result
        assert not os.path.exists(os.path.join(target_root, "X_X_bundle.carra2"))
        assert _read(_cache_file(root, "hashX1", "hashX12", "__data")) == b"ORIG_X"
        assert not os.path.exists(_cache_file(root, "hashX1", "hashX12", "__original"))
        shutil.rmtree(x_path)

        # 投放包删除失败时 uninstall_launcher_package 必须返回失败而不是静默。
        w_path = os.path.join(launcher_mods, "W")
        _write_json(os.path.join(w_path, "mod_info.json"), {
            "name": "W",
            "settings": {"enable": True},
            "file_names": ["W_bundle.carra2"],
        })
        _write_zip(
            os.path.join(w_path, "W_bundle.carra2"),
            {"hashW1/hashW12/0.1": b"x"},
        )
        _write_json(os.path.join(target_root, "launcher_manifest.json"), {
            "W_W_bundle.carra2": {
                "kind": "package", "source": "W", "origin": "W_bundle.carra2",
            },
        })
        _write_zip(
            os.path.join(target_root, "W_W_bundle.carra2"),
            {"hashW1/hashW12/0.1": b"x"},
        )

        original_unload = mod_utils.ModManager.unload_mod
        mod_utils.ModManager.unload_mod = lambda self, *a, **k: "W"
        try:
            ok, error = mfu.uninstall_launcher_package("W")
        finally:
            mod_utils.ModManager.unload_mod = original_unload

        assert not ok and error and "未清理" in error, (ok, error)
        os.remove(os.path.join(target_root, "W_W_bundle.carra2"))
        shutil.rmtree(w_path)

        # 存在无法解析的 carra2 投放包时，孤儿缓存清理必须跳过而不是误还原。
        broken_package = os.path.join(target_root, "Broken.carra2")
        _write(broken_package, b"not a zip")
        _write(_cache_file(root, "hashO1", "hashO12", "__data"), b"MOD_ORPHAN")
        _write(_cache_file(root, "hashO1", "hashO12", "__original"), b"ORIG_ORPHAN")

        cleaned = mfu.cleanup_orphan_carra2_backups(
            mfu.active_carra2_hashes(), log=lambda *_: None)
        assert cleaned == 0, cleaned
        assert _read(_cache_file(root, "hashO1", "hashO12", "__data")) == b"MOD_ORPHAN"
        assert os.path.exists(_cache_file(root, "hashO1", "hashO12", "__original"))

        os.remove(broken_package)
        cleaned = mfu.cleanup_orphan_carra2_backups(
            mfu.active_carra2_hashes(), log=lambda *_: None)
        assert cleaned == 1, cleaned
        assert _read(_cache_file(root, "hashO1", "hashO12", "__data")) == b"ORIG_ORPHAN"
        assert not os.path.exists(_cache_file(root, "hashO1", "hashO12", "__original"))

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
