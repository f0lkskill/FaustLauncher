"""【已废弃】从本机当前版本的 dump.cs 与 GameAssembly.dll 静态解析 PacketId。

运行期不再使用本模块：官方玩法的 ``LoadUserDataAll`` packetId 改为从服务器
固定记录获取（见 :mod:`packet_ids`）。本文件仅供游戏版本更新时重新生成
服务器 ``data/protocol_packet_ids.json`` 的开发工具使用。

只做离线读取：解析 ReqPacket_*/ResPacket_* 的 get_PacketId 地址，再对混淆函数做
小型指令求值。不启动游戏，不联网，结果按当前构建有效。
"""
from __future__ import annotations

import re
import struct
import sys
import threading
from pathlib import Path

from capstone import CS_ARCH_X86, CS_MODE_64, Cs

_MASK64 = (1 << 64) - 1


class PacketIdError(RuntimeError):
    """解析失败；消息只说明原因，不含凭据。"""


class _PEImage:
    def __init__(self, path: Path):
        self.data = path.read_bytes()
        pe = struct.unpack_from("<I", self.data, 0x3C)[0]
        if self.data[pe:pe + 4] != b"PE\0\0":
            raise PacketIdError("game_assembly_not_pe")
        sections = struct.unpack_from("<H", self.data, pe + 6)[0]
        opt_size = struct.unpack_from("<H", self.data, pe + 20)[0]
        opt = pe + 24
        if struct.unpack_from("<H", self.data, opt)[0] != 0x20B:
            raise PacketIdError("game_assembly_not_pe32plus")
        self.image_base = struct.unpack_from("<Q", self.data, opt + 24)[0]
        self.sections = []
        offset = opt + opt_size
        for index in range(sections):
            vsize, vaddr, rsize, raddr = struct.unpack_from("<IIII", self.data, offset + index * 40 + 8)
            self.sections.append((vaddr, max(vsize, rsize), raddr, rsize))

    def read_rva(self, rva: int, size: int) -> bytes:
        for vaddr, span, raddr, rsize in self.sections:
            if vaddr <= rva < vaddr + span:
                delta = rva - vaddr
                if delta + size > rsize:
                    break
                start = raddr + delta
                return self.data[start:start + size]
        raise PacketIdError("rva_not_mapped")

    def double_at(self, rva: int) -> float:
        return struct.unpack("<d", self.read_rva(rva, 8))[0]


