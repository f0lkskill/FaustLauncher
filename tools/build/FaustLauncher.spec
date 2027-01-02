# -*- mode: python ; coding: utf-8 -*-
import os as _os, sys as _sys

# 仓库根 = 本 spec 所在目录（tools/build/）往上一级。
# ⚠ SPECPATH 是 **spec 所在目录**，不是仓库根：本 spec 挪进 tools/build/ 之后，
#   原来直接用 SPECPATH 拼 web/ 与 config/ 的写法会变成 tools/build/web、tools/build/config
#   —— 都存在不了，于是 web/ 前端与内嵌的 web_config 会被**静默漏掉**（打包后界面起不来，
#   而且不报错）。所以这里统一先算出仓库根，下面所有源路径都用绝对路径，
#   顺带让打包不再依赖当前工作目录（以前要靠 build.py 先 chdir 到根）。
_ROOT = _os.path.abspath(_os.path.join(SPECPATH, '..', '..'))

if SPECPATH not in _sys.path:
    _sys.path.insert(0, SPECPATH)

_VERSION_FILE = _os.path.join(SPECPATH, 'version_info.txt')
try:
    _cwd = _os.getcwd()
    _os.chdir(_ROOT)
    import version_info_gen
    version_info_gen.main()
except Exception as _exc:
    print('[spec] version_info.txt 生成失败: %s' % _exc)
finally:
    try:
        _os.chdir(_cwd)
    except Exception:
        pass


_tcl_dir = _os.path.join(_os.path.dirname(_os.path.abspath(_sys.executable)), 'tcl')
if not _os.path.isdir(_tcl_dir):
    _tcl_dir = _os.path.join(_sys.prefix, 'tcl')

_datas = []
# 旧插件仍使用 functions.base.<模块> 兼容导入；随包带上重定向文件。
_datas.append((_os.path.join(_ROOT, 'functions', 'base', 'compat', '*.py'),
               'functions/base/compat'))
if _tcl_dir and _os.path.isdir(_tcl_dir):
    _datas.append((_tcl_dir, 'tcl'))

# 收集 pyfiglet 字体数据(banner3-D 等)
try:
    from PyInstaller.utils.hooks import collect_data_files
    _datas += collect_data_files('pyfiglet')
except Exception:
    pass

# 收集 web/ 前端页面树 (pywebview 各窗口的 HTML/CSS/JS 与皮肤素材)。
# 目标目录写 'web': onedir 布局下 PyInstaller 会把它放进 _internal/web/,
# 与 exe 同级但对用户不可见 (不再作为顶层 web/ 目录出现在发布包中)。
# 运行时由 functions.base.common.path_utils.get_web_root() 优先在 _internal 下定位。
#
# web/app_skins/ 整棵子树的**内容**不进包: 皮肤改为云端清单驱动
# (functions/base/skin_store.py), 首次点选时按需下载解压到 _internal/web/app_skins/。
# 源码仓库里留着的 app_skins/*.zip 只是开发时的皮肤包样例, 跟着打包会让每个用户白背几百兆。
# 注意: 目录本身由 build.py 步骤 3.5 创建为空目录再入包 —— 没有这个目录, 皮肤就只能
# 下载到 exe 同级目录, 装在 Program Files 时那里不可写, 表现为"构建出来的包找不到皮肤"。
_SKIP_DIRS = {'app_skins'}
_web_src_dir = _os.path.join(_ROOT, 'web')
if _os.path.isdir(_web_src_dir):
    for _root, _dirs, _files in _os.walk(_web_src_dir):
        _dirs[:] = [_d for _d in _dirs if _d not in _SKIP_DIRS]
        for _f in _files:
            _src = _os.path.join(_root, _f)
            _rel = _os.path.relpath(_root, _web_src_dir)
            _dest = 'web' if _rel == '.' else _os.path.join('web', _rel)
            _datas.append((_src, _dest))

# Mod loader 资源引擎依赖：UnityPy 的数据文件与原生扩展必须随包收集，
# 不再依赖独立的 resources/mod_loader/_internal/venv。
_unitypy_datas, _unitypy_binaries, _unitypy_hidden = [], [], []
try:
    from PyInstaller.utils.hooks import collect_all
except Exception as _exc:
    raise RuntimeError(f"PyInstaller 缺少 collect_all 工具: {_exc}")
for _pkg in (
    'UnityPy', 'fmod_toolkit', 'archspec', 'PIL',
    'lz4', 'xxhash', 'fsspec', 'etcpak', 'texture2ddecoder',
):
    try:
        _d, _b, _h = collect_all(_pkg)
    except Exception as _exc:
        raise RuntimeError(
            f"启动器环境缺少 Mod 加载器依赖包 {_pkg}，请先安装 requirements/build.txt: {_exc}"
        )
    _unitypy_datas += _d
    _unitypy_binaries += _b
    _unitypy_hidden += _h

