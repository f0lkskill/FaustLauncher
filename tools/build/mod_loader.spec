# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the unified Mod loader runtime (yisangModLoader.exe).

Built from functions/extension/mod_loader/runtime/main.py with the unified
mod_loader package available as hidden imports. FMOD DLLs are not committed;
build_mod_loader.py verifies/copies them into the loader _internal directory.
"""
import os as _os
import sys as _sys

_ROOT = _os.path.abspath(_os.path.join(SPECPATH, '..', '..'))
_RUNTIME = _os.path.join(_ROOT, 'functions', 'extension', 'mod_loader', 'runtime')
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

_datas, _binaries, _hidden = [], [], []
try:
    from PyInstaller.utils.hooks import collect_all
    for _pkg in ('UnityPy', 'fmod_toolkit', 'archspec'):
        _d, _b, _h = collect_all(_pkg)
        _datas += _d
        _binaries += _b
        _hidden += _h
except Exception:
    pass

_dll_dir = _os.environ.get('MOD_LOADER_DLL_DIR', '')
if _dll_dir and _os.path.isdir(_dll_dir):
    for _name in ('fmod64.dll', 'fsbank64.dll', 'libfsbvorbis64.dll'):
        _p = _os.path.join(_dll_dir, _name)
        if _os.path.isfile(_p):
            _binaries.append((_p, '.'))

_hidden += [
    'functions.extension.mod_loader',
    'functions.extension.mod_loader.mod_info',
    'functions.extension.mod_loader.manifest_store',
    'functions.extension.mod_loader.pack_apply',
    'functions.extension.mod_loader.planner',
    'functions.extension.mod_loader.skin_manifest',
    'functions.extension.mod_loader.environment',
    'functions.extension.mod_loader.external_sd',
    'functions.extension.mod_loader.uninstall',
    'functions.extension.mod_loader.patchers.bundle_patcher',
    'functions.extension.mod_loader.patchers.fx_patcher',
    'functions.extension.mod_loader.patchers.spine_patcher',
    'functions.extension.mod_loader.patchers.sd_frame_builder',
    'functions.extension.mod_loader.patchers.atlas_packer',
    'functions.extension.mod_loader.patchers.voice_patcher',
    'UnityPy', 'lz4', 'xxhash', 'fsspec', 'PIL',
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
