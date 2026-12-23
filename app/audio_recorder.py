"""麦克风录音模块：独立会话隔离、零阻塞关流、按名称抗重启漂移与 0 帧自动自愈重连。"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import sounddevice as sd

from .runtime import get_logger

log = get_logger("audio")

TARGET_SAMPLE_RATE = 16000
_LEVEL_EMIT_INTERVAL_SEC = 0.04  # 25fps，顺滑且减轻队列压力
_STALL_WATCHDOG_SEC = 0.85  # 若打开流 0.85s 内 0 帧回调，判定驱动/设备挂起并自动自愈重连

_PA_LOCK = threading.Lock()


@dataclass
class _RecordingSession:
    """单次录音的隔离上下文，确保旧音频流异步关闭时绝不污染新会话。"""

    sample_rate: int
    start_ts: float
    active: bool = True
    auto_stop_fired: bool = False
    last_level_ts: float = 0.0
    frames_received: int = 0
    recovered: bool = False
    chunks: list[np.ndarray] = field(default_factory=list)


def reinit_audio_backend() -> bool:
    """重新初始化底层 PortAudio，解决 Win10 重启/开机自启早于声卡就绪或热插拔导致的设备表过期。"""
    with _PA_LOCK:
        try:
            sd._terminate()
        except Exception:
            pass
        try:
            sd._initialize()
            return True
        except Exception:
            log.exception("PortAudio 重新初始化失败")
            return False


def list_input_devices(refresh: bool = False) -> list[tuple[int, str]]:
    """返回可用的音频输入设备列表: [(device_index, display_name), ...]。"""
    if refresh:
        reinit_audio_backend()
    devices: list[tuple[int, str]] = []
    try:
        hostapis = sd.query_hostapis()
        all_devs = sd.query_devices()
        default_api = sd.default.hostapi
        seen_names: set[str] = set()
        for idx, dev in enumerate(all_devs):
            if dev.get("max_input_channels", 0) <= 0:
                continue
            if dev.get("hostapi") != default_api:
                continue
            name = str(dev.get("name", f"Device {idx}")).strip()
            if name in seen_names:
                continue
            seen_names.add(name)
            api_name = hostapis[dev["hostapi"]]["name"] if dev["hostapi"] < len(hostapis) else ""
            label = f"{name} ({api_name})" if api_name else name
            devices.append((idx, label))
    except Exception:
        log.exception("枚举音频输入设备失败")
    return devices


def resolve_device_index(
    device_index: int | None,
    device_name: str | None,
    available: list[tuple[int, str]] | None = None,
) -> int | None:
    """优先按设备名称定位最新索引，避免 Windows 重启后设备序号漂移指向空设备。"""
    if device_name is None and device_index is None:
        return None
    devs = list_input_devices(refresh=False) if available is None else available
    if device_name:
        for idx, label in devs:
            if label == device_name or label.startswith(device_name):
                return idx
        log.warning("配置的麦克风 '%s' 当前不可用，自动回退至系统默认麦克风", device_name)
        return None
    if device_index is not None:
        valid_ids = {idx for idx, _ in devs}
        if device_index in valid_ids:
            return device_index
        log.warning("配置的麦克风索引 %s 已失效，自动回退至系统默认麦克风", device_index)
        return None
    return None


def _resample_linear(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or audio.size == 0:
        return audio.astype(np.float32, copy=False)
    dst_len = int(round(audio.size * dst_sr / src_sr))
    if dst_len <= 0:
        return np.zeros(0, dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


class AudioRecorder:
    def __init__(
        self,
        device_index: int | None = None,
        device_name: str | None = None,
        max_seconds: int = 120,
        on_level: Callable[[float, float], None] | None = None,
        on_auto_stop: Callable[[], None] | None = None,
    ) -> None:
        self._device_index = device_index
        self._device_name = device_name
        self._max_seconds = max_seconds
        self._on_level = on_level
        self._on_auto_stop = on_auto_stop

        self._lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._session: _RecordingSession | None = None
        self._watchdog: threading.Timer | None = None
        self._close_done = threading.Event()
        self._close_done.set()

    @property
    def is_recording(self) -> bool:
        session = self._session
        return session is not None and session.active

    def set_device(self, device_index: int | None, device_name: str | None = None) -> None:
        self._device_index = device_index
        self._device_name = device_name

    def _make_callback(self, session: _RecordingSession):
        on_level = self._on_level
        on_auto_stop = self._on_auto_stop
        max_seconds = self._max_seconds

        def _callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if not session.active:
                return
            mono = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()
            session.chunks.append(mono)
            session.frames_received += mono.size

            now = time.monotonic()
            elapsed = now - session.start_ts

            if on_level is not None and (now - session.last_level_ts >= _LEVEL_EMIT_INTERVAL_SEC):
                session.last_level_ts = now
                if mono.size:
                    rms = math.sqrt(float(np.dot(mono, mono)) / mono.size)
                else:
                    rms = 0.0
                level = min(1.0, max(0.0, rms * 10.0))
                on_level(level, elapsed)

            if elapsed >= max_seconds and not session.auto_stop_fired:
                session.auto_stop_fired = True
                if on_auto_stop is not None:
                    threading.Thread(target=on_auto_stop, daemon=True).start()

        return _callback

    def _open_stream(
        self,
        callback,
        force_native_sr: bool = False,
        use_default_device: bool = False,
    ) -> tuple[sd.InputStream, int]:
        dev_idx = (
            None
            if use_default_device
            else resolve_device_index(self._device_index, self._device_name)
        )

        # 使用 blocksize=0 让驱动自动选择最佳兼容帧长，避免 Win10 老 MME 驱动挂起不推回调
        if not force_native_sr:
            try:
                stream = sd.InputStream(
                    samplerate=TARGET_SAMPLE_RATE,
                    channels=1,
                    dtype="float32",
                    blocksize=0,
                    device=dev_idx,
                    callback=callback,
                )
                return stream, TARGET_SAMPLE_RATE
            except Exception:
                pass

        dev_info = sd.query_devices(dev_idx, kind="input")
        chosen_sr = int(dev_info.get("default_samplerate", 44100))
        stream = sd.InputStream(
            samplerate=chosen_sr,
            channels=1,
            dtype="float32",
            blocksize=0,
            device=dev_idx,
            callback=callback,
        )
        return stream, chosen_sr

    def _cancel_watchdog_locked(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

    def _watchdog_recover(self, expected_session: _RecordingSession) -> None:
        """若录音启动 0.85s 内仍 0 帧回调（典型 Win10 重启后设备表过期/MME 挂起），自动重建重连。"""
        with self._lock:
            if (
                self._session is not expected_session
                or not expected_session.active
                or expected_session.frames_received > 0
                or expected_session.recovered
            ):
                return
            expected_session.recovered = True
            stalled_stream = self._stream
            self._stream = None

        log.warning("检测到麦克风流 %.2fs 内 0 帧回调（可能重启后驱动未就绪或 MME 挂起），正在自动重建音频流...", _STALL_WATCHDOG_SEC)

        if stalled_stream is not None:
            try:
                stalled_stream.abort()
            except Exception:
                pass
            try:
                stalled_stream.close()
            except Exception:
                pass

        reinit_audio_backend()

        with self._lock:
            if self._session is not expected_session or not expected_session.active:
                return
            try:
                callback = self._make_callback(expected_session)
                new_stream, chosen_sr = self._open_stream(
                    callback,
                    force_native_sr=True,
                    use_default_device=True,
                )
                expected_session.sample_rate = chosen_sr
                expected_session.start_ts = time.monotonic()
                self._stream = new_stream
                new_stream.start()
                log.info("麦克风流自动重连成功 (native_sr=%dHz, default device)", chosen_sr)
            except Exception:
                log.exception("麦克风流自动重连失败")

    def start(self) -> None:
        self._close_done.wait(timeout=0.6)
        with self._lock:
            if self._session is not None and self._session.active:
                return
            self._cancel_watchdog_locked()
            session = _RecordingSession(sample_rate=TARGET_SAMPLE_RATE, start_ts=time.monotonic())
            callback = self._make_callback(session)
            try:
                stream, chosen_sr = self._open_stream(callback)
            except Exception:
                # 若首次打开失败（例如重启后设备表过期），刷新 PortAudio 后以系统默认设备重试一次
                log.warning("首次打开麦克风失败，正在刷新音频后端并回退至默认设备重试...")
                reinit_audio_backend()
                stream, chosen_sr = self._open_stream(
                    callback, force_native_sr=True, use_default_device=True
                )

            session.sample_rate = chosen_sr
            session.start_ts = time.monotonic()
            self._session = session
            self._stream = stream
            stream.start()

            timer = threading.Timer(_STALL_WATCHDOG_SEC, self._watchdog_recover, args=(session,))
            timer.daemon = True
            timer.name = "AudioWatchdog"
            self._watchdog = timer
            timer.start()

    def _close_stream_async(self, stream: sd.InputStream) -> None:
        try:
            stream.abort()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass
        finally:
            self._close_done.set()

    def stop(self) -> tuple[np.ndarray, float]:
        """零阻塞停止录音：立刻冻结当前会话并取出音频，后台异步释放麦克风句柄。"""
        with self._lock:
            self._cancel_watchdog_locked()
            session = self._session
            if session is None or not session.active:
                return np.zeros(0, dtype=np.float32), 0.0
            session.active = False
            elapsed = time.monotonic() - session.start_ts
            stream = self._stream
            self._stream = None
            self._session = None

        if stream is not None:
            self._close_done.clear()
            threading.Thread(
                target=self._close_stream_async,
                args=(stream,),
                name="AudioCloseThread",
                daemon=True,
            ).start()

        chunks = list(session.chunks)
        if not chunks:
            return np.zeros(0, dtype=np.float32), elapsed

        audio = np.concatenate(chunks, axis=0).astype(np.float32, copy=False)
        if session.sample_rate != TARGET_SAMPLE_RATE:
            audio = _resample_linear(audio, session.sample_rate, TARGET_SAMPLE_RATE)
        return audio, elapsed

    def cancel(self) -> None:
        """取消录音并丢弃音频缓冲。"""
        self.stop()