# FMOD / FSBANK 原生 DLL：内嵌 Mod 加载器运行时通过 fmodbank 直接加载，
# 必须随启动器 _internal 分发（DLL 不入库，构建时按清单校验 sha256）。
import hashlib as _hashlib
import json as _json

_fmod_manifest = _json.loads(
    open(_os.path.join(_ROOT, 'tools', 'build', 'mod_loader_manifest.json'),
         encoding='utf-8').read()
)
_fmod_search = []
if _os.environ.get('FMOD_DLL_DIR'):
    _fmod_search.append(_os.environ['FMOD_DLL_DIR'])
_fmod_search.append(_os.path.join(_ROOT, 'tools', 'third_party', 'fmod'))
_fmod_search.append(_os.path.join(_ROOT, 'resources', 'mod_loader', '_internal'))
for _item in _fmod_manifest['components']['fmodbank']['dlls']:
    _name = _item['name']
    _expected = str(_item['sha256']).lower()
    _found = None
    for _folder in _fmod_search:
        _cand = _os.path.join(_folder, _name)
        if not _os.path.isfile(_cand):
            continue
        _h = _hashlib.sha256(open(_cand, 'rb').read()).hexdigest()
        if _h != _expected:
            raise RuntimeError(f"{_name} sha256 不匹配: {_h} != {_expected}")
        _found = _cand
        break
    if not _found:
        raise RuntimeError(
            f"缺少 {_name}；请放到 tools/third_party/fmod 或设置 FMOD_DLL_DIR"
        )
    _unitypy_binaries.append((_found, '.'))

# 显式收集 cffi, 确保 _cffi_backend 扩展模块一定被打包
# (pywebview -> pythonnet -> clr_loader 均依赖 cffi)
_cffi_datas, _cffi_binaries, _cffi_hidden = [], [], []
try:
    from PyInstaller.utils.hooks import collect_all
    _cffi_datas, _cffi_binaries, _cffi_hidden = collect_all('cffi')
except Exception:
    pass

# Web UI (pywebview winforms) 依赖收集: 后端按需加载 winforms/pythonnet,
# 静态分析无法自动追踪, 必须显式收集 webview 及其平台后端
_web_datas, _web_binaries, _web_hidden = [], [], []
try:
    from PyInstaller.utils.hooks import collect_all
    _web_datas, _web_binaries, _web_hidden = collect_all('webview')
except Exception:
    pass

# pythonnet: Python.Runtime.dll (托管 + native host) 必须完整收集, 否则打包后
# clr_loader 报 "Failed to resolve Python.Runtime.Loader.Initialize"
_py_datas, _py_binaries, _py_hidden = [], [], []
try:
    from PyInstaller.utils.hooks import collect_all
    _py_datas, _py_binaries, _py_hidden = collect_all('pythonnet')
except Exception:
    pass

_web_hidden += ['webview', 'webview.platforms.winforms',
                'clr_loader', 'clr_loader.ffi', 'clr_loader.pythonnet_core',
                'pythonnet', 'pythonnet.initialize', 'pythonnet.runtime'] + _py_hidden
_web_datas += _py_datas
_web_binaries += _py_binaries

# 云端配置 (web_config.json) 内嵌进 PYZ: 构建时读取 config/web_config.json,
# 生成 web_config_data 模块 (含 EMBEDDED_CONFIG), 编入可执行文件, 不以独立文件分发
_web_data_dir = _os.path.join(_ROOT, 'cache', 'artifacts', 'build', 'web_config_data')
_web_config_src = _os.path.join(_ROOT, 'config', 'web_config.json')
_web_embedded = None
try:
    with open(_web_config_src, 'r', encoding='utf-8') as _f:
        _web_cfg_text = _f.read()
    _os.makedirs(_web_data_dir, exist_ok=True)
    with open(_os.path.join(_web_data_dir, 'web_config_data.py'), 'w', encoding='utf-8') as _f:
        _f.write('# -*- coding: utf-8 -*-\n')
        _f.write('# 构建时由 FaustLauncher.spec 从 config/web_config.json 生成, 内嵌于 PYZ\n')
        _f.write('EMBEDDED_CONFIG = %r\n' % _web_cfg_text)
    _web_embedded = True
except Exception:
    _web_embedded = False


_pathex = []
if _web_embedded:
    _pathex.append(_web_data_dir)

