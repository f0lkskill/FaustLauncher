"""提示音播放（Windows winmm + 简易混音）。

`play_sound` 把 16bit WAV 丢给后台守护线程；线程把多个正在播放的片段按
当前时间偏移叠加成一段新 WAV，再通过 ``PlaySoundW`` 异步播放，从而实现
短音效的重叠。超过 6 层时只保留最新几层；格式不一致时以最新片段为准。
非 16bit WAV 不支持，会打印提示并跳过。
"""

import ctypes
import ctypes.wintypes
import io
import os
import struct
import tempfile
import threading
import time
import wave

SND_FILENAME = 0x00020000
SND_ASYNC = 0x00000001
SND_NODEFAULT = 0x00000002
SND_PURGE = 0x00000040

_winmm = ctypes.WinDLL("winmm", use_last_error=True)
_winmm.PlaySoundW.argtypes = [ctypes.c_wchar_p, ctypes.wintypes.HMODULE, ctypes.c_uint]
_winmm.PlaySoundW.restype = ctypes.c_int

def _playsound_wav(path_or_none, flags):
    """调用 PlaySoundW；返回是否成功，失败时打印 Win32 错误码。"""
    result = _winmm.PlaySoundW(path_or_none, None, flags)
    if not result:
        print(f"PlaySoundW 失败 (error={ctypes.get_last_error()})")
        return False
    return True

_pcm_cache = {}

def _load_pcm(file_path):
    """读 WAV 的 PCM 采样并缓存；非 16bit 返回 samples=None。

    超大文件截到 8MB，避免一次点击占太多内存。
    """
    item = _pcm_cache.get(file_path)
    if item is None:
        with wave.open(file_path, "rb") as wf:
            rate = wf.getframerate()
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
        if len(raw) > 8 * 1024 * 1024:
            raw = raw[:8 * 1024 * 1024]
        samples = list(struct.unpack(f"<{len(raw) // 2}h", raw)) if sw == 2 else None
        item = (rate, nch, sw, samples)
        _pcm_cache[file_path] = item
    return item

