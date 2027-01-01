from __future__ import annotations

import ctypes
import hashlib
import math
import os
import re
import struct
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from .sd_frame_builder import SD_EXPANSION_PAD  # noqa: F401 - keeps package relative graph clean
from ..models import ProjectConfig

# Verified bit-exact against official Limbus Company fmodstudio.dll 2.2.26 (max_diff == 0)
FADPCM_COEFS: tuple[tuple[int, int], ...] = (
    (0, 0),
    (60, 0),
    (122, -60),
    (115, -52),
    (98, -55),
)

FMOD_FREQ_TABLE = {
    1: 8000,
    2: 11000,
    3: 11025,
    4: 16000,
    5: 22050,
    6: 24000,
    7: 32000,
    8: 44100,
    9: 48000,
}

SUPPORTED_FMOD_RATES = set(FMOD_FREQ_TABLE.values())
FMOD_VERSION_DEFAULT = 0x0002021A  # 2.02.26
PEAK_CEILING_PCM16 = 30920  # -0.5 dBFS headroom against FADPCM clipping distortion
MIN_VERIFY_SNR_DB = 18.0
SHARED_SLICE_GAP_MS = 150.0
INST_START_OFFSET_BYTE = 114
INST_MIN_SIZE = 118

_BANK_EVENT_PATH_CACHE: dict[tuple[str, int, int], dict[bytes, str]] = {}


class _FMOD_GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _FMOD_CREATESOUNDEXINFO(ctypes.Structure):
    _fields_ = [
        ("cbsize", ctypes.c_int), ("length", ctypes.c_uint), ("fileoffset", ctypes.c_uint),
        ("numchannels", ctypes.c_int), ("defaultfrequency", ctypes.c_int), ("format", ctypes.c_int),
        ("decodebuffersize", ctypes.c_uint), ("initialsubsound", ctypes.c_int), ("numsubsounds", ctypes.c_int),
        ("inclusionlist", ctypes.c_void_p), ("inclusionlistnum", ctypes.c_int),
        ("pcmreadcallback", ctypes.c_void_p), ("pcmsetposcallback", ctypes.c_void_p), ("nonblockcallback", ctypes.c_void_p),
        ("dlsname", ctypes.c_char_p), ("encryptionkey", ctypes.c_char_p), ("maxpolyphony", ctypes.c_int),
        ("userdata", ctypes.c_void_p), ("suggestedsoundtype", ctypes.c_int),
        ("fileuseropen", ctypes.c_void_p), ("fileuserclose", ctypes.c_void_p), ("fileuserread", ctypes.c_void_p),
        ("fileuserseek", ctypes.c_void_p), ("fileuserasyncread", ctypes.c_void_p), ("fileuserasynccancel", ctypes.c_void_p),
        ("fileuserdata", ctypes.c_void_p), ("filebuffersize", ctypes.c_int), ("channelorder", ctypes.c_int),
        ("initialsoundgroup", ctypes.c_void_p), ("initialseekposition", ctypes.c_uint), ("initialseekpostype", ctypes.c_int),
        ("ignoresetfilesystem", ctypes.c_int), ("audioqueuepolicy", ctypes.c_uint), ("minmidigranularity", ctypes.c_uint),
        ("nonblockthreadid", ctypes.c_int), ("fsbguid", ctypes.c_void_p),
    ]


