"""钩子偏移索引：加载、指纹比对与云端发布数据结构。

云端偏移量更新策略已废弃：``pull_cloud`` / ``push_cloud`` /
``refresh_local_from_cloud`` 及 ``get_index(allow_cloud=True)`` 仅为手动工具与
旧调用兼容保留，启动器客户端不再主动从云端拉取或刷新偏移索引。
"""


from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field

from . import paths as paths_mod
from . import targets as targets_mod

SCHEMA = 1
DEFAULT_NOTE_KEY = "FaustLauncher.hook_index"
CONFIG_NOTE_ID = "hook_index"
MAX_PUBLISH_METHODS = 1500
MAX_PUBLISH_FIELDS = 800
NOTE_BUDGET_BYTES = 48_000
_SYMBOL_BUDGET_STEPS = ((MAX_PUBLISH_METHODS, MAX_PUBLISH_FIELDS),
                        (300, 200), (120, 80), (40, 30), (0, 0))

def _note_address() -> str:
    """云端配置里 ``hook_index`` 的原始地址（可能带 ``note/`` 等路由前缀）。"""
    try:
        from functions.base.config.web_config import get_webnote
        address, _pwd = get_webnote(CONFIG_NOTE_ID)
        if address:
            return str(address)
    except Exception:
        pass
    return DEFAULT_NOTE_KEY

def note_key() -> str:
    """笔记纯名称（用于展示、日志与写回，不含 ``data/`` / ``note/`` 前缀）。"""
    try:
        from functions.base.config.web_config import split_note_address
        _route, name = split_note_address(_note_address())
        if name:
            return name
    except Exception:
        pass
    return DEFAULT_NOTE_KEY

@dataclass
class HookIndex:

    """钩子索引。"""
    schema: int = SCHEMA
    kind: str = DEFAULT_NOTE_KEY
    generated_at: str = ""
    game: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    dumper: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    targets: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    symbols: dict = field(default_factory=dict)
    cheat_damage: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self, compact: bool = False, caps: tuple[int, int] | None = None) -> dict:
        """todict相关处理。"""
        payload = {
            "schema": self.schema,
            "kind": self.kind,
            "generated_at": self.generated_at,
            "game": self.game,
            "metadata": self.metadata,
            "dumper": self.dumper,
            "cheat_damage": self.cheat_damage,
            "hooks": self.hooks,
            "targets": self.targets,
            "fields": self.fields,
            "symbols": (_compact_symbols(self.symbols, self.hooks, caps)
                        if compact else self.symbols),
            "warnings": self.warnings,
        }
        return payload

    def to_json(self, compact: bool = False, indent: int = 1) -> str:
        """tojson相关处理。"""
        return json.dumps(self.to_dict(compact=compact), ensure_ascii=False, indent=indent)

    def to_publish_dict(self, budget: int = NOTE_BUDGET_BYTES) -> dict:
        """topublishdict相关处理。"""
        payload = None
        for caps in _SYMBOL_BUDGET_STEPS:
            payload = self.to_dict(compact=True, caps=caps)
            size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if size <= budget:
                return payload
        return payload if payload is not None else self.to_dict(compact=True)

    def to_publish_json(self, budget: int = NOTE_BUDGET_BYTES, indent: int = 1) -> str:
        """topublishjson相关处理。"""
        return json.dumps(self.to_publish_dict(budget), ensure_ascii=False, indent=indent)

    @staticmethod
    def from_json(text: str) -> "HookIndex | None":
        """fromjson相关处理。"""
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or "hooks" not in data and "targets" not in data:
            if not isinstance(data, dict):
                return None
        return HookIndex(
            schema=int(data.get("schema") or SCHEMA),
            kind=str(data.get("kind") or DEFAULT_NOTE_KEY),
            generated_at=str(data.get("generated_at") or ""),
            game=dict(data.get("game") or {}),
            metadata=dict(data.get("metadata") or {}),
            dumper=dict(data.get("dumper") or {}),
            hooks=dict(data.get("hooks") or {}),
            targets=dict(data.get("targets") or {}),
            fields=dict(data.get("fields") or {}),
            symbols=dict(data.get("symbols") or {}),
            cheat_damage=dict(data.get("cheat_damage") or {}),
            warnings=list(data.get("warnings") or []),
        )

    def fingerprint(self) -> tuple:
        """fingerprint相关处理。"""
        return (int(self.game.get("gameassembly_size") or 0),
                str(self.game.get("gameassembly_sha256") or "").upper())

    def matches(self, size: int, sha256: str) -> bool:
        """matches相关处理。"""
        return self.fingerprint() == (int(size), str(sha256).upper())

    def target(self, key: str) -> dict:
        """目标相关处理。"""
        return dict(self.targets.get(key) or {})

    def hook(self, key: str) -> dict:
        """钩子相关处理。"""
        return dict(self.hooks.get(key) or {})

    def field_offset(self, key: str, default: int = 0) -> int:
        """字段偏移相关处理。"""
        item = self.fields.get(key) or {}
        try:
            return int(item.get("offset"))
        except (TypeError, ValueError):
            return int(default)

    def symbol_offset(self, name: str) -> int | None:
        """符号偏移相关处理。"""
        fields = self.symbols.get("fields") or {}
        for candidate in _name_variants(name):
            value = fields.get(candidate)
            if isinstance(value, int):
                return value
            if isinstance(value, dict) and "offset" in value:
                return int(value["offset"])
        return None

    def symbol_rva(self, name: str) -> int | None:
        """符号rva相关处理。"""
        methods = self.symbols.get("methods") or {}
        for candidate in _name_variants(name):
            value = methods.get(candidate)
            if isinstance(value, int):
                return value
            if isinstance(value, dict) and "rva" in value:
                return int(value["rva"])
        return None

    def describe(self) -> str:
        """describe相关处理。"""
        size, sha = self.fingerprint()
        game = self.game or {}
        version_bits = " ".join(bit for bit in (
            f"版本={game.get('game_version')}" if game.get("game_version") else "",
            f"build={game.get('game_build_id')}" if game.get("game_build_id") else "",
            f"更新于={game.get('game_updated_at')}" if game.get("game_updated_at") else "",
            f"DLL编译于={game.get('dll_build_time')}" if game.get("dll_build_time") else "",
        ) if bit)
        lines = [
            f"索引: {self.kind} schema={self.schema} 生成于 {self.generated_at}",
            f"游戏: size={size} sha256={sha[:16] or '(空)'}",
            f"版本: {version_bits or '(未记录)'}",
            f"元数据: {self.metadata.get('source', '?')} version={self.metadata.get('version', '?')}",
            f"钩子 {len(self.hooks)} 个: " + ", ".join(
                f"{k}(0x{int(v.get('rva') or 0):X})" for k, v in list(self.hooks.items())[:6]),
            f"数据链 {len(self.targets)} 条: " + ", ".join(self.targets.keys()),
            f"符号: {len(self.symbols.get('methods') or {})} 方法 / "
            f"{len(self.symbols.get('fields') or {})} 字段",
        ]
        if self.warnings:
            lines.append("警告: " + "；".join(self.warnings[:4]))
        return "\n".join(lines)

    def render_c_header(self, prefix: str = "LIMBUS_") -> str:
        """渲染cheader。"""
        return render_c_header(self, prefix=prefix)

