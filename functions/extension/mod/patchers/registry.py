from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..models import TargetBundlePlan


@dataclass
class PatchContext:
    plan: TargetBundlePlan
    env: Any
    obj_by_pid: dict[int, Any]
    resolve_external_bundle: Callable[[str], Path | None] | None = None
    replaced_illusts: list[str] = field(default_factory=list)
    replaced_sd_frames: list[str] = field(default_factory=list)
    replaced_partner_sd_frames: list[str] = field(default_factory=list)
    replaced_fx_sprites: list[str] = field(default_factory=list)
    replaced_fx_materials: list[str] = field(default_factory=list)
    replaced_fx_textures: list[str] = field(default_factory=list)
    cloned_fx_materials: list[str] = field(default_factory=list)
    cloned_fx_nodes: list[str] = field(default_factory=list)
    applied_fx_node_overrides: list[str] = field(default_factory=list)
    patched_fx_clips: list[str] = field(default_factory=list)
    replaced_spine_textures: list[str] = field(default_factory=list)
    replaced_spine_assets: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    shared_state: dict[str, Any] = field(default_factory=dict)


class PatchStage(Protocol):
    name: str
    order: int

    def apply(self, ctx: PatchContext) -> bool:
        """Apply patch stage to ctx.env in-memory. Return True if env was modified."""
        ...


class PatchStageRegistry:
    """Ordered registry for pluggable bundle patch stages."""

    def __init__(self) -> None:
        self._stages: list[PatchStage] = []

    def register(self, stage: PatchStage) -> None:
        self._stages.append(stage)
        self._stages.sort(key=lambda s: (s.order, s.name))

    def list_stages(self) -> list[PatchStage]:
        return list(self._stages)

    def run_all(self, ctx: PatchContext) -> bool:
        modified = False
        for stage in self._stages:
            if stage.apply(ctx):
                modified = True
        return modified