class _MixerPlayer(threading.Thread):
    """后台播放线程：把待播片段叠成一段 WAV 后异步播放。"""

    MAX_LAYERS = 6

    def __init__(self):
        """初始化对象状态。"""
        super().__init__(daemon=True, name="sound-player")
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._pending = []
        self._stop_flag = False
        self._layers = []
        self._fmt = None
        self._mix_start = 0.0
        self._expected_end = 0.0
        self._tmp_files = []

    def submit(self, file_path):
        """把音频文件加入待播队列并唤醒播放线程。"""
        with self._lock:
            self._pending.append(file_path)
        self._wake.set()

    def request_stop(self):
        """请求停止：丢掉待播队列并清掉当前混音层。"""
        with self._lock:
            self._stop_flag = True
            self._pending.clear()
        self._wake.set()

    def is_playing(self):
        """按预期结束时间判断当前是否还在播放。"""
        return time.monotonic() < self._expected_end

    def run(self):
        """线程主循环：处理一次队列后等待事件唤醒。"""
        while True:
            try:
                self._process()
            except Exception as e:
                print(f"播放线程异常: {e}")
            self._wake.wait()
            self._wake.clear()

    def _process(self):
        """取出待播项，推进已有片段的播放位置，混音后重新播放。"""
        with self._lock:
            pending = list(self._pending)
            self._pending.clear()
            stop_requested = self._stop_flag
            self._stop_flag = False
            layers = list(self._layers)
            fmt = self._fmt
            mix_start = self._mix_start

        if layers and fmt is not None and mix_start:
            elapsed = time.monotonic() - mix_start
            advance = int(elapsed * fmt[0])
            layers = [(s, c + advance) for s, c in layers]

        if stop_requested:
            layers = []
            fmt = None
            pending = []

        for path in pending:
            try:
                rate, nch, sw, samples = _load_pcm(path)
            except Exception as e:
                print(f"读取音频失败 {path}: {e}")
                continue
            if samples is None:
                print(f"不支持的音频格式（仅支持16bit WAV）: {path}")
                continue
            if fmt is None:
                fmt = (rate, nch, sw)
            if (rate, nch, sw) != fmt:
                layers = [(samples, 0)]
                fmt = (rate, nch, sw)
            else:
                layers.append((samples, 0))
            if len(layers) > self.MAX_LAYERS:
                layers = layers[-self.MAX_LAYERS:]

        if fmt is not None:
            nch = fmt[1]
            layers = [(s, c) for s, c in layers if c * nch < len(s)]

        self._purge()
        if layers and fmt is not None:
            wav_bytes = self._mix_to_wav(layers, fmt)
            self._play_async(wav_bytes)
            with self._lock:
                self._layers = layers
                self._fmt = fmt
                self._mix_start = time.monotonic()
                remaining = max((len(s) - c * fmt[1]) / (fmt[0] * fmt[1])
                                for s, c in layers)
                self._expected_end = self._mix_start + remaining
        else:
            with self._lock:
                self._layers = []
                self._fmt = None
                self._mix_start = 0.0
                self._expected_end = 0.0

    def _mix_to_wav(self, layers, fmt):
        """按各层的已消费采样数对齐叠加，限幅后写成 WAV 字节。"""
        rate, nch, sw = fmt
        total_frames = 0
        for samples, consumed in layers:
            total_frames = max(total_frames, (len(samples) // nch) - consumed)
        total_frames = min(total_frames, 10 * 60 * rate)
        mixed = [0] * (total_frames * nch)
        for samples, consumed in layers:
            off = consumed * nch
            seg = samples[off:off + total_frames * nch]
            for i, v in enumerate(seg):
                mixed[i] += v
        for i in range(len(mixed)):
            v = mixed[i]
            if v > 32767:
                mixed[i] = 32767
            elif v < -32768:
                mixed[i] = -32768
        pcm = struct.pack(f"<{len(mixed)}h", *mixed)
        bio = io.BytesIO()
        with wave.open(bio, "wb") as wf:
            wf.setnchannels(nch)
            wf.setsampwidth(sw)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return bio.getvalue()

    def _purge(self):
        """停掉当前播放并清理上一轮生成的临时 WAV。"""
        _playsound_wav(None, SND_PURGE)
        for p in self._tmp_files:
            try:
                os.remove(p)
            except OSError:
                pass
        self._tmp_files = []

    def _play_async(self, wav_bytes):
        """把混音结果写临时 WAV 并异步播放，路径留到下一轮清理。"""
        fd, path = tempfile.mkstemp(prefix="faust_snd_", suffix=".wav")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes)
            _playsound_wav(path, SND_FILENAME | SND_ASYNC | SND_NODEFAULT)
        except BaseException:
            # 写入或播放失败时清理临时 WAV，再把原始异常交给调用方。
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        self._tmp_files.append(path)

_player = None
_player_lock = threading.Lock()

def _get_player():
    """懒加载全局播放线程（首次调用才启动 daemon 线程）。"""
    global _player
    with _player_lock:
        if _player is None:
            p = _MixerPlayer()
            p.start()
            _player = p
    return _player

def play_sound(file_path):
    """提交一个音频文件到播放队列。

    Returns:
        bool: 文件存在且提交成功为 True；不存在或异常为 False。
    """
    if not file_path or not os.path.exists(file_path):
        print(f"音频文件不存在: {file_path}")
        return False
    try:
        _get_player().submit(file_path)
        return True
    except Exception as e:
        print(f"播放失败: {e}")
        return False

def stop_sound():
    """请求停止所有提示音；总是返回 True，失败只静默忽略。"""
    try:
        _get_player().request_stop()
    except Exception:
        pass
    return True
