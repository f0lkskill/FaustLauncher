"""资源下载与解压链路（GUI 与无界面调用共用）。

下载入口分两级：先用笔记/云端里记录的**原始链接**请求，确认拿到的不是文件
（HTML/JSON 页面或 HTTP 错误）才触发 :func:`resolve_download_url` 走启动器
本地的蓝奏直链解析；解析成功再请求直链。整个过程只在必要时解析一次，失败
会明确抛错，不把同一个链接当“回退直链”反复请求。

下载完成后由 ``extract_*`` 系列解压到目标目录；``download_and_extract_mod``
是无界面入口（下载中心/重装流程调用），``download_and_extract_gui`` 是带
进度界面的入口。取消、限流、失败状态都通过 HeadlessDownloadGUI 回传。
"""

import os
import sys

if getattr(sys, 'frozen', False):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import time
import threading
import requests
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from functions.pages.download.download_gui import DownloadGUI
from functions.web_update.github_utils import GitHubReleaseFetcher
from functions.web_update.download_utils import check_need_up_translate
from functions.web_update import fast_download
from functions.base.config.settings_manager import get_settings_manager
from functions.base.config.web_config import get_webnote

SEVEN_ZIP_PATH = r"resources\7-zip\7z.exe"

def get_github_release_url() -> tuple[str, str] | None:
    """从 GitHub Releases 查找最新的官方汉化包。"""
    try:
        fetcher = GitHubReleaseFetcher(
            repo_owner="LocalizeLimbusCompany",
            repo_name="LocalizeLimbusCompany",
            use_proxy=False
        )
        
        latest_release = fetcher.get_latest_release()
        if not latest_release:
            return None
            
        windows_assets = latest_release.get_assets_by_extension(".7z")
        for asset in windows_assets:
            if "LimbusLocalize" in asset.name:
                return asset.download_url, latest_release.name
                
        return None
    except Exception as e:
        print(f"获取GitHub Release失败: {e}")
        return None

def _invalidate_direct_link(source_url):
    """原始链接对应的直链失效时，清掉缓存迫使下一轮重新解析。"""
    try:
        from functions.web_update.lanzou_utils import InvalidateDirectLink
        InvalidateDirectLink(source_url)
    except Exception:
        pass

def _open_stream(url, source_url, **kwargs):
    """请求直链；失败时让旧直链失效、重新解析一次再请求。"""
    try:
        resp = fast_download.session().get(url, **kwargs)
        resp.raise_for_status()
        return resp
    except requests.exceptions.RequestException:
        if not source_url or source_url == url:
            raise
        print("[Download] 直链可能已失效，重新解析: %s" % source_url[:90])
        _invalidate_direct_link(source_url)
        retry_url = resolve_download_url(source_url)
        if not retry_url or retry_url == url:
            raise
        resp = fast_download.session().get(retry_url, **kwargs)
        resp.raise_for_status()
        return resp

#: 这些是下载链路的内部实现细节，只写终端日志，不要出现在下载抽屉里。
_HIDDEN_STATUS_WORDS = ('直链', '原链接', '解析', '蓝奏', '限流', 'HTTP')


def _status_reporter(gui, label=''):
    """生成一个状态回调：终端保留细节，下载抽屉只显示用户能理解的阶段。"""
    prefix = f"{label}: " if label else ""

    def _status(text):
        """内部状态相关处理。"""
        raw = str(text)
        try:
            if gui is not None and getattr(gui, 'current_file_var', None) is not None:
                if any(word in raw for word in _HIDDEN_STATUS_WORDS):
                    # 转直链/解析/HTTP 状态码都属于内部步骤，统一收成一句。
                    gui.current_file_var.set(prefix + '正在准备下载...')
                else:
                    gui.current_file_var.set(prefix + raw)
        except Exception:
            pass
        print(f"[Download] {prefix}{text}")
    return _status

# 原链接只试一次: 失败立刻改走直链解析, 不再"等几秒再重试"。
# 蓝奏/第三方解析链本来就慢, 再压在原链接上重试只会让用户干等。
RAW_LINK_ATTEMPTS = 1
RAW_LINK_RETRY_WAIT = 0.0

def _close_quietly(resp):
    """尽力关闭响应对象，None/已关闭都不算错误。"""
    try:
        if resp is not None:
            resp.close()
    except Exception:
        pass

