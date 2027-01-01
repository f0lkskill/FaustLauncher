"""Resolve pack-route skin targets for uninstall and state invalidation.

``launcher_manifest.json::__loader__.skin_targets`` stores only stable target
identifiers and their backup class (``original`` for Unity ``__original``,
``orig`` for FMOD ``.bank.orig``). This module maps those identifiers back to
game files, builds scan items compatible with ``mod_force_uninstall`` and
invalidates the loader state after restoration.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .environment import (
    classify_personality_bundle_role,
    parse_unity6_catalog_bin,
)
from .manifest_store import (
    invalidate_loader,
    manifest_path,
    normalize_skin_targets,
    read_skin_targets,
)
from .pack_apply import build_project_config
from .skin_manifest import collect_mod_voice_wavs, load_manifest


def _project_config(game_path: str, mod_root: str, launcher_mods_dir: str):
    return build_project_config(game_path, launcher_mods_dir)


def _resolve_personality_target(cfg, target: str):
    parts = target.split(":")
    if len(parts) < 3:
        return None
    try:
        pid = int(parts[1])
    except ValueError:
        return None
    role = ":".join(parts[2:])
    if not cfg.catalog_bin_path.is_file():
        return None
    try:
        records = parse_unity6_catalog_bin(cfg.catalog_bin_path, cfg.unity_cache_root)
    except Exception:
        return None
    for rec in records:
        parsed = classify_personality_bundle_role(rec.bundle_filename)
        if parsed is not None and parsed[0] == pid and parsed[1] == role:
            return Path(rec.data_path)
    return None


def _resolve_shared_target(cfg, target: str):
    query = target.split(":", 1)[1] if ":" in target else ""
    if not query or not cfg.catalog_bin_path.is_file():
        return None
    from .environment import find_bundle_by_query

    rec = find_bundle_by_query(cfg, query)
    if rec is None:
        return None
    return Path(rec.data_path)


def resolve_skin_target(target: str, cfg) -> tuple[str, str] | None:
    """Map a stored target identifier to ``(kind, path)`` for uninstall."""
    target = str(target or "").strip()
    if not target:
        return None
    if target.startswith("bank:"):
        name = target.split(":", 1)[1].strip()
        if not name:
            return None
        path = cfg.fmod_desktop_dir / name
        return "rebank", str(path)
    if target.startswith("personality:"):
        path = _resolve_personality_target(cfg, target)
        return ("carra2", str(path)) if path is not None else None
    if target.startswith("shared:"):
        path = _resolve_shared_target(cfg, target)
        return ("carra2", str(path)) if path is not None else None
    return None


def _mod_skin_target_candidates(mod_dir: str, cfg) -> set[str]:
    """Compute the skin target identifiers a specific Mod can own."""
    from .mod_info import load_mod_info

    info = load_mod_info(mod_dir)
    if info is None or not info.skin_manifests:
        return set()
    candidates: set[str] = set()
    for manifest_path in info.skin_manifests:
        skin_dir = Path(manifest_path).parent
        try:
            m = load_manifest(skin_dir, cfg=cfg, pack_meta=dict(info.raw))
        except Exception:
            continue
        pid = int(m.target_personality_id or 0)
        if m.target_kind == "personality" and pid > 0:
            candidates.add(f"personality:{pid}:")
        for spec in m.fx_shared_bundle_patches or []:
            if not isinstance(spec, dict):
                continue
            query = str(spec.get("source_bundle_query") or spec.get("bundle_query") or "").strip()
            if query:
                candidates.add(f"shared:{query}")
        if m.voice_dir is not None:
            try:
                wavs = collect_mod_voice_wavs(cfg, m)
                if wavs and cfg.fmod_desktop_dir.is_dir():
                    from .patchers.voice_patcher import map_voices_to_banks

                    bank_map, _ = map_voices_to_banks(
                        cfg.fmod_desktop_dir, wavs, dll_dir=cfg.fmod_dll_dir
                    )
                    for stem in bank_map:
                        candidates.add(f"bank:{stem}.bank")
                        candidates.add(f"bank:{stem}.assets.bank")
            except Exception:
                pass
    return candidates


def _target_matches(candidate: str, target: str) -> bool:
    if candidate.endswith(":"):
        return target.startswith(candidate)
    return target == candidate


def collect_pack_scan_items(
    *,
    mod_name: str | None = None,
    mod_root: str,
    game_path: str,
    launcher_mods_dir: str,
    log=None,
) -> list[dict[str, Any]]:
    """Build scan items for stored skin targets (all or one Mod)."""
    stored = read_skin_targets(mod_root)
    if not stored:
        return []
    cfg = _project_config(game_path, mod_root, launcher_mods_dir)

    candidates: set[str] | None = None
    if mod_name:
        mod_dir = os.path.join(launcher_mods_dir, mod_name)
        if not os.path.isdir(mod_dir):
            return []
        candidates = _mod_skin_target_candidates(mod_dir, cfg)

    items: list[dict[str, Any]] = []
    for entry in stored:
        target = entry["target"]
        if candidates is not None and not any(
            _target_matches(c, target) for c in candidates
        ):
            continue
        resolved = resolve_skin_target(target, cfg)
        if resolved is None:
            continue
        kind, path = resolved
        if kind == "carra2":
            # Existing uninstall convention treats a carra2 target as the
            # <hash1> cache directory that holds __data / __original.
            target_path = str(Path(path).parent.parent) if Path(path).name == "__data" else path
        else:
            target_path = path
        items.append(
            {
                "name": f"pack:{target}",
                "path": target_path,
                "source": "pack",
                "origin": "pack",
                "skin_target": target,
                "kind": kind,
                "target": target_path,
                "targets": [target_path],
                "exists": os.path.exists(target_path),
            }
        )
    return items


def prune_skin_targets(mod_root: str, restored_targets) -> None:
    """Remove restored target identifiers and invalidate applied loader state."""
    if not os.path.isfile(manifest_path(mod_root)):
        return
    restored = {str(t) for t in (restored_targets or []) if t}
    stored = read_skin_targets(mod_root)
    remaining = [e for e in stored if e["target"] not in restored]
    invalidate_loader(mod_root, skin_targets=remaining)
