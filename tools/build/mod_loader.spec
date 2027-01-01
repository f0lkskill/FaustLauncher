# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the unified Mod loader runtime (yisangModLoader.exe).

Built from functions/extension/mod/runtime/main.py with the unified
mod package available as hidden imports. FMOD DLLs are not committed;
build_mod_loader.py verifies/copies them into the loader _internal directory.
"""
import os as _os
import sys as _sys

_ROOT = _os.path.abspath(_os.path.join(SPECPATH, '..', '..'))
_RUNTIME = _os.path.join(_ROOT, 'functions', 'extension', 'mod', 'runtime')
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

_datas, _binaries, _hidden = [], [], []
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
            f"启动器环境缺少 Mod 加载器依赖包 {_pkg}，请先安装 requirements/mod_loader.txt: {_exc}"
        )
    _datas += _d
    _binaries += _b
    _hidden += _h

_dll_dir = _os.environ.get('MOD_LOADER_DLL_DIR', '')
if _dll_dir and _os.path.isdir(_dll_dir):
    for _name in ('fmod64.dll', 'fsbank64.dll', 'libfsbvorbis64.dll'):
        _p = _os.path.join(_dll_dir, _name)
        if _os.path.isfile(_p):
            _binaries.append((_p, '.'))

_hidden += [
    'functions.extension.mod',
    'functions.extension.mod.mod_info',
    'functions.extension.mod.manifest_store',
    'functions.extension.mod.models',
    'functions.extension.mod.pack_apply',
    'functions.extension.mod.bundle_engine',
    'functions.extension.mod.planner',
    'functions.extension.mod.skin_manifest',
    'functions.extension.mod.environment',
    'functions.extension.mod.uninstall',
    'functions.extension.mod.dispatcher',
    'functions.extension.mod.pack_lang',
    'fmodbank',
    'UnityPy', 'lz4', 'xxhash', 'fsspec', 'PIL',
    'etcpak', 'texture2ddecoder', 'fmod_toolkit', 'archspec',
]

a = Analysis(
    [_os.path.join(_RUNTIME, 'main.py')],
    pathex=[_ROOT, _RUNTIME],
    binaries=_binaries,
    datas=_datas,
    hiddenimports=_hidden,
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
    name='yisangModLoader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='yisangModLoader',
)
