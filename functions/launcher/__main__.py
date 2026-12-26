"""Line-delimited JSON over private stdio. All legacy output goes to stderr."""

from __future__ import annotations

import errno
import json
import os
import sys
import traceback
from pathlib import Path
from threading import Lock, Thread

VERSION = 1
LIMIT = 256 * 1024
CANCELLABLE = {"launch", "translate", "download"}


class Server:
    """Serialize mutations. Cancellation stays available while the worker is busy."""

    def __init__(self, output, root):
        from .service import Service

        self._write_lock = Lock()
        self._state_lock = Lock()
        self.output = output
        self.disconnected = False
        self.current = None
        self.worker = None
        self.service = Service(root, self.event)
        from .tray import Tray

        self.tray = Tray(lambda action: self.send(id=0, event="tray", data=action))

    def send(self, **message):
        line = json.dumps(
            {"v": VERSION, **message}, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        with self._write_lock:
            if self.disconnected:
                return
            try:
                self.output.write(line + "\n")
                self.output.flush()
            except OSError as exc:
                # Windows can return EINVAL when a pipe reader exits during a large write.
                if exc.errno not in {errno.EPIPE, errno.EINVAL} and getattr(exc, "winerror", 0) not in {
                    109,
                    232,
                }:
                    raise
                self.disconnected = True
                try:
                    self.output.close()
                except OSError:
                    pass

    def event(self, event, data):
        with self._state_lock:
            current = self.current
        if current:
            self.send(id=current[0], event=event, data=data)

    def handle(self, serial, action, args):
        try:
            if action == "tray":
                self.tray.show()
                result = {}
            else:
                result = self.service.dispatch(action, args, serial)
            response = {"data": result}
        except (KeyError, TypeError, OverflowError):
            traceback.print_exc()
            response = {"error": "参数格式不正确，请刷新后重试。"}
        except ModuleNotFoundError as exc:
            response = {"error": f"缺少 Python 组件 {exc.name}，请检查运行依赖。"}
        except Exception as exc:
            if not isinstance(exc, (ValueError, OSError)):
                traceback.print_exc()
            response = {"error": (str(exc) or "操作未完成。")[:512]}
        with self._state_lock:
            self.current = None
        try:
            self.send(id=serial, **response)
        except (TypeError, ValueError):
            self.send(id=serial, error="后台返回了无法显示的数据。")

    def receive(self, request):
        if (
            not isinstance(request, dict)
            or type(request.get("v")) is not int
            or request["v"] != VERSION
        ):
            raise ValueError("协议版本不匹配。")
        serial, action, args = request.get("id"), request.get("action"), request.get("args", {})
        if (
            type(serial) is not int
            or not 0 < serial < 2**64
            or not isinstance(action, str)
            or not isinstance(args, dict)
        ):
            raise ValueError("请求格式不正确。")
        if action == "icons":
            self.service.icons.request(
                args.get("refs"), lambda data: self.send(id=serial, event="icon", data=data)
            )
            self.send(id=serial, event="icons_queued", data={})
            return
        # Only this reader issues commands. Worker callbacks can synchronously
        # publish progress from cancel(), so never hold _state_lock across it.
        with self._state_lock:
            current = self.current
            if not current and action != "cancel":
                self.current = serial, action
        if action == "cancel":
            if (
                current
                and type(args.get("id")) is int
                and current[0] == args["id"]
                and current[1] in CANCELLABLE
            ):
                try:
                    self.service.runtime.cancel()
                except Exception:
                    traceback.print_exc()
                    self.send(id=serial, error="无法取消任务，请等待任务结束。")
                else:
                    self.send(id=serial, data={"requested": True})
            else:
                self.send(id=serial, error="该任务已结束。")
            return
        if current:
            self.send(id=serial, error="请等待当前任务完成。")
            return
        self.service.runtime.reset()
        self.worker = Thread(target=self.handle, args=(serial, action, args), name="faust-service")
        self.worker.start()

    def run(self, stream):
        try:
            while line := stream.readline(LIMIT + 1):
                if len(line) > LIMIT:
                    while line and not line.endswith("\n"):
                        line = stream.readline(LIMIT + 1)
                    self.send(id=0, error="请求过长。")
                    continue
                try:
                    self.receive(json.loads(line))
                except (ValueError, RecursionError):
                    self.send(id=0, error="无法识别的桌面请求。")
        finally:
            with self._state_lock:
                current = self.current
            if current and current[1] in CANCELLABLE:
                try:
                    self.service.runtime.cancel()
                except Exception:
                    traceback.print_exc()
            if self.worker:
                self.worker.join()
            self.tray.close()
            self.service.runtime.close()


def main():
    root = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[2]
    )
    os.chdir(root)
    # Keep a private descriptor so print(), native dependencies and subprocesses
    # cannot accidentally inject unframed text into the protocol stream.
    output = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", newline="\n")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    # Frozen Windows builds can use the local code page for redirected logs.
    # Use one encoding for both pipes, including messages from legacy modules.
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stdout = sys.stderr
    sys.stdin.reconfigure(encoding="utf-8")
    with output:
        Server(output, root).run(sys.stdin)


if __name__ == "__main__":
    main()
