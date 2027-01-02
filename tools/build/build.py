"""FaustLauncher 可视化构建工具（pywebview 版）。

界面在 ``web/build_ui/``（HTML/CSS/JS，与 web/version_update、web/mod_manager 同层），
本文件只做两件事：

1. **搬运构建步骤**（与旧 Tk 版逐条一致：PyInstaller → 清理 → 目录 → 运行环境 → 资产 →
   字体 → 配置 → 资源 → 文档 → exe → 压缩 7z），每步的状态/日志/进度推给前端；
2. **暴露 JS API**（``BuildApi``）：前端每 150ms 轮询 ``poll()`` 取事件队列。

与原 Tk 版的差异（按需求）：
  · **取消"版本信息地址"配置** —— 上传统一走私有配置里的版本发布业务路由
    （带发布令牌，服务端只插入一条版本，不再回传整份笔记）；界面上不再有输入框；
  · 上传发布有**真实进度条**：蓝奏云 ``UploadFile`` 自带 ``progress_callback``（真百分比），
    版本信息上传则是阶段式进度（业务路由是单次 POST，拿不到字节级进度）。
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time

# 仓库根 = 本文件（tools/build/build.py）往上两级。
# ⚠ 本文件挪进 tools/build/ 之后**不能**再拿"自己所在目录"当仓库根，否则两处会直接炸：
#   1) 下面 `from functions.base.config.web_config import ...` 靠 sys.path[0]（= 脚本所在目录）
#      找到 functions 包 —— 不补仓库根就是 ModuleNotFoundError，构建工具根本起不来；
#   2) venv/ 、cache/artifacts/dist 、cache/artifacts/build/web_config_data 、web/build_ui
#      会全部指到 tools/build 下面。
_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# spec 与 build.py 同目录；调用 PyInstaller 时用绝对路径，不依赖当前工作目录
_TOOLS_BUILD_DIR = os.path.dirname(os.path.abspath(__file__))
_SPEC_PATH = os.path.join(_TOOLS_BUILD_DIR, "FaustLauncher.spec")
# 所有构建产物统一收进 cache/artifacts/，根目录只留源码与运行期目录：
#   build/    PyInstaller workpath（含 web_config_data）
#   dist/     PyInstaller distpath
#   build_<版本>/ 最终发布目录
#   packages/     7z / 资源包等归档
#   temp/         压缩用的临时视图
_ARTIFACTS_DIR = os.path.join(_ROOT, "cache", "artifacts")
_BUILD_WORK_DIR = os.path.join(_ARTIFACTS_DIR, "build")
_DIST_DIR = os.path.join(_ARTIFACTS_DIR, "dist")
_PACKAGES_DIR = os.path.join(_ARTIFACTS_DIR, "packages")
# 签名助手（code_sign.py）与本文件同目录：以 `python tools/build/build.py` 运行时
# sys.path[0] 本来就是这里，但被别处 import 时就不是了，所以显式补一条。
if _TOOLS_BUILD_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_BUILD_DIR)

from code_sign import load_config as load_signing_config, pfx_path, sign_file  # noqa: E402
from functions.base.ui.skin_theme import window_background  # noqa: E402
from functions.base.ui.window_chrome import (  # noqa: E402
    WindowChromeBridge,
    apply_window_chrome,
    child_window_size,
    window_icon_path,
)

# 与 build_ui/style.css 里的配色保持一致的语义（前端按 level 着色）
LEVEL_OK, LEVEL_BAD, LEVEL_WARN = "ok", "bad", "warn"

BUILD_STEPS = [
    ("pyinstaller", "PyInstaller 打包"),
    ("cleanup", "清理旧构建"),
    ("mkdir", "创建版本目录"),
    ("runtime", "复制运行环境"),
    ("assets", "复制资产文件"),
    ("font", "重置字体目录"),
    ("config", "复制配置文件"),
    ("resources", "复制资源文件"),
    ("docs", "复制文档文件"),
    ("exe", "复制可执行文件"),
    ("sign", "签名可执行文件"),
    ("compress", "压缩打包 7z"),
]


# --------------------------------------------------------------------------- 上传版本信息
def load_version_description(version: str) -> str:
    """读取 ``.local/<版本号>.md`` 中的版本更新描述；找不到时返回空串。"""
    candidates = [str(version or "").strip()]
    if candidates[0].startswith(("V", "v")):
        candidates.append(candidates[0][1:])
    for name in candidates:
        if not name:
            continue
        path = os.path.join(_ROOT, ".local", name + ".md")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""
    return ""


def upload_version_info(
    version,
    download_url: str = "",
    description: str = "",
    log=None,
) -> bool:
    """提交新版本到私有配置里的 ``version_add`` 业务路由（不再回传整份笔记）。

    服务端负责在锁内读取 ``FaustLauncher.version_info``、插入一条版本记录并写回，
    因此历史版本不会被本地旧缓存覆盖；版本号重复时服务端幂等返回。

    调用 ``functions/webFunc/Webnote.post_publish()``：POST JSON + Bearer 令牌，
    令牌取自 NOTE_WRITE_TOKEN 或 config/note_write_token.key，未配置直接拒绝。
    """
    log = log or (lambda text, level="": None)
    try:
        from functions.webFunc.Webnote import post_publish

        # 版本信息改走服务端业务路由：只提交“新增一条版本”，不再回传整份笔记。
        # 重复版本由服务端判定并幂等返回，历史版本不会被覆盖。
        log(f"· 提交版本信息 {version} …\n")
        result = post_publish("version_add", {
            "version": version,
            "url": download_url or "",
            "description": description or "",
        }) or {}
        if result.get("status") == 1:
            if result.get("added") is False:
                log(f"⏭ 版本 {version} 已存在于云端，跳过上传\n")
            else:
                log(f"✔ 版本信息上传成功：{version}\n", LEVEL_OK)
            return True
        log(f"✕ 版本信息上传失败：{result.get('error') or result}\n", LEVEL_BAD)
        return False
    except Exception as exc:  # noqa: BLE001
        log(f"⚠ 上传版本信息失败（不影响构建结果）：{exc}\n", LEVEL_BAD)
        return False


def _seven_zip_path():
    """返回可用的 7z.exe 路径（优先随包分发的 resources/7-zip）。"""
    candidates = [
        os.path.join(_ROOT, "resources", "7-zip", "7z.exe"),
        shutil.which("7z"),
        shutil.which("7za"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError("未找到 7z.exe（resources/7-zip/7z.exe 或 PATH）")


def compress_7z(folder, archive, log=None):
    """把构建目录压成 7z，归档根目录固定为 ``FaustLauncher``。

    7z 命令行会把传入的目录名原样写进归档；发布包需要解压后得到
    ``FaustLauncher/``（与原 zip 一致），所以先把目录临时改名成
    ``FaustLauncher`` 再压缩，结束后改回 ``build_<version>``。

    Args:
        folder: 构建目录（如 ``build_V0.9.9-release.fix.1.h1``）。
        archive: 输出 7z 路径。
        log: 可选日志回调。

    Raises:
        FileNotFoundError: 构建目录或 7z.exe 不存在。
        RuntimeError: 7z 返回非零退出码。
    """
    log = log or (lambda *_a, **_k: None)
    if not os.path.isdir(folder):
        raise FileNotFoundError(f"{folder} 不存在，无法打包")
    seven = _seven_zip_path()
    stage_root = os.path.join(_ARTIFACTS_DIR, "temp", "7z_stage")
    shutil.rmtree(stage_root, ignore_errors=True)
    os.makedirs(stage_root, exist_ok=True)
    stage = os.path.join(stage_root, "FaustLauncher")
    os.makedirs(stage, exist_ok=True)
    try:
        # 不重命名构建目录：构建产物可能被杀毒/索引短暂占用，改名会直接
        # WinError 5。这里用硬链接搭一个只读的 FaustLauncher 视图（同盘
        # 瞬间完成，不支持硬链接时退回复制），压缩完直接丢掉视图。
        for root, _dirs, files in os.walk(folder):
            rel = os.path.relpath(root, folder)
            dst_root = stage if rel == os.curdir else os.path.join(stage, rel)
            os.makedirs(dst_root, exist_ok=True)
            for name in files:
                src = os.path.join(root, name)
                dst = os.path.join(dst_root, name)
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
        proc = subprocess.run(
            [seven, "a", "-t7z", "-mx=9", "-y",
             os.path.abspath(archive), "FaustLauncher"],
            cwd=stage_root, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            detail = ((proc.stdout or "") + (proc.stderr or "")).strip()
            raise RuntimeError(f"7z 压缩失败（{proc.returncode}）：{detail[-800:]}")
        log(f"· 7z 压缩完成：{archive}\n")
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


# --------------------------------------------------------------------------- JS API
class BuildApi(WindowChromeBridge):
    """暴露给前端（``pywebview`` 的 js_api）。所有耗时活儿都在后台线程里跑。"""

    def __init__(self, version_info: str):
        self.version_info = str(version_info or "unknown")
        self._events: "queue.Queue[dict]" = queue.Queue()
        self._window = None
        self._zip_path = ""
        self._building = False
        self._published = False

    # ---- 事件推给前端用的内部工具 ----
    def _emit(self, **event) -> None:
        self._events.put(event)

    def _log(self, text: str, level: str = "", color: str | None = None) -> None:
        """记一行日志。

        ``level`` 是给前端着色的语义（ok/bad/warn）；``color`` 是为了兼容旧调用方
        （蓝奏那套助手是按 ``log(text, color='#ef4444')`` 调的）—— 传了颜色就按颜色归类。
        """
        if not level and color:
            low = str(color).lower().strip()
            if low.startswith("#") and len(low) >= 7:
                try:
                    r = int(low[1:3], 16)
                    g = int(low[3:5], 16)
                    b = int(low[5:7], 16)
                    # 偏红=错误 / 偏绿=成功 / 其它=提示（不猜具体色号，按通道算）
                    level = (LEVEL_BAD if (r > g + 40 and r > b + 40)
                             else LEVEL_OK if (g > r + 40 and g > b + 40)
                             else LEVEL_WARN)
                except ValueError:
                    level = LEVEL_WARN
            else:
                level = (LEVEL_BAD if "red" in low
                         else LEVEL_OK if "green" in low else LEVEL_WARN)
        self._emit(type="log", text=str(text), level=level)

    def _step(self, index: int, state: str) -> None:
        self._emit(type="step", index=index, state=state)

    def _progress(self, value: float, cls: str = "") -> None:
        self._emit(type="progress", value=value, cls=cls)

    def _status(self, text: str, level: str = "") -> None:
        self._emit(type="status", text=str(text), level=level)

    def _upload(self, percent: float, text: str = "") -> None:
        self._emit(type="upload", percent=percent, text=text)

    # ---- 前端调用 ----
    def get_state(self) -> dict:
        return {
            "version": self.version_info,
            "steps": [{"key": k, "name": n} for k, n in BUILD_STEPS],
            "building": self._building,
            "zip": self._zip_path,
        }

    def poll(self) -> dict:
        """取走事件队列（前端每 150ms 调一次）。"""
        events: list[dict] = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                break
        return {"ok": True, "events": events}

    def start_build(self) -> dict:
        if self._building:
            return {"ok": False, "error": "构建已在进行中"}
        self._building = True
        threading.Thread(target=self._run_all_steps, name="faust-build", daemon=True).start()
        return {"ok": True}

    def publish(self) -> dict:
        if self._published:
            return {"ok": False, "error": "已发起过发布"}
        self._published = True
        threading.Thread(target=self._publish_release, name="faust-publish", daemon=True).start()
        return {"ok": True}

    def open_build_dir(self) -> dict:
        target = os.path.join(_ARTIFACTS_DIR, f"build_{self.version_info}")
        try:
            os.startfile(target)               # noqa: S606（Windows 专用）
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            self._log(f"打开目录失败：{exc}\n", LEVEL_BAD)
            return {"ok": False, "error": str(exc)}

    def close(self) -> dict:
        try:
            if self._window is not None:
                self._window.destroy()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True}

    # ---- 构建步骤（与旧 Tk 版逐条一致） ----
    def _run_pyinstaller(self) -> int:
        py = sys.executable
        venv_py = os.path.join(_ROOT, "venv", "Scripts", "python.exe")
        if os.path.isfile(venv_py):
            py = venv_py
            self._log(f"· 使用项目 venv 解释器打包：{venv_py}\n")
        else:
            self._log(f"· 未找到项目 venv，使用当前解释器：{sys.executable}\n", LEVEL_WARN)
        proc = subprocess.Popen(
            [py, "-m", "PyInstaller", "--noconfirm",
             "--workpath", _BUILD_WORK_DIR,
             "--distpath", _DIST_DIR,
             _SPEC_PATH],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        for line in proc.stdout:  # type: ignore[union-attr]
            self._log(line)
        proc.wait()
        return int(proc.returncode)

    # 打包前必须存在的素材（文件已从仓库移出，见 assets_pack.py）
    ASSET_REQUIRED = ("assets/images/icon/icon.ico", "assets/voices/click.wav")

    def _check_assets(self) -> str:
        """素材没拉全时给一句能直接照做的话。

        素材移出仓库之后，缺了**不会报错**：图标变成默认图标、音效静默不响、皮肤背景空白，
        打出来的包照样能跑。所以在这里提前拦住，别等发版之后才发现。
        """
        missing = [p for p in self.ASSET_REQUIRED if not os.path.isfile(p)]
        if not missing:
            return ""
        return ("缺少素材 " + "、".join(missing)
                + "。素材不在仓库里，先拉资源包：tools\\run\\assets.bat fetch"
                "（或把资源包 zip 解压到项目根）")

    def _fail(self, index: int, message: str) -> None:
        self._step(index, "failed")
        self._status(message, LEVEL_BAD)
        self._log(f"\n✕ {message}\n", LEVEL_BAD)
        self._emit(type="done", ok=False)

    def _run_all_steps(self) -> None:
        vi = self.version_info
        build_dir = os.path.join(_ARTIFACTS_DIR, f"build_{vi}")

        problem = self._check_assets()
        if problem:
            self._fail(0, problem)
            self._building = False
            return

        # ---- 0. PyInstaller ----
        self._step(0, "running")
        self._status("正在运行 PyInstaller…")
        self._progress(3)
        try:
            rc = self._run_pyinstaller()
        except Exception as exc:  # noqa: BLE001
            self._fail(0, f"PyInstaller 异常：{exc}")
            self._building = False
            return
        if rc != 0:
            self._fail(0, f"PyInstaller 失败（code {rc}）")
            self._building = False
            return
        self._step(0, "done")
        self._progress(12)

        # ---- 1. 清理旧构建 ----
        self._step(1, "running")
        self._status("清理旧版本文件夹…")
        shutil.rmtree(build_dir, ignore_errors=True)
        self._step(1, "done")
        self._progress(20)

        # ---- 2. 创建版本目录 ----
        self._step(2, "running")
        self._status("创建版本目录…")
        os.makedirs(build_dir, exist_ok=True)
        self._step(2, "done")
        self._progress(30)

        # ---- 3. 复制运行环境（取自 PyInstaller 产物） ----
        self._step(3, "running")
        self._status("复制运行环境（来自 dist）…")
        try:
            pyi_dist = os.path.join(_DIST_DIR, "FaustLauncher")
            pyi_internal = os.path.join(pyi_dist, "_internal")
            if not os.path.isdir(pyi_internal):
                raise FileNotFoundError(f"未找到 {pyi_internal}")
            shutil.copytree(pyi_internal, os.path.join(build_dir, "_internal"),
                            dirs_exist_ok=True)
            for d in ("addons", "mods"):
                os.makedirs(os.path.join(build_dir, d), exist_ok=True)
            from functions.web_update.translation_source import get_translation_dir
            os.makedirs(os.path.join(build_dir, get_translation_dir()), exist_ok=True)
            # 版本更新器源码在 tools/build_temp/ 下（跟本文件一样属于"工具"而非根目录）
            updater_vbs = os.path.join(_ROOT, "tools", "build_temp", "updater.vbs")
            if not os.path.isfile(updater_vbs):
                raise FileNotFoundError(
                    f"未找到 {updater_vbs}（版本更新器必备）")
            shutil.copy(updater_vbs, os.path.join(build_dir, "updater.vbs"))
            if os.path.isdir("functions/webFunc"):
                shutil.copytree("functions/webFunc",
                                os.path.join(build_dir, "_internal", "webFunc"),
                                dirs_exist_ok=True)
            pyz_toc = os.path.join(_BUILD_WORK_DIR, "FaustLauncher", "PYZ-00.toc")
            pyz_txt = ""
            try:
                with open(pyz_toc, encoding="utf-8", errors="replace") as fh:
                    pyz_txt = fh.read()
            except Exception:  # noqa: BLE001
                pass
            for module, tip in (("pystray", "系统托盘不可用"),
                                ("webview", "新版 Web 界面无法启动"),
                                ("cffi", "pywebview 依赖缺失"),
                                ("functions.extension.mod.runtime.main",
                                 "内嵌 Mod 加载器运行时缺失")):
                if f"'{module}'" not in pyz_txt:
                    raise FileNotFoundError(
                        f"PyInstaller 未收集 {module}（{tip}），请用项目 venv 运行本构建工具")
            for dll in ("fmod64.dll", "fsbank64.dll", "libfsbvorbis64.dll"):
                if not os.path.isfile(os.path.join(pyi_internal, dll)):
                    raise FileNotFoundError(
                        f"PyInstaller 未收集 {dll}（Mod 音频运行时依赖缺失）")
            pr_dll = os.path.join(pyi_internal, "pythonnet",
                                  "runtime", "Python.Runtime.dll")
            if not os.path.isfile(pr_dll):
                raise FileNotFoundError(
                    "PyInstaller 未收集 pythonnet runtime（Python.Runtime.dll），Web 界面无法启动")
            web_index = os.path.join(pyi_internal, "web", "app", "index.html")
            if not os.path.isfile(web_index):
                raise FileNotFoundError(
                    "PyInstaller 未把 web/ 收进 _internal/web（Web 界面无法启动）；"
                    "请确认 FaustLauncher.spec 的 web/ 收集逻辑与 web/app/index.html 存在")
            # 皮肤不随包分发 (spec 已排除 web/app_skins), 但**目录本身必须留着**:
            # 玩家点选皮肤时下载解压的落点就是它, 目录缺失会退回 exe 同级目录, 少数
            # 安装位置 (Program Files) 写不进去, 表现为"新构建的包找不到皮肤"。
            skins_dir = os.path.join(pyi_internal, "web", "app_skins")
            if os.path.isdir(skins_dir):
                shutil.rmtree(skins_dir, ignore_errors=True)
            os.makedirs(skins_dir, exist_ok=True)
            self._log("✔ 已清空 _internal/web/app_skins（保留空目录，皮肤云端按需下载）\n",
                      LEVEL_OK)
        except Exception as exc:  # noqa: BLE001
            self._fail(3, f"复制运行环境失败：{exc}")
            self._building = False
            return
        self._step(3, "done")
        self._progress(38)

        # ---- 3.5 皮肤目录: 清空内容但保留目录本身 ----
        # 皮肤包不随包分发 (玩家点选时从云端按需下载到 _internal\web\app_skins),
        # 但目录本身必须存在: skin_store.builtin_root() 按目录是否存在定位皮肤根,
        # 找不到就只能退回 exe 同级目录 —— 装在 Program Files 时那里是只读的,
        # 结果就是"皮肤下载不下来 / 构建出来的包认不到皮肤"。
        skins_dir = os.path.join(build_dir, "_internal", "web", "app_skins")
        for folder in (skins_dir, os.path.join(build_dir, "web", "app_skins")):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                target = os.path.join(folder, name)
                if os.path.isdir(target):
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    try:
                        os.remove(target)
                    except OSError:
                        pass
        os.makedirs(skins_dir, exist_ok=True)
        self._log("✔ 已清空 _internal/web/app_skins 并保留空目录\n", LEVEL_OK)

        # ---- 4. 复制资产（web/ 已由 spec 收进 _internal） ----
        self._step(4, "running")
        self._status("复制资产文件…")
        try:
            shutil.copytree("assets", os.path.join(build_dir, "assets"), dirs_exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            self._fail(4, f"复制 assets 失败：{exc}")
            self._building = False
            return
        self._step(4, "done")
        self._progress(46)

        # ---- 5. 重置字体 ----
        self._step(5, "running")
        self._status("重置字体目录…")
        shutil.rmtree(os.path.join(build_dir, "assets", "Font"), ignore_errors=True)
        os.makedirs(os.path.join(build_dir, "assets", "Font"), exist_ok=True)
        self._step(5, "done")
        self._progress(54)

        # ---- 6. 复制配置（排除内嵌的 web_config.json 与本机业务配置） ----
        self._step(6, "running")
        self._status("复制配置文件…")
        config_dst = os.path.join(build_dir, "config")
        template_src = os.path.join("config", "example.settings.json")
        try:
            if not os.path.isfile(template_src):
                raise FileNotFoundError("未找到 config/example.settings.json")
            shutil.copytree("config", config_dst, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(
                                "web_config.json", "*.key", "*.env", ".env",
                                "settings.json", "settings.json.bak"))
            # 发布目录统一使用仓库里的模板生成默认 settings.json。
            shutil.copy2(template_src, os.path.join(config_dst, "settings.json"))
        except Exception as exc:  # noqa: BLE001
            self._fail(6, f"复制 config 失败：{exc}")
            self._building = False
            return
        if os.path.exists("config/web_config.json"):
            self._log("✔ web_config.json 已内嵌进 exe（PYZ），不随构建产物分发\n", LEVEL_OK)
        else:
            self._log("⚠ 未发现 config/web_config.json，云端功能将静默降级\n", LEVEL_WARN)
        self._step(6, "done")
        self._progress(62)

        # ---- 7. 复制资源（7-zip；Mod 加载器运行时与 FMOD DLL 已随启动器 _internal 打包） ----
        self._step(7, "running")
        self._status("复制资源文件…")
        try:
            os.makedirs(os.path.join(build_dir, "resources", "7-zip"), exist_ok=True)
            if os.path.isdir("resources/7-zip"):
                shutil.copytree("resources/7-zip",
                                os.path.join(build_dir, "resources", "7-zip"),
                                dirs_exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            self._fail(7, f"复制 resources 失败：{exc}")
            self._building = False
            return
        self._step(7, "done")
        self._progress(74)

        # ---- 8. 复制文档 ----
        self._step(8, "running")
        self._status("复制文档…")
        for name in ("LICENSE", "README.md"):
            try:
                shutil.copy(name, os.path.join(build_dir, name))
            except Exception:  # noqa: BLE001
                pass
        self._step(8, "done")
        self._progress(86)

        # ---- 9. 复制 exe ----
        self._step(9, "running")
        self._status("复制可执行文件…")
        src = os.path.join(_DIST_DIR, "FaustLauncher", "FaustLauncher.exe")
        if not os.path.exists(src):
            self._fail(9, f"未找到 {src}")
            self._building = False
            return
        try:
            shutil.copy(src, os.path.join(build_dir, "FaustLauncher.exe"))
        except Exception as exc:  # noqa: BLE001
            self._fail(9, f"复制 exe 失败：{exc}")
            self._building = False
            return
        self._step(9, "done")
        self._progress(90)

        # ---- 10. 代码签名（Authenticode） ----
        # 证书与配置在 tools/build/signing/（私钥不入库，见那里的 README）。
        # 放在「复制 exe」之后、「压缩 7z」之前 —— 归档里装的必须是签好的 exe。
        # 没配证书只是跳过，其它机器 clone 下来照样能跑完整构建。
        self._step(10, "running")
        self._status("签名可执行文件…")
        try:
            cfg = load_signing_config()
            cert = pfx_path(cfg)
            if not cert or not os.path.isfile(cert):
                self._log("⚠ 未找到代码签名证书（tools/build/signing/），本次跳过签名\n",
                          LEVEL_WARN)
            else:
                ok, message = sign_file(os.path.join(build_dir, "FaustLauncher.exe"), cfg, log=self._log)
                if not ok:
                    if cfg.get("required"):
                        self._fail(10, message)
                        self._building = False
                        return
                    self._log(f"⚠ 签名失败，按 required=false 继续打包：{message}\n", LEVEL_WARN)
        except Exception as exc:  # noqa: BLE001
            self._fail(10, f"签名步骤异常：{exc}")
            self._building = False
            return
        self._step(10, "done")
        self._progress(94)

        # ---- 11. 压缩打包 7z ----
        self._step(11, "running")
        self._status("压缩打包 7z…")
        try:
            folder = build_dir
            archive = os.path.join(
                _PACKAGES_DIR,
                "FaustLauncher-" + str(vi).lstrip("V") + ".7z")
            os.makedirs(_PACKAGES_DIR, exist_ok=True)
            if os.path.exists(archive):
                os.remove(archive)
            if not os.path.isdir(folder):
                raise FileNotFoundError(f"{folder} 不存在，无法打包")
            self._progress(95)
            compress_7z(folder, archive, log=self._log)
            size_mb = os.path.getsize(archive) / 1024.0 / 1024.0
            self._log(f"✔ 压缩完成：{archive}（{size_mb:.1f} MB）\n", LEVEL_OK)
            self._zip_path = archive
        except Exception as exc:  # noqa: BLE001
            self._fail(11, f"压缩打包失败：{exc}")
            self._building = False
            return
        self._step(11, "done")
        self._progress(100, "ok")
        self._status(f"构建完成！v{vi}", LEVEL_OK)
        self._log(f"\n✔ 构建完成：{build_dir}\n", LEVEL_OK)
        self._log(f"已生成压缩包：{self._zip_path}\n", LEVEL_OK)
        self._emit(type="done", ok=True)
        self._building = False

    # ---- 上传发布（**真实进度**来自蓝奏云 UploadFile 的 progress_callback） ----
    def _publish_release(self) -> None:
        zip_path = self._zip_path or os.path.join(
            _PACKAGES_DIR,
            "FaustLauncher-" + str(self.version_info).lstrip("V") + ".7z")
        if not os.path.isfile(zip_path):
            self._upload(0, "未找到压缩包")
            self._log(f"✕ 未找到压缩包：{zip_path}\n", LEVEL_BAD)
            return
        try:
            from functions.tools.post_extension_tools import _lanzou_session, PARSER_BASE
            from functions.web_update.lanzou_utils import GetOrCreateFolder, UploadFile
            from functions.base.config.web_config import get_lanzou_config

            self._upload(0, "登录蓝奏云…")
            self._log(f"开始发布 {self.version_info} …\n")
            session = _lanzou_session(self._log)
            self._upload(2, "定位文件夹 FaustLauncher…")
            fid = GetOrCreateFolder(session, "FaustLauncher")
            if not fid:
                raise RuntimeError("无法创建/定位蓝奏云文件夹：FaustLauncher")

            max_mb = int(get_lanzou_config().get("max_size_mb") or 66)
            self._upload(4, "上传压缩包…")
            last = {"pct": -1}

            def _on_progress(progress: float) -> None:
                percent = min(100, max(0, int(progress * 100)))
                if percent != last["pct"]:
                    last["pct"] = percent
                    self._upload(4 + percent * 0.9, f"上传中 {percent}%")   # 留 6% 给版本信息

            ret = UploadFile(session, zip_path, folder_id=fid, max_size_mb=max_mb, # type: ignore
                             progress_callback=_on_progress) or {}
            if ret.get("status") != 1:
                raise RuntimeError(f"上传失败：{ret.get('msg')}")

            share = ret.get("share_url") or ""
            url = PARSER_BASE + share
            self._upload(94, "写入版本信息…")
            self._log(f"✔ 上传成功，直链：{url}\n", LEVEL_OK)
            description = load_version_description(self.version_info)
            if description:
                self._log(f"· 已读取版本描述（{len(description)} 字）\n")
            else:
                self._log(f"⚠ 未找到 .local/{self.version_info}.md，版本描述将为空\n", LEVEL_WARN)
            upload_version_info(
                self.version_info,
                download_url=url,
                description=description,
                log=self._log,
            )
            self._upload(100, "发布完成")
            self._log(f"\n✔ 发布完成！下载链接：{url}\n", LEVEL_OK)
        except Exception as exc:  # noqa: BLE001
            self._upload(0, f"发布失败：{exc}")
            self._log(f"\n✕ 发布失败：{exc}\n", LEVEL_BAD)
    _window = None


# 入口
def main() -> int:
    # 源码用相对路径（按仓库根算）；构建产物统一走 cache/artifacts/ 的绝对路径
    os.chdir(_ROOT)
    try:
        from functions.base.config.settings_manager import get_settings_manager
        sm = get_settings_manager()
        sm.reset_all_settings()
        sm.save_settings()
        version = sm.get_setting("version_info")
    except Exception:  # noqa: BLE001
        version = "unknown"

    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        print(f"[BuildTool] 需要 pywebview：{exc}", file=sys.stderr)
        return 1

    api = BuildApi(version) # type: ignore
    index_html = os.path.join(_ROOT, "web", "build_ui", "index.html")
    win_w, win_h = child_window_size(780, 800)     # 内容区 780x800 + 40px 自绘标题栏
    min_w, min_h = child_window_size(680, 620)
    win = webview.create_window(
        f"FaustLauncher 构建工具 — v{version}",
        index_html, js_api=api, # type: ignore
        width=win_w, height=win_h, min_size=(min_w, min_h),
        background_color=window_background("#14161c"),
        frameless=True,    # 去掉系统标题栏, 改用与主界面同款的自绘标题栏
        easy_drag=False,   # 只允许拖标题栏
        shadow=False,
        hidden=True,     # 先隐藏, 注入主题+标题栏后淡入
    )
    api._window = win # type: ignore
    apply_window_chrome(win, show_when_ready=True)   # 共享主题层 + 当前皮肤 + 统一标题栏 (注入完再淡入)
    webview.start(icon=window_icon_path())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
