"""Mod 加载流程使用的数据模型。

本模块只描述「源 Mod 信息」「游戏资源目录」「执行计划」等运行期数据，
不负责任何文件读写。所有类都使用中文文档说明，便于后续维护。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class ConflictLevel(str, Enum):
    """计划冲突级别：错误会阻止执行，警告只提示。"""

    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class BundleKey:
    """一个可修补游戏 bundle 的稳定标识。"""

    kind: str
    role: str = "main"
    personality_id: int | None = None
    query: str = ""

    @property
    def key(self) -> str:
        """返回写入清单的目标标识。"""
        if self.kind == "personality":
            return f"personality:{self.personality_id}:{self.role}"
        return f"shared:{self.query}"

    @classmethod
    def personality(cls, personality_id: int, role: str = "main") -> "BundleKey":
        """构造人格资源目标。"""
        return cls(kind="personality", role=role, personality_id=int(personality_id))

    @classmethod
    def shared(cls, query: str) -> "BundleKey":
        """构造共享资源目标。"""
        return cls(kind="shared", role="shared", query=str(query).strip())


@dataclass(frozen=True)
class ProjectPaths:
    """一次加载任务涉及的目录配置。"""

    game_root: Path
    mods_dir: Path
    cache_root: Path
    catalog_dir: Path
    mod_root: Path
    fmod_dll_override: Path | None = None

    @property
    def game_data(self) -> Path:
        """游戏数据目录。"""
        return self.game_root / "LimbusCompany_Data"

    @property
    def catalog_file(self) -> Path:
        """Addressables 资源目录索引文件。"""
        preferred = self.catalog_dir / "catalog_S1.bin"
        if preferred.is_file():
            return preferred
        return self.game_data / "StreamingAssets" / "aa" / "catalog.bin"

    @property
    def fmod_dir(self) -> Path:
        """FMOD 语音库目录。"""
        return (
            self.game_data
            / "StreamingAssets"
            / "Assets"
            / "Sound"
            / "FMODBuilds"
            / "Desktop"
        )

    @property
    def fmod_dll_dir(self) -> Path:
        """FMOD 相关原生 DLL 所在目录。"""
        if self.fmod_dll_override is not None:
            return self.fmod_dll_override
        return self.game_data / "Plugins" / "x86_64"


@dataclass(frozen=True)
class BundleInfo:
    """从游戏资源索引中解析出的单个 bundle 信息。"""

    filename: str
    top_hash: str
    version_hash: str
    data_path: Path
    cached: bool
    size: int


@dataclass
class SkinManifest:
    """一个皮肤 manifest 解析后的统一对象。"""

    dir_name: str
    mod_dir: Path
    mod_id: str
    name: str
    enabled: bool
    priority: int
    target_kind: str
    personality_id: int
    description: str = ""
    locale_dir: Path | None = None
    skill_names: dict[str, Any] = field(default_factory=dict)
    skill_flavors: dict[str, Any] = field(default_factory=dict)
    illust_dir: Path | None = None
    sd_dir: Path | None = None
    spine_dir: Path | None = None
    fx_dir: Path | None = None
    voice_dir: Path | None = None
    spine_targets: dict[str, str] = field(default_factory=dict)
    fx_shared_bundle_patches: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class BundlePlan:
    """单个 bundle 的合并修补计划。"""

    key: BundleKey
    bundle: BundleInfo
    sources: list[str] = field(default_factory=list)
    illusts: dict[str, Path] = field(default_factory=dict)
    spine_textures: dict[str, Path] = field(default_factory=dict)
    sd_frames: dict[str, Path] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        """是否没有任何可应用修改。"""
        return not (self.illusts or self.spine_textures or self.sd_frames)


@dataclass
class PlanIssue:
    """计划阶段发现的问题。"""

    level: ConflictLevel
    code: str
    message: str
    target: str = ""
    mods: list[str] = field(default_factory=list)


@dataclass
class LoadPlan:
    """一次 pack 路线的完整执行计划。"""

    selected: list[SkinManifest] = field(default_factory=list)
    bundles: dict[BundleKey, BundlePlan] = field(default_factory=dict)
    issues: list[PlanIssue] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        """是否存在阻止执行的问题。"""
        return any(item.level == ConflictLevel.ERROR for item in self.issues)
