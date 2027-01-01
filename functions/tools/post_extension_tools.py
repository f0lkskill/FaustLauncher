"""插件/Mod 打包发布工具。"""

#! 扩展工具 — 后端操作 (GUI 为 web/extension_tools/index.html, 经 extension_tools_window.py 的 js_api 调用)

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

import requests

from PIL import Image, ImageDraw, ImageFont

from functions.base.config.web_config import get_webnote, get_lanzou_config
from functions.base.common.json_io import read_json, write_json
from functions.base.common.cloud_tags import (
    merge_tags_style,
    normalize_tags,
    normalize_tags_style,
)

MODS_DIR = 'mods'
ADDONS_DIR = 'addons'
MOD_FILE_EXTS = ('.bank', '.carra2', '.rebank')
DEFAULT_ICON_BG = (30, 41, 59, 255)
DEFAULT_ICON_ACCENT = (99, 102, 241, 255)

PAGE_SIZE = 5

PARSER_BASE = 'https://lz.qaiu.top/parser?url='

def _note_read_url(address):
    """内部笔记read链接相关处理。"""
    try:
        from functions.webFunc.Webnote import get_note_bases
        bases = get_note_bases()
        base = str((bases[0] if bases else '') or '').strip()
    except Exception:
        base = ''
    if not base:
        return ''
    return (base.replace('{key}', str(address)) if '{key}' in base
            else base.rstrip('/') + '/' + str(address))

def generate_icon(path, text=''):
    """generate图标相关处理。"""
    img = Image.new('RGBA', (256, 256), DEFAULT_ICON_BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, 247, 247], radius=24,
                           outline=DEFAULT_ICON_ACCENT, width=6)
    if text:
        try:
            font = ImageFont.truetype('msyh.ttc', 110)
        except Exception:
            font = ImageFont.load_default()
        draw.text((128, 128), text[0], font=font, fill=(226, 232, 240, 255),
                  anchor='mm')
    img.save(path)

ADDON_INFO_TEMPLATE = {
    'name': '',
    'desc': '',
    'authors': {},
    'settings': {'enable': False},
    'version': '0.0.1',
}

SCR_TEMPLATE = """# 插件代码入口: 在此编写插件的加载逻辑
# 可用全局变量: ADDON_ARG (含 AddonManager / AddonName)
# 完整示例请参考 addons/example/scr.py
"""

def spawn_extension(name, info=None):
    """拉起extension。"""
    name = (name or '').strip()
    if not name:
        return False, '插件名称不能为空'
    if not os.path.isdir(ADDONS_DIR):
        return False, f'未找到 addons 目录: {os.path.abspath(ADDONS_DIR)}'
    target = os.path.join(ADDONS_DIR, name)
    if os.path.exists(target):
        return False, f'插件 {name} 已存在: {target}'
    try:
        os.makedirs(target)
        with open(os.path.join(target, 'scr.py'), 'w', encoding='utf-8') as f:
            f.write(SCR_TEMPLATE)
        if info and info.get('icon_path'):
            shutil.copy2(info['icon_path'], os.path.join(target, 'icon.png'))
        else:
            generate_icon(os.path.join(target, 'icon.png'), text=name)
        info_json = dict(ADDON_INFO_TEMPLATE)
        info_json['name'] = name
        if info:
            info_json['desc'] = (info.get('desc') or '').strip()
            info_json['authors'] = info.get('authors') or {}
            info_json['version'] = (info.get('version') or '0.0.1').strip() or '0.0.1'
        write_json(os.path.join(target, 'addon_info.json'), info_json, indent=4)
        return True, f'插件模板已生成: {target}'
    except Exception as e:
        shutil.rmtree(target, ignore_errors=True)
        return False, f'生成插件模板失败: {e}'

def _scan_mod_files(mod_dir):
    """内部扫描Mod文件。"""
    result = []
    try:
        for f in os.listdir(mod_dir):
            full = os.path.join(mod_dir, f)
            if os.path.isfile(full) and os.path.splitext(f)[1].lower() in MOD_FILE_EXTS:
                result.append(f)
    except Exception:
        pass
    return sorted(result)