def open_download_source(url, gui=None, label='', **kwargs):
    """打开下载流: 先试原始链接, 失败**立刻**改走直链解析(不重试原链接)。

    返回 ``(response, source_url)``; 两条路都拿不到文件时抛
    ``requests.exceptions.RequestException``, 由调用方统一记为失败。

    Args:
        url: 笔记/云端里记录的原始链接（可能是解析器包装链接）。
        gui: 可选下载 GUI，用于回传阶段文案。
        label: 日志里的资源名前缀。
        **kwargs: 透传给 ``session.get``（如 stream=True、timeout）。

    Returns:
        tuple[requests.Response, str]: 响应体与原始链接。

    Raises:
        requests.exceptions.RequestException: 原始链接和直链都无法下载。
    """
    if not url:
        raise ValueError('下载链接为空')

    from functions.web_update.lanzou_utils import LooksLikeFileResponse

    status = _status_reporter(gui, label)

    resp = None
    try:
        resp = fast_download.session().get(url, **kwargs)
        if resp.status_code < 400 and LooksLikeFileResponse(resp):
            return resp, url
        status(f'原链接未返回文件(HTTP {resp.status_code})')
    except requests.exceptions.RequestException as e:
        status(f'原链接下载失败({type(e).__name__})')
        resp = None
    _close_quietly(resp)

    status('原链接失败，立刻解析直链...')
    resolved = resolve_download_url(url, gui=gui, label=label)
    if resolved and resolved != url:
        try:
            return _open_stream(resolved, url, **kwargs), url
        except requests.exceptions.RequestException as e:
            status(f'直链下载失败({type(e).__name__})')

    raise requests.exceptions.ConnectionError(
        '原链接与直链均无法下载: %s' % (label or url))

def resolve_download_url(url, gui=None, label=''):
    """触发本地蓝奏直链解析，并把阶段信息回报给下载 UI。

    Args:
        url: 原始链接；非蓝奏链接时原样返回。
        gui: 可选下载 GUI。
        label: 日志前缀。

    Returns:
        str: 直链；解析失败仍是原始链接，调用方需比较两者是否相同。
    """
    if not url:
        return url
    try:
        from functions.web_update.lanzou_utils import IsLanzouUrl, ResolveDownloadUrl
        if not IsLanzouUrl(url):
            return url

        _status = _status_reporter(gui, label)

        resolved = ResolveDownloadUrl(url, log=_status, retries=2)
        print(f"[Download] 直链解析 {label or ''}: {url[:90]} -> {resolved[:90]}")
        return resolved
    except Exception as e:
        print(f"[Download] 直链解析失败，使用原始链接: {e}")
        return url

def download_file(url, local_filename):
    """把 URL 下载到本地文件并打印进度，失败返回 False。"""
    try:
        response, _source = open_download_source(
            url, label=os.path.basename(local_filename), stream=True)
        response.raise_for_status()

        total_size = int(response.headers.get('content-length', 0))
        os.makedirs(os.path.dirname(local_filename), exist_ok=True)

        def _progress(done, total):
            """内部进度相关处理。"""
            size = total or total_size
            if size > 0:
                percent = (done / size) * 100
                print(f"\r下载进度: {percent:.1f}% ({done}/{size} bytes)", end='')

        ok = fast_download.download(url, local_filename, resp=response, progress=_progress)

        print("\n下载完成!")
        return ok

    except requests.exceptions.RequestException as e:
        print(f"下载失败: {e}")
        return False
    except Exception as e:
        print(f"下载过程中出现错误: {e}")
        return False

def extract_with_7zip(archive_path, extract_path):
    """Prefer the original 7-Zip installation, then Windows' built-in archive reader."""
    archive = Path(archive_path).resolve()
    folder = Path(extract_path).resolve()
    if not archive.is_file():
        return False
    candidates = [Path(SEVEN_ZIP_PATH)]
    if os.name == "nt":
        candidates.extend(Path(os.environ[key]) / "7-Zip" / "7z.exe"
                          for key in ("ProgramFiles", "ProgramFiles(x86)") if key in os.environ)
    seven = next((exe for exe in candidates if exe.is_file()), None)
    if seven is not None:
        command = [str(seven.resolve()), "x", str(archive), f"-o{folder}", "-y", "-r"]
    elif os.name == "nt" and "SystemRoot" in os.environ:
        tar = Path(os.environ["SystemRoot"]) / "System32" / "tar.exe"
        if not tar.is_file():
            return False
        command = [str(tar), "-xf", str(archive), "-C", str(folder)]
    else:
        return False
    try:
        folder.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, errors="replace", check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            print(f"解压失败 ({result.returncode}) {result.stderr[:400]}")
            return False
        return True
    except OSError as exc:
        print(f"无法解压文件 {exc}")
        return False


