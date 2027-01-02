"""Build the unified Mod loader runtime (yisangModLoader.exe).

Reads tools/build/mod_loader_manifest.json, verifies the declared FMOD DLL
hashes (DLLs are not committed), and runs PyInstaller with mod_loader.spec.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "tools" / "build" / "mod_loader_manifest.json"
SPEC = ROOT / "tools" / "build" / "mod_loader.spec"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_dlls(declared: list[dict], search_dirs: list[Path]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for item in declared:
        name = item["name"]
        expected = item["sha256"].lower()
        for folder in search_dirs:
            cand = folder / name
            if not cand.is_file():
                continue
            actual = _sha256(cand)
            if actual != expected:
                raise SystemExit(f"{name} sha256 不匹配: {actual} != {expected}")
            found[name] = cand
            break
        if name not in found:
            raise SystemExit(
                f"缺少 {name}；请把它放到 tools/third_party/fmod 或设置 FMOD_DLL_DIR"
            )
    return found


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    dlls = manifest["components"]["fmodbank"]["dlls"]
    search = [
        Path(os.environ.get("FMOD_DLL_DIR", "")) if os.environ.get("FMOD_DLL_DIR") else None,
        ROOT / "tools" / "third_party" / "fmod",
        ROOT / "resources" / "mod_loader" / "_internal",
    ]
    search = [p for p in search if p is not None and p.is_dir()]
    found = _find_dlls(dlls, search)

    work = ROOT / "cache" / "artifacts" / "mod_loader_build"
    dist = ROOT / "cache" / "artifacts" / "mod_loader_dist"
    with tempfile.TemporaryDirectory() as tmp:
        dll_dir = Path(tmp)
        for name, src in found.items():
            shutil.copy2(src, dll_dir / name)
        env = dict(os.environ)
        env["MOD_LOADER_DLL_DIR"] = str(dll_dir)
        cmd = [
            sys.executable, "-m", "PyInstaller", "--noconfirm",
            "--workpath", str(work), "--distpath", str(dist), str(SPEC),
        ]
        rc = subprocess.call(cmd, cwd=str(ROOT), env=env)
        if rc != 0:
            return rc
    built_exe = dist / "yisangModLoader" / "yisangModLoader.exe"
    built_internal = dist / "yisangModLoader" / "_internal"
    target_dir = ROOT / "resources" / "mod_loader"
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built_exe, target_dir / "yisangModLoader.exe")
    if built_internal.is_dir():
        target_internal = target_dir / "_internal"
        preserve_names = ("assets", "readme")
        preserve_dir = target_dir / ".preserve_internal"
        shutil.rmtree(preserve_dir, ignore_errors=True)
        preserve_dir.mkdir(parents=True, exist_ok=True)
        for name in preserve_names:
            src = target_internal / name
            if src.is_dir():
                shutil.copytree(src, preserve_dir / name, dirs_exist_ok=True)
        shutil.rmtree(target_internal, ignore_errors=True)
        shutil.copytree(built_internal, target_internal, dirs_exist_ok=True)
        for name in preserve_names:
            src = preserve_dir / name
            if src.is_dir():
                shutil.copytree(src, target_internal / name, dirs_exist_ok=True)
        shutil.rmtree(preserve_dir, ignore_errors=True)
    print(f"built {target_dir / 'yisangModLoader.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