def _name_variants(name: str) -> list[str]:
    """内部名称variants相关处理。"""
    raw = str(name or "").strip()
    out = [raw, raw.replace("$$", "::"), raw.replace("::", "$$")]
    if "." in raw:
        out.append(raw.split(".")[-1])
    seen = []
    for item in out:
        if item and item not in seen:
            seen.append(item)
    return seen

def _compact_symbols(symbols: dict, hooks: dict,
                     caps: tuple[int, int] | None = None) -> dict:
    """内部compact符号相关处理。"""
    max_methods, max_fields = caps or (MAX_PUBLISH_METHODS, MAX_PUBLISH_FIELDS)
    methods = dict(symbols.get("methods") or {})
    fields = dict(symbols.get("fields") or {})
    if not max_methods and not max_fields:
        return {}
    wanted = set()
    for item in (hooks or {}).values():
        symbol = str(item.get("symbol") or "")
        if symbol:
            wanted.add(symbol)
            wanted.add(symbol.replace("::", "$$"))
    ordered = sorted(methods.items(), key=lambda kv: 0 if kv[0] in wanted else 1)
    trimmed_methods = {}
    for key, value in ordered[:max_methods]:
        trimmed_methods[key] = int(value.get("rva") or 0) if isinstance(value, dict) else int(value)
    trimmed_fields = {}
    for key, value in list(fields.items())[:max_fields]:
        trimmed_fields[key] = int(value.get("offset") or 0) if isinstance(value, dict) else int(value)
    return {"methods": trimmed_methods, "fields": trimmed_fields}

def marker_path() -> str:
    """marker路径相关处理。"""
    return paths_mod.cache_path("published.json")

def payload_hash(payload: str) -> str:
    """载荷hash相关处理。"""
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()