def extract_with_zipfile_backup(archive_path, extract_path):
    """extractwithzipfilebackup相关处理。"""
    import zipfile
    try:
        print("尝试使用zipfile作为备用方案...")
        
        with zipfile.ZipFile(archive_path, 'r') as zip_ref:
            zip_ref.extractall(extract_path)
        print("zipfile解压成功!")
        return True
    except zipfile.BadZipFile:
        print("文件不是zip格式，无法使用zipfile解压")
        return False
    except Exception as e:
        print(f"zipfile解压失败: {e}")
        return False
def extract_7z_file(archive_path, extract_path):
    """extract7z文件相关处理。"""
    print(f"开始解压文件到: {extract_path}")
    
    if not os.path.exists(archive_path):
        print(f"错误: 压缩文件不存在: {archive_path}")
        return False
    
    if extract_with_7zip(archive_path, extract_path):
        return True
    
    print("7-Zip解压失败，尝试使用zipfile备用方案...")
    return extract_with_zipfile_backup(archive_path, extract_path)

def _install_fonts(archive_path):
    """内部安装fonts。"""
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix='faust_font_')
    try:
        if not extract_7z_file(archive_path, tmp):
            return False
        font_src = None
        for cand in (
            os.path.join(tmp, 'Font'),
            os.path.join(tmp, 'assets', 'Font'),
        ):
            if os.path.isdir(cand):
                font_src = cand
                break
        if not font_src:
            for root, dirs, _ in os.walk(tmp):
                if os.path.basename(root).lower() == 'font':
                    font_src = root
                    break
        if not font_src:
            print("[Font] 字体包中未找到 Font 目录, 跳过", flush=True)
            return False
        dest = os.path.join(_PROJECT_ROOT, 'assets', 'Font')
        os.makedirs(dest, exist_ok=True)
        for root, dirs, files in os.walk(font_src):
            rel = os.path.relpath(root, font_src)
            target_dir = os.path.join(dest, rel) if rel != '.' else dest
            os.makedirs(target_dir, exist_ok=True)
            for f in files:
                shutil.copy2(os.path.join(root, f), os.path.join(target_dir, f))
        print(f"[Font] 已安装字体到 {dest}", flush=True)
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def create_config_file(game_path):
    """创建配置文件。"""
    try:
        config_path = os.path.join(game_path, 'LimbusCompany_Data', 'Lang', 'config.json')
        config_dir = os.path.dirname(config_path)

        os.makedirs(config_dir, exist_ok=True)

        from functions.web_update.translation_source import get_translation_dir_name
        config_content = f"""{{
    "lang": "{get_translation_dir_name()}",
    "titleFont": "",
    "contextFont": "",
    "samplingPointSize": 78,
    "padding": 5
}}"""
        
        with open(config_path, 'w', encoding='utf-8') as f:
            f.write(config_content)
        
        print(f"[base] 配置文件已创建: {config_path}")
        return True
        
    except Exception as e:
        print(f"创建配置文件失败: {e}")
        return False

def cleanup_temp_files(temp_path):
    """清理temp文件。"""
    try:
        if os.path.exists(temp_path):
            os.remove(temp_path)
            print("临时文件已清理")
    except Exception as e:
        print(f"清理临时文件失败: {e}")

def verify_download(file_path):
    """verify下载相关处理。"""
    try:
        file_size = os.path.getsize(file_path)
        if file_size < 1000:
            print(f"错误: 下载的文件太小，可能不完整: {file_size} bytes")
            return False
        
        with open(file_path, 'rb') as f:
            header = f.read(10)
            if len(header) < 10:
                print("错误: 文件头读取失败，文件可能损坏")
                return False
        
        print(f"文件验证通过，大小: {file_size} bytes")
        return True
    except Exception as e:
        print(f"文件验证失败: {e}")
        return False
    