def load_wav_pcm16_mono(path: Path) -> tuple[list[int], int]:
    """Read 16-bit PCM WAV (mono or stereo downmixed to mono)."""
    with wave.open(str(path), "rb") as wf:
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        nf = wf.getnframes()
        raw = wf.readframes(nf)
    if sw != 2:
        raise ValueError(f"Unsupported WAV sample width ({sw * 8}-bit, expected 16-bit PCM): {path}")
    vals = struct.unpack(f"<{len(raw) // 2}h", raw)
    if nch == 1:
        samples = list(vals)
    elif nch == 2:
        samples = [(vals[i] + vals[i + 1]) // 2 for i in range(0, len(vals), 2)]
    else:
        raise ValueError(f"Unsupported channel count ({nch}): {path}")
    return samples, sr


def _resample_linear(samples: list[int], src_sr: int, dst_sr: int) -> list[int]:
    if src_sr == dst_sr or not samples:
        return samples
    n_src = len(samples)
    n_dst = max(1, int(round(n_src * (dst_sr / src_sr))))
    if n_dst == 1:
        return [samples[0]]
    out = [0] * n_dst
    ratio = (n_src - 1) / (n_dst - 1) if n_dst > 1 else 0.0
    for i in range(n_dst):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = samples[idx]
        s1 = samples[idx + 1] if idx + 1 < n_src else s0
        val = int(round(s0 + (s1 - s0) * frac))
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        out[i] = val
    return out


def preprocess_pcm16_mono(samples: list[int], sr: int) -> tuple[list[int], int, list[str]]:
    """
    Anti-pop / anti-clipping preprocessor for replacement voice WAVs:
    1. Normalize unsupported sample rates (e.g. 96kHz/192kHz) cleanly to 48000 Hz.
    2. Remove DC offset to prevent start/end click pops.
    3. Apply soft peak ceiling (-0.5 dBFS) to prevent FADPCM predictor saturation pops.
    4. Apply 3ms linear fade-in / fade-out at boundaries.
    """
    notes: list[str] = []
    if not samples:
        return [0] * 256, (sr if sr in SUPPORTED_FMOD_RATES else 48000), ["empty_audio"]

    work = list(samples)
    out_sr = sr
    if sr not in SUPPORTED_FMOD_RATES:
        target_sr = 48000 if sr > 48000 else 44100
        work = _resample_linear(work, sr, target_sr)
        out_sr = target_sr
        notes.append(f"resampled:{sr}->{target_sr}")

    # 1. DC offset removal
    mean_val = sum(work) / len(work)
    if abs(mean_val) >= 8.0:
        shift = int(round(mean_val))
        work = [max(-32768, min(32767, s - shift)) for s in work]
        notes.append(f"dc_removed:{shift}")

    # 2. Peak ceiling normalization (-0.5 dBFS headroom)
    peak_abs = max(abs(s) for s in work)
    if peak_abs > PEAK_CEILING_PCM16:
        gain = PEAK_CEILING_PCM16 / float(peak_abs)
        work = [int(round(s * gain)) for s in work]
        notes.append(f"peak_limited:{peak_abs}->{PEAK_CEILING_PCM16}")

    # 3. 3ms boundary micro-fade to eliminate zero-crossing pops
    fade_len = min(len(work) // 4, max(1, int(out_sr * 0.003)))
    if fade_len > 1:
        for i in range(fade_len):
            w = i / float(fade_len)
            work[i] = int(round(work[i] * w))
            work[-1 - i] = int(round(work[-1 - i] * w))

    return work, out_sr, notes


def encode_fadpcm_mono(samples: list[int]) -> tuple[bytes, int, float]:
    """Encode 16-bit signed mono PCM samples into FMOD FADPCM frames (140 B / 256 samples)."""
    orig_len = len(samples)
    peak = max((abs(s) for s in samples), default=0) / 32768.0
    pad = (-orig_len) % 256
    padded = samples + [0] * pad

    out = bytearray((len(padded) // 256) * 140)
    out_pos = 0
    hist1 = 0
    hist2 = 0
    coefs = FADPCM_COEFS
    pack_hdr = struct.Struct("<IIhh").pack_into
    pack_u32 = struct.Struct("<I").pack_into

    for f_off in range(0, len(padded), 256):
        frame_h1 = hist1
        frame_h2 = hist2
        coefs_u32 = 0
        shifts_u32 = 0
        cur_h1 = frame_h1
        cur_h2 = frame_h2
        body_base = out_pos + 12

        for sb in range(8):
            sub = padded[f_off + sb * 32 : f_off + (sb + 1) * 32]
            best_err = 1 << 62
            best_c = 0
            best_sh = 0
            best_nibs = [0] * 32
            best_h1 = cur_h1
            best_h2 = cur_h2

            for ci, (c1, c2) in enumerate(coefs):
                th1 = cur_h1
                th2 = cur_h2
                mres = 0
                for t in sub:
                    r = t - ((th1 * c1 + th2 * c2) >> 6)
                    if r < 0:
                        r = -r
                    if r > mres:
                        mres = r
                    th2 = th1
                    th1 = t

                if mres <= 7:
                    sh0 = 0
                else:
                    sh0 = int(math.ceil(math.log2(mres / 7.0)))
                    if sh0 > 15:
                        sh0 = 15
                sh_lo = sh0 - 2 if sh0 >= 2 else 0
                sh_hi = sh0 + 2 if sh0 <= 13 else 15

                for sh in range(sh_lo, sh_hi + 1):
                    half = (1 << sh) >> 1
                    s1 = cur_h1
                    s2 = cur_h2
                    err = 0
                    nibs = [0] * 32
                    for k, t in enumerate(sub):
                        pred = (s1 * c1 + s2 * c2) >> 6
                        diff = t - pred
                        if diff >= 0:
                            nib = (diff + half) >> sh
                        else:
                            nib = -((-diff + half) >> sh)
                        if nib > 7:
                            nib = 7
                        elif nib < -8:
                            nib = -8
                        val = (nib << sh) + pred
                        if val > 32767:
                            val = 32767
                        elif val < -32768:
                            val = -32768
                        d = t - val
                        err += d * d
                        if err >= best_err:
                            break
                        nibs[k] = nib & 0xF
                        s2 = s1
                        s1 = val
                    if err < best_err:
                        best_err = err
                        best_c = ci
                        best_sh = sh
                        best_nibs = nibs
                        best_h1 = s1
                        best_h2 = s2

            coefs_u32 |= (best_c & 0xF) << (sb * 4)
            shifts_u32 |= (best_sh & 0xF) << (sb * 4)
            sb_pos = body_base + sb * 16
            bn = best_nibs
            for w in range(4):
                w8 = w * 8
                word = (
                    bn[w8]
                    | (bn[w8 + 1] << 4)
                    | (bn[w8 + 2] << 8)
                    | (bn[w8 + 3] << 12)
                    | (bn[w8 + 4] << 16)
                    | (bn[w8 + 5] << 20)
                    | (bn[w8 + 6] << 24)
                    | (bn[w8 + 7] << 28)
                )
                pack_u32(out, sb_pos + w * 4, word)
            cur_h1 = best_h1
            cur_h2 = best_h2

        pack_hdr(out, out_pos, coefs_u32, shifts_u32, frame_h1, frame_h2)
        out_pos += 140
        hist1 = cur_h1
        hist2 = cur_h2

    return bytes(out), len(padded), peak


def decode_fadpcm_mono(raw: bytes, nsamp: int) -> list[int]:
    """Decode mono FMOD FADPCM frames (140 B / 256 samples) back to 16-bit signed PCM."""
    if not raw or nsamp <= 0:
        return []
    n_frames = len(raw) // 140
    out: list[int] = []
    coefs = FADPCM_COEFS
    unpack_hdr = struct.Struct("<IIhh").unpack_from
    unpack_u32 = struct.Struct("<I").unpack_from

    for f_idx in range(n_frames):
        base = f_idx * 140
        coefs_u32, shifts_u32, hist1, hist2 = unpack_hdr(raw, base)
        s1 = int(hist1)
        s2 = int(hist2)
        body = base + 12
        for sb in range(8):
            ci = (coefs_u32 >> (sb * 4)) & 0xF
            sh = (shifts_u32 >> (sb * 4)) & 0xF
            c1, c2 = coefs[ci] if ci < len(coefs) else (0, 0)
            sb_pos = body + sb * 16
            for w in range(4):
                word = unpack_u32(raw, sb_pos + w * 4)[0]
                for k in range(8):
                    nib = (word >> (k * 4)) & 0xF
                    if nib >= 8:
                        nib -= 16
                    pred = (s1 * c1 + s2 * c2) >> 6
                    val = (nib << sh) + pred
                    if val > 32767:
                        val = 32767
                    elif val < -32768:
                        val = -32768
                    out.append(val)
                    s2 = s1
                    s1 = val
                    if len(out) >= nsamp:
                        return out
    return out[:nsamp]


def _encode_wav_worker(args: tuple[str, str]) -> tuple[str, bytes, int, int, float, int, list[int], list[str]]:
    key, wav_path_str = args
    raw_samples, raw_sr = load_wav_pcm16_mono(Path(wav_path_str))
    clean_samples, sr, notes = preprocess_pcm16_mono(raw_samples, raw_sr)
    enc, enc_nsamp, peak = encode_fadpcm_mono(clean_samples)
    return key, enc, enc_nsamp, sr, peak, len(clean_samples), clean_samples, notes


def _encode_pcm_fadpcm_worker(args: tuple[int, list[int]]) -> tuple[int, bytes, int, float]:
    sub_idx, pcm = args
    enc, enc_nsamp, peak = encode_fadpcm_mono(pcm)
    return sub_idx, enc, enc_nsamp, peak


def _parse_timeline_boxes(mdata: bytes) -> dict[bytes, list[tuple[bytes, int, int]]]:
    """
    Parse FMOD Studio LIST(TLNS) -> LIST(TMLN) -> TLNB trigger boxes:
      timeline_guid (16B) -> [(inst_guid, start_ticks, len_ticks), ...]
    Handles real FMOD 2.02.26 banks (24-byte trigger boxes starting at TLNB[22]);
    returns empty dict for simplified synthetic banks without LIST(TMLN).
    """
    tl_boxes: dict[bytes, list[tuple[bytes, int, int]]] = {}
    for cid, _pos, _sz, body in _iter_riff_list_children(mdata, b"TLNS"):
        if cid != b"LIST" or body[:4] != b"TMLN":
            continue
        p = 4
        tlnb: bytes | None = None
        while p + 8 <= len(body):
            c2 = body[p : p + 4]
            s2 = struct.unpack_from("<I", body, p + 4)[0]
            if c2 == b"TLNB":
                tlnb = body[p + 8 : p + 8 + s2]
                break
            p += 8 + s2 + (s2 % 2)
        if not tlnb or len(tlnb) < 28:
            continue
        tlg = bytes(tlnb[0:16])
        n_boxes = max(0, (len(tlnb) - 22 - 6) // 24)
        boxes: list[tuple[bytes, int, int]] = []
        for bi in range(n_boxes):
            off = 22 + bi * 24
            if off + 24 <= len(tlnb):
                ig = bytes(tlnb[off : off + 16])
                st, ln = struct.unpack_from("<II", tlnb, off + 16)
                boxes.append((ig, int(st), int(ln)))
        if boxes:
            tl_boxes[tlg] = boxes
    return tl_boxes


def _iter_snd_chunks(data: bytes) -> list[tuple[int, int]]:
    """Return all top-level RIFF 'SND ' chunks as [(chunk_pos, chunk_size), ...]."""
    if data[:4] != b"RIFF" or data[8:12] != b"FEV ":
        return []
    pos = 12
    chunks: list[tuple[int, int]] = []
    n = len(data)
    while pos + 8 <= n:
        cid = data[pos : pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        if cid == b"SND ":
            chunks.append((pos, sz))
        pos += 8 + sz + (sz % 2)
    return chunks


def _find_fadpcm_snd_chunk(data: bytes) -> tuple[int, int, int, int] | None:
    """
    Locate the first SND chunk containing a named FADPCM (mode=16, nt>0) FSB5 stream.
    Handles banks where SND #0 is Vorbis/SFX and FADPCM voice resides in SND #1+ (e.g. S5_3).
    Returns (snd_idx, snd_pos, snd_sz, fsb_off) or None.
    """
    for snd_idx, (cpos, csz) in enumerate(_iter_snd_chunks(data)):
        fsb_off = data.find(b"FSB5", cpos + 8, min(cpos + 8 + csz, cpos + 72))
        if fsb_off == -1 or fsb_off + 28 > len(data):
            continue
        _ver, num, _sh, nt, _ds, mode = struct.unpack_from("<6I", data, fsb_off + 4)
        if mode == 16 and nt > 0 and num > 0:
            return snd_idx, cpos, csz, fsb_off
    return None


def inspect_single_assets_bank(assets_path: Path) -> dict[str, Any]:
    """Read-only structural health summary of one Voice_*.assets.bank file for diagnostics."""
    info: dict[str, Any] = {
        "name": assets_path.name,
        "size_bytes": 0,
        "meta_exists": False,
        "fadpcm_snd_idx": None,
        "snd_summary": [],
    }
    try:
        info["size_bytes"] = int(assets_path.stat().st_size)
        bank_stem = assets_path.name[: -len(".assets.bank")] if assets_path.name.endswith(".assets.bank") else assets_path.stem
        info["meta_exists"] = (assets_path.parent / f"{bank_stem}.bank").is_file()
        data = assets_path.read_bytes()
    except OSError as exc:
        info["error"] = str(exc)
        return info

    if data[:4] != b"RIFF" or data[8:12] != b"FEV ":
        info["error"] = "invalid_riff_fev_header"
        return info

    snd_summary: list[dict[str, Any]] = []
    fadpcm_idx: int | None = None
    for idx, (cpos, csz) in enumerate(_iter_snd_chunks(data)):
        fsb_off = data.find(b"FSB5", cpos + 8, min(cpos + 8 + csz, cpos + 72))
        if fsb_off == -1 or fsb_off + 28 > len(data):
            snd_summary.append({"idx": idx, "fsb5": False, "chunk_size": csz})
            continue
        _ver, num, _sh, nt, _ds, mode = struct.unpack_from("<6I", data, fsb_off + 4)
        snd_summary.append({"idx": idx, "mode": mode, "num": num, "nt": nt})
        if fadpcm_idx is None and mode == 16 and nt > 0 and num > 0:
            fadpcm_idx = idx

    info["snd_summary"] = snd_summary
    info["fadpcm_snd_idx"] = fadpcm_idx
    return info


def inspect_fmod_environment(cfg: ProjectConfig) -> dict[str, Any]:
    """Read-only FMOD Desktop voice environment snapshot for diagnostic exports."""
    fmod_dir = cfg.fmod_desktop_dir
    dll_path = cfg.fmod_dll_dir / "fmodstudio.dll"
    status: dict[str, Any] = {
        "fmod_desktop_dir_exists": fmod_dir.is_dir(),
        "fmod_dll_exists": dll_path.is_file(),
        "master_bank_exists": (fmod_dir / "Master.bank").is_file(),
        "master_strings_exists": (fmod_dir / "Master.strings.bank").is_file(),
        "voice_bank_count": 0,
        "invalid_fadpcm_banks": [],
        "missing_pair_banks": [],
        "missing_season_gaps": [],
        "banks": [],
    }
    if not fmod_dir.is_dir():
        return status

    banks: list[dict[str, Any]] = []
    invalid: list[str] = []
    missing_pairs: list[str] = []
    asset_stems: set[str] = set()
    meta_stems: set[str] = set()
    for mp in sorted(fmod_dir.glob("Voice_*.bank")):
        if mp.name.endswith(".assets.bank"):
            continue
        meta_stems.add(mp.stem)
    for ap in sorted(fmod_dir.glob("Voice_*.assets.bank")):
        stem = ap.name[: -len(".assets.bank")]
        asset_stems.add(stem)
        binfo = inspect_single_assets_bank(ap)
        banks.append(binfo)
        if binfo.get("fadpcm_snd_idx") is None:
            invalid.append(ap.name)

    for stem in sorted(meta_stems - asset_stems):
        missing_pairs.append(f"{stem}.assets.bank")
    for stem in sorted(asset_stems - meta_stems):
        missing_pairs.append(f"{stem}.bank")

    # Detect internal numbering gaps per season (e.g. S7_1, S7_2, S7_4 present -> S7_3 missing)
    season_parts: dict[int, set[int]] = {}
    for stem in asset_stems | meta_stems:
        m = re.match(r"^Voice_Default_S(\d+)_(\d+)$", stem)
        if m:
            season_parts.setdefault(int(m.group(1)), set()).add(int(m.group(2)))
    missing_gaps: list[str] = []
    for season, parts in sorted(season_parts.items()):
        max_part = max(parts)
        for p in range(1, max_part + 1):
            if p not in parts:
                cand = f"Voice_Default_S{season}_{p}.assets.bank"
                if cand not in missing_pairs:
                    missing_gaps.append(cand)

    status["voice_bank_count"] = len(banks)
    status["invalid_fadpcm_banks"] = invalid
    status["missing_pair_banks"] = missing_pairs
    status["missing_season_gaps"] = missing_gaps
    status["banks"] = banks
    return status


def parse_assets_bank_fsb0_index(assets_path: Path) -> tuple[dict[str, dict[str, Any]], dict[int, bytes]]:
    """Fast read-only parser for the FADPCM voice SND chunk (SND #0 or SND #1+) sample names, durations, and WAV GUID map."""
    data = assets_path.read_bytes()
    found = _find_fadpcm_snd_chunk(data)
    if found is None:
        return {}, {}

    target_snd_idx, first_snd_pos, _snd_sz, fsb_off = found
    snd_chunks = _iter_snd_chunks(data)
    first_snd_pos = snd_chunks[0][0] if snd_chunks else first_snd_pos

    _ver, num, sh, nt, _ds, _mode = struct.unpack_from("<6I", data, fsb_off + 4)

    sp = fsb_off + 60
    nt_start = sp + sh
    samples: dict[str, dict[str, Any]] = {}
    for i in range(num):
        raw = struct.unpack_from("<Q", data, sp)[0]
        sp += 8
        has_next = raw & 1
        freq_idx = (raw >> 1) & 0xF
        freq = FMOD_FREQ_TABLE.get(freq_idx, 28000)
        nsamp = (raw >> 34) & 0x3FFFFFFF
        while has_next:
            ch = struct.unpack_from("<I", data, sp)[0]
            sp += 4
            has_next = ch & 1
            csz = (ch >> 1) & 0xFFFFFF
            ct = (ch >> 25) & 0x7F
            if ct == 2 and csz == 4:
                freq = struct.unpack_from("<I", data, sp)[0]
            sp += csz
        noff = struct.unpack_from("<I", data, nt_start + i * 4)[0]
        se = data.find(b"\x00", nt_start + noff, nt_start + nt)
        name = data[nt_start + noff : se].decode("utf-8", errors="replace")
        samples[name.lower()] = {
            "sub_idx": i,
            "name": name,
            "freq": freq,
            "nsamp": nsamp,
            "ms": nsamp * 1000.0 / max(freq, 1),
        }

    sub_to_guid: dict[int, bytes] = {}
    wavs_tag = data.find(b"WAVS", 0, min(len(data), first_snd_pos))
    if wavs_tag >= 8 and data[wavs_tag - 8 : wavs_tag - 4] == b"LIST":
        lsize = struct.unpack_from("<I", data, wavs_tag - 4)[0]
        p = wavs_tag + 4
        end = wavs_tag - 4 + 4 + lsize
        while p + 8 <= end:
            cid = data[p : p + 4]
            sz = struct.unpack_from("<I", data, p + 4)[0]
            if cid == b"WAV " and sz >= 30:
                g = data[p + 8 : p + 24]
                _, snd_idx, sub_idx, _ = struct.unpack_from("<HIII", data, p + 24)
                if snd_idx == target_snd_idx:
                    sub_to_guid[sub_idx] = g
            p += 8 + sz + (sz % 2)

    return samples, sub_to_guid


def _iter_riff_list_children(data: bytes, list_tag: bytes) -> list[tuple[bytes, int, int, bytes]]:
    """Return [(chunk_id, abs_chunk_pos, chunk_size, body_bytes)] inside LIST(<list_tag>)."""
    tag_pos = data.find(list_tag)
    if tag_pos < 8 or data[tag_pos - 8 : tag_pos - 4] != b"LIST":
        return []
    lsize = struct.unpack_from("<I", data, tag_pos - 4)[0]
    p = tag_pos + 4
    end = min(len(data), tag_pos - 4 + 4 + lsize)
    items: list[tuple[bytes, int, int, bytes]] = []
    while p + 8 <= end:
        cid = data[p : p + 4]
        sz = struct.unpack_from("<I", data, p + 4)[0]
        items.append((cid, p, sz, data[p + 8 : p + 8 + sz]))
        p += 8 + sz + (sz % 2)
    return items


def load_bank_event_paths_via_dll(
    fmod_dir: Path,
    dll_dir: Path | None,
    meta_bank: Path,
) -> dict[bytes, str]:
    """Resolve Event GUID (16B) -> Event path via official fmodstudio.dll (cached per file stat)."""
    if dll_dir is None or not meta_bank.is_file():
        return {}
    dll_path = dll_dir / "fmodstudio.dll"
    master_bank = fmod_dir / "Master.bank"
    strings_bank = fmod_dir / "Master.strings.bank"
    if not (dll_path.is_file() and master_bank.is_file() and strings_bank.is_file()):
        return {}

    st = meta_bank.stat()
    cache_key = (str(meta_bank.resolve()), st.st_mtime_ns, st.st_size)
    if cache_key in _BANK_EVENT_PATH_CACHE:
        return dict(_BANK_EVENT_PATH_CACHE[cache_key])

    os.add_dll_directory(str(dll_dir))
    fmod = ctypes.CDLL(str(dll_path))
    sys_ptr = ctypes.c_void_p()
    fmod.FMOD_Studio_System_Create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
    fmod.FMOD_Studio_System_Create.restype = ctypes.c_int
    if fmod.FMOD_Studio_System_Create(ctypes.byref(sys_ptr), FMOD_VERSION_DEFAULT) != 0:
        return {}

    result: dict[bytes, str] = {}
    try:
        core_ptr = ctypes.c_void_p()
        fmod.FMOD_Studio_System_GetCoreSystem.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        fmod.FMOD_Studio_System_GetCoreSystem(sys_ptr, ctypes.byref(core_ptr))
        fmod.FMOD_System_SetOutput.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fmod.FMOD_System_SetOutput(core_ptr, 2)  # FMOD_OUTPUTTYPE_NOSOUND
        fmod.FMOD_Studio_System_Initialize.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
        ]
        fmod.FMOD_Studio_System_Initialize.restype = ctypes.c_int
        if fmod.FMOD_Studio_System_Initialize(sys_ptr, 64, 0, 0, None) != 0:
            return {}

        fmod.FMOD_Studio_System_LoadBankFile.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p),
        ]
        fmod.FMOD_Studio_System_LoadBankFile.restype = ctypes.c_int
        meta_handle = ctypes.c_void_p()
        for p in (master_bank, strings_bank, meta_bank):
            bh = ctypes.c_void_p()
            if fmod.FMOD_Studio_System_LoadBankFile(sys_ptr, str(p).encode("utf-8"), 0, ctypes.byref(bh)) != 0:
                return {}
            if p == meta_bank:
                meta_handle = bh

        cnt = ctypes.c_int()
        fmod.FMOD_Studio_Bank_GetEventCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        fmod.FMOD_Studio_Bank_GetEventCount(meta_handle, ctypes.byref(cnt))
        if cnt.value > 0:
            arr = (ctypes.c_void_p * cnt.value)()
            got = ctypes.c_int()
            fmod.FMOD_Studio_Bank_GetEventList.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.POINTER(ctypes.c_int),
            ]
            fmod.FMOD_Studio_Bank_GetEventList(meta_handle, arr, cnt.value, ctypes.byref(got))
            fmod.FMOD_Studio_EventDescription_GetID.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FMOD_GUID)]
            fmod.FMOD_Studio_EventDescription_GetPath.argtypes = [
                ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
            ]
            pbuf = ctypes.create_string_buffer(512)
            ret = ctypes.c_int()
            for i in range(got.value):
                g = _FMOD_GUID()
                fmod.FMOD_Studio_EventDescription_GetID(arr[i], ctypes.byref(g))
                pbuf.value = b""
                fmod.FMOD_Studio_EventDescription_GetPath(arr[i], pbuf, 512, ctypes.byref(ret))
                epath = pbuf.value.decode("utf-8", errors="replace")
                if epath:
                    result[bytes(g)] = epath
    finally:
        fmod.FMOD_Studio_System_Release.argtypes = [ctypes.c_void_p]
        fmod.FMOD_Studio_System_Release(sys_ptr)

    _BANK_EVENT_PATH_CACHE[cache_key] = dict(result)
    return result