def load_marker() -> dict:
    """加载marker。"""
    try:
        with open(marker_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def mark_published(index: HookIndex) -> None:
    """markpublished相关处理。"""
    size, sha256 = index.fingerprint()
    data = {"size": size, "sha256": sha256,
            "payload_sha1": payload_hash(index.to_publish_json()),
            "at": paths_mod.now_iso()}
    path = marker_path()
    try:
        paths_mod.ensure_cache_dir(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass

def already_published(index: HookIndex) -> bool:
    """alreadypublished相关处理。"""
    marker = load_marker()
    size, sha256 = index.fingerprint()
    return (int(marker.get("size") or 0) == size
            and str(marker.get("sha256") or "").upper() == sha256
            and marker.get("payload_sha1") == payload_hash(index.to_publish_json()))

def save_local(index: HookIndex, path: str = "") -> str:
    """保存local。"""
    path = path or paths_mod.local_index_path()
    paths_mod.ensure_cache_dir(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(index.to_json(compact=False))
    return path

def load_local(path: str = "") -> HookIndex | None:
    """加载local。"""
    path = path or paths_mod.local_index_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return HookIndex.from_json(fh.read())
    except (OSError, ValueError):
        return None

def pull_cloud(allow_refresh: bool = False, on_log=None) -> HookIndex | None:
    """已废弃：从云端笔记拉取偏移索引（云端偏移量更新策略已停止）。

    仅保留给手动工具或旧调用显式使用；启动器客户端不得再调用。
    """
    log = on_log or (lambda _m: None)
    try:
        from functions.webFunc.Webnote import Note
    except Exception as exc:  # noqa: BLE001
        log(f"[hook_index] 云端笔记模块不可用: {exc}")
        return None
    key = note_key()
    note = Note(CONFIG_NOTE_ID, _note_address())
    try:
        note.fetch_note_info(allow_refresh=allow_refresh)
    except Exception as exc:  # noqa: BLE001
        log(f"[hook_index] 读取云端笔记失败: {exc}")
        return None
    text = (note.note_content or "").strip()
    if not text:
        log(f"[hook_index] 云端笔记 {key} 为空（首次使用属正常）")
        return None
    index = HookIndex.from_json(text)
    if index is None:
        log(f"[hook_index] 云端笔记 {key} 不是合法 JSON")
        return None
    log(f"[hook_index] 已从云端读取 {key}（{len(text)} 字节）")
    return index

def push_cloud(index: HookIndex, on_log=None) -> dict:
    """已废弃：把偏移索引写回云端笔记（云端偏移量更新策略已停止）。

    仅保留给手动发布或旧调用显式使用；启动器客户端不再自动上传。
    """
    log = on_log or (lambda _m: None)
    try:
        from functions.webFunc.Webnote import Note
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"云端笔记模块不可用: {exc}"}
    payload = index.to_publish_json()
    if len(payload.encode("utf-8")) > NOTE_BUDGET_BYTES:
        log(f"[hook_index] 发布体积 {len(payload)} 字节仍偏大（预算 {NOTE_BUDGET_BYTES}），"
            f"笔记服务可能以 413 拒绝")
    key = note_key()
    note = Note(CONFIG_NOTE_ID, _note_address())
    try:
        result = note.update_note_content(payload)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    ok = int(result.get("status") or 0) == 1
    if ok:
        mark_published(index)
    log(f"[hook_index] 写回云端 {key}: {'成功' if ok else '失败 ' + str(result.get('error'))}"
        f"（{len(payload)} 字节, {result.get('method')}）")
    return {"ok": ok, "error": result.get("error"), "bytes": len(payload), "key": key}

def refresh_local_from_cloud(allow_refresh: bool = True, on_log=None) -> HookIndex | None:
    """已废弃：从云端刷新本地偏移索引缓存（云端偏移量更新策略已停止）。

    仅保留给手动工具或旧调用显式使用；客户端预检与成就监测已不再调用。
    """
    index = pull_cloud(allow_refresh=allow_refresh, on_log=on_log)
    if index is not None:
        save_local(index, paths_mod.cloud_index_path())
        if not os.path.isfile(paths_mod.local_index_path()):
            save_local(index)
    return index

_MEMO: HookIndex | None = None
_MEMO_SOURCE = ""

def use_index(index: HookIndex | None, source: str = "") -> None:
    """use索引相关处理。"""
    global _MEMO, _MEMO_SOURCE
    _MEMO = index
    _MEMO_SOURCE = source

def clear_memo() -> None:
    """清空memo。"""
    global _MEMO, _MEMO_SOURCE
    _MEMO = None
    _MEMO_SOURCE = ""

def get_index(allow_cloud: bool = False, allow_refresh: bool = False,
              on_log=None) -> tuple[HookIndex | None, str]:
    """获取索引（优先进程内记忆与本地缓存）。

    ``allow_cloud`` / ``allow_refresh`` 对应的云端获取策略已废弃：仅为兼容旧调用
    保留，启动器客户端应保持默认值，不得依赖云端拉取来更新偏移。
    """
    global _MEMO, _MEMO_SOURCE
    if _MEMO is not None:
        return _MEMO, _MEMO_SOURCE
    local = load_local()
    if local is None:
        local = load_local(paths_mod.cloud_index_path())
        if local is not None:
            _MEMO, _MEMO_SOURCE = local, "cloud-cache"
            return _MEMO, _MEMO_SOURCE
    if local is not None:
        _MEMO, _MEMO_SOURCE = local, "cache"
        return _MEMO, _MEMO_SOURCE
    if allow_cloud:
        cloud = pull_cloud(allow_refresh=allow_refresh, on_log=on_log)
        if cloud is not None:
            save_local(cloud)
            _MEMO, _MEMO_SOURCE = cloud, "cloud"
            return _MEMO, _MEMO_SOURCE
    return None, ""

def get_target_chain(key: str, on_log=None) -> tuple[dict, str]:
    """获取目标链。"""
    index, source = get_index()
    if index is not None:
        item = index.target(key)
        if item.get("base_offset") is not None and item.get("offsets"):
            return item, source or "index"
    default = next((t for t in targets_mod.CHAIN_TARGETS if t.key == key), None)
    if default is None:
        return {}, ""
    return default.as_dict(), "builtin"

def default_index(launcher_version: str = "") -> HookIndex:
    """default索引相关处理。"""
    index = HookIndex(generated_at=paths_mod.now_iso(),
                      game={"launcher_version": launcher_version},
                      metadata={"source": "builtin"})
    for chain in targets_mod.CHAIN_TARGETS:
        index.targets[chain.key] = chain.as_dict(source="builtin")
    return index

def render_c_header(index: HookIndex, prefix: str = "LIMBUS_") -> str:
    """渲染cheader。"""
    lines = [
        "/* 由 FaustLauncher functions/hook 自动生成，请勿手改。",
        f" * 生成时间: {index.generated_at}",
        f" * 游戏指纹: size={index.game.get('gameassembly_size')} "
        f"sha256={str(index.game.get('gameassembly_sha256') or '')[:32]}...",
        " */",
        "#ifndef FAUST_HOOK_INDEX_H",
        "#define FAUST_HOOK_INDEX_H",
        "",
        "#include <stddef.h>",
        "#include <stdint.h>",
        "",
        f"#define {prefix}GA_SHA256        \"{index.game.get('gameassembly_sha256', '')}\"",
        f"#define {prefix}GA_SIZE          {int(index.game.get('gameassembly_size') or 0)}ULL",
        f"#define {prefix}METADATA_VERSION {int(index.metadata.get('version') or 0)}",
        "",
    ]
    for key, item in index.hooks.items():
        macro = f"{prefix}{key.upper()}"
        rva = int(item.get("rva") or 0)
        lines += [
            f"/* {item.get('description', '')} */",
            f"/* symbol: {item.get('symbol', '')} */",
            f"#define {macro}_RVA      {rva}ULL",
            f"#define {macro}_RVA_HEX  0x{rva:X}ULL",
        ]
        prologue = item.get("prologue") or ""
        if prologue:
            values = ", ".join(f"0x{byte:02X}" for byte in bytes.fromhex(prologue.replace(" ", "")))
            lines.append(f"static const unsigned char {macro}_PROLOGUE[16] = {{ {values} }};")
        lines.append("")
    for key, item in index.targets.items():
        macro = f"{prefix}{key.upper()}"
        offsets = ", ".join(f"0x{int(off):X}" for off in (item.get("offsets") or []))
        lines += [
            f"/* 数据链: {item.get('description', '')} */",
            f"#define {macro}_BASE_OFFSET  0x{int(item.get('base_offset') or 0):X}ULL",
            f"#define {macro}_OFFSETS      {{ {offsets} }}",
            f"#define {macro}_OFFSET_COUNT {len(item.get('offsets') or [])}",
            "",
        ]
    lines.append("#endif /* FAUST_HOOK_INDEX_H */")
    return "\n".join(lines)
