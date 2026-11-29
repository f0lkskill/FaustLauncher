import ast
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
sys.dont_write_bytecode = True
from functions.base import settings_manager as settings
from functions.base.steam_locator import resolve_game_dir

def extract(path, names, scope, cls=None):
    tree = ast.parse((root / path).read_text(encoding="utf-8"))
    nodes = next(node.body for node in tree.body if isinstance(node, ast.ClassDef) and node.name == cls) if cls else tree.body
    body = [node for node in nodes if isinstance(node, ast.FunctionDef) and node.name in names]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(root / path), "exec"), scope)

with tempfile.TemporaryDirectory(prefix="faust_settings_review_") as folder:
    tmp = Path(folder)
    cfg = tmp / "config" / "settings.json"
    cfg.parent.mkdir()
    cfg.write_bytes((root / "config/settings.json").read_bytes())
    sm = settings.SettingsManager(str(cfg))
    target = tmp / "Game Install"
    target.mkdir()
    (target / "LimbusCompany.exe").touch()
    ctx = {"os": os}
    extract("functions/pages/app/app_web.py", {"apply_game_path", "set_setting"}, ctx, "AppApi")
    api = SimpleNamespace(core=SimpleNamespace(settings_manager=sm), _notify_path_synced=lambda: None, _guard_user_name=lambda *_: "", _sync_steam_binding_setting=lambda *_: False)
    ctx["apply_game_path"](api, str(target))
    assert resolve_game_dir(settings.SettingsManager(str(cfg)).get_setting("game_path")) == str(target)

    other = tmp / "Other Install"
    other.mkdir()
    (other / "LimbusCompany.exe").touch()
    with cfg.open("rb"):
        response = ctx["apply_game_path"](api, str(other))
    in_memory = sm.get_setting("game_path")
    on_restart = settings.SettingsManager(str(cfg)).get_setting("game_path")
    assert not response["ok"] and in_memory == on_restart == str(target)

    response = ctx["set_setting"](api, "game_path", sm.get_setting_info("game_path")["default"])
    effective = settings.SettingsManager(str(cfg)).get_setting("game_path")
    assert response is True and not effective

    ext_loader = tmp / "External Mod Loader.exe"
    ext_loader.touch()
    loader = tmp / "resources/mod_loader/_internal/main.py"
    runner = tmp / "resources/mod_loader/_internal/venv/Bins/python.exe"
    loader.parent.mkdir(parents=True)
    runner.parent.mkdir(parents=True)
    runner.touch()
    loader.touch()
    sm.set_setting("game_path", str(target))
    sm.set_setting("extra_mod_loader", str(ext_loader))
    calls = []
    scope = {
        "os": os, "_settings": sm, "GAME_EXE": "LimbusCompany.exe", "FILE_MODE_FLAG": "--file-mode",
        "project_root": lambda: str(tmp), "_open_progress": lambda *_: None,
        "subprocess": SimpleNamespace(CREATE_NO_WINDOW=1, Popen=lambda argv, **kw: calls.append(argv) or SimpleNamespace(pid=1)),
    }
    extract("functions/base/load_mod.py", {"_start_with_mod_loader"}, scope)
    scope["_start_with_mod_loader"]()
    scope["_start_with_mod_loader"]()
    sm.set_setting("mod_loader_no_clean", False)
    scope["_start_with_mod_loader"]()
    choices = [Path(argv[0]).name for argv in calls]
    assert choices == [ext_loader.name] * 3
    assert "--no-clean" in calls[0] and "--no-clean" not in calls[2]



    from types import ModuleType

    def fake_module(name, **exports):
        mod = ModuleType(name)
        mod.__dict__.update(exports)
        return mod

    launch_count = []
    events = []
    fake_gui = SimpleNamespace(is_downloading=False, root=SimpleNamespace(destroy=lambda: None))
    deps = {m.__name__: m for m in [
        fake_module("functions.base.game_launcher", GameLauncher=lambda *a, **kw: SimpleNamespace(launch=lambda: launch_count.append("launched"))),
        fake_module("functions.web_update.zeroasso_download", main_gui=lambda *_: fake_gui, DownloadGUI=lambda *a, **kw: fake_gui, download_and_extract_gui=lambda *_: None, _web_progress=lambda *args: events.append(args)),
        fake_module("functions.web_update.update_resource", check_resource_update=lambda *_: None),
        fake_module("functions.fancy.bubble_transfer", main=lambda *_: None),
        fake_module("functions.web_update.translation_source", get_translation_dir=lambda: str(tmp / "isolated-lang"), get_translation_dir_name=lambda: "zh", is_ourplay_source=lambda: False, get_builtin_translation_dir=lambda: str(tmp / "isolated-lang"), get_builtin_dir_name=lambda: "zh"),
    ]}
    pipeline_scope = {"downloading": False, "is_cancel_requested": lambda: False, "_PipelineAborted": ValueError, "clear_cancel": lambda: None}
    import time
    extract("functions/pages/app/page_loader.py", {"download_and_launch"}, pipeline_scope)
    cwd = Path.cwd()
    try:
        os.chdir(tmp)
        with patch.dict(sys.modules, deps), patch.object(settings, "_settings_manager", sm), patch.object(time, "sleep", return_value=None):
            with patch.object(sys, "argv", ["FaustLauncher.exe"]):
                pipeline_scope["download_and_launch"](obj=None, need_run_game=False, manual=True)
                assert launch_count == []
            with patch.object(sys, "argv", ["FaustLauncher.exe", "--web-ui"]):
                pipeline_scope["download_and_launch"](obj=None, need_run_game=False, manual=True)
                assert launch_count == []
    finally:
        os.chdir(cwd)

    update_count = []
    deps["functions.web_update.zeroasso_download"].main_gui = lambda *_: update_count.append("downloaded") or fake_gui
    sm.set_setting("check_translate_update", False)
    fake_core = {"Thread": lambda target, kwargs: SimpleNamespace(start=lambda: target(**kwargs))}
    extract("functions/pages/app/app_core.py", {"update_translation"}, fake_core, "FaustLauncherCore")
    mock_page_loader = fake_module("functions.pages.app.page_loader", download_and_launch=pipeline_scope["download_and_launch"])
    deps[mock_page_loader.__name__] = mock_page_loader
    try:
        os.chdir(tmp)
        with patch.dict(sys.modules, deps), patch.object(settings, "_settings_manager", sm), patch.object(time, "sleep", return_value=None), patch.object(sys, "argv", ["FaustLauncher.exe"]):
            fake_core["update_translation"](None)
            assert update_count == ["downloaded"]
            pipeline_scope["download_and_launch"](obj=None, need_run_game=False, manual=True)
            assert update_count == ["downloaded", "downloaded"]
    finally:
        os.chdir(cwd)
