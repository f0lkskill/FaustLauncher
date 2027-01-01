from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class IntegrityStatus(str, Enum):
    CLEAN = "clean"
    MODDED_INTACT = "modded_intact"
    WASHED_BY_GAME = "washed_by_game"
    MODIFIED_EXTERNALLY = "modified_externally"
    PARTIAL = "partial"


class SyncRole(str, Enum):
    NONE = "none"
    PARTNER_SYNC = "partner_sync"


class SlotKind(str, Enum):
    ILLUST = "illust"
    SD_FRAMES = "sd_frames"
    SPINE = "spine"
    FX = "fx"
    PARTNER_SD = "partner_sd"
    SHARED_FX_PREFAB = "shared_fx_prefab"
    LANG = "lang"
    VOICE = "voice"


class ConflictSeverity(str, Enum):
    ERROR = "error"
    WARNING = "warning"


class BaselineVerdict(str, Enum):
    CLEAN = "clean"
    SUSPECT_DIRTY = "suspect_dirty"
    CORRUPTED = "corrupted"


@dataclass(frozen=True)
class BundleTargetKey:
    """Universal immutable target identifier for personality bundles and shared FX bundles."""

    kind: str  # "personality" | "shared_query"
    role: str = "main"  # "main" | "sd" | "shared"
    personality_id: int | None = None
    bundle_query: str = ""

    @property
    def storage_key(self) -> str:
        if self.kind == "personality":
            return f"personality:{self.personality_id}:{self.role}"
        return f"shared:{self.bundle_query}"

    def __str__(self) -> str:
        return self.storage_key

    @classmethod
    def for_personality(cls, personality_id: int, role: str = "main") -> "BundleTargetKey":
        return cls(kind="personality", role=role, personality_id=int(personality_id), bundle_query="")

    @classmethod
    def for_shared(cls, bundle_query: str, role: str = "shared") -> "BundleTargetKey":
        return cls(kind="shared_query", role=role, personality_id=None, bundle_query=str(bundle_query).strip())


@dataclass(frozen=True)
class ProjectConfig:
    workspace_root: Path
    game_root: Path
    addressables_catalog_dir: Path
    unity_cache_root: Path
    active_lang_override: str
    mods_dir: Path
    build_dir: Path
    state_dir: Path
    fmod_dll_dir_override: Path | None = None

    @property
    def game_data_dir(self) -> Path:
        return self.game_root / "LimbusCompany_Data"

    @property
    def lang_root_dir(self) -> Path:
        return self.game_data_dir / "Lang"

    @property
    def catalog_bin_path(self) -> Path:
        local_bin = self.addressables_catalog_dir / "catalog_S1.bin"
        if local_bin.exists():
            return local_bin
        return self.game_data_dir / "StreamingAssets" / "aa" / "catalog.bin"

    @property
    def fmod_desktop_dir(self) -> Path:
        return self.game_data_dir / "StreamingAssets" / "Assets" / "Sound" / "FMODBuilds" / "Desktop"

    @property
    def fmod_dll_dir(self) -> Path:
        if self.fmod_dll_dir_override is not None:
            return self.fmod_dll_dir_override
        return self.game_data_dir / "Plugins" / "x86_64"


@dataclass(frozen=True)
class BundleRecord:
    bundle_filename: str
    top_folder_hash: str
    version_hash: str
    data_path: Path
    is_cached: bool
    size_bytes: int


@dataclass(frozen=True)
class LangEnvironmentStatus:
    active_lang: str
    lang_dir: Path | None
    is_detected: bool
    version: str = ""
    version_source: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VoiceBankStatus:
    name: str
    status: str
    backup_ok: bool
    live_path: str = ""
    live_sha256: str = ""
    clean_sha256: str = ""
    patched_sha256: str = ""