def download_file_with_gui(url, local_filename, gui, file_name):
    """下载文件with界面相关处理。"""
    try:
        response, source_url = open_download_source(url, gui=gui, label=file_name,
                                                    stream=True, verify=False)
        gui.current_file_var.set(f"{file_name}")

        response.raise_for_status()

        total_size = int(response.headers.get('content-length', 0))
        if total_size == 0:
            total_size = 10 * 1024 * 1024

        folder = os.path.dirname(local_filename)
        if folder:
            os.makedirs(folder, exist_ok=True)

        # 下载线程（分块时是多个）只往 state 里写数字，UI 更新仍然只在
        # 0.1 秒一次的节流窗口里做，避免把 tkinter 拖垮。
        state = {
            "done": 0,
            "target": 0.0,
            "animated": 0.0,
            "speed": 0.0,
            "last_time": time.time(),
            "last_done": 0,
            "last_anim": time.time(),
        }
        animation_speed = 0.15
        state_lock = threading.Lock()

        def on_progress(done, total):
            """响应进度。"""
            now = time.time()
            with state_lock:
                span = now - state["last_time"]
                if span > 0:
                    state["speed"] = (done - state["last_done"]) / span / 1024
                state["done"] = done
                if total:
                    state["target"] = min(100.0, done / total * 100)
                state["last_time"] = now
                state["last_done"] = done
                if now - state["last_anim"] <= 0.1:
                    return
                diff = state["target"] - state["animated"]
                if diff > 0:
                    state["animated"] += diff * animation_speed
                percent = state["animated"]
                speed = state["speed"]
                state["last_anim"] = now
            gui.update_progress(percent, done, total or total_size, speed)

        ok = fast_download.download(
            url, local_filename, resp=response, progress=on_progress,
            cancel=lambda: gui.is_downloading)
        if not ok:
            return False

        downloaded_size = state["done"] or os.path.getsize(local_filename)
        if not gui.is_downloading:
            return False
        # Progress animation belongs to the UI. A completed transfer must not
        # keep its worker asleep, especially when processing several resources.
        gui.update_progress(100, downloaded_size, total_size, 0)
        return True

    except requests.exceptions.RequestException as e:
        gui.current_file_var.set(f"下载失败: {e}")
        return False
    except Exception as e:
        gui.current_file_var.set(f"下载过程中出现错误: {e}")
        return False

def _fetch_download_path(note_name: str, pwd: str, get_path) -> tuple[str, str] | None:
    """内部拉取下载路径。"""
    from functions.webFunc import Note
    from json import loads
    if not note_name:
        return None
    note = Note("translation", note_name, pwd)
    note.fetch_note_info()

    note = loads(note.note_content)
    path = get_path(note)
    version = str(note.get('llc_version') or '')

    if path:
        print(f"成功获取到下载地址: {path}")
        return (path, version)
    print("未获取到下载地址,失败...")
    return None

def get_download_path_ByNote() -> tuple[str, str] | None:
    """获取下载路径By笔记。"""
    address, pwd = get_webnote('translation')
    return _fetch_download_path(address, pwd,
                                lambda n: n['llc_download_mirror']['seven']['direct'])

def get_download_path_ByGhProxy() -> tuple[str, str] | None:
    """获取下载路径ByGhProxy。"""
    address, _ = get_webnote('translation')
    return _fetch_download_path(address, "",
                                lambda n: 'https://gh-proxy.org/' + n['llc_download_url']['seven'])

def get_download_path_ByLanzouyun() -> tuple[str, str] | None:
    """获取下载路径ByLanzouyun；云端未提供蓝奏云镜像时回退到 UpFile 镜像。"""
    address, _ = get_webnote('translation')

    def _pick_path(note) -> str:
        """优先取蓝奏云转存链接，缺失时回退到笔记里的 UpFile 镜像。"""
        # 蓝奏云镜像缺失或失效时优先回退到 GitHub(gh-proxy) 直链，
        # 最后才退到 UpFile 镜像；避免把“没有蓝奏云链接”直接当成下载失败。
        lanzou = note.get('lanzou_download_url') or {}
        path = lanzou.get('seven') if isinstance(lanzou, dict) else ''
        if path:
            return path
        github = note.get('llc_download_url') or {}
        seven = github.get('seven') if isinstance(github, dict) else ''
        if seven:
            print("[Download] 云端未提供蓝奏云镜像, 回退到 GitHub 代理源")
            return 'https://gh-proxy.org/' + seven
        mirror = note.get('llc_download_mirror') or {}
        seven = mirror.get('seven') if isinstance(mirror, dict) else {}
        direct = seven.get('direct') if isinstance(seven, dict) else ''
        if direct:
            print("[Download] 云端未提供蓝奏云镜像, 回退到 UpFile 镜像")
        return direct

    return _fetch_download_path(address, "", _pick_path)