def _validate_wrap_source(source_folder):
    """内部校验wrap来源。"""
    source = (source_folder or '').strip()
    if not source:
        return '请先选择原始文件夹'
    if not os.path.isdir(source):
        return f'原始文件夹不存在: {source}'
    entries = {e.lower(): e for e in os.listdir(source)}
    required = ('installer.bat', 'uninstaller.bat', 'assets')
    missing = [r for r in required if r not in entries]
    if missing:
        return '原始文件夹缺少必需内容: ' + ', '.join(missing) + \
               '\n(需要 Installer.bat / Uninstaller.bat / Assets 文件夹)'
    if not os.path.isdir(os.path.join(source, entries['assets'])):
        return 'Assets 必须是文件夹'
    return None

def wrap_mod(source_folder, info=None, icon_path=None, extra_files=None, files_only=False):
    """wrapMod相关处理；files_only 只决定包装输入布局，不进入 Mod 元信息。"""
    source = (source_folder or '').strip()
    if not source:
        return False, '请先选择原始文件夹'
    if not os.path.isdir(source):
        return False, f'原始文件夹不存在: {source}'
    if not files_only:
        err = _validate_wrap_source(source)
        if err:
            return False, err
    info = info or {}
    extra_files = extra_files or info.get('extra_files') or []
    icon_path = icon_path or info.get('icon_path')
    name = (info.get('name') or os.path.basename(os.path.normpath(source))).strip()
    if not name:
        return False, '无法确定 Mod 名称'
    entries = {e.lower(): e for e in os.listdir(source)}
    target = os.path.join(MODS_DIR, name)
    created_target = False
    try:
        if not os.path.isdir(MODS_DIR):
            os.makedirs(MODS_DIR)
        if os.path.abspath(source) != os.path.abspath(target):
            if os.path.exists(target):
                return False, f'mods 下已存在同名 Mod: {target}'
            os.makedirs(target, exist_ok=True)
            created_target = True
            if not files_only:
                for entry in ('installer.bat', 'uninstaller.bat', 'assets', 'changes.json'):
                    real = entries.get(entry)
                    if not real:
                        continue
                    src_entry = os.path.join(source, real)
                    dst_entry = os.path.join(target, real)
                    if os.path.isdir(src_entry):
                        shutil.copytree(src_entry, dst_entry)
                    else:
                        os.makedirs(os.path.dirname(dst_entry), exist_ok=True)
                        shutil.copy2(src_entry, dst_entry)
        # 额外文件统一复制到 Mod 根目录；.json 等辅助文件只跟随放置、不做其它处理，
        # 数量不限；只有游戏可载入的扩展名才写入 mod_info.json 的 file_names。
        extra_names = []
        for f in extra_files:
            if not f or not os.path.isfile(f):
                continue
            base = os.path.basename(f)
            shutil.copy2(f, os.path.join(target, base))
            if os.path.splitext(base)[1].lower() in MOD_FILE_EXTS:
                extra_names.append(base)
        file_names = sorted(
            name for name in (set(info.get('file_names') or []) | set(extra_names))
            if os.path.splitext(name)[1].lower() in MOD_FILE_EXTS
        )
        same_dir = os.path.abspath(source) == os.path.abspath(target)
        for fn in file_names:
            src_file = os.path.join(source, fn)
            dst_file = os.path.join(target, fn)
            if os.path.isfile(src_file) and not same_dir:
                shutil.copy2(src_file, dst_file)
        target_icon = os.path.join(target, 'icon.png')
        if icon_path and os.path.isfile(icon_path):
            shutil.copy2(icon_path, target_icon)
        elif not os.path.exists(target_icon):
            generate_icon(target_icon, text=name)
        info_json = dict(ADDON_INFO_TEMPLATE)
        info_json['name'] = name
        info_json['desc'] = (info.get('desc') or '').strip()
        info_json['authors'] = info.get('authors') or {}
        info_json['version'] = (info.get('version') or '0.0.1').strip() or '0.0.1'
        info_json['file_names'] = file_names
        info_json['settings'] = {'enable': True}
        write_json(os.path.join(target, 'mod_info.json'), info_json, indent=4)
        return True, f'Mod 包装完成: {target}'
    except Exception as e:
        if created_target:
            shutil.rmtree(target, ignore_errors=True)
            print(f"包装失败, 已回滚残留目录: {target}", flush=True)
        return False, f'包装 Mod 失败: {e}'