@dataclass(frozen=True)
class IntegrityReport:
    status: IntegrityStatus
    bundle_statuses: dict[str, IntegrityStatus] = field(default_factory=dict)
    lang_statuses: dict[str, IntegrityStatus] = field(default_factory=dict)
    voice_statuses: list[VoiceBankStatus] = field(default_factory=list)
    washed_targets: list[str] = field(default_factory=list)
    externally_modified_targets: list[str] = field(default_factory=list)
    stale_catalog_targets: list[str] = field(default_factory=list)
    last_profile: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModManifest:
    dir_name: str
    mod_dir: Path
    mod_id: str
    name: str
    author: str
    version: str
    enabled: bool
    priority: int
    target_personality_id: int
    schema_version: int = 1
    target_kind: str = "personality"  # "personality" | "abnormality" | "shared_fx"
    character_label: str = ""
    description: str = ""
    illust_tier: str = "none"  # "u1_only" | "u1_and_u3" | "none"
    preview_path: Path | None = None
    pack_id: str = ""
    pack_name: str = ""
    sync_role: SyncRole = SyncRole.NONE
    optional_sync: bool = False
    partner_mods: list[str] = field(default_factory=list)
    combo_mirror_hosts: list[int] = field(default_factory=list)
    sync_targets: list[int] = field(default_factory=list)
    vanilla_appearance_id: str = ""
    vanilla_normal_cg_key: str = ""
    force_rgba32_atlas: bool = False
    illust_params: dict[str, Any] = field(default_factory=dict)
    frame_params: dict[str, Any] = field(default_factory=dict)
    spine_targets: dict[str, str] = field(default_factory=dict)
    gacksung_static_override: dict[str, Any] = field(default_factory=dict)
    min_manager_version: str = ""
    fx_shadow_specs: list[dict[str, Any]] = field(default_factory=list)
    fx_custom_sprites: list[Any] | dict[str, Any] = field(default_factory=list)
    fx_custom_materials: list[Any] | dict[str, Any] = field(default_factory=list)
    fx_local_materials: list[dict[str, Any]] = field(default_factory=list)
    fx_local_textures: list[dict[str, Any]] = field(default_factory=list)
    fx_clone_materials: list[dict[str, Any]] = field(default_factory=list)
    fx_clone_nodes: list[dict[str, Any]] = field(default_factory=list)
    fx_node_overrides: list[Any] | dict[str, Any] = field(default_factory=list)
    fx_clip_color_overrides: list[dict[str, Any]] = field(default_factory=list)
    fx_shared_bundle_patches: list[dict[str, Any]] = field(default_factory=list)
    extra_effect_bundle_specs: list[dict[str, Any]] = field(default_factory=list)
    skill_names: dict[str, Any] = field(default_factory=dict)
    skill_flavors: dict[str, Any] = field(default_factory=dict)
    unit_keywords: dict[str, str] = field(default_factory=dict)
    capabilities: list[str] | dict[str, Any] = field(default_factory=list)
    compat_targets: list[str] = field(default_factory=list)
    private_server: dict[str, Any] = field(default_factory=dict)
    illust_dir: Path | None = None
    sd_frames_dir: Path | None = None
    spine_dir: Path | None = None
    fx_dir: Path | None = None
    locale_exclusive_dir: Path | None = None
    locale_shared_optional_dir: Path | None = None
    voice_dir: Path | None = None
    has_shared_optional_locale: bool = False
    is_u1_only: bool = False
    u1_notice: str = ""
    has_illust: bool = False
    has_sd_frames: bool = False
    has_spine: bool = False
    has_lang: bool = False
    voice_count: int = 0
    notes: str = ""
    unknown_fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_manifest: dict[str, Any] = field(default_factory=dict)

    @property
    def is_optional_sync(self) -> bool:
        return self.optional_sync or self.sync_role == SyncRole.PARTNER_SYNC

    @property
    def has_advanced_fx(self) -> bool:
        return bool(
            self.fx_custom_sprites
            or self.fx_custom_materials
            or self.fx_local_materials
            or self.fx_local_textures
            or self.fx_clone_materials
            or self.fx_clone_nodes
            or self.fx_node_overrides
            or self.fx_clip_color_overrides
            or self.fx_shared_bundle_patches
        )


@dataclass(frozen=True)
class ModStatusInfo:
    manifest: ModManifest
    cached: bool
    bundles: list[dict[str, Any]] = field(default_factory=list)
    is_active: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass
class PartnerSDSpec:
    source_mod: str
    partner_pid: int
    custom_frames: dict[str, Path] = field(default_factory=dict)
    frame_params: dict[str, Any] = field(default_factory=dict)
    high_quality_rgba: bool = False
    ref_frame_sizes: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass
class TargetBundlePlan:
    target_key: BundleTargetKey
    bundle_record: BundleRecord
    source_mods: list[str] = field(default_factory=list)
    custom_illusts: dict[str, Path] = field(default_factory=dict)
    illust_params: dict[str, Any] = field(default_factory=dict)
    gacksung_static_override: dict[str, Any] = field(default_factory=dict)
    gacksung_static_mod_dir: Path | None = None
    custom_frames: dict[str, Path] = field(default_factory=dict)
    frame_params: dict[str, Any] = field(default_factory=dict)
    high_quality_rgba: bool = False
    custom_spine_tex: dict[str, Path] = field(default_factory=dict)
    custom_spine_atlas: dict[str, Path] = field(default_factory=dict)
    custom_spine_json: dict[str, Path] = field(default_factory=dict)
    spine_targets: dict[str, str] = field(default_factory=dict)
    fx_shadow_specs: list[dict[str, Any]] = field(default_factory=list)
    fx_custom_sprites: list[dict[str, Any]] = field(default_factory=list)
    fx_custom_materials: list[dict[str, Any]] = field(default_factory=list)
    fx_local_materials: list[dict[str, Any]] = field(default_factory=list)
    fx_local_textures: list[dict[str, Any]] = field(default_factory=list)
    fx_clone_materials: list[dict[str, Any]] = field(default_factory=list)
    fx_clone_nodes: list[dict[str, Any]] = field(default_factory=list)
    fx_node_overrides: list[dict[str, Any]] = field(default_factory=list)
    fx_clip_color_overrides: list[dict[str, Any]] = field(default_factory=list)
    extra_fx_specs: list[dict[str, Any]] = field(default_factory=list)
    shared_fx_patches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    partner_sd_specs: dict[int, PartnerSDSpec] = field(default_factory=dict)
    slot_owners: dict[str, str] = field(default_factory=dict)

    @property
    def personality_id(self) -> int:
        return int(self.target_key.personality_id or 0)

    @property
    def role(self) -> str:
        return self.target_key.role

    @property
    def is_empty(self) -> bool:
        return not (
            self.custom_illusts
            or self.gacksung_static_override
            or self.custom_frames
            or self.partner_sd_specs
            or self.custom_spine_tex
            or self.custom_spine_atlas
            or self.custom_spine_json
            or self.fx_shadow_specs
            or self.fx_custom_sprites
            or self.fx_custom_materials
            or self.fx_local_materials
            or self.fx_local_textures
            or self.fx_clone_materials
            or self.fx_clone_nodes
            or self.fx_node_overrides
            or self.fx_clip_color_overrides
            or self.extra_fx_specs
            or self.shared_fx_patches
        )


@dataclass(frozen=True)
class PlanConflict:
    severity: ConflictSeverity
    code: str
    message: str
    target: str = ""
    mods: list[str] = field(default_factory=list)


@dataclass
class ExecutionPlan:
    selected_mods: list[ModManifest] = field(default_factory=list)
    bundle_plans: dict[BundleTargetKey, TargetBundlePlan] = field(default_factory=dict)
    deferred_shared_fx_plans: dict[BundleTargetKey, TargetBundlePlan] = field(default_factory=dict)
    lang_plan: Any | None = None
    apply_shared_locale: bool = False
    exclusive_locale_dirs: list[tuple[str, Path]] = field(default_factory=list)
    shared_optional_locale_dirs: list[tuple[str, Path]] = field(default_factory=list)
    voice_bank_wavs: dict[str, dict[str, Path]] = field(default_factory=dict)
    voice_pids: list[int] = field(default_factory=list)
    unmatched_voice_wavs: list[str] = field(default_factory=list)
    apply_voice: bool = True
    requested_voice_wav_count: int = 0
    conflicts: list[PlanConflict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped_uncached_mods: list[tuple[str, int, str]] = field(default_factory=list)

    @property
    def has_blocking_errors(self) -> bool:
        return any(c.severity == ConflictSeverity.ERROR for c in self.conflicts)


@dataclass(frozen=True)
class ProgressEvent:
    phase: str
    message: str
    current: int = 0
    total: int = 0
    level: str = "info"
    detail: dict[str, Any] = field(default_factory=dict)


ProgressCallback = Callable[[ProgressEvent], None]


@dataclass(frozen=True)
class BaselineCheckResult:
    verdict: BaselineVerdict
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BundleBuildResult:
    personality_id: int
    role: str
    bundle_filename: str
    staging_path: Path
    target_data_path: Path
    target_key: BundleTargetKey | None = None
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


@dataclass(frozen=True)
class ApplyResult:
    success: bool
    dry_run: bool
    applied_mods: list[str] = field(default_factory=list)
    bundle_results: list[BundleBuildResult] = field(default_factory=list)
    lang_changes: list[dict[str, Any]] = field(default_factory=list)
    voice_stats: list[dict[str, Any]] = field(default_factory=list)
    reverted_stale_bundles: list[str] = field(default_factory=list)
    reverted_stale_langs: list[str] = field(default_factory=list)
    reverted_stale_voices: list[str] = field(default_factory=list)
    skipped_unchanged_bundles: list[str] = field(default_factory=list)
    skipped_unchanged_voices: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rolled_back: bool = False
    error_message: str = ""


@dataclass(frozen=True)
class RevertResult:
    success: bool
    restored_bundles: list[Path] = field(default_factory=list)
    restored_langs: list[Path] = field(default_factory=list)
    restored_voices: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error_message: str = ""


@dataclass(frozen=True)
class DiagnosticSnapshot:
    app_version: str
    generated_at: str
    game_root: str
    game_root_ok: bool
    unity_version: str
    game_running: bool
    lang_status: LangEnvironmentStatus
    integrity: IntegrityReport
    mods: list[dict[str, Any]] = field(default_factory=list)
    python_deps: dict[str, str] = field(default_factory=dict)
    catalog_stats: dict[str, int] = field(default_factory=dict)
    fmod_status: dict[str, Any] = field(default_factory=dict)
