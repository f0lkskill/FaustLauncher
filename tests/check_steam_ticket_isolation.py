"""Steam 取票隔离与启动异常回退回归测试（离线，不启动真实游戏）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functions.base.game import load_mod
from functions.base.player_core import steam_ticket


def main():
    # 主进程内不应存在直接调用 SteamTicketSession 的取票路径。
    assert hasattr(steam_ticket, "acquire_steam_ticket")
    assert hasattr(steam_ticket, "run_ticket_process")
    source = Path(steam_ticket.__file__).read_text(encoding="utf-8")
    assert "subprocess.run(" in source
    assert "--acquire-steam-ticket" in source
    main_source = (Path(steam_ticket.__file__).resolve().parents[3]
                   / "main.py").read_text(encoding="utf-8")
    assert "run_ticket_process" in main_source
    assert "--acquire-steam-ticket" in main_source

    # 打包后 sys.executable 是启动器自身：子进程必须走专用参数分支，
    # 不能套用 python -m，否则会启动第二个启动器并以空输出退出。
    import subprocess
    seen = {}
    saved_run = steam_ticket.subprocess.run
    saved_dll = steam_ticket.find_steam_api_dll
    had_frozen = hasattr(sys, "frozen")
    saved_frozen = getattr(sys, "frozen", False)
    try:
        def fake_run(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="SteamTicketError: probe\n")

        steam_ticket.find_steam_api_dll = lambda: "fake.dll"
        steam_ticket.subprocess.run = fake_run
        sys.frozen = True
        try:
            steam_ticket.acquire_steam_ticket(timeout=5)
        except steam_ticket.SteamTicketError as exc:
            assert str(exc) == "probe", str(exc)
        else:
            raise AssertionError("expected SteamTicketError")
        assert seen["cmd"][1:] == ["--acquire-steam-ticket"], seen["cmd"]
        assert "-m" not in seen["cmd"], seen["cmd"]
    finally:
        steam_ticket.subprocess.run = saved_run
        steam_ticket.find_steam_api_dll = saved_dll
        if had_frozen:
            sys.frozen = saved_frozen
        else:
            del sys.frozen

    # 模拟 Steam 将 AppID 1973530 登记为运行中，但真实游戏进程不存在时，
    # _start_game 必须无提示回退到直接启动游戏 exe。
    saved = {
        "ids": load_mod._steam_running_app_ids,
        "game": load_mod._game_is_running,
        "exe": load_mod._run_game_exe,
        "steam": load_mod._launch_via_steam,
        "bound": load_mod._steam_launch_bound,
    }
    try:
        calls = []
        load_mod._run_game_exe = lambda: calls.append("exe") or True
        load_mod._launch_via_steam = lambda: calls.append("steam") or True
        load_mod._steam_launch_bound = lambda: False

        load_mod._steam_running_app_ids = lambda: [load_mod.STEAM_APP_ID]
        load_mod._game_is_running = lambda: False
        load_mod._start_game(False)
        assert calls == ["exe"], calls

        calls.clear()
        load_mod._steam_running_app_ids = lambda: []
        load_mod._start_game(False)
        assert calls == ["steam"], calls

        # 真实游戏进程已经在运行时，不误判为异常，仍走正常 Steam 启动。
        calls.clear()
        load_mod._steam_running_app_ids = lambda: [load_mod.STEAM_APP_ID]
        load_mod._game_is_running = lambda: True
        load_mod._start_game(False)
        assert calls == ["steam"], calls
    finally:
        load_mod._steam_running_app_ids = saved["ids"]
        load_mod._game_is_running = saved["game"]
        load_mod._run_game_exe = saved["exe"]
        load_mod._launch_via_steam = saved["steam"]
        load_mod._steam_launch_bound = saved["bound"]
    print("Passed steam ticket isolation checks")


if __name__ == "__main__":
    main()
