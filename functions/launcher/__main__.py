"""桌面启动器服务：通过私有标准输入输出传输按行分隔的 JSON 协议。

旧模块的日志统一写入标准错误，避免普通输出混入协议流。
"""

from __future__ import annotations

import errno
import json
import os
import sys
import traceback
from pathlib import Path
from threading import Lock, Thread

# 协议版本与单行请求上限（256 KiB）。
VERSION = 1
LIMIT = 256 * 1024

# 允许在处理过程中响应取消请求的操作。
CANCELLABLE = {"launch", "translate", "download"}


class Server:
    """串行执行会修改状态的操作，工作线程忙碌时仍可响应取消请求。"""

    def __init__(self, output, root):
        from .service import Service

        # 输出锁保护协议写入；状态锁只保护当前任务字段，不能跨耗时调用持有。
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
        """向客户端发送一条 JSON 应答或事件，失败时标记连接已断开。"""
        line = json.dumps(
            {"v": VERSION, **message},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        with self._write_lock:
            if self.disconnected:
                return
            try:
                self.output.write(line + "\n")
                self.output.flush()
            except OSError as exc:
                # Windows 在管道读取端提前退出时可能返回 EINVAL，
                # 这类错误视为客户端已经断开，不再向上抛出。
                if exc.errno not in {errno.EPIPE, errno.EINVAL} and getattr(
                    exc, "winerror", 0
                ) not in {109, 232}:
                    raise
                self.disconnected = True
                try:
                    self.output.close()
                except OSError:
                    pass

    def event(self, event, data):
        """把后台工作线程产生的进度事件转发给当前请求。"""
        with self._state_lock:
            current = self.current
        if current:
            self.send(id=current[0], event=event, data=data)

    def handle(self, serial, action, args):
        """在工作线程中执行一次请求，并把结果或错误写回客户端。"""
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
            # ValueError 和 OSError 通常是面向用户的业务错误，不必打印完整堆栈。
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
        """校验并分派一条已解析的请求。"""
        if (
            not isinstance(request, dict)
            or type(request.get("v")) is not int
            or request["v"] != VERSION
        ):
            raise ValueError("协议版本不匹配。")

        serial = request.get("id")
        action = request.get("action")
        args = request.get("args", {})
        if (
            type(serial) is not int
            or not 0 < serial < 2**64
            or not isinstance(action, str)
            or not isinstance(args, dict)
        ):
            raise ValueError("请求格式不正确。")

        # 图标请求不占用唯一的任务槽，由图标队列异步处理。
        if action == "icons":
            self.service.icons.request(
                args.get("refs"),
                lambda data: self.send(id=serial, event="icon", data=data),
            )
            self.send(id=serial, event="icons_queued", data={})
            return

        # 只有当前读取线程会发起命令；工作线程可能从 cancel() 同步回调进度，
        # 因此不要在处理回调时持有 _state_lock。
        with self._state_lock:
            current = self.current
            if not current and action != "cancel":
                self.current = serial, action

        if action == "cancel":
            self._handle_cancel(serial, args, current)
            return

        if current:
            self.send(id=serial, error="请等待当前任务完成。")
            return

        self.service.runtime.reset()
        self.worker = Thread(
            target=self.handle,
            args=(serial, action, args),
            name="faust-service",
        )
        self.worker.start()

    def _handle_cancel(self, serial, args, current):
        """处理取消请求；只允许取消仍在执行且支持取消的任务。"""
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

    def run(self, stream):
        """持续读取请求，直到客户端关闭连接，并在退出时清理后台任务。"""
        try:
            while line := stream.readline(LIMIT + 1):
                if len(line) > LIMIT:
                    # 丢弃超长行的剩余部分，避免后续内容被误解析成新请求。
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
    """启动桌面服务，并把标准输出重定向到标准错误以保护协议流。"""
    root = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parents[2]
    )
    os.chdir(root)

    # 单独复制标准输出描述符供协议使用，防止 print()、底层依赖或子进程
    # 把无格式文本写进协议流。
    output = os.fdopen(
        os.dup(sys.stdout.fileno()),
        "w",
        encoding="utf-8",
        newline="\n",
    )
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

    # 打包后的 Windows 程序可能按本地代码页写日志，这里统一输出编码。
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stdout = sys.stderr
    sys.stdin.reconfigure(encoding="utf-8")

    with output:
        Server(output, root).run(sys.stdin)


if __name__ == "__main__":
    main()