def parse_bank_event_subsound_map(
    assets_path: Path,
    meta_path: Path,
    *,
    dll_dir: Path | None = None,
    fmod_dir: Path | None = None,
    event_guid_to_path: dict[bytes, str] | None = None,
) -> tuple[dict[int, list[dict[str, Any]]], dict[str, int]]:
    """
    Build authoritative mapping between FSB5 subsounds and FMOD Studio Events:
      sub_idx -> [{inst_guid, wav_guid, timeline_guid, event_guid, event_path, event_stem,
                   start_offset_ticks, tl_start_ticks, tl_len_ticks, inst_chunk_len}, ...]
      event_stem (lowercase) -> sub_idx
    Supports both official fmodstudio.dll event path lookup and injected event_guid_to_path for offline tests.
    """
    samples, sub_to_guid = parse_assets_bank_fsb0_index(assets_path)
    if not samples or not meta_path.is_file():
        return {}, {}

    guid_to_sub = {g: idx for idx, g in sub_to_guid.items()}
    sub_to_name = {int(info["sub_idx"]): str(info["name"]) for info in samples.values()}

    mdata = meta_path.read_bytes()
    if mdata[:4] != b"RIFF" or mdata[8:12] != b"FEV ":
        return {}, {}

    ev_map: dict[bytes, str] = {}
    if event_guid_to_path is not None:
        ev_map = dict(event_guid_to_path)
    elif dll_dir is not None:
        strings_dir = fmod_dir if fmod_dir is not None else meta_path.parent
        ev_map = load_bank_event_paths_via_dll(strings_dir, dll_dir, meta_path)

    # 1. EVTS -> EVNT -> EVTB: map timeline_guid -> event_guid
    tl_to_ev: dict[bytes, bytes] = {}
    zero_guid = b"\x00" * 16
    for cid, _pos, _sz, body in _iter_riff_list_children(mdata, b"EVTS"):
        if cid != b"LIST" or body[:4] != b"EVNT":
            continue
        ep = body.find(b"EVTB")
        if ep == -1 or ep + 8 > len(body):
            continue
        esz = struct.unpack_from("<I", body, ep + 4)[0]
        eb = body[ep + 8 : ep + 8 + esz]
        if len(eb) >= 48:
            eg = bytes(eb[0:16])
            tlg = bytes(eb[32:48])
            if tlg != zero_guid:
                tl_to_ev[tlg] = eg

    tlns_tag = mdata.find(b"TLNS")
    tlns_start = tlns_tag + 4 if tlns_tag >= 8 else -1
    tlns_end = (tlns_tag + struct.unpack_from("<I", mdata, tlns_tag - 4)[0]) if tlns_tag >= 8 else -1
    tl_boxes_map = _parse_timeline_boxes(mdata)

    # 2. WAIS -> WAIT -> (WAIB + 130B INST)
    sub_to_bindings: dict[int, list[dict[str, Any]]] = {}
    event_stem_to_sub: dict[str, int] = {}

    for cid, _pos, _sz, body in _iter_riff_list_children(mdata, b"WAIS"):
        if cid != b"LIST" or body[:4] != b"WAIT":
            continue
        p = 4
        waib: bytes | None = None
        inst: bytes | None = None
        while p + 8 <= len(body):
            c2 = body[p : p + 4]
            s2 = struct.unpack_from("<I", body, p + 4)[0]
            b2 = body[p + 8 : p + 8 + s2]
            if c2 == b"WAIB":
                waib = b2
            elif c2 == b"INST":
                inst = b2
            p += 8 + s2 + (s2 % 2)
        if not waib or len(waib) < 32:
            continue
        ig = bytes(waib[0:16])
        wg = bytes(waib[16:32])
        sub_idx = guid_to_sub.get(wg)
        if sub_idx is None:
            continue

        tlg = bytes(inst[0:16]) if (inst and len(inst) >= 16) else zero_guid
        so_ticks = (
            struct.unpack_from("<I", inst, INST_START_OFFSET_BYTE)[0]
            if (inst and len(inst) >= INST_MIN_SIZE)
            else 0
        )
        eg = tl_to_ev.get(tlg, b"")
        epath = ev_map.get(eg, "") if eg else ""
        estem = epath.rsplit("/", 1)[-1].lower() if epath else ""

        tl_start_ticks = 0
        tl_len_ticks = 0
        other_tl_max_end_ticks = 0
        boxes = tl_boxes_map.get(tlg)
        if boxes:
            matched_box = False
            for bg, bst, bln in boxes:
                if bg == ig and not matched_box:
                    tl_start_ticks, tl_len_ticks = bst, bln
                    matched_box = True
                elif bg != ig:
                    end_t = bst + bln
                    if end_t > other_tl_max_end_ticks:
                        other_tl_max_end_ticks = end_t
        elif tlns_start != -1:
            toff = mdata.find(ig, tlns_start, tlns_end)
            if toff != -1 and toff + 24 <= tlns_end:
                tl_start_ticks, tl_len_ticks = struct.unpack_from("<II", mdata, toff + 16)

        sub_to_bindings.setdefault(sub_idx, []).append(
            {
                "sub_idx": sub_idx,
                "sub_name": sub_to_name.get(sub_idx, ""),
                "inst_guid": ig,
                "wav_guid": wg,
                "timeline_guid": tlg,
                "event_guid": eg,
                "event_path": epath,
                "event_stem": estem,
                "start_offset_ticks": int(so_ticks),
                "tl_start_ticks": int(tl_start_ticks),
                "tl_len_ticks": int(tl_len_ticks),
                "other_tl_max_end_ticks": int(other_tl_max_end_ticks),
                "inst_chunk_len": len(inst) if inst else 0,
            }
        )
        if estem:
            event_stem_to_sub.setdefault(estem, sub_idx)

    return sub_to_bindings, event_stem_to_sub


