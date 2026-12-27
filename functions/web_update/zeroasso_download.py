"""资源下载、解压与可选字体处理链路（兼容 GUI 和无界面入口）。

下载源处理顺序：
1. 先尝试云端提供的原始链接；只请求一次，失败后立刻切换，不在慢速解析链上反复重试。
2. 原始链接未返回文件（HTML、JSON 或 HTTP 错误）时，调用本地蓝奏直链解析。
3. 直链仍失败时抛出明确异常，由调用方统一展示为下载失败。

解压相关函数负责在外层目录完成准备后再替换正式目录；可选字体安装失败
只提示用户，不影响汉化包本身的安装结果。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from functions.base.config.settings_manager import get_settings_manager
from functions.base.config.web_config import get_webnote
from functions.pages.download.download_gui import DownloadGUI
from functions.web_update import fast_download
from functions.web_update.download_utils import (
    check_need_up_translate,
    get_download_temp_root,
)
from functions.web_update.github_utils import GitHubReleaseFetcher

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    )

SEVEN_ZIP_PATH = r"resources\7-zip\7z.exe"


# ---------------------------------------------------------------------------
# 下载源打开与状态提示
# ---------------------------------------------------------------------------


def get_github_release_url():
    """从 GitHub Releases 查找最新的官方汉化包，返回 ``(下载地址, 版本)``。"""
    try:
        fetcher = GitHubReleaseFetcher(
            repo_owner="LocalizeLimbusCompany",
            repo_name="LocalizeLimbusCompany",
            use_proxy=False,
        )
        latest_release = fetcher.get_latest_release()
        if not latest_release:
            return None

        # 官方仓库同时可能发布其他格式附件，只挑选名为 LimbusLocalize 的 7z 包。
        for asset in latest_release.get_assets_by_extension(".7z"):
            if "LimbusLocalize" in asset.name:
                return asset.download_url, latest_release.name
        return None
    except (
        requests.exceptions.RequestException,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RuntimeError,
    ) as exc:
        print(f"获取 GitHub Release 失败: {exc}")
        return None


def _invalidate_direct_link(source_url):
    """原始链接对应的直链已失效时清掉本地缓存，便于下一次重新解析。"""
    try:
        from functions.web_update.lanzou_utils import InvalidateDirectLink

        InvalidateDirectLink(source_url)
    except (ImportError, OSError, ValueError, KeyError, RuntimeError, AttributeError):
        # 清理缓存只是辅助步骤，失败不影响随后的重新解析。
        pass


def _get_stream(url, **kwargs):
    """向指定地址发起流式 GET 请求，并检查 HTTP 状态。"""
    response = fast_download.session().get(url, **kwargs)
    response.raise_for_status()
    return response


def _open_stream(url, source_url, **kwargs):
    """打开直链下载流；直链失效时重新解析一次再请求。"""
    try:
        return _get_stream(url, **kwargs)
    except requests.exceptions.RequestException:
        # 没有原始链接或重解析结果相同，说明没有可回退的新地址，直接把原异常抛给上层。
        if not source_url or source_url == url:
            raise

        print(f"[Download] 直链可能已失效，重新解析: {source_url[:90]}")
        _invalidate_direct_link(source_url)
        retry_url = resolve_download_url(source_url)
        if not retry_url or retry_url == url:
            raise

        print(f"[Download] 重新解析得到直链: {retry_url[:90]}")
        return _get_stream(retry_url, **kwargs)


# 这些词属于下载链路的实现细节，只保留在终端日志中，不显示给界面用户。
_HIDDEN_STATUS_WORDS = ("直链", "原链接", "解析", "蓝奏", "限流", "HTTP")


def _status_reporter(gui, label=""):
    """生成阶段状态回调：终端保留细节，下载界面只展示用户能理解的提示。"""
    prefix = f"{label}: " if label else ""

    def report(text):
        raw = str(text)
        try:
            if gui is not None and getattr(gui, "current_file_var", None) is not None:
                if any(word in raw for word in _HIDDEN_STATUS_WORDS):
                    gui.current_file_var.set(prefix + "正在准备下载...")
                else:
                    gui.current_file_var.set(prefix + raw)
        except Exception:
            # 界面可能已关闭，状态栏写入失败不能中断下载流程。
            pass
        print(f"[Download] {prefix}{text}")

    return report


def _close_quietly(response):
    """尽力关闭响应对象；空响应或关闭失败都忽略。"""
    if response is None:
        return
    try:
        response.close()
    except (OSError, AttributeError, RuntimeError, requests.exceptions.RequestException):
        pass


def open_download_source(url, gui=None, label="", **kwargs):
    """打开下载流，返回 ``(response, 原始链接)``。

    先请求云端记录的原始链接一次；如果响应不是文件，则立刻切换到底层直链解析。
    两条路径都失败时抛出 ``requests.exceptions.RequestException``。
    """
    if not url:
        raise ValueError("下载链接为空")

    from functions.web_update.lanzou_utils import LooksLikeFileResponse, InvalidateDirectLink

    status = _status_reporter(gui, label)
    raw_response = None

    try:
        raw_response = fast_download.session().get(url, **kwargs)
        if raw_response.status_code < 400 and LooksLikeFileResponse(raw_response):
            return raw_response, url

        status(f"原链接未返回文件(HTTP {raw_response.status_code})")
    except requests.exceptions.RequestException as exc:
        status(f"原链接下载失败({type(exc).__name__})")
        raw_response = None

    _close_quietly(raw_response)

    # 原始链接失败后立即切换直链，避免在已经不可用的链接上重复等待。
    status("原链接失败，立刻解析直链...")
    resolved_url = resolve_download_url(url, gui=gui, label=label)
    for attempt in (1, 2):
        if not resolved_url or resolved_url == url:
            break
        response = None
        try:
            response = _open_stream(resolved_url, url, **kwargs)
        except requests.exceptions.RequestException as exc:
            status(f"直链下载失败({type(exc).__name__})")
        else:
            if response.status_code < 400 and LooksLikeFileResponse(response):
                return response, url
            status(f"直链未返回文件(HTTP {response.status_code})")
        _close_quietly(response)
        if attempt == 1:
            # 缓存的直链可能已过期或返回 200 HTML 错误页：清理缓存后重新解析一次。
            try:
                InvalidateDirectLink(url)
            except Exception:
                pass
            status("直链可能已失效，清理缓存后重新解析...")
            resolved_url = resolve_download_url(url, gui=gui, label=label)

    raise requests.exceptions.ConnectionError(
        f"原链接与直链均无法下载: {label or url}"
    )


def resolve_download_url(url, gui=None, label=""):
    """把蓝奏原始链接解析成直链并回报进度。

    非蓝奏链接或者解析失败时返回原始链接，调用方据此判断是否需要换源。
    """
    if not url:
        return url

    try:
        from functions.web_update.lanzou_utils import IsLanzouUrl, ResolveDownloadUrl

        if not IsLanzouUrl(url):
            return url

        status = _status_reporter(gui, label)
        resolved_url = ResolveDownloadUrl(url, log=status, retries=2)
        print(
            f"[Download] 直链解析 {label or ''}: {url[:90]} -> {resolved_url[:90]}"
        )
        return resolved_url
    except (ImportError, OSError, ValueError, KeyError, RuntimeError, AttributeError) as exc:
        print(f"[Download] 直链解析失败，使用原始链接: {exc}")
        return url


def download_file(url, local_filename):
    """无界面下载文件到指定路径，打印进度；成功返回 True，失败返回 False。"""
    try:
        response, _source_url = open_download_source(
            url,
            label=os.path.basename(local_filename),
            stream=True,
            verify=False,
        )
        response.raise_for_status()

        total_size = int(response.headers.get("content-length", 0))
        os.makedirs(os.path.dirname(local_filename), exist_ok=True)

        def report_progress(done, total):
            size = total or total_size
            if size > 0:
                percent = done / size * 100
                print(
                    f"\r下载进度: {percent:.1f}% ({done}/{size} bytes)",
                    end="",
                )

        ok = fast_download.download(
            url,
            local_filename,
            resp=response,
            progress=report_progress,
        )
        print("\n下载完成!")
        return ok
    except requests.exceptions.RequestException as exc:
        print(f"下载失败: {exc}")
        return False
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"下载过程中出现错误: {exc}")
        return False


# ---------------------------------------------------------------------------
# 解压与配置
# ---------------------------------------------------------------------------


def _find_7zip_executable():
    """查找可用的 7z.exe：优先随包版本，再尝试系统安装目录。"""
    candidates = [Path(SEVEN_ZIP_PATH)]
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "7-Zip" / "7z.exe")

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _find_system_tar():
    """查找 Windows 自带的 tar.exe，用于没有 7-Zip 时解压归档。"""
    if os.name != "nt":
        return None
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        return None
    tar = Path(system_root) / "System32" / "tar.exe"
    return tar if tar.is_file() else None


def extract_with_7zip(archive_path, extract_path):
    """优先用 7z.exe 解压；没有 7-Zip 时回退 Windows 自带 tar。"""
    archive = Path(archive_path).resolve()
    folder = Path(extract_path).resolve()
    if not archive.is_file():
        return False

    seven_zip = _find_7zip_executable()
    if seven_zip is not None:
        command = [
            str(seven_zip),
            "x",
            str(archive),
            f"-o{folder}",
            "-y",
            "-r",
        ]
    else:
        tar = _find_system_tar()
        if tar is None:
            return False
        command = [str(tar), "-xf", str(archive), "-C", str(folder)]

    try:
        folder.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            print(f"解压失败 ({result.returncode}) {result.stderr[:400]}")
            return False
        return True
    except OSError as exc:
        print(f"无法解压文件: {exc}")
        return False


def extract_with_zipfile_backup(archive_path, extract_path):
    """用 Python 标准库 zipfile 作为 7-Zip 失败后的备用解压方案。"""
    try:
        print("尝试使用 zipfile 作为备用方案...")
        with zipfile.ZipFile(archive_path, "r") as archive:
            archive.extractall(extract_path)
        print("zipfile 解压成功!")
        return True
    except zipfile.BadZipFile:
        print("文件不是 zip 格式，无法使用 zipfile 解压")
        return False
    except (OSError, ValueError) as exc:
        print(f"zipfile 解压失败: {exc}")
        return False


def extract_7z_file(archive_path, extract_path):
    """解压归档文件到目标目录，优先 7-Zip，失败后回退 zipfile。"""
    print(f"开始解压文件到: {extract_path}")
    if not os.path.exists(archive_path):
        print(f"错误: 压缩文件不存在: {archive_path}")
        return False

    if extract_with_7zip(archive_path, extract_path):
        return True

    print("7-Zip 解压失败，尝试使用 zipfile 备用方案...")
    return extract_with_zipfile_backup(archive_path, extract_path)


def _install_fonts(archive_path):
    """解压字体包并覆盖到项目的 assets/Font 目录。"""
    with TemporaryDirectory(prefix="faust_font_", dir=get_download_temp_root()) as temp_dir:
        work = Path(temp_dir)
        if not extract_7z_file(archive_path, str(work)):
            return False

        font_source = None
        for candidate in (work / "Font", work / "assets" / "Font"):
            if candidate.is_dir():
                font_source = candidate
                break

        if font_source is None:
            for root, _dirs, _files in os.walk(work):
                if Path(root).name.lower() == "font":
                    font_source = Path(root)
                    break

        if font_source is None:
            print("[Font] 字体包中未找到 Font 目录，跳过")
            return False

        destination = Path(_PROJECT_ROOT) / "assets" / "Font"
        destination.mkdir(parents=True, exist_ok=True)

        for root, _dirs, files in os.walk(font_source):
            source_dir = Path(root)
            relative = source_dir.relative_to(font_source)
            target_dir = destination / relative
            target_dir.mkdir(parents=True, exist_ok=True)
            for filename in files:
                shutil.copy2(source_dir / filename, target_dir / filename)

        print(f"[Font] 已安装字体到 {destination}")
        return True


def create_config_file(game_path):
    """在游戏语言目录写入 config.json，使游戏使用已安装的汉化。"""
    try:
        from functions.web_update.translation_source import get_translation_dir_name

        config_path = Path(game_path) / "LimbusCompany_Data" / "Lang" / "config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config = {
            "lang": get_translation_dir_name(),
            "titleFont": "",
            "contextFont": "",
            "samplingPointSize": 78,
            "padding": 5,
        }
        config_path.write_text(
            json.dumps(config, ensure_ascii=False, indent=4),
            encoding="utf-8",
        )
        print(f"[base] 配置文件已创建: {config_path}")
        return True
    except (OSError, ValueError, TypeError) as exc:
        print(f"创建配置文件失败: {exc}")
        return False


def cleanup_temp_files(temp_path):
    """删除单个临时文件；文件不存在视为已清理。"""
    try:
        if os.path.exists(temp_path):
            os.remove(temp_path)
            print("临时文件已清理")
    except OSError as exc:
        print(f"清理临时文件失败: {exc}")


def verify_download(file_path):
    """检查下载文件基本特征：大小不能过小，文件头至少可读取 10 字节。"""
    try:
        file_size = os.path.getsize(file_path)
        if file_size < 1000:
            print(f"错误: 下载的文件太小，可能不完整: {file_size} bytes")
            return False

        with open(file_path, "rb") as stream:
            header = stream.read(10)
        if len(header) < 10:
            print("错误: 文件头读取失败，文件可能损坏")
            return False

        print(f"文件验证通过，大小: {file_size} bytes")
        return True
    except OSError as exc:
        print(f"文件验证失败: {exc}")
        return False


# ---------------------------------------------------------------------------
# GUI 下载进度
# ---------------------------------------------------------------------------


class _GuiDownloadProgress:
    """把底层进度回调节流成 GUI 更新，并平滑显示下载百分比。"""

    ANIMATION_SPEED = 0.15
    UPDATE_INTERVAL = 0.1

    def __init__(self, gui, fallback_total):
        self.gui = gui
        self.fallback_total = fallback_total
        self._lock = threading.Lock()
        now = time.time()
        self._done = 0
        self._target = 0.0
        self._animated = 0.0
        self._speed = 0.0
        self._last_time = now
        self._last_done = 0
        self._last_anim = now

    @property
    def done(self):
        """返回最近一次回调记录的已下载字节数。"""
        return self._done

    def update(self, done, total):
        """接收下载线程进度，最多每 0.1 秒刷新一次界面。"""
        now = time.time()
        with self._lock:
            span = now - self._last_time
            if span > 0:
                self._speed = (done - self._last_done) / span / 1024
            self._done = done
            if total:
                self._target = min(100.0, done / total * 100)
            self._last_time = now
            self._last_done = done

            if now - self._last_anim <= self.UPDATE_INTERVAL:
                return

            diff = self._target - self._animated
            if diff > 0:
                self._animated += diff * self.ANIMATION_SPEED
            percent = self._animated
            speed = self._speed
            self._last_anim = now

        self.gui.update_progress(
            percent,
            done,
            total or self.fallback_total,
            speed,
        )


def download_file_with_gui(url, local_filename, gui, file_name):
    """下载单个文件并同步 GUI 进度；取消或失败时返回 False。"""
    try:
        response, _source_url = open_download_source(
            url,
            gui=gui,
            label=file_name,
            stream=True,
            verify=False,
        )
        gui.current_file_var.set(f"{file_name}")
        response.raise_for_status()

        total_size = int(response.headers.get("content-length", 0))
        if total_size == 0:
            # 部分源不返回 Content-Length，用 10 MB 作为进度展示的兜底总量。
            total_size = 10 * 1024 * 1024

        folder = os.path.dirname(local_filename)
        if folder:
            os.makedirs(folder, exist_ok=True)

        progress = _GuiDownloadProgress(gui, total_size)
        ok = fast_download.download(
            url,
            local_filename,
            resp=response,
            progress=progress.update,
            cancel=lambda: gui.is_downloading,
        )
        if not ok:
            return False

        # 下载线程正常返回后，以实际已写入字节数补发一次 100%，避免界面停在 99%。
        downloaded_size = progress.done or os.path.getsize(local_filename)
        if not gui.is_downloading:
            return False

        gui.update_progress(100, downloaded_size, total_size, 0)
        return True
    except requests.exceptions.RequestException as exc:
        gui.current_file_var.set(f"下载失败: {exc}")
        return False
    except (OSError, ValueError, TypeError, RuntimeError, KeyError) as exc:
        gui.current_file_var.set(f"下载过程中出现错误: {exc}")
        return False


# ---------------------------------------------------------------------------
# 云端汉化下载地址
# ---------------------------------------------------------------------------


def _fetch_download_path(note_name, pwd, get_path):
    """读取云端笔记内容，并按调用方提供的取值函数提取下载地址。"""
    from functions.webFunc import Note

    if not note_name:
        return None

    note = Note("translation", note_name, pwd)
    note.fetch_note_info()
    data = json.loads(note.note_content)
    path = get_path(data)
    version = str(data.get("llc_version") or "")

    if path:
        print(f"成功获取到下载地址: {path}")
        return path, version

    print("未获取到下载地址，失败...")
    return None


def get_download_path_ByNote():
    """从笔记中读取蓝奏云/镜像直链下载地址。"""
    address, pwd = get_webnote("translation")

    def pick_path(note):
        return note["llc_download_mirror"]["seven"]["direct"]

    return _fetch_download_path(address, pwd, pick_path)


def get_download_path_ByGhProxy():
    """从笔记读取 GitHub 地址并拼接 gh-proxy 代理前缀。"""
    address, _pwd = get_webnote("translation")

    def pick_path(note):
        return "https://gh-proxy.org/" + note["llc_download_url"]["seven"]

    return _fetch_download_path(address, "", pick_path)


def get_download_path_ByLanzouyun():
    """读取蓝奏云下载镜像；缺失时依次回退 GitHub 代理和 UpFile 镜像。"""
    address, _pwd = get_webnote("translation")

    def pick_path(note):
        # 1. 优先使用云端记录的蓝奏云转存链接。
        lanzou = note.get("lanzou_download_url") or {}
        if isinstance(lanzou, dict) and lanzou.get("seven"):
            return lanzou["seven"]

        # 2. 蓝奏云缺失时回退 GitHub 直链，通过 gh-proxy 加速。
        github = note.get("llc_download_url") or {}
        if isinstance(github, dict) and github.get("seven"):
            print("[Download] 云端未提供蓝奏云镜像，回退到 GitHub 代理源")
            return "https://gh-proxy.org/" + github["seven"]

        # 3. 最后才使用 UpFile 镜像，避免没有蓝奏云地址就直接判定失败。
        mirror = note.get("llc_download_mirror") or {}
        seven = mirror.get("seven") if isinstance(mirror, dict) else None
        if isinstance(seven, dict) and seven.get("direct"):
            print("[Download] 云端未提供蓝奏云镜像，回退到 UpFile 镜像")
            return seven["direct"]

        return ""

    return _fetch_download_path(address, "", pick_path)


def _find_refer_root():
    """查找可用的汉化参考目录，供 OurPlay 结构转换时重命名哈希文件。"""
    from functions.web_update.translation_source import (
        get_translation_dir,
        get_translation_dir_name,
    )

    # 优先在已配置的游戏目录内查找当前汉化文件夹以及历史目录名。
    game_path = get_settings_manager().get_setting("game_path")
    if game_path:
        lang_root = os.path.join(game_path, "LimbusCompany_Data", "Lang")
        translated = os.path.join(lang_root, get_translation_dir_name())
        if os.path.isdir(translated):
            return translated

        for directory in ("LLC_zh-CN", "OurPlayHanHua"):
            candidate = os.path.join(lang_root, directory)
            if os.path.isdir(candidate):
                return candidate

    # 游戏目录未配置或未命中时，再回退到启动器自身的 lang 目录。
    candidate = os.path.abspath(get_translation_dir())
    if os.path.isdir(candidate):
        return candidate

    for directory in ("LLC_zh-CN", "OurPlayHanHua"):
        candidate = os.path.abspath(os.path.join("lang", directory))
        if os.path.isdir(candidate):
            return candidate

    return ""


def _zero_release(gui):
    """按设置中的下载源索引获取零协会汉化包信息（地址、版本）。"""
    way = get_settings_manager().get_setting("translate_download_way")

    if way == 3:
        # GitHub 下载源失败时最多重试 3 次，只有界面仍处于下载状态才继续。
        for attempt in range(3):
            if not gui.is_downloading:
                return None

            release = get_github_release_url()
            if release and release[0]:
                return release

            if attempt < 2:
                gui.current_file_var.set("获取 GitHub 版本失败，正在重试…")
                time.sleep(0.35 * (attempt + 1))
        return None

    # 0=蓝奏云直链回退链，1=GitHub 代理，2=UpFile 镜像；索引来自设置页。
    fetchers = {
        0: get_download_path_ByLanzouyun,
        1: get_download_path_ByGhProxy,
        2: get_download_path_ByNote,
    }
    fetch = fetchers.get(way)
    if fetch is None:
        raise ValueError("请重新选择汉化下载源。")

    result = fetch()
    # 云端完全未配置汉化笔记时，不直接判定失败，尝试官方 GitHub Release。
    if not result and not get_webnote("translation")[0] and gui.is_downloading:
        gui.current_file_var.set("未配置汉化镜像，正在检查官方版本…")
        return get_github_release_url()
    return result


def _transfer(gui, url, path, label):
    """下载并校验单个文件；取消、下载失败或校验失败时返回 False。"""
    if not gui.is_downloading or not url:
        return False
    if not download_file_with_gui(url, str(path), gui, label):
        return False
    if not gui.is_downloading:
        return False
    return verify_download(str(path))


def _ensure_refer_root(gui):
    """确保存在参考汉化包；先下载到暂存目录，完整后再替换正式目录。"""
    from functions.base.common.deploy import replace_tree

    # 已有可用的参考包就直接复用，避免每次安装 OurPlay 包都重复下载。
    refer = _find_refer_root()
    if refer:
        return refer

    gui.current_file_var.set("正在获取零协会参考包…")
    release = _zero_release(gui)
    if not release:
        return ""

    lang_root = Path("lang").absolute()
    lang_root.mkdir(exist_ok=True)

    # 下载暂存统一放在 cache/download_tmp；后续替换仍由 replace_tree 处理。
    with TemporaryDirectory(prefix="reference_", dir=get_download_temp_root()) as work_dir:
        archive = Path(work_dir) / "reference.7z"
        if not _transfer(gui, release[0], archive, "零协会参考包"):
            return ""
        if not extract_7z_file(str(archive), work_dir) or not gui.is_downloading:
            return ""

        source = Path(work_dir) / "LimbusCompany_Data" / "Lang" / "LLC_zh-CN"
        if not source.is_dir():
            return ""

        replace_tree(source, lang_root / "LLC_zh-CN")

    return str(lang_root / "LLC_zh-CN")


# ---------------------------------------------------------------------------
# 汉化与资源安装
# ---------------------------------------------------------------------------


def _remove_bundled_fonts(target):
    """移除汉化包中混入的字体文件，避免覆盖用户本地字体。"""
    removed = 0
    for folder_name in ("Font", "Font/Context", "Font/Title"):
        font_dir = os.path.join(target, folder_name)
        if not os.path.isdir(font_dir):
            continue

        for filename in os.listdir(font_dir):
            if not filename.lower().endswith((".ttf", ".otf", ".ttc")):
                continue
            try:
                os.remove(os.path.join(font_dir, filename))
                removed += 1
            except OSError:
                pass

    if removed:
        print(f"[OurPlay] 已移除汉化包中混入的字体文件: {removed} 个")
    return removed


def _write_ourplay_version(target, version, is_god):
    """把 OurPlay 汉化版本和平台标记写入 info/version.json。"""
    info_dir = os.path.join(target, "info")
    os.makedirs(info_dir, exist_ok=True)
    payload = {
        "version": str(version),
        "platform": "ourplay_god" if is_god else "ourplay_normal",
    }
    with open(os.path.join(info_dir, "version.json"), "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


def _install_ourplay(gui, temp_file, game_path, version, is_god):
    """解包并安装 OurPlay 汉化包；失败时保留旧版本并返回 False。"""
    from functions.base.common.deploy import replace_tree
    from functions.web_update.ourplay_download import prepare_ourplay_dir
    from functions.web_update.translation_source import get_builtin_translation_dir

    gui.current_file_var.set("正在处理汉化包结构...")
    ourplay_root = ""
    temp_extract = ""

    try:
        refer_root = _ensure_refer_root(gui)
        if not refer_root:
            gui.current_file_var.set("汉化包处理失败: 参考包获取失败, 无法重命名哈希文件")
            print("_install_ourplay: 参考包获取失败")
            return False

        ourplay_root, temp_extract = prepare_ourplay_dir(
            temp_file,
            refer_root=refer_root,
        )
    except (
        OSError,
        shutil.Error,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        zipfile.BadZipFile,
    ) as exc:
        gui.current_file_var.set(f"汉化包处理失败: {exc}")
        print(f"_install_ourplay: 汉化包处理失败: {exc}")
        return False

    def prepare(target):
        # 替换正式目录前先清理混入字体并补写版本信息，避免替换到一半失败。
        _remove_bundled_fonts(target)
        _write_ourplay_version(target, version, is_god)

    try:
        if not gui.is_downloading:
            return False

        replace_tree(ourplay_root, get_builtin_translation_dir(), prepare=prepare)
        return True
    except (OSError, shutil.Error, ValueError) as exc:
        gui.current_file_var.set(f"汉化包安装失败，已保留原版本。{exc}")
        return False
    finally:
        if temp_extract:
            shutil.rmtree(temp_extract, ignore_errors=True)


def _translation(gui, folder, work):
    """检查当前平台的汉化版本，下载并解压到暂存目录；失败返回 False。"""
    from functions.web_update.translation_source import (
        get_builtin_dir_name,
        is_god_source,
        is_ourplay_source,
    )

    ourplay = is_ourplay_source()
    god = is_god_source()
    label = "OurPlay 汉化包" if ourplay else "零协会汉化包"
    gui.current_file_var.set(f"正在检查{label}…")

    # OurPlay 平台走 Android 风格的安装包结构，需要额外获取其官方信息并转换目录。
    if ourplay:
        from functions.web_update.ourplay_download import get_ourplay_download_info

        info = get_ourplay_download_info(official=not god)
        release = (info[0], info[3]) if info else None
    else:
        release = _zero_release(gui)

    if not release or not release[0]:
        gui.current_file_var.set(f"获取{label}下载地址失败")
        return False

    url, version = release
    if not check_need_up_translate(version):
        gui.current_file_var.set("已是最新汉化版本")
        return True

    # 下载后先放在临时工作目录，解压/转换确认完整后才替换正式目录。
    archive = work / ("ourplay_translation.zip" if ourplay else "LimbusLocalize_latest.7z")
    if not _transfer(gui, url, archive, label):
        return False

    if ourplay:
        return _install_ourplay(gui, str(archive), str(folder), version, god)

    if not extract_7z_file(str(archive), str(folder)) or not gui.is_downloading:
        return False

    source = folder / "LimbusCompany_Data" / "Lang" / get_builtin_dir_name()
    if not source.is_dir() or not any(source.iterdir()):
        gui.current_file_var.set("未找到有效的汉化包目录")
        return False
    return True


def _optional_fonts(gui, work):
    """尝试安装可选字体包；未配置字体地址或安装失败时保留当前字体。"""
    font_target = Path(_PROJECT_ROOT) / "assets/Font/Context/ChineseFont.ttf"
    # 用户或历史版本已经放置字体时不再覆盖，避免每次更新汉化都重下字体包。
    if font_target.is_file():
        return

    # 字体包属于可选资源，地址放在 web_config.json 的 webnote.font.address；
    # 缺失时直接跳过，不能因为可选字体配置缺失阻断汉化安装。
    url, _pwd = get_webnote("font")
    if not url:
        print("[Font] 未配置 webnote.font.address，跳过可选字体更新")
        return

    archive = work / "LLCCN-Font.7z"
    try:
        if _transfer(gui, url, archive, "TTF 字体文件") and _install_fonts(str(archive)):
            return
    except (OSError, shutil.Error, ValueError, TypeError, RuntimeError) as exc:
        print(f"[Font] 字体包安装失败: {exc}")

    if gui.is_downloading:
        gui.current_file_var.set("字体未更新，保留当前字体")


def download_and_extract_gui(
    gui: DownloadGUI,
    config_path: str = "",
    download_files=None,
    auto_close: bool = True,
) -> bool:
    """下载并解压汉化包或自定义资源；可选字体失败不影响整体任务结果。"""
    try:
        if not config_path or not Path(config_path).is_dir() or not gui.is_downloading:
            return False

        target = Path(config_path)
        with TemporaryDirectory(prefix="download_", dir=get_download_temp_root()) as temp_dir:
            work = Path(temp_dir)

            # 自定义资源模式：调用方给出明确的下载列表，逐一下载并直接解压到目标目录。
            if download_files is not None:
                if not download_files:
                    return False
                for spec in download_files:
                    archive = work / Path(spec["temp_filename"]).name
                    if not _transfer(gui, spec["url"], archive, spec["name"]):
                        return False
                    if not extract_7z_file(str(archive), str(target)):
                        return False
                return bool(gui.is_downloading)

            # 汉化模式：先确认并安装汉化包，再尝试可选字体，最后写入游戏语言配置。
            if not _translation(gui, target, work) or not gui.is_downloading:
                return False

            _optional_fonts(gui, work)
            if not gui.is_downloading:
                return False

            create_config_file(str(target))
            return True
    except (
        OSError,
        shutil.Error,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        requests.exceptions.RequestException,
        zipfile.BadZipFile,
    ) as exc:
        gui.current_file_var.set(f"下载失败，{exc}")
        return False
    finally:
        if auto_close:
            gui.is_downloading = False


def main_gui(parent, config_path: str = ""):
    """创建带下载进度的 GUI 对象，供旧版页面入口调用。"""
    return DownloadGUI(parent, config_path, download_func=download_and_extract_gui)


def _remove_archive_junk(target_dir):
    """清理资源包解压后常见的无关文件或目录。"""
    for name in ("__MACOSX", ".DS_Store", ".gitkeep"):
        path = os.path.join(target_dir, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def download_and_extract_mod(gui, target_dir, download_files):
    """无界面下载并解压资源包，供下载中心与重装流程调用。

    Args:
        gui: HeadlessDownloadGUI 实例，承载进度文案和取消状态。
        target_dir: 解压目标目录。
        download_files: 资源列表，每项包含 ``url``、``name``、``temp_filename``。

    Returns:
        bool: 全部文件下载并解压成功返回 True；取消或失败返回 False。
    """
    with TemporaryDirectory(prefix="download_", dir=get_download_temp_root()) as temp_root:
        try:
            for file_info in download_files:
                if not gui.is_downloading:
                    return False

                url = file_info.get("url", "")
                name = file_info.get("name", "unknown")
                temp_filename = file_info.get("temp_filename", f"{name}.7z")
                if not url:
                    return False

                temp_file = os.path.join(temp_root, os.path.basename(temp_filename))
                gui.current_file_var.set(f"正在下载 {name}...")
                print(f"[DownloadCenter] 开始下载: {url}")
                ok = download_file_with_gui(url, temp_file, gui, name)
                print(
                    f"[DownloadCenter] 下载结果: ok={ok}, "
                    f"exists={os.path.exists(temp_file)}"
                )

                if not ok or not gui.is_downloading or not os.path.isfile(temp_file):
                    # 及时写入失败文案，避免下载抽屉一直显示“等待中”。
                    gui.current_file_var.set(f"{name} 下载失败")
                    return False

                gui.current_file_var.set(f"正在解压 {name}...")
                if not extract_7z_file(temp_file, target_dir):
                    gui.current_file_var.set(f"{name} 解压失败")
                    return False

                _remove_archive_junk(target_dir)

            return bool(download_files) and gui.is_downloading
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            zipfile.BadZipFile,
        ) as exc:
            print(f"[DownloadCenter] 下载/解压失败: {exc}")
            import traceback

            traceback.print_exc()
            return False