def _find_refer_root() -> str:
    """内部查找refer根。"""
    from functions.web_update.translation_source import (
        get_translation_dir_name, get_translation_dir,
    )
    from functions.base.config.settings_manager import get_settings_manager as _gsm

    game_path = _gsm().get_setting('game_path')
    if game_path:
        candidate = os.path.join(game_path, 'LimbusCompany_Data', 'Lang', get_translation_dir_name()) # type: ignore
        if os.path.isdir(candidate):
            return candidate
        for d in ("LLC_zh-CN", "OurPlayHanHua"):
            p = os.path.join(game_path, 'LimbusCompany_Data', 'Lang', d) # type: ignore
            if os.path.isdir(p):
                return p
    candidate = os.path.abspath(get_translation_dir())
    if os.path.isdir(candidate):
        return candidate
    for d in ("LLC_zh-CN", "OurPlayHanHua"):
        p = os.path.abspath(os.path.join("lang", d))
        if os.path.isdir(p):
            return p
    return ""

def _zero_release(gui):
    """Use the same four source indices as config/settings.json for both clients."""
    way = get_settings_manager().get_setting("translate_download_way")
    if way == 3:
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
    fetch = {0: get_download_path_ByLanzouyun, 1: get_download_path_ByGhProxy,
             2: get_download_path_ByNote}.get(way)
    if not fetch:
        raise ValueError("请重新选择汉化下载源。")
    result = fetch()
    if not result and not get_webnote("translation")[0] and gui.is_downloading:
        gui.current_file_var.set("未配置汉化镜像，正在检查官方版本…")
        return get_github_release_url()
    return result


def _transfer(gui, url, path, label):
    return bool(gui.is_downloading and url
                and download_file_with_gui(url, str(path), gui, label)
                and gui.is_downloading and verify_download(str(path)))


def _ensure_refer_root(gui) -> str:
    """Keep the previous reference intact until a complete replacement exists."""
    from functions.base.common.deploy import replace_tree
    refer = _find_refer_root()
    if refer:
        return refer
    gui.current_file_var.set("正在获取零协会参考包…")
    release = _zero_release(gui)
    if not release:
        return ""
    root = Path("lang").absolute()
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".reference-", dir=root) as work:
        archive = Path(work) / "reference.7z"
        if not _transfer(gui, release[0], archive, "零协会参考包"):
            return ""
        if not extract_7z_file(str(archive), work) or not gui.is_downloading:
            return ""
        source = Path(work) / "LimbusCompany_Data" / "Lang" / "LLC_zh-CN"
        if not source.is_dir():
            return ""
        replace_tree(source, root / "LLC_zh-CN")
    return str(root / "LLC_zh-CN")


def _install_ourplay(gui, temp_file, game_path, version, is_god):
    """内部安装ourplay。"""
    import json
    from functions.web_update.ourplay_download import prepare_ourplay_dir
    from functions.web_update.translation_source import get_builtin_translation_dir
    from functions.base.common.deploy import replace_tree
    import shutil as _shutil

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
            temp_file, refer_root=refer_root)
    except Exception as e:
        gui.current_file_var.set(f"汉化包处理失败: {e}")
        print(f"_install_ourplay: 汉化包处理失败: {e}")
        return False

    def prepare(target):
        # Finish the downloaded tree before replacing a usable installation.
        removed_fonts = 0
        for font_dir in ("Font", "Font/Context", "Font/Title"):
            font_path = os.path.join(target, font_dir)
            if os.path.isdir(font_path):
                for fname in os.listdir(font_path):
                    if fname.lower().endswith((".ttf", ".otf", ".ttc")):
                        try:
                            os.remove(os.path.join(font_path, fname))
                            removed_fonts += 1
                        except OSError:
                            pass
        if removed_fonts:
            print(f"[OurPlay] 已移除汉化包中混入的字体文件: {removed_fonts} 个")
        info_dir = os.path.join(target, 'info')
        os.makedirs(info_dir, exist_ok=True)
        with open(os.path.join(info_dir, 'version.json'), 'w', encoding='utf-8') as f:
            json.dump({"version": str(version),
                       "platform": "ourplay_god" if is_god else "ourplay_normal"},
                      f, ensure_ascii=False, indent=2)

    try:
        if not gui.is_downloading:
            return False
        replace_tree(ourplay_root, get_builtin_translation_dir(), prepare=prepare)
        return True
    except (OSError, ValueError) as exc:
        gui.current_file_var.set(f"汉化包安装失败，已保留原版本。{exc}")
        return False
    finally:
        if temp_extract:
            _shutil.rmtree(temp_extract, ignore_errors=True)