INFO_KINDS = {
    'mod': {
        'dir': MODS_DIR, 'info_file': 'mod_info.json', 'note': 'mod_info',
        'label': 'Mod', 'body': 'Mod 本体',
        'folder_key': 'mods_folder', 'folder_default': 'FaustLauncher.Mods',
        'counter': 'total_mods',
    },
    'addon': {
        'dir': ADDONS_DIR, 'info_file': 'addon_info.json', 'note': 'addon_info',
        'label': '插件', 'body': '插件本体',
        'folder_key': 'addons_folder', 'folder_default': 'FaustLauncher.Addons',
        'counter': 'total_addons',
    },
}

def _drop_legacy_mod_info(folder):
    """存在 pack.json 时合并旧版 mod_info.json 信息并补齐 pack 最小字段。"""
    folder = (folder or '').strip()
    if not folder:
        return
    pack_path = os.path.join(folder, 'pack.json')
    if not os.path.isfile(pack_path):
        return
    try:
        from functions.workflow.core import normalize_pack_manifest
        normalize_pack_manifest(folder)
        return
    except Exception:
        pass
    legacy_path = os.path.join(folder, 'mod_info.json')
    if os.path.isfile(legacy_path):
        try:
            os.remove(legacy_path)
        except OSError:
            pass


def resolve_extension_icon(kind, folder):
    """解析扩展图标：Mod 兼容 pack.json 的 preview/icon，回退 icon.png。"""
    folder = (folder or '').strip()
    if not folder:
        return ''
    if kind == 'mod':
        try:
            from functions.extension.mod import load_mod_info
            info = load_mod_info(folder)
            if info is not None and info.icon_path is not None:
                return str(info.icon_path)
        except Exception:
            pass
    icon_path = os.path.join(folder, 'icon.png')
    return icon_path if os.path.isfile(icon_path) else ''


def load_extension_info(kind, folder):
    """加载extension信息。"""
    meta = INFO_KINDS.get(kind)
    if not meta:
        return None, f'未知的扩展类型: {kind}'
    label = meta['label']
    info_file = meta['info_file']
    folder = (folder or '').strip()
    if not folder:
        return None, f'请先选择 {label} 文件夹'
    if not os.path.isdir(folder):
        return None, f'{label} 文件夹不存在: {folder}'

    # 新版 Mod 包以 pack.json 为唯一清单，自动删除旧 mod_info.json 后统一读取。
    if kind == 'mod':
        _drop_legacy_mod_info(folder)
        try:
            from functions.extension.mod import load_mod_info
            loaded = load_mod_info(folder)
        except Exception as e:
            return None, f'读取 pack.json 失败: {e}'
        if loaded is not None:
            info = loaded.as_dict()
            name = str(info.get('name') or '').strip()
            if not name:
                return None, f'{info_file} 缺少 name 字段'
            version = str(info.get('version') or '').strip()
            if not version or version == 'unknown':
                info['version'] = '0.0.1'
            authors = info.get('authors')
            if isinstance(authors, dict):
                info['authors'] = {
                    str(key).strip(): str(value or '').strip()
                    for key, value in authors.items() if str(key).strip()
                }
            elif isinstance(authors, str) and authors.strip():
                info['authors'] = {authors.strip(): ''}
            else:
                info['authors'] = {}
            return info, None

    path = os.path.join(folder, info_file)
    if not os.path.isfile(path):
        return None, f'未找到 {info_file}: {path}'
    try:
        info = read_json(path)
    except Exception as e:
        return None, f'读取 {info_file} 失败: {e}'
    if not isinstance(info, dict):
        return None, f'{info_file} 内容不是对象格式'
    name = (info.get('name') or '').strip()
    if not name:
        return None, f'{info_file} 缺少 name 字段'
    if not (info.get('version') or '').strip() and (info.get('addon_version') or '').strip():
        info['version'] = str(info['addon_version']).strip()
    return info, None

def load_mod_info(mod_folder):
    """加载Mod信息。"""
    return load_extension_info('mod', mod_folder)

def load_addon_info(addon_folder):
    """加载插件信息。"""
    return load_extension_info('addon', addon_folder)

