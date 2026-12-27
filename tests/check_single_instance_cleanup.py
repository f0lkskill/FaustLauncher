"""回归：启动器初始化时单向清理其它 FaustLauncher 实例。"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from functions.base.startup import app_initializer as ai


def check_query_and_kill_command():
    fake = MagicMock(stdout=f"4321\n{os.getpid()}\n{os.getppid()}\n")
    with patch.object(ai.subprocess, "run", return_value=fake) as run:
        pids = ai._kill_other_faust_instances()

    assert pids == [4321]
    args, kwargs = run.call_args
    command = args[0]
    script = command[-1]
    env = kwargs["env"]

    assert "powershell" in command[0].lower()
    assert "Win32_Process" in script
    assert "ProcessId -ne $me" in script
    assert "ProcessId -ne $parent" in script
    assert "Stop-Process" in script
    assert "WaitForExit" in script
    assert env["FAUST_SELF_PID"] == str(os.getpid())
    assert env["FAUST_PARENT_PID"] == str(os.getppid())
    assert env["FAUST_FROZEN"] == "0"
    assert env["FAUST_TARGET_NAME"]
    assert env["FAUST_PY_DIR"]
    assert env["FAUST_ROOT"]
    assert kwargs["creationflags"] == getattr(ai.subprocess, "CREATE_NO_WINDOW", 0)


def check_frozen_mode_uses_exe_name():
    with (
        patch.object(ai.sys, "frozen", True, create=True),
        patch.object(ai.subprocess, "run", return_value=MagicMock(stdout="88\n")) as run,
    ):
        pids = ai._kill_other_faust_instances()

    assert pids == [88]
    env = run.call_args.kwargs["env"]
    assert env["FAUST_FROZEN"] == "1"
    assert env["FAUST_TARGET_NAME"].lower().endswith(".exe")


def check_query_failure_is_non_fatal():
    with patch.object(ai.subprocess, "run", side_effect=OSError("no powershell")):
        assert ai._kill_other_faust_instances() == []


def check_runs_once_on_normal_startup_path():
    source = Path(ai.__file__).read_text(encoding="utf-8")
    lines = source.splitlines()
    call_lines = [
        index for index, line in enumerate(lines)
        if line.strip() == "_kill_other_faust_instances()"
    ]
    assert len(call_lines) == 1
    call_line = call_lines[0]
    before = "\n".join(lines[:call_line])
    after = "\n".join(lines[call_line:])
    assert "LAUNCH_MODE.get(arg)" in before
    assert "if detect_ui_mode():" in after


def run_all():
    checks = [
        check_query_and_kill_command,
        check_frozen_mode_uses_exe_name,
        check_query_failure_is_non_fatal,
        check_runs_once_on_normal_startup_path,
    ]
    for check in checks:
        check()
        print(f"OK {check.__name__}")


if __name__ == "__main__":
    run_all()