a = Analysis(
    [_os.path.join(_ROOT, 'main.py')],
    pathex=_pathex,
    binaries=_cffi_binaries + _web_binaries + _unitypy_binaries,
    datas=_datas + _cffi_datas + _web_datas + _unitypy_datas,
    hiddenimports=_cffi_hidden + _web_hidden + _unitypy_hidden + (['web_config_data'] if _web_embedded else []) + [
    # 统一 Mod 加载器（pack 皮肤资源 + 传统文件路线）
    'functions.extension.mod',
    'functions.extension.mod.mod_info',
    'functions.extension.mod.manifest_store',
    'functions.extension.mod.dispatcher',
    'functions.extension.mod.models',
    'functions.extension.mod.pack_apply',
    'functions.extension.mod.pack_lang',
    'functions.extension.mod.bundle_engine',
    'functions.extension.mod.planner',
    'functions.extension.mod.skin_manifest',
    'functions.extension.mod.environment',
    'functions.extension.mod.uninstall',
    # 内嵌 Mod 加载器运行时（--mod-loader 入口通过 runpy 动态加载，必须显式收集）
    'functions.extension.mod.runtime',
    'functions.extension.mod.runtime.main',
    'functions.extension.mod.runtime.modfolder',
    'functions.extension.mod.runtime.progress',
    'functions.extension.mod.runtime.compress',
    'functions.extension.mod.runtime.patch',
    'functions.extension.mod.runtime.sound',
    'functions.extension.mod.runtime.rebank',
    'functions.extension.mod.runtime.fmodbank',
    'UnityPy', 'lz4', 'xxhash', 'fsspec', 'PIL',
    'etcpak', 'texture2ddecoder', 'fmod_toolkit', 'archspec',
    # hook 子系统：偏移索引（懒加载 + capstone 在 try 里 import，显式列一下更稳）
    'functions.hook',
    'functions.hook.updater',
    'functions.hook.metadata_source',
    'functions.hook.metadata_recovery',
    'functions.hook.metadata_recovery.pipeline',
    'functions.hook.metadata_recovery.universal',
    'functions.hook.metadata_recovery.universal.extract_disasm',
    'functions.hook.metadata_recovery.universal.init_locator',
    'functions.hook.metadata_recovery.universal.layouts',
    # 用户系统：app_web 在函数内 import 它们（走服务端 API，不再读写用户笔记），显式列一下更稳
    'functions.base.player_core.user_system',
    'functions.base.player_core.user_api',
    # 创意工坊：运行时用 --yisang-workflow / --yisang-worker 原生入口加载，
    # 在 app_initializer 内延迟导入，显式列全保证打包后可用。
    'functions.workflow',
    'functions.workflow.core',
    'functions.workflow.overview_api',
    'functions.workflow.worker',
    'functions.workflow.package_publish',
    'functions.workflow.extension_api',
    # 云端皮肤仓库：skin_store 只在皮肤相关方法里延迟导入，PyInstaller 静态分析看不到
    'functions.base.ui.skin_store',
    # 成就模块：都是**动态/函数内导入**的，PyInstaller 静态分析看不到 —— 漏了就是打包后
    # "[成就] 模块 data.ach_xxx 导入失败: No module named ..."（实测踩过）。
    # 注：achievements.py 里现在也改成静态 import 了一遍（双保险），这里列全是为了
    # 以后新增模块时即使在函数内导入也不会漏。
    'functions.achievement.data',
    'functions.achievement.data.ach_yisang_lcb_s3',
    'functions.achievement.data.ach_faust_kui_speed9',
    'functions.achievement.data.ach_index_furioso',
    'functions.achievement.data.ach_magical_girl_tragedy',
    'functions.achievement.data.ach_heathcliff_sunshower_hurt',
    'functions.achievement.data.ach_custom_examples',
    'functions.achievement.data.ach_railway6_100t',
    'functions.achievement.data.ach_story_10_4',
    'functions.achievement.data.ach_battle_01',
    'functions.achievement.data.ach_battle_02',
    'functions.achievement.data.ach_battle_03',
    'functions.achievement.data.ach_enkephalin_100',
    'capstone',
    # il2cpp 导出映射：插件在函数内 import，静态分析看不到。内嵌的基准名字表
    # 也必须一并打包 —— 否则打包后的启动器算不出「标准名 -> 混淆名」映射，
    # 插件只会报「取不到 il2cpp 接口（导出名映射缺失）」。
    'functions.base.runtime.il2cpp_exports',
    'functions.base.runtime.il2cpp_api_names',
    'pefile',
],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='FaustLauncher',
    version=_VERSION_FILE,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX 加壳会显著抬高杀软误报率（本仓库并未依赖 upx，这里显式关掉）
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[_os.path.join(_ROOT, 'assets', 'images', 'icon', 'icon.ico')],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    # UPX 加壳会显著抬高杀软误报率（本仓库并未依赖 upx，这里显式关掉）
    upx=False,
    name='FaustLauncher',
)