def _fetch_note(address, label='Mod'):
    """内部拉取笔记。"""
    from functions.webFunc.Webnote import read_note_live
    text, _used, err = read_note_live(None, address)
    text = str(text or '').strip()
    if not text:
        url = _note_read_url(address)
        if url:
            try:
                probe = requests.get(url, verify=False, timeout=20)
            except Exception as e:
                raise RuntimeError(f'云端{label}笔记读取失败: {e}')
            if probe.status_code == 200 and not (probe.text or '').strip():
                return None
        raise RuntimeError(f'云端{label}笔记读取失败: {err or "内容为空"}')
    try:
        data = json.loads(text)
    except Exception as e:
        raise ValueError(f'云端笔记不是合法 JSON: {e}')
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise ValueError(f'云端{label}笔记结构异常 (应为 [总信息, 页1, 页2...])')
    return data

def _fetch_mod_note(address):
    """内部拉取Mod笔记。"""
    return _fetch_note(address, 'Mod')

def _lanzou_session(log=None):
    """内部lanzousession相关处理。"""
    cfg = get_lanzou_config()
    cookie = {}
    for key in ('phpdisk_info', 'ylogin', 'ylogins'):
        if cfg.get(key):
            cookie[key] = str(cfg[key])
    if not cookie.get('phpdisk_info') or not cookie.get('ylogin'):
        raise RuntimeError('web_config.json 未配置 lanzou 凭据 (phpdisk_info/ylogin)')
    from functions.web_update.lanzou_utils import LoginByCookie
    if log:
        log('登录蓝奏云...')
    session = LoginByCookie(cookie)
    if not session:
        raise RuntimeError('蓝奏云登录失败: cookie 已失效, 请更新 web_config.json 中的 lanzou 凭据')
    return session