def map_voices_to_banks(
    fmod_dir: Path,
    wavs: dict[str, Path],
    *,
    dll_dir: Path | None = None,
) -> tuple[dict[str, dict[str, Path]], list[str]]:
    """Map wav stems (including multi-event shared subsound slice names) to target Voice_*.assets.bank files."""
    bank_to_wavs: dict[str, dict[str, Path]] = {}
    matched_keys: set[str] = set()
    scanned_banks: list[tuple[str, Path]] = []

    for ap in sorted(fmod_dir.glob("Voice_*.assets.bank")):
        samples, _ = parse_assets_bank_fsb0_index(ap)
        if not samples:
            continue
        bank_stem = ap.name[: -len(".assets.bank")]
        scanned_banks.append((bank_stem, ap))
        for k, wp in wavs.items():
            if k in samples:
                bank_to_wavs.setdefault(bank_stem, {})[k] = wp
                matched_keys.add(k)

    # Resolve remaining unmatched WAVs via FMOD Event -> shared subsound bindings (e.g. -01/-02 slices)
    remaining = {k: wp for k, wp in wavs.items() if k not in matched_keys}
    if remaining and dll_dir is not None:
        # Prioritize banks that already matched WAVs (fast path for single-season mods like 10315)
        ordered_banks = sorted(scanned_banks, key=lambda item: (item[0] not in bank_to_wavs, item[0]))
        for bank_stem, ap in ordered_banks:
            if not remaining:
                break
            meta_p = fmod_dir / f"{bank_stem}.bank"
            if not meta_p.is_file():
                continue
            _, event_stem_to_sub = parse_bank_event_subsound_map(
                ap, meta_p, dll_dir=dll_dir, fmod_dir=fmod_dir
            )
            if not event_stem_to_sub:
                continue
            for k in list(remaining.keys()):
                if k in event_stem_to_sub:
                    bank_to_wavs.setdefault(bank_stem, {})[k] = remaining.pop(k)
                    matched_keys.add(k)

    unmatched = sorted(k for k in wavs if k not in matched_keys)
    return bank_to_wavs, unmatched