def parse_dump_addresses(dump_path: Path) -> dict[str, dict[str, int]]:
    """返回 {"req": {类名: VA}, "res": {类名: VA}}。"""
    result: dict[str, dict[str, int]] = {"req": {}, "res": {}}
    current = None
    pending = None
    with open(dump_path, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = re.match(r"public class (ReqPacket|ResPacket)_([A-Za-z0-9_]+)", line)
            if match:
                current = ("req" if match.group(1) == "ReqPacket" else "res", match.group(2))
                pending = None
                continue
            match = re.search(r" Offset: 0x[0-9A-F]+ VA: 0x([0-9A-F]+)", line)
            if match:
                pending = int(match.group(1), 16)
                continue
            if pending is not None and current is not None and "get_PacketId()" in line:
                kind, name = current
                result[kind].setdefault(name, pending)
                pending = None
    return result


def _parse_imm(text: str) -> int:
    match = re.search(r"(0x[0-9a-fA-F]+|\d+)$", text.strip())
    if not match:
        raise PacketIdError("missing_immediate")
    return int(match.group(1), 0)


def _rip_target(ins) -> int:
    match = re.search(r"rip ([+-]) (0x[0-9a-f]+)", ins.op_str)
    if not match:
        raise PacketIdError("missing_rip_target")
    delta = int(match.group(2), 16)
    return ins.address + ins.size + (delta if match.group(1) == "+" else -delta)


def evaluate_packet_id(pe: _PEImage, va: int) -> int:
    """反汇编并求值一个 get_PacketId 方法。未识别的形态直接失败。"""
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    code = pe.read_rva(va - pe.image_base, 0x120)
    base = exponent = None
    registers: dict[str, int] = {}
    after_cvtt = False
    negative_abs = False
    saw_pow_call = False
    immediate_form = None
    for ins in md.disasm(code, va):
        mnemonic, ops = ins.mnemonic, ins.op_str
        if mnemonic == "ret":
            break
        if mnemonic == "movsd":
            target = _rip_target(ins)
            value = pe.double_at(target - pe.image_base)
            if ops.startswith("xmm0"):
                base = value
            elif ops.startswith("xmm1"):
                exponent = value
            continue
        if mnemonic == "movaps":
            match = re.match(r"xmm([01]), xmm([01])$", ops.strip())
            if match:
                value = base if match.group(2) == "0" else exponent
                if match.group(1) == "0":
                    base = value
                else:
                    exponent = value
            continue
        if mnemonic == "call":
            if base is not None or exponent is not None:
                saw_pow_call = True
            continue
        if mnemonic == "cvttsd2si":
            if base is None or exponent is None:
                raise PacketIdError("incomplete_pow_operands")
            try:
                value = int(base ** exponent)
            except (ValueError, OverflowError):
                value = int(abs(base) ** exponent) if exponent == int(exponent) else 0
            dest = ops.split(",", 1)[0].strip()
            registers = {dest: value & _MASK64}
            after_cvtt = True
            continue
        if not after_cvtt:
            # 立即数形态：没有 pow 调用，直接 mov eax/rax, imm。
            if mnemonic == "mov" and re.match(r"(eax|rax), (0x[0-9a-fA-F]+|\d+)$", ops.strip()):
                immediate_form = _parse_imm(ops.split(",")[1])
            continue
        if mnemonic == "mov":
            dst, src = [part.strip() for part in ops.split(",", 1)]
            if src in registers:
                registers[dst] = registers[src]
            elif re.match(r"^(0x[0-9a-fA-F]+|\d+)$", src):
                registers[dst] = int(src, 0) & _MASK64
            continue
        if mnemonic == "imul":
            dst, src, imm = [part.strip() for part in ops.split(",", 2)]
            value = registers.get(src, 0)
            registers[dst] = (value * _parse_imm(imm)) & _MASK64
            continue
        if mnemonic in ("add", "sub", "xor", "or", "and"):
            dst, src = [part.strip() for part in ops.split(",", 1)]
            left = registers.get(dst, 0)
            right = registers[src] if src in registers else _parse_imm(src)
            if mnemonic == "add":
                value = left + right
            elif mnemonic == "sub":
                value = left - right
            elif mnemonic == "xor":
                value = left ^ right
            elif mnemonic == "or":
                value = left | right
            else:
                value = left & right
            registers[dst] = value & _MASK64
            continue
        if mnemonic == "shl":
            dst, imm = [part.strip() for part in ops.split(",", 1)]
            registers[dst] = (registers.get(dst, 0) << _parse_imm(imm)) & _MASK64
            continue
        if mnemonic == "lea":
            dst, expr = [part.strip() for part in ops.split(",", 1)]
            inner = expr.strip("[]")
            value = 0
            for term in re.split(r"\s+([+-])\s+", inner):
                term = term.strip()
                if not term or term == "+":
                    continue
                if term == "-":
                    sign = -1
                    continue
                sign = -1 if term.startswith("-") else 1
                term = term.lstrip("+-").strip()
                if "*" in term:
                    reg, scale = term.split("*", 1)
                    value += sign * registers.get(reg.strip(), 0) * _parse_imm(scale)
                elif term in registers:
                    value += sign * registers[term]
                else:
                    value += sign * _parse_imm(term)
            registers[dst] = value & _MASK64
            continue
        if mnemonic == "neg":
            dst = ops.strip()
            registers[dst] = (-registers.get(dst, 0)) & _MASK64
            continue
        if mnemonic in ("cmovs", "cmovns"):
            if mnemonic == "cmovs":
                dst, src = [part.strip() for part in ops.split(",", 1)]
                registers[dst] = registers.get(src, registers.get(dst, 0))
            negative_abs = True
            continue
        if mnemonic in ("cmp", "test", "nop", "lock or", "push", "pop", "endbr64"):
            continue
        if mnemonic.startswith("j"):
            continue
        if "rsp" in ops:
            continue
        raise PacketIdError(f"unhandled_instruction:{mnemonic}")

    if immediate_form is not None and not saw_pow_call:
        result = immediate_form
    elif after_cvtt:
        result = registers.get("rax", 0)
    else:
        raise PacketIdError("no_result")
    if negative_abs or not after_cvtt:
        result = abs(result)
    # 混淆方法返回 C# long；按 64 位有符号解释。
    if result >= 1 << 63:
        result -= 1 << 64
    return abs(result)


def resolve_packet_ids(dump_path: Path, game_assembly: Path, names=None) -> dict[str, dict[str, int]]:
    addresses = parse_dump_addresses(dump_path)
    pe = _PEImage(game_assembly)
    wanted = names if names is not None else set(addresses["req"]) | set(addresses["res"])
    result: dict[str, dict[str, int]] = {}
    for name in sorted(wanted):
        entry = {}
        for kind in ("req", "res"):
            va = addresses[kind].get(name)
            if va is not None:
                entry[kind] = evaluate_packet_id(pe, va)
        result[name] = entry
    return result


def _dump_search_roots() -> list[Path]:
    """可能存放 ``cache/hook/dump`` 的根目录。

    源码运行时是项目根；打包运行时会话目录在 ``_internal`` 里，找不到 dump，
    所以还要看 exe 所在目录及其上级（开发构建产物位于项目的 cache/artifacts 下）。
    """
    roots = [Path(__file__).resolve().parents[3]]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        roots.append(exe_dir)
        roots.extend(list(exe_dir.parents)[:3])
    return roots


def find_dump_cs():
    """返回 cache/hook/dump 下最新的转储 dump.cs；找不到返回 None。"""
    candidates = []
    seen = set()
    for root in _dump_search_roots():
        dump_root = root / "cache" / "hook" / "dump"
        try:
            key = str(dump_root.resolve()).lower()
        except OSError:
            key = str(dump_root).lower()
        if key in seen or not dump_root.is_dir():
            continue
        seen.add(key)
        candidates.extend(dump_root.glob("*/out/dump.cs"))
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def find_game_assembly():
    try:
        from functions.base.steam.steam_locator import find_steam_game_path
    except Exception:
        return None
    game_dir = find_steam_game_path()
    if not game_dir:
        return None
    path = Path(game_dir) / "GameAssembly.dll"
    return path if path.is_file() else None


_resolve_lock = threading.Lock()
_resolve_cache: dict = {}


def _file_key(path):
    """用路径、修改时间与大小描述文件版本；文件变化时缓存自动失效。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def resolve_current_packet_ids(names):
    dump_path = find_dump_cs()
    assembly = find_game_assembly()
    if dump_path is None or assembly is None:
        raise PacketIdError("dump_or_game_assembly_missing")
    # dump.cs 与 GameAssembly.dll 很大，同一版本内复用解析结果。
    key = (_file_key(dump_path), _file_key(assembly), tuple(sorted(names)))
    with _resolve_lock:
        cached = _resolve_cache.get(key)
    if cached is not None:
        return {name: dict(entry) for name, entry in cached.items()}
    values = resolve_packet_ids(dump_path, assembly, names)
    with _resolve_lock:
        if len(_resolve_cache) >= 8:
            _resolve_cache.clear()
        _resolve_cache[key] = {name: dict(entry) for name, entry in values.items()}
    return values


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dump")
    parser.add_argument("--dll")
    parser.add_argument("--ops", nargs="*")
    args = parser.parse_args()
    dump_path = Path(args.dump) if args.dump else find_dump_cs()
    dll_path = Path(args.dll) if args.dll else find_game_assembly()
    try:
        if dump_path is None or dll_path is None:
            raise PacketIdError("dump_or_game_assembly_missing")
        values = resolve_packet_ids(dump_path, dll_path, args.ops)
    except PacketIdError as exc:
        raise SystemExit(str(exc)) from None
    print(json.dumps(values, ensure_ascii=True, indent=2))