def _zip_folder(folder, target_zip, arc_name=None, progress=None, label='Mod'):
    """内部zipfolder相关处理。"""
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise RuntimeError(f'{label} 文件夹不存在: {folder}')
    arc_name = (arc_name or os.path.basename(folder.rstrip('\\/')) or label).strip().strip('/\\')
    if not arc_name:
        arc_name = label
    files = []
    for root, _dirs, fs in os.walk(folder):
        for f in fs:
            files.append(os.path.join(root, f))
    if not files:
        raise RuntimeError(f'{label} 文件夹为空, 无法打包')
    with zipfile.ZipFile(target_zip, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, full in enumerate(files):
            arc = os.path.join(arc_name, os.path.relpath(full, folder)).replace('\\', '/')
            zf.write(full, arc)
            if progress:
                progress((i + 1) / len(files) * 100, f'压缩中 {os.path.basename(full)} ({i + 1}/{len(files)})')

def _zip_mod_folder(mod_folder, target_zip, arc_name=None, progress=None):
    """内部zipModfolder相关处理。"""
    return _zip_folder(mod_folder, target_zip, arc_name=arc_name, progress=progress,
                       label='Mod')

def _find_7z_exe():
    """定位随包附带的 7z.exe；找不到时再查环境变量和 PATH。

    Returns:
        str: 可用的 7z 可执行文件路径；找不到返回空串。
    """
    candidates = []
    env = os.environ.get('SEVENZIP_PATH', '').strip()
    if env:
        candidates.append(env)
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        exe_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.extend([
        os.path.join(exe_dir, 'resources', '7-zip', '7z.exe'),
        os.path.join(os.getcwd(), 'resources', '7-zip', '7z.exe'),
    ])
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return shutil.which('7z') or shutil.which('7za') or ''

def _compress_folder_7z(folder, target_7z, progress=None, label='Mod'):
    """把文件夹压成 7z，压缩包内直接以文件夹内容为根。

    下载端统一使用 7-Zip 解压，是否多一层同名目录不影响安装；这样也避免
    为了保留顶层目录再复制一遍大文件。

    Args:
        folder: 待压缩目录。
        target_7z: 输出文件路径。
        progress: 可选进度回调 ``(percent, text)``。
        label: 日志里显示的资源类型。

    Returns:
        int: 写入压缩包的文件数。

    Raises:
        RuntimeError: 找不到 7z、目录为空或 7z 返回非零退出码。
    """
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise RuntimeError(f'{label} 文件夹不存在: {folder}')
    seven = _find_7z_exe()
    if not seven:
        raise RuntimeError('未找到 7z.exe，无法生成 7z 包')
    files = []
    for root, _dirs, fs in os.walk(folder):
        for f in fs:
            files.append(os.path.join(root, f))
    if not files:
        raise RuntimeError(f'{label} 文件夹为空, 无法打包')
    try:
        os.remove(target_7z)
    except OSError:
        pass
    if progress:
        progress(0, f'压缩{label} (7z)...')
    cmd = [seven, 'a', '-t7z', '-mx=9', '-mmt=on', '-y', target_7z, '.']
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    proc = subprocess.run(
        cmd, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding='utf-8', errors='replace', creationflags=flags)
    if proc.returncode != 0:
        lines = [ln for ln in (proc.stdout or '').splitlines() if ln.strip()]
        raise RuntimeError('7z 压缩失败(%d): %s'
                           % (proc.returncode, lines[-1] if lines else ''))
    if not os.path.isfile(target_7z):
        raise RuntimeError('7z 压缩结束但未生成压缩包')
    if progress:
        progress(100, f'压缩{label}完成 (7z)')
    return len(files)

def _build_upload_archive(folder, tmpdir, name, log, progress, label, body):
    """生成上传包：默认 7z，7z 不可用或失败时回退 zip。

    Returns:
        tuple[str, str]: ``(压缩包路径, 格式)``，格式为 ``'7z'`` 或 ``'zip'``。
    """
    target = os.path.join(tmpdir, f'{name}.7z')
    log(f'压缩{body}: {name}.7z')
    try:
        _compress_folder_7z(folder, target, progress=progress, label=label)
        return target, '7z'
    except Exception as exc:
        log(f'7z 压缩失败，回退 zip: {exc}')
        try:
            if os.path.isfile(target):
                os.remove(target)
        except OSError:
            pass
    target = os.path.join(tmpdir, f'{name}.zip')
    log(f'压缩{body}: {name}.zip')
    _zip_folder(folder, target, arc_name=name, progress=progress, label=label)
    return target, 'zip'

def upload_extension_to_lanzou(kind, folder, log=None, progress=None):
    """uploadextensiontolanzou相关处理。"""
    meta = INFO_KINDS.get(kind)
    if not meta:
        raise RuntimeError(f'未知的扩展类型: {kind}')
    if log is None:
        log = print
    label, body = meta['label'], meta['body']
    info, err = load_extension_info(kind, folder)
    if err:
        raise RuntimeError(err)
    name = info['name']  # type: ignore
    icon_path = resolve_extension_icon(kind, folder)
    if not icon_path or not os.path.isfile(icon_path):
        raise RuntimeError(f'缺少图标文件: {os.path.join(folder, "icon.png")} '
                           f'(Mod 请先包装；插件请先生成模板/放上 icon.png)')

    cfg = get_lanzou_config()
    icons_folder = (cfg.get('icons_folder') or 'FaustLauncher.icons').strip()
    target_folder = (cfg.get(meta['folder_key']) or meta['folder_default']).strip()
    max_size_mb = int(cfg.get('max_size_mb') or 66)

    from functions.web_update.lanzou_utils import GetOrCreateFolder, UploadFile
    session = _lanzou_session(log)

    partial = {}

    def _fail(msg):
        """内部fail相关处理。"""
        e = RuntimeError(msg)
        e.partial_urls = dict(partial)
        raise e

    tmpdir = tempfile.mkdtemp(prefix='fl_lanzou_')
    try:
        pack_path, pack_format = _build_upload_archive(
            folder, tmpdir, name, log, progress, label, body)
        pack_size_mb = os.path.getsize(pack_path) / 1024.0 / 1024.0
        log(f'压缩完成: {pack_size_mb:.1f} MB ({pack_format})')
        zip_too_big_msg = None
        if pack_size_mb > max_size_mb:
            zip_too_big_msg = (f'{label}包 {pack_size_mb:.1f} MB ({pack_format}) '
                               f'超过蓝奏云单文件上限 {max_size_mb} MB'
                               f'（该账号实测约 66MB；可在 web_config.json 的 lanzou.max_size_mb 调整）')
            log(f'⚠ {zip_too_big_msg}（压缩包无法上传，仍会先上传图标供数据库使用）')

        log(f'定位蓝奏云文件夹: {icons_folder}')
        icon_fid = GetOrCreateFolder(session, icons_folder)
        if not icon_fid:
            _fail(f'无法创建/定位蓝奏云文件夹: {icons_folder}')
        log('上传图标...')
        ret_icon = UploadFile(session, icon_path, folder_id=icon_fid,
                              progress_callback=lambda p: progress and progress(p * 100, f'上传图标 {p * 100:.0f}%'))
        if ret_icon.get('status') != 1:
            _fail(f'图标上传失败: {ret_icon.get("msg")}')
        icon_share = ret_icon.get('share_url') or ''
        if not icon_share:
            _fail('图标上传返回成功但缺少 share_url, 无法生成直链')
        partial = {
            'icon_url': PARSER_BASE + icon_share,
            'icon_share_url': icon_share,
        }

        if zip_too_big_msg:
            _fail(zip_too_big_msg)
        log(f'定位蓝奏云文件夹: {target_folder}')
        pack_fid = GetOrCreateFolder(session, target_folder)
        if not pack_fid:
            _fail(f'无法创建/定位蓝奏云文件夹: {target_folder}')
        log('上传压缩包...')
        ret_pack = UploadFile(session, pack_path, folder_id=pack_fid, max_size_mb=max_size_mb,
                              progress_callback=lambda p: progress and progress(p * 100, f'上传压缩包 {p * 100:.0f}%'))
        if ret_pack.get('status') != 1:
            _fail(f'压缩包上传失败: {ret_pack.get("msg")}')
        pack_share = ret_pack.get('share_url') or ''
        if not pack_share:
            _fail('压缩包上传返回成功但缺少 share_url, 无法生成直链')

        return {
            'icon_url': PARSER_BASE + icon_share,
            'dowload_url': PARSER_BASE + pack_share,
            'icon_share_url': icon_share,
            'mod_share_url': pack_share,
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

def upload_mod_to_lanzou(mod_folder, log=None, progress=None):
    """uploadModtolanzou相关处理。"""
    return upload_extension_to_lanzou('mod', mod_folder, log=log, progress=progress)

def upload_addon_to_lanzou(addon_folder, log=None, progress=None):
    """upload插件tolanzou相关处理。"""
    return upload_extension_to_lanzou('addon', addon_folder, log=log, progress=progress)

def _workshop_check(log=None):
    """向服务端测验当前用户今天是否还有上传资格（每日 3 次）。"""
    try:
        from functions.base.player_core import user_api
        result = user_api._request("POST", "/api/workshop/check", {}, note="workshop-check")
    except Exception as e:
        return False, f"无法确认上传资格: {e}"
    data = result.get("data") or {}
    if not result.get("ok"):
        return False, str(data.get("reason") or result.get("error") or "无法确认上传资格")
    if not data.get("allow"):
        return False, str(data.get("reason") or "今日上传次数已达上限")
    return True, ""


def _workshop_submit(payload, log=None):
    """提交审核（服务端按名字决定更新/追加，并对同名重置 approve）。"""
    try:
        from functions.base.player_core import user_api
        result = user_api._request("POST", "/api/workshop/submit", payload, note="workshop-submit")
    except Exception as e:
        return False, f"提交审核失败: {e}"
    data = result.get("data") or {}
    if not result.get("ok"):
        return False, str(data.get("msg") or result.get("error") or "提交审核失败")
    return True, str(data.get("msg") or "已提交审核，请等待管理员审核")


def _compact_cloud_payload(payload, required=()):
    """提交云端前移除空的可选字段，但保留必要字段。"""
    required = set(required)
    result = {}
    for key, value in (payload or {}).items():
        if key in required:
            result[key] = value
            continue
        if value is None or value is False:
            continue
        if isinstance(value, str):
            if not value.strip():
                continue
        elif isinstance(value, (list, tuple, dict)):
            if len(value) == 0:
                continue
        result[key] = value
    return result


def publish_extension(kind, folder, address=None, log=None, progress=None,
                      tags=None, tags_style=None):
    """发布 = 上传资格测验 → 上传文件 → 提交审核（审核通过后由服务端并入资源库）。"""
    meta = INFO_KINDS.get(kind)
    if not meta:
        return False, f'未知的扩展类型: {kind}'
    label = meta['label']
    if log is None:
        log = print

    # 1) 上传资格测验（每日 3 次，跨天服务端自动重置）
    allow, reason = _workshop_check(log)
    if not allow:
        log(f'上传被拒绝: {reason}')
        return False, reason

    # 2) 上传文件到蓝奏云
    log(f'开始上传{label}本体...')
    try:
        urls = upload_extension_to_lanzou(kind, folder, log=log, progress=progress)
    except Exception as e:
        log(f'上传失败: {e}')
        return False, f'上传失败: {e}'

    # 3) 提交审核（服务端决定更新或追加，approve 重置为 false）
    info, err = load_extension_info(kind, folder)
    if err:
        return False, err
    name = info.get('name')
    payload = {
        'kind': kind,
        'name': name,
        'version': info.get('version') or '0.0.1',
        'desc': info.get('desc') or '',
        'authors': info.get('authors') or {},
        'download_url': urls.get('dowload_url') or '',
        'icon_url': urls.get('icon_url') or '',
    }
    # 依赖/永久启用/提供命名空间等元数据必须随审核提交一起上传。
    # 之前这里只发了基础字段，服务端审核落库时自然拿不到 requires，
    # 云端条目就会永远没有依赖数据。
    requires = info.get('requires')
    if isinstance(requires, str):
        requires = [requires]
    requires = [str(x).strip() for x in (requires or []) if str(x).strip()]
    if requires:
        payload['requires'] = requires
        log(f'{label} {name} 依赖: {", ".join(requires)}\n')
    if info.get('permanent'):
        payload['permanent'] = True
    provides = info.get('provides')
    if isinstance(provides, str):
        provides = [provides]
    provides = [str(x).strip() for x in (provides or []) if str(x).strip()]
    if provides:
        payload['provides'] = provides
    item_tags = normalize_tags(info.get('tags') if tags is None else tags)
    if item_tags:
        payload['tags'] = item_tags
    style_source = tags_style if tags_style is not None else info.get('tags_style')
    if isinstance(style_source, str) and style_source.strip():
        try:
            style_source = json.loads(style_source)
        except Exception as e:
            return False, f'tags_style 不是合法 JSON: {e}'
    if style_source is not None:
        style = normalize_tags_style(style_source)
        if style:
            payload['tags_style'] = style
    payload = _compact_cloud_payload(
        payload,
        required=('kind', 'name', 'version', 'authors', 'download_url', 'icon_url'),
    )
    if progress:
        progress(100, '提交审核...')
    log('提交审核...')
    ok, msg = _workshop_submit(payload, log)
    if ok:
        msg = msg + '；可点击右上角头像进入主页查看审核进度'
        log(msg)
    else:
        log(f'提交审核失败: {msg}')
    return ok, msg

def publish_mod(mod_folder, address=None, log=None, progress=None,
                tags=None, tags_style=None):
    """publishMod相关处理。"""
    return publish_extension('mod', mod_folder, address=address, log=log, progress=progress,
                             tags=tags, tags_style=tags_style)

def publish_addon(addon_folder, address=None, log=None, progress=None,
                  tags=None, tags_style=None):
    """publish插件相关处理。"""
    return publish_extension('addon', addon_folder, address=address, log=log,
                             progress=progress, tags=tags, tags_style=tags_style)

def upload_extension_info(kind, folder, address=None, log=None, urls=None,
                          keep_old_urls=True, tags=None, tags_style=None):
    """uploadextension信息相关处理。"""
    meta = INFO_KINDS.get(kind)
    if not meta:
        return False, f'未知的扩展类型: {kind}'
    label = meta['label']
    if log is None:
        log = print

    info, err = load_extension_info(kind, folder)
    if err:
        return False, err
    name = info['name']  # type: ignore
    if not address:
        address, _pwd = get_webnote(meta['note'])
    if not address:
        return False, f'web_config.json 未配置 {meta["note"]} 地址'

    urls = urls or {}

    try:
        log(f'读取云端{label}信息: {address}\n')
        data = _fetch_note(address, label)

        if data is None:
            data = [{}]
        header = dict(data[0]) if isinstance(data[0], dict) else {}

        old_count = 0
        old_item = None
        for page in data[1:]:
            if not isinstance(page, list):
                continue
            for m in page:
                if isinstance(m, dict) and m.get('name') == name:
                    old_count = m.get('download_count') or 0
                    old_item = m

        dowload_url = urls.get('dowload_url') or ''
        icon_url = urls.get('icon_url') or ''
        if keep_old_urls and old_item:
            if not dowload_url:
                dowload_url = old_item.get('dowload_url') or ''
            if not icon_url:
                icon_url = old_item.get('icon_url') or ''

        item = {
            'name': name,
            'desc': (info.get('desc') or '').strip(),
            'authors': info.get('authors') or {},
            'version': (info.get('version') or '0.0.1').strip(),
            'dowload_url': dowload_url,
            'icon_url': icon_url,
            'download_count': old_count,
            'disabled': False,
            'is_new': True
        }
        item_tags = normalize_tags(info.get('tags') if tags is None else tags)
        if item_tags:
            item['tags'] = item_tags
            log(f'{label} {name} 标签: {", ".join(item_tags)}\n')
        # 依赖声明：只有本地确实写了 requires 才带上这个键，这样启动器下载插件时
        # 才知道要先把依赖装上；没有依赖的插件，云端条目里也不会多出一个空数组。
        requires = info.get('requires')
        if isinstance(requires, str):
            requires = [requires]
        requires = [str(x).strip() for x in (requires or []) if str(x).strip()]
        if requires:
            item['requires'] = requires
            log(f'{label} {name} 依赖: {", ".join(requires)}\n')
        # 依赖库自身（permanent）也照实写上去，方便界面标注成"永久启用"
        if info.get('permanent'):
            item['permanent'] = True
        provides = info.get('provides')
        if isinstance(provides, str):
            provides = [provides]
        provides = [str(x).strip() for x in (provides or []) if str(x).strip()]
        if provides:
            item['provides'] = provides

        style_source = tags_style if tags_style is not None else info.get('tags_style')
        if isinstance(style_source, str) and style_source.strip():
            try:
                style_source = json.loads(style_source)
            except Exception as e:
                return False, f'tags_style 不是合法 JSON: {e}'
        if style_source is not None:
            incoming_style = normalize_tags_style(style_source)
            header['tags_style'] = merge_tags_style(header.get('tags_style'), incoming_style)
            if incoming_style:
                log(f'{label} 标签样式: {json.dumps(incoming_style, ensure_ascii=False)}\n')
        elif 'tags_style' in header:
            header['tags_style'] = normalize_tags_style(header.get('tags_style'))

        item = _compact_cloud_payload(
            item,
            required=('name', 'authors', 'version', 'dowload_url', 'icon_url',
                      'download_count', 'disabled', 'is_new'),
        )
        items = [item]
        for page in data[1:]:
            if not isinstance(page, list):
                continue
            for m in page:
                if isinstance(m, dict) and m.get('name') != name:
                    items.append(m)
        new_pages = [items[i * PAGE_SIZE:(i + 1) * PAGE_SIZE]
                     for i in range((len(items) + PAGE_SIZE - 1) // PAGE_SIZE)]
        header['total_page'] = len(new_pages)
        header[meta['counter']] = len(items)
        new_data = [header] + new_pages

        new_content = json.dumps(new_data, ensure_ascii=False, indent=4)
        log(f'上传{label}信息: {name}\n')
        from functions.webFunc.Webnote import write_note
        res = write_note(address, new_content)
        if res.get('status') == 1:
            return True, f'发布成功: {name} → {address}'
        return False, f'发布失败: {res.get("error") or res}'
    except Exception as e:
        return False, f'发布失败: {e}'

def upload_mod_info(mod_folder, address=None, log=None, urls=None, keep_old_urls=True,
                    tags=None, tags_style=None):
    """uploadMod信息相关处理。"""
    return upload_extension_info('mod', mod_folder, address=address, log=log, urls=urls,
                                 keep_old_urls=keep_old_urls, tags=tags,
                                 tags_style=tags_style)

def upload_addon_info(addon_folder, address=None, log=None, urls=None, keep_old_urls=True,
                      tags=None, tags_style=None):
    """upload插件信息相关处理。"""
    return upload_extension_info('addon', addon_folder, address=address, log=log, urls=urls,
                                 keep_old_urls=keep_old_urls, tags=tags,
                                 tags_style=tags_style)