def _translation(gui, folder, work):
    from functions.web_update.translation_source import (
        is_ourplay_source, is_god_source, get_builtin_dir_name,
    )
    ourplay, god = is_ourplay_source(), is_god_source()
    label = "OurPlay 汉化包" if ourplay else "零协会汉化包"
    gui.current_file_var.set(f"正在检查{label}…")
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
    if (Path(_PROJECT_ROOT) / "assets/Font/Context/ChineseFont.ttf").is_file():
        return
    url = "https://lz.qaiu.top/parser?url=https://folkskill.lanzouc.com/irAGt3iha71c"
    archive = work / "LLCCN-Font.7z"
    try:
        if _transfer(gui, url, archive, "TTF 字体文件") and _install_fonts(str(archive)):
            return
    except Exception as exc:
        print(f"字体包安装失败 {exc}")
    if gui.is_downloading:
        gui.current_file_var.set("字体未更新，保留当前字体")


def download_and_extract_gui(gui: DownloadGUI, config_path: str = "", download_files=None,
                             auto_close: bool = True) -> bool:
    """An optional font can never make a failed translation task succeed."""
    try:
        if not config_path or not Path(config_path).is_dir() or not gui.is_downloading:
            return False
        folder = Path(config_path)
        with TemporaryDirectory(prefix="faust-download-") as temp:
            work = Path(temp)
            if download_files is not None:
                if not download_files:
                    return False
                for spec in download_files:
                    archive = work / Path(spec["temp_filename"]).name
                    if not _transfer(gui, spec["url"], archive, spec["name"]):
                        return False
                    if not extract_7z_file(str(archive), str(folder)):
                        return False
                return bool(gui.is_downloading)
            if not _translation(gui, folder, work) or not gui.is_downloading:
                return False
            _optional_fonts(gui, work)
            if not gui.is_downloading:
                return False
            create_config_file(str(folder))
            return True
    except Exception as exc:
        gui.current_file_var.set(f"下载失败，{exc}")
        return False
    finally:
        if auto_close:
            gui.is_downloading = False


def main_gui(parent, config_path: str = ""):
    """主入口界面相关处理。"""
    gui = DownloadGUI(parent, config_path, download_func=download_and_extract_gui)
    
    return gui

def download_and_extract_mod(gui, target_dir, download_files):
    """无界面下载+解压入口，供下载中心/重装流程调用。

    Args:
        gui: HeadlessDownloadGUI 实例，承载进度文案与取消状态。
        target_dir: 解压目标目录（``addons`` 或 ``mods``）。
        download_files: ``[{'url', 'name', 'temp_filename'}, ...]``。

    Returns:
        bool: 全部文件下载且解压成功；取消、失败或异常返回 False。
    """
    import traceback as _tb
    import tempfile as _tf
    import shutil
    with _tf.TemporaryDirectory() as temp_root:
        try:
            for file_info in download_files:
                if not gui.is_downloading:
                    return False
                url = file_info.get('url', '')
                name = file_info.get('name', 'unknown')
                temp_filename = file_info.get('temp_filename', f"{name}.7z")
                if not url:
                    return False
                temp_file = os.path.join(temp_root, os.path.basename(temp_filename))
                gui.current_file_var.set(f"正在下载 {name}...")
                print(f"[DownloadCenter] 开始下载: {url}")
                ok = download_file_with_gui(url, temp_file, gui, name)
                print(f"[DownloadCenter] 下载结果: ok={ok}, exists={os.path.exists(temp_file)}")
                if not ok or not gui.is_downloading or not os.path.isfile(temp_file):
                    # 让下载抽屉能把这一行标成失败，而不是一直挂在"等待中"
                    gui.current_file_var.set(f"{name} 下载失败")
                    return False
                gui.current_file_var.set(f"正在解压 {name}...")
                if os.path.exists(temp_file):
                    if not extract_7z_file(temp_file, target_dir):
                        gui.current_file_var.set(f"{name} 解压失败")
                        return False
                    for junk in ('__MACOSX', '.DS_Store', '.gitkeep'):
                        p = os.path.join(target_dir, junk)
                        if os.path.isdir(p):
                            shutil.rmtree(p, ignore_errors=True)
                        elif os.path.exists(p):
                            try:
                                os.remove(p)
                            except Exception:
                                pass
            return bool(download_files) and gui.is_downloading
        except Exception as e:
            print(f"[DownloadCenter] 下载/解压失败: {e}")
            _tb.print_exc()
            return False