def inspect_voice_banks(
    fmod_dir: Path,
    voice_dirs: list[Path],
    pids: set[int] | None = None,
    *,
    dll_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only inspection mapping WAV files to official FMOD banks (including shared-subsound slices)."""
    pid_re = re.compile(r"(?:^|[_-])(\d{5})(?:[_-]|$)")
    wavs: dict[str, Path] = {}
    for vd in voice_dirs:
        if not vd.is_dir():
            continue
        for p in sorted(vd.rglob("*.wav")):
            stem_l = p.stem.lower()
            if pids is not None:
                found = {int(m.group(1)) for m in pid_re.finditer(stem_l)}
                if found and not (found & pids):
                    continue
            wavs[stem_l] = p

    bank_map, unmatched = map_voices_to_banks(fmod_dir, wavs, dll_dir=dll_dir)
    banks_summary: list[dict[str, Any]] = []
    for bank_stem, mapping in bank_map.items():
        ap = fmod_dir / f"{bank_stem}.assets.bank"
        meta_p = fmod_dir / f"{bank_stem}.bank"
        samples, _ = parse_assets_bank_fsb0_index(ap)
        sub_bindings: dict[int, list[dict[str, Any]]] = {}
        ev_to_sub: dict[str, int] = {}
        if dll_dir is not None and meta_p.is_file():
            sub_bindings, ev_to_sub = parse_bank_event_subsound_map(
                ap, meta_p, dll_dir=dll_dir, fmod_dir=fmod_dir
            )
        longer = 0
        shorter = 0
        shared_events = 0
        for k, wp in mapping.items():
            with wave.open(str(wp), "rb") as wf:
                new_ms = wf.getnframes() * 1000.0 / wf.getframerate()
            if k in samples:
                orig_ms = samples[k]["ms"]
            elif k in ev_to_sub:
                shared_events += 1
                b_list = sub_bindings.get(ev_to_sub[k], [])
                hit_b = next((b for b in b_list if b["event_stem"] == k), None)
                orig_ms = (hit_b["tl_len_ticks"] / 48.0) if (hit_b and hit_b["tl_len_ticks"] > 0) else 0.0
            else:
                continue
            if orig_ms > 0:
                if new_ms > orig_ms + 50:
                    longer += 1
                elif new_ms < orig_ms - 50:
                    shorter += 1
        banks_summary.append(
            {
                "bank_stem": bank_stem,
                "matched": len(mapping),
                "shared_slice_matched": shared_events,
                "total_subsounds": len(samples),
                "longer": longer,
                "shorter": shorter,
            }
        )
    return {"total_wavs": len(wavs), "banks": banks_summary, "unmatched": unmatched}


def repack_bank_pair(
    src_assets: Path,
    src_meta: Path,
    dst_assets: Path,
    dst_meta: Path,
    replacements: dict[str, Path],
    workers: int | None = None,
    *,
    dll_dir: Path | None = None,
    fmod_dir: Path | None = None,
    event_guid_to_path: dict[bytes, str] | None = None,
) -> dict[str, Any]:
    """
    Repack one (bank.assets.bank, bank.bank) pair into dst_assets and dst_meta.
    Supports both 1:1 single-event subsounds and Multi-Event Shared Subsounds (splicing
    replaced + preserved slices onto 256-sample FADPCM frame boundaries and remapping
    each WAIB's INST[114:118] start_offset_ticks & TLNS length).
    """
    t0 = time.perf_counter()
    adata = src_assets.read_bytes()

    snd_chunks = _iter_snd_chunks(adata)
    if not snd_chunks:
        raise ValueError(f"No SND chunks found in {src_assets}")

    found_fadpcm = _find_fadpcm_snd_chunk(adata)
    if found_fadpcm is None:
        raise ValueError(f"No valid FADPCM (mode=16) SND chunk found in {src_assets}")
    target_snd_idx, _target_snd_pos, _target_snd_sz, fsb0_off = found_fadpcm

    snd0_pos = snd_chunks[0][0]
    sndh_pos = adata.find(b"SNDH", 0, snd0_pos)
    if sndh_pos == -1:
        raise ValueError(f"SNDH chunk not found in {src_assets}")
    sndh_size = struct.unpack_from("<I", adata, sndh_pos + 4)[0]
    sndh_vals = list(struct.unpack_from(f"<{sndh_size // 4}I", adata, sndh_pos + 8))

    expected_sndh_off = sndh_vals[1 + target_snd_idx * 2]
    if fsb0_off != expected_sndh_off:
        raise ValueError(
            f"SNDH offset mismatch in {src_assets} (SND #{target_snd_idx}): {fsb0_off} vs {expected_sndh_off}"
        )

    ver, num_samples, sh_size, nt_size, data_size, mode = struct.unpack_from("<6I", adata, fsb0_off + 4)
    if mode != 16:
        raise ValueError(f"Expected FADPCM (16) in {src_assets}, got {mode}")
    fsb_header_60 = adata[fsb0_off : fsb0_off + 60]
    sp = fsb0_off + 60
    nt_start = sp + sh_size
    data_start = nt_start + nt_size

    entries: list[dict[str, Any]] = []
    for i in range(num_samples):
        raw = struct.unpack_from("<Q", adata, sp)[0]
        sp += 8
        has_next = raw & 1
        freq_idx = (raw >> 1) & 0xF
        ch_bit = (raw >> 5) & 1
        data_off = ((raw >> 6) & 0x0FFFFFFF) * 16
        nsamp = (raw >> 34) & 0x3FFFFFFF
        freq = FMOD_FREQ_TABLE.get(freq_idx, 28000)
        chunks: list[list[Any]] = []
        while has_next:
            ch = struct.unpack_from("<I", adata, sp)[0]
            sp += 4
            has_next = ch & 1
            csz = (ch >> 1) & 0xFFFFFF
            ct = (ch >> 25) & 0x7F
            cdata = adata[sp : sp + csz]
            if ct == 2 and csz == 4:
                freq = struct.unpack_from("<I", cdata, 0)[0]
            sp += csz
            chunks.append([ct, cdata])
        noff = struct.unpack_from("<I", adata, nt_start + i * 4)[0]
        se = adata.find(b"\x00", nt_start + noff, nt_start + nt_size)
        name = adata[nt_start + noff : se].decode("utf-8", errors="replace")
        entries.append(
            {
                "idx": i,
                "name": name,
                "freq_idx": freq_idx,
                "freq": freq,
                "ch_bit": ch_bit,
                "data_off": data_off,
                "nsamp": nsamp,
                "orig_ms": nsamp * 1000.0 / max(freq, 1),
                "chunks": chunks,
            }
        )

    norm_replacements: dict[str, Path] = {k.lower(): v for k, v in replacements.items()}

    # Parse Event -> WAIB/INST -> Subsound bindings for shared-subsound splicing
    sub_to_bindings, _event_stem_to_sub = parse_bank_event_subsound_map(
        src_assets,
        src_meta,
        dll_dir=dll_dir,
        fmod_dir=fmod_dir,
        event_guid_to_path=event_guid_to_path,
    )

    # Identify true multi-event shared subsounds (>=2 distinct events with valid 130B INST chunks)
    # Single-event self-sliced subsounds (e.g. battle_s3_10115_1_6 split into 2 segments on the same timeline)
    # stay on the direct single-event path so the replacement WAV is not spliced and played twice.
    shared_sub_plan: dict[int, list[dict[str, Any]]] = {}
    direct_sub_indices: set[int] = set()
    voice_warnings: list[str] = []
    pid_token_re = re.compile(r"(?:^|[_-])(\d{5})(?:[_-]|$)")

    for e in entries:
        sub_idx = int(e["idx"])
        key = e["name"].lower()
        bindings = sub_to_bindings.get(sub_idx) or []
        distinct_events = {
            (bytes(b["event_guid"]) if b.get("event_guid") else bytes(b["timeline_guid"]))
            for b in bindings
        }
        valid_shared = (
            len(bindings) >= 2
            and len(distinct_events) >= 2
            and all(int(b.get("inst_chunk_len", 0)) >= INST_MIN_SIZE for b in bindings)
        )
        if valid_shared:
            ordered = sorted(
                bindings,
                key=lambda b: (int(b["start_offset_ticks"]), str(b["event_stem"]), bytes(b["inst_guid"])),
            )
            matched_any = False
            enriched_bindings: list[dict[str, Any]] = []
            for idx_b, b in enumerate(ordered):
                estem = str(b.get("event_stem") or "").lower()
                wav_key: str | None = None
                if estem and estem in norm_replacements:
                    wav_key = estem
                elif not estem and idx_b == 0 and int(b["start_offset_ticks"]) == 0 and key in norm_replacements:
                    wav_key = key
                if wav_key is not None:
                    matched_any = True
                enriched_bindings.append({**b, "matched_wav_key": wav_key})
            if matched_any:
                shared_sub_plan[sub_idx] = enriched_bindings
                # Warn if the same personality PID has unreplaced sibling events inside this shared master
                matched_pids: set[str] = set()
                for eb in enriched_bindings:
                    if eb.get("matched_wav_key"):
                        for pm in pid_token_re.finditer(str(eb.get("event_stem") or eb.get("matched_wav_key") or "")):
                            matched_pids.add(pm.group(1))
                if matched_pids:
                    unreplaced_same_pid: list[str] = []
                    for eb in enriched_bindings:
                        if eb.get("matched_wav_key") is not None:
                            continue
                        estem = str(eb.get("event_stem") or "")
                        epids = {pm.group(1) for pm in pid_token_re.finditer(estem)}
                        if estem and (epids & matched_pids):
                            unreplaced_same_pid.append(estem)
                    if unreplaced_same_pid:
                        voice_warnings.append(
                            f"[{src_meta.stem}] 共享母带 sub#{sub_idx} 中同人格 {', '.join(sorted(matched_pids))} "
                            f"存在未提供替换 WAV 的子事件 ({', '.join(unreplaced_same_pid)})，"
                            "这些隐藏子事件将继续播放原版语音（如需全覆盖请在语音包补充对应同名 WAV）。"
                        )
                continue
        if key in norm_replacements:
            direct_sub_indices.add(sub_idx)

    # Encode all direct single-event replacements in parallel (existing fast path)
    direct_jobs = [
        (entries[i]["name"].lower(), str(norm_replacements[entries[i]["name"].lower()]))
        for i in sorted(direct_sub_indices)
    ]
    max_w = workers or max(1, min(os.cpu_count() or 4, max(1, len(direct_jobs) + len(shared_sub_plan))))
    encoded_map: dict[str, tuple[bytes, int, int, float, int, list[int], list[str]]] = {}
    if max_w > 1 and len(direct_jobs) > 2:
        with ProcessPoolExecutor(max_workers=max_w) as pool:
            for key, enc, enc_nsamp, sr, peak, raw_len, clean_pcm, notes in pool.map(_encode_wav_worker, direct_jobs):
                encoded_map[key] = (enc, enc_nsamp, sr, peak, raw_len, clean_pcm, notes)
    else:
        for job in direct_jobs:
            key, enc, enc_nsamp, sr, peak, raw_len, clean_pcm, notes = _encode_wav_worker(job)
            encoded_map[key] = (enc, enc_nsamp, sr, peak, raw_len, clean_pcm, notes)

    # Build merged master streams for multi-event shared subsounds (dedup identical WAVs + parallel FADPCM encode)
    shared_encoded_map: dict[int, tuple[bytes, int, int, float, int, list[int], list[dict[str, Any]]]] = {}
    shared_pending_encode: dict[int, tuple[int, list[int], list[dict[str, Any]]]] = {}
    shared_inst_patches: dict[bytes, dict[str, Any]] = {}
    preprocess_notes: dict[str, list[str]] = {}
    wav_hash_cache: dict[Path, str] = {}

    def _get_wav_sha1(wp: Path) -> str:
        cached = wav_hash_cache.get(wp)
        if cached is None:
            cached = hashlib.sha1(wp.read_bytes()).hexdigest()
            wav_hash_cache[wp] = cached
        return cached

    for sub_idx, binding_list in sorted(shared_sub_plan.items()):
        e = entries[sub_idx]
        next_off = entries[sub_idx + 1]["data_off"] if sub_idx + 1 < num_samples else data_size
        orig_slice_bytes = adata[data_start + e["data_off"] : data_start + next_off]
        orig_freq = int(e["freq"])
        orig_nsamp = int(e["nsamp"])
        orig_pcm_cache: list[int] | None = None

        # Preload & preprocess every replaced slice first to choose a unified target_sr
        prepared_segs: list[tuple[dict[str, Any], list[int], int, bool, str]] = []
        candidate_srs: list[int] = []
        loaded_by_hash: dict[str, tuple[list[int], int, list[str]]] = {}
        for b in binding_list:
            wkey = b.get("matched_wav_key")
            if wkey is not None:
                wp = norm_replacements[wkey]
                whash = _get_wav_sha1(wp)
                if whash in loaded_by_hash:
                    clean_s, seg_sr, notes = loaded_by_hash[whash]
                else:
                    raw_s, raw_sr = load_wav_pcm16_mono(wp)
                    clean_s, seg_sr, notes = preprocess_pcm16_mono(raw_s, raw_sr)
                    loaded_by_hash[whash] = (clean_s, seg_sr, notes)
                if notes:
                    preprocess_notes[wkey] = notes
                candidate_srs.append(seg_sr)
                prepared_segs.append((b, clean_s, seg_sr, True, whash))
            else:
                if orig_pcm_cache is None:
                    orig_pcm_cache = decode_fadpcm_mono(orig_slice_bytes, orig_nsamp)
                so_samples = int(round(int(b["start_offset_ticks"]) * orig_freq / 48000.0))
                so_samples = max(0, min(len(orig_pcm_cache), so_samples))
                tl_len_t = int(b.get("tl_len_ticks") or 0)
                if tl_len_t > 0:
                    len_samples = int(math.ceil(tl_len_t * orig_freq / 48000.0))
                    seg_pcm = orig_pcm_cache[so_samples : min(len(orig_pcm_cache), so_samples + len_samples)]
                else:
                    seg_pcm = orig_pcm_cache[so_samples:]
                if not seg_pcm:
                    seg_pcm = [0] * 256
                prepared_segs.append((b, seg_pcm, orig_freq, False, ""))

        target_sr = max(candidate_srs) if candidate_srs else (orig_freq if orig_freq in SUPPORTED_FMOD_RATES else 44100)
        gap_samples = max(256, int(round(target_sr * SHARED_SLICE_GAP_MS / 1000.0)))

        merged_pcm: list[int] = []
        slice_meta_list: list[dict[str, Any]] = []
        placed_replaced_by_hash: dict[str, tuple[int, int, list[int]]] = {}

        for _seg_idx, (b, seg_pcm, seg_sr, is_replaced, whash) in enumerate(prepared_segs):
            if is_replaced and whash and whash in placed_replaced_by_hash:
                seg_start_sample, seg_len_samples, seg_pcm = placed_replaced_by_hash[whash]
            else:
                if seg_sr != target_sr:
                    seg_pcm = _resample_linear(seg_pcm, seg_sr, target_sr)

                if merged_pcm:
                    merged_pcm.extend([0] * gap_samples)
                # Align every slice start to a 256-sample FADPCM frame boundary with zero predictor history
                pad_align = (-len(merged_pcm)) % 256
                if pad_align:
                    merged_pcm.extend([0] * pad_align)

                seg_start_sample = len(merged_pcm)
                seg_len_samples = len(seg_pcm)
                merged_pcm.extend(seg_pcm)
                # Pad end of slice to 256-sample boundary so the subsequent silence starts cleanly
                tail_pad = (-len(merged_pcm)) % 256
                if tail_pad:
                    merged_pcm.extend([0] * tail_pad)
                if is_replaced and whash:
                    placed_replaced_by_hash[whash] = (seg_start_sample, seg_len_samples, seg_pcm)

            new_start_ticks = int(round(seg_start_sample * 48000.0 / target_sr))
            seg_dur_ms = seg_len_samples * 1000.0 / target_sr
            if is_replaced:
                new_tl_len_ticks = max(2400, int(math.ceil((seg_dur_ms + 15.0) * 48.0)))
            else:
                orig_tl_t = int(b.get("tl_len_ticks") or 0)
                new_tl_len_ticks = orig_tl_t if orig_tl_t > 0 else max(2400, int(math.ceil((seg_dur_ms + 15.0) * 48.0)))

            ig = bytes(b["inst_guid"])
            shared_inst_patches[ig] = {
                "start_offset_ticks": new_start_ticks,
                "tl_len_ticks": new_tl_len_ticks,
                "update_tlns": bool(is_replaced),
                "event_stem": str(b.get("event_stem") or ""),
                "event_path": str(b.get("event_path") or ""),
            }
            self_end_ticks = int(b.get("tl_start_ticks") or 0) + new_tl_len_ticks
            other_end_ticks = int(b.get("other_tl_max_end_ticks") or 0)
            slice_meta_list.append(
                {
                    "event_stem": str(b.get("event_stem") or b.get("matched_wav_key") or ""),
                    "event_path": str(b.get("event_path") or ""),
                    "is_replaced": bool(is_replaced),
                    "wav_path": str(norm_replacements[b["matched_wav_key"]]) if b.get("matched_wav_key") else "",
                    "seg_start_sample": seg_start_sample,
                    "seg_len_samples": seg_len_samples,
                    "start_offset_ticks": new_start_ticks,
                    "tl_start_ticks": int(b.get("tl_start_ticks") or 0),
                    "tl_len_ticks": new_tl_len_ticks,
                    "other_tl_max_end_ticks": other_end_ticks,
                    "expected_event_len_ms": max(self_end_ticks, other_end_ticks) / 48.0,
                    "clean_pcm": seg_pcm if is_replaced else None,
                }
            )

        shared_pending_encode[sub_idx] = (target_sr, merged_pcm, slice_meta_list)

    shared_encode_jobs = [(sub_idx, item[1]) for sub_idx, item in sorted(shared_pending_encode.items())]
    if max_w > 1 and len(shared_encode_jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(max_w, len(shared_encode_jobs))) as pool:
            for sub_idx, enc_bytes, enc_nsamp, peak in pool.map(_encode_pcm_fadpcm_worker, shared_encode_jobs):
                target_sr, merged_pcm, slice_meta_list = shared_pending_encode[sub_idx]
                shared_encoded_map[sub_idx] = (
                    enc_bytes, enc_nsamp, target_sr, peak, len(merged_pcm), merged_pcm, slice_meta_list
                )
    else:
        for sub_idx, merged_pcm in shared_encode_jobs:
            _, enc_bytes, enc_nsamp, peak = _encode_pcm_fadpcm_worker((sub_idx, merged_pcm))
            target_sr, merged_pcm, slice_meta_list = shared_pending_encode[sub_idx]
            shared_encoded_map[sub_idx] = (
                enc_bytes, enc_nsamp, target_sr, peak, len(merged_pcm), merged_pcm, slice_meta_list
            )

    new_sh = bytearray()
    new_data = bytearray()
    replaced_meta: dict[int, dict[str, Any]] = {}
    for i, e in enumerate(entries):
        next_off = entries[i + 1]["data_off"] if i + 1 < num_samples else data_size
        orig_slice = adata[data_start + e["data_off"] : data_start + next_off]
        cur_off = len(new_data)
        if cur_off % 32 != 0:
            raise RuntimeError(f"Internal alignment error at sample {i}: {cur_off}")

        key = e["name"].lower()
        if i in shared_encoded_map:
            enc_bytes, enc_nsamp, sr, peak, raw_len, merged_pcm, slice_meta_list = shared_encoded_map[i]
            new_data.extend(enc_bytes)
            pad32 = (-len(new_data)) % 32
            if pad32:
                new_data.extend(b"\x00" * pad32)

            e["nsamp"] = enc_nsamp
            e["ch_bit"] = 0
            has_freq = False
            has_peak = False
            for c in e["chunks"]:
                if c[0] == 2:
                    c[1] = struct.pack("<I", sr)
                    has_freq = True
                elif c[0] == 13:
                    c[1] = struct.pack("<f", peak)
                    has_peak = True
            if not has_freq:
                e["freq_idx"] = 0
                e["chunks"].insert(0, [2, struct.pack("<I", sr)])
            if not has_peak:
                e["chunks"].append([13, struct.pack("<f", peak)])

            replaced_meta[i] = {
                "name": e["name"],
                "orig_ms": e["orig_ms"],
                "new_ms": raw_len * 1000.0 / sr,
                "is_shared_master": True,
                "target_sr": sr,
                "clean_pcm": merged_pcm,
                "shared_slices": slice_meta_list,
            }
        elif key in encoded_map:
            enc_bytes, enc_nsamp, sr, peak, raw_len, clean_pcm, notes = encoded_map[key]
            if notes:
                preprocess_notes[e["name"]] = notes
            new_data.extend(enc_bytes)
            pad32 = (-len(new_data)) % 32
            if pad32:
                new_data.extend(b"\x00" * pad32)

            e["nsamp"] = enc_nsamp
            e["ch_bit"] = 0
            has_freq = False
            has_peak = False
            for c in e["chunks"]:
                if c[0] == 2:
                    c[1] = struct.pack("<I", sr)
                    has_freq = True
                elif c[0] == 13:
                    c[1] = struct.pack("<f", peak)
                    has_peak = True
            if not has_freq:
                e["freq_idx"] = 0
                e["chunks"].insert(0, [2, struct.pack("<I", sr)])
            if not has_peak:
                e["chunks"].append([13, struct.pack("<f", peak)])

            new_ms = raw_len * 1000.0 / sr
            replaced_meta[i] = {
                "name": e["name"],
                "orig_ms": e["orig_ms"],
                "new_ms": new_ms,
                "wav_path": str(norm_replacements[key]),
                "clean_pcm": clean_pcm,
            }
        else:
            new_data.extend(orig_slice)
            pad32 = (-len(new_data)) % 32
            if pad32:
                new_data.extend(b"\x00" * pad32)

        has_chunks = 1 if e["chunks"] else 0
        raw_hdr = (
            (has_chunks & 1)
            | ((e["freq_idx"] & 0xF) << 1)
            | ((e["ch_bit"] & 1) << 5)
            | (((cur_off // 16) & 0x0FFFFFFF) << 6)
            | ((e["nsamp"] & 0x3FFFFFFF) << 34)
        )
        new_sh.extend(struct.pack("<Q", raw_hdr))
        for ci, (ct, cdata) in enumerate(e["chunks"]):
            nxt = 1 if ci + 1 < len(e["chunks"]) else 0
            ch_hdr = (nxt & 1) | ((len(cdata) & 0xFFFFFF) << 1) | ((ct & 0x7F) << 25)
            new_sh.extend(struct.pack("<I", ch_hdr))
            new_sh.extend(cdata)

    nt_bytes = adata[nt_start : nt_start + nt_size]
    new_fsb0_hdr = bytearray(fsb_header_60)
    struct.pack_into("<6I", new_fsb0_hdr, 4, ver, num_samples, len(new_sh), nt_size, len(new_data), mode)
    new_fsb0 = bytes(new_fsb0_hdr) + bytes(new_sh) + nt_bytes + bytes(new_data)

    out = bytearray(adata[:snd0_pos])
    for k, (cpos, csz) in enumerate(snd_chunks):
        if k == target_snd_idx:
            if k == 0:
                pre_fsb_pad = adata[cpos + 8 : fsb0_off]
                new_ck_body = pre_fsb_pad + new_fsb0
                new_fsb_abs = len(out) + 8 + len(pre_fsb_pad)
            else:
                body_start = len(out) + 8
                pad_needed = (-body_start) % 32
                new_ck_body = (b"\x00" * pad_needed) + new_fsb0
                new_fsb_abs = body_start + pad_needed
            out.extend(b"SND ")
            out.extend(struct.pack("<I", len(new_ck_body)))
            out.extend(new_ck_body)
            if len(new_ck_body) % 2 == 1:
                out.append(0)
            sndh_vals[1 + k * 2] = new_fsb_abs
            sndh_vals[2 + k * 2] = len(new_fsb0)
        else:
            orig_fsb_off = adata.find(b"FSB5", cpos + 8, min(cpos + 8 + csz, cpos + 72))
            if orig_fsb_off == -1:
                raw_ck = adata[cpos + 8 : cpos + 8 + csz]
                out.extend(b"SND ")
                out.extend(struct.pack("<I", len(raw_ck)))
                out.extend(raw_ck)
                if len(raw_ck) % 2 == 1:
                    out.append(0)
                continue
            orig_fsb_bytes = adata[orig_fsb_off : cpos + 8 + csz]
            if k == 0:
                pre_fsb_pad = adata[cpos + 8 : orig_fsb_off]
                new_ck_body = pre_fsb_pad + orig_fsb_bytes
                new_fsb_abs = len(out) + 8 + len(pre_fsb_pad)
            else:
                body_start = len(out) + 8
                pad_needed = (-body_start) % 32
                new_ck_body = (b"\x00" * pad_needed) + orig_fsb_bytes
                new_fsb_abs = body_start + pad_needed
            out.extend(b"SND ")
            out.extend(struct.pack("<I", len(new_ck_body)))
            out.extend(new_ck_body)
            if len(new_ck_body) % 2 == 1:
                out.append(0)
            sndh_vals[1 + k * 2] = new_fsb_abs
            sndh_vals[2 + k * 2] = len(orig_fsb_bytes)

    struct.pack_into(f"<{len(sndh_vals)}I", out, sndh_pos + 8, *sndh_vals)
    struct.pack_into("<I", out, 4, len(out) - 8)
    dst_assets.parent.mkdir(parents=True, exist_ok=True)
    dst_assets.write_bytes(out)

    _, sub_to_guid = parse_assets_bank_fsb0_index(src_assets)
    mdata = bytearray(src_meta.read_bytes())

    wais_tag = mdata.find(b"WAIS")
    tlns_tag = mdata.find(b"TLNS")
    tlns_patched = 0
    tlns_skipped_sliced = 0
    tlns_extended = 0
    tlns_shortened = 0
    shared_events_remapped = 0

    if wais_tag >= 8 and tlns_tag >= 8:
        wais_sz = struct.unpack_from("<I", mdata, wais_tag - 4)[0]
        wais_end = wais_tag + wais_sz
        wav_to_insts: dict[bytes, list[bytes]] = {}
        inst_to_inst_body_off: dict[bytes, tuple[int, int]] = {}

        p = wais_tag + 4
        while p < wais_end:
            idx = mdata.find(b"WAIB", p, wais_end)
            if idx == -1:
                break
            sz = struct.unpack_from("<I", mdata, idx + 4)[0]
            if sz >= 32:
                ig = bytes(mdata[idx + 8 : idx + 24])
                wg = bytes(mdata[idx + 24 : idx + 40])
                wav_to_insts.setdefault(wg, []).append(ig)
                # Locate sibling INST chunk right after WAIB inside the same LIST(WAIT)
                after_waib = idx + 8 + sz + (sz % 2)
                if after_waib + 8 <= wais_end and mdata[after_waib : after_waib + 4] == b"INST":
                    isz = struct.unpack_from("<I", mdata, after_waib + 4)[0]
                    inst_to_inst_body_off[ig] = (after_waib + 8, isz)
            p = idx + 8 + max(sz, 1)

        tlns_sz = struct.unpack_from("<I", mdata, tlns_tag - 4)[0]
        tlns_start = tlns_tag + 4
        tlns_end = tlns_tag + tlns_sz

        # 1. Patch shared-subsound WAIB instances: update INST[114:118] start_offset_ticks & TLNS length
        for ig, spatch in shared_inst_patches.items():
            inst_loc = inst_to_inst_body_off.get(ig)
            if inst_loc is not None:
                ibody_off, isz = inst_loc
                if isz >= INST_MIN_SIZE:
                    struct.pack_into("<I", mdata, ibody_off + INST_START_OFFSET_BYTE, int(spatch["start_offset_ticks"]))
                    shared_events_remapped += 1

            if spatch["update_tlns"]:
                target_ticks = int(spatch["tl_len_ticks"])
                search_pos = tlns_start
                while True:
                    off = mdata.find(ig, search_pos, tlns_end)
                    if off == -1:
                        break
                    _start_t, len_t = struct.unpack_from("<II", mdata, off + 16)
                    if target_ticks != len_t:
                        struct.pack_into("<I", mdata, off + 20, target_ticks)
                        tlns_patched += 1
                        if target_ticks > len_t:
                            tlns_extended += 1
                        else:
                            tlns_shortened += 1
                    search_pos = off + 24

        # 2. Patch standard single-event subsounds (existing logic 100% preserved)
        for sub_idx, info in replaced_meta.items():
            if info.get("is_shared_master"):
                continue
            wg = sub_to_guid.get(sub_idx)
            if not wg:
                continue
            orig_ms = info["orig_ms"]
            new_ms = info["new_ms"]
            target_ticks = max(2400, int(math.ceil((new_ms + 15.0) * 48.0)))

            for ig in wav_to_insts.get(wg, []):
                if ig in shared_inst_patches:
                    continue
                search_pos = tlns_start
                while True:
                    off = mdata.find(ig, search_pos, tlns_end)
                    if off == -1:
                        break
                    start_t, len_t = struct.unpack_from("<II", mdata, off + 16)
                    orig_tl_ms = len_t / 48.0
                    is_sliced = (start_t > 0) or (orig_tl_ms < orig_ms * 0.70 and orig_ms - orig_tl_ms > 200.0)
                    if is_sliced:
                        if target_ticks < len_t:
                            struct.pack_into("<I", mdata, off + 20, target_ticks)
                            tlns_patched += 1
                            tlns_shortened += 1
                        else:
                            tlns_skipped_sliced += 1
                    else:
                        if target_ticks != len_t:
                            struct.pack_into("<I", mdata, off + 20, target_ticks)
                            tlns_patched += 1
                            if target_ticks > len_t:
                                tlns_extended += 1
                            else:
                                tlns_shortened += 1
                    search_pos = off + 24

    dst_meta.write_bytes(mdata)
    elapsed = time.perf_counter() - t0
    replaced_events_total = sum(
        sum(1 for sl in info["shared_slices"] if sl["is_replaced"])
        if info.get("is_shared_master")
        else 1
        for info in replaced_meta.values()
    )
    return {
        "bank_stem": src_meta.stem,
        "target_snd_idx": target_snd_idx,
        "total_subsounds": num_samples,
        "replaced_count": len(replaced_meta),
        "replaced_events_count": replaced_events_total,
        "shared_subsounds_merged": len(shared_encoded_map),
        "shared_events_remapped": shared_events_remapped,
        "tlns_patched": tlns_patched,
        "tlns_extended": tlns_extended,
        "tlns_shortened": tlns_shortened,
        "tlns_skipped_sliced": tlns_skipped_sliced,
        "out_assets_bytes": len(out),
        "out_meta_bytes": len(mdata),
        "elapsed_sec": round(elapsed, 2),
        "preprocess_notes": preprocess_notes,
        "warnings": voice_warnings,
        "replaced_meta": replaced_meta,
    }


def verify_repacked_bank_pair(
    cfg: ProjectConfig,
    built_meta: Path,
    built_assets: Path,
    replaced_meta: dict[int, dict[str, Any]],
    *,
    min_snr_db: float = MIN_VERIFY_SNR_DB,
    target_snd_idx: int = 0,
) -> dict[str, Any]:
    """
    Verify repacked (.bank, .assets.bank) offline via official fmodstudio.dll
    and enforce strict SNR quality gate against anti-pop distortion.
    """
    dll_dir = cfg.fmod_dll_dir
    fmod_dir = cfg.fmod_desktop_dir
    os.add_dll_directory(str(dll_dir))
    fmod = ctypes.CDLL(str(dll_dir / "fmodstudio.dll"))

    sys_ptr = ctypes.c_void_p()
    fmod.FMOD_Studio_System_Create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
    fmod.FMOD_Studio_System_Create.restype = ctypes.c_int
    rc = fmod.FMOD_Studio_System_Create(ctypes.byref(sys_ptr), FMOD_VERSION_DEFAULT)
    if rc != 0:
        raise RuntimeError(f"FMOD_Studio_System_Create failed: rc={rc}")

    try:
        core_ptr = ctypes.c_void_p()
        fmod.FMOD_Studio_System_GetCoreSystem.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        fmod.FMOD_Studio_System_GetCoreSystem(sys_ptr, ctypes.byref(core_ptr))
        fmod.FMOD_System_SetOutput.argtypes = [ctypes.c_void_p, ctypes.c_int]
        fmod.FMOD_System_SetOutput(core_ptr, 2)

        fmod.FMOD_Studio_System_Initialize.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
        fmod.FMOD_Studio_System_Initialize.restype = ctypes.c_int
        rc = fmod.FMOD_Studio_System_Initialize(sys_ptr, 64, 0, 0, None)
        if rc != 0:
            raise RuntimeError(f"FMOD_Studio_System_Initialize failed: rc={rc}")

        fmod.FMOD_Studio_System_LoadBankFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
        fmod.FMOD_Studio_System_LoadBankFile.restype = ctypes.c_int
        bank_handles = {}
        for p in [fmod_dir / "Master.bank", fmod_dir / "Master.strings.bank", built_meta, built_assets]:
            bp = ctypes.c_void_p()
            rc = fmod.FMOD_Studio_System_LoadBankFile(sys_ptr, str(p).encode("utf-8"), 0, ctypes.byref(bp))
            if rc != 0:
                raise RuntimeError(f"FMOD_Studio_System_LoadBankFile failed (rc={rc}) for {p.name}")
            bank_handles[p.name] = bp

        ev_cnt = ctypes.c_int()
        fmod.FMOD_Studio_Bank_GetEventCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        fmod.FMOD_Studio_Bank_GetEventCount(bank_handles[built_meta.name], ctypes.byref(ev_cnt))

        adata = built_assets.read_bytes()
        sndh_pos = adata.find(b"SNDH", 0, 120000)
        sndh_sz = struct.unpack_from("<I", adata, sndh_pos + 4)[0]
        sndh_vals = struct.unpack_from(f"<{sndh_sz // 4}I", adata, sndh_pos + 8)
        n_snds = (len(sndh_vals) - 1) // 2

        fmod.FMOD_System_CreateSound.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint,
            ctypes.POINTER(_FMOD_CREATESOUNDEXINFO), ctypes.POINTER(ctypes.c_void_p),
        ]
        fmod.FMOD_System_CreateSound.restype = ctypes.c_int
        fmod.FMOD_Sound_GetNumSubSounds.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        fmod.FMOD_Sound_GetSubSound.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        fmod.FMOD_Sound_GetLength.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.c_uint]
        fmod.FMOD_Sound_Lock.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
        ]
        fmod.FMOD_Sound_Unlock.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
        fmod.FMOD_Sound_Release.argtypes = [ctypes.c_void_p]

        snd_counts: list[int] = []
        snr_checks: list[tuple[str, float]] = []
        shared_event_checks: list[dict[str, Any]] = []
        shared_indices = sorted(i for i, info in replaced_meta.items() if info.get("is_shared_master"))
        single_indices = sorted(i for i, info in replaced_meta.items() if not info.get("is_shared_master"))
        if len(single_indices) > 8:
            step = max(1, len(single_indices) // 8)
            single_indices = single_indices[::step][:8]
        spot_indices = sorted(set(single_indices) | set(shared_indices))

        fmod.FMOD_Studio_System_GetEvent.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        fmod.FMOD_Studio_System_GetEvent.restype = ctypes.c_int
        fmod.FMOD_Studio_EventDescription_GetLength.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        fmod.FMOD_Studio_EventDescription_GetLength.restype = ctypes.c_int

        for sub_idx in shared_indices:
            for sl in replaced_meta[sub_idx].get("shared_slices") or []:
                epath = str(sl.get("event_path") or "")
                if not epath:
                    continue
                ed = ctypes.c_void_p()
                erc = fmod.FMOD_Studio_System_GetEvent(sys_ptr, epath.encode("utf-8"), ctypes.byref(ed))
                if erc != 0:
                    raise RuntimeError(f"共享切片事件加载失败: {epath} (rc={erc})")
                elen = ctypes.c_int()
                fmod.FMOD_Studio_EventDescription_GetLength(ed, ctypes.byref(elen))
                exp_ms = float(sl.get("expected_event_len_ms") or 0.0)
                if sl.get("is_replaced") and exp_ms > 0 and abs(elen.value - exp_ms) > 50.0:
                    raise RuntimeError(
                        f"共享切片事件时长校验失败: {epath} api_len={elen.value}ms != expected={exp_ms:.1f}ms"
                    )
                shared_event_checks.append(
                    {
                        "event_path": epath,
                        "api_length_ms": int(elen.value),
                        "expected_ms": round(exp_ms, 1),
                        "start_offset_ms": round(int(sl.get("start_offset_ticks") or 0) / 48.0, 1),
                        "is_replaced": bool(sl.get("is_replaced")),
                    }
                )

        for k in range(n_snds):
            off = sndh_vals[1 + k * 2]
            sz = sndh_vals[2 + k * 2]
            fsb = adata[off : off + sz]
            ex = _FMOD_CREATESOUNDEXINFO()
            ex.cbsize = ctypes.sizeof(_FMOD_CREATESOUNDEXINFO)
            ex.length = len(fsb)
            sp = ctypes.c_void_p()
            rc = fmod.FMOD_System_CreateSound(core_ptr, fsb, 0x00000802, ctypes.byref(ex), ctypes.byref(sp))
            if rc != 0:
                raise RuntimeError(f"Core CreateSound failed (rc={rc}) for SND #{k} in {built_assets.name}")
            ns = ctypes.c_int()
            fmod.FMOD_Sound_GetNumSubSounds(sp, ctypes.byref(ns))
            snd_counts.append(ns.value)

            if k == target_snd_idx:
                for sub_idx in spot_indices:
                    sub = ctypes.c_void_p()
                    rc = fmod.FMOD_Sound_GetSubSound(sp, sub_idx, ctypes.byref(sub))
                    if rc != 0 or not sub.value:
                        raise RuntimeError(
                            f"FMOD_Sound_GetSubSound 失败 (rc={rc}, sub_idx={sub_idx}) in {built_assets.name}"
                        )
                    plen = ctypes.c_uint()
                    rc = fmod.FMOD_Sound_GetLength(sub, ctypes.byref(plen), 2)
                    if rc != 0:
                        raise RuntimeError(
                            f"FMOD_Sound_GetLength 失败 (rc={rc}, sub_idx={sub_idx}) in {built_assets.name}"
                        )
                    p1, p2, l1, l2 = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_uint(), ctypes.c_uint()
                    rc = fmod.FMOD_Sound_Lock(
                        sub, 0, plen.value * 2, ctypes.byref(p1), ctypes.byref(p2), ctypes.byref(l1), ctypes.byref(l2)
                    )
                    if rc != 0 or not p1.value:
                        raise RuntimeError(
                            f"FMOD_Sound_Lock 失败 (rc={rc}, sub_idx={sub_idx}, bytes={plen.value * 2}) in {built_assets.name}"
                        )
                    try:
                        dec = struct.unpack(f"<{l1.value // 2}h", ctypes.string_at(p1.value, l1.value))
                    finally:
                        rc_u = fmod.FMOD_Sound_Unlock(sub, p1, p2, l1, l2)
                        if rc_u != 0:
                            raise RuntimeError(
                                f"FMOD_Sound_Unlock 失败 (rc={rc_u}, sub_idx={sub_idx}) in {built_assets.name}"
                            )

                    info = replaced_meta[sub_idx]
                    if info.get("is_shared_master"):
                        for sl in info.get("shared_slices") or []:
                            if not sl.get("is_replaced"):
                                continue
                            orig_seg = sl.get("clean_pcm")
                            if not orig_seg:
                                continue
                            s0 = int(sl["seg_start_sample"])
                            slen = int(sl["seg_len_samples"])
                            dec_seg = dec[s0 : s0 + slen]
                            n = min(len(orig_seg), len(dec_seg))
                            if n <= 0:
                                raise RuntimeError(f"共享切片解码区间越界: {sl.get('event_stem')}")
                            sig_p = sum(x * x for x in orig_seg[:n])
                            err_p = sum((orig_seg[j] - dec_seg[j]) ** 2 for j in range(n))
                            if sig_p > 0:
                                snr = 10.0 * math.log10(sig_p / max(err_p, 1))
                                snr_rounded = round(snr, 2)
                                snr_checks.append((str(sl.get("event_stem") or info["name"]), snr_rounded))
                                if snr < min_snr_db:
                                    raise RuntimeError(
                                        f"共享切片语音校验未通过（防爆音拦截）: {sl.get('event_stem')} "
                                        f"SNR={snr_rounded}dB < 阈值 {min_snr_db}dB"
                                    )
                    else:
                        orig = info.get("clean_pcm")
                        if orig is None:
                            orig, _ = load_wav_pcm16_mono(Path(info["wav_path"]))
                        n = min(len(orig), len(dec))
                        sig_p = sum(x * x for x in orig[:n])
                        err_p = sum((orig[j] - dec[j]) ** 2 for j in range(n))
                        if sig_p > 0:
                            snr = 10.0 * math.log10(sig_p / max(err_p, 1))
                            snr_rounded = round(snr, 2)
                            snr_checks.append((info["name"], snr_rounded))
                            if snr < min_snr_db:
                                raise RuntimeError(
                                    f"语音校验未通过（防爆音拦截）: {info['name']} "
                                    f"SNR={snr_rounded}dB < 阈值 {min_snr_db}dB"
                                )

            fmod.FMOD_Sound_Release(sp)

        return {
            "studio_load_ok": True,
            "event_count": ev_cnt.value,
            "snd_subsound_counts": snd_counts,
            "snr_spot_checks": snr_checks,
            "shared_event_checks": shared_event_checks,
        }
    finally:
        fmod.FMOD_Studio_System_Release.argtypes = [ctypes.c_void_p]
        fmod.FMOD_Studio_System_Release(sys_ptr)

