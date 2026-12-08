"""麦克风录音模块：独立会话隔离防串台、零阻塞异步关流、40ms 电平节流与自动重采样。"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import sounddevice as sd

TARGET_SAMPLE_RATE = 16000
_LEVEL_EMIT_INTERVAL_SEC = 0.04  # 25fps，足够顺滑且减少一半队列压力


@dataclass
class _RecordingSession:
    """单次录音的隔离上下文，确保旧音频流异步关闭时绝不污染新会话。"""

    sample_rate: int
    start_ts: float
    active: bool = True
    auto_stop_fired: bool = False
    last_level_ts: float = 0.0
    chunks: list[np.ndarray] = field(default_factory=list)


def list_input_devices() -> list[tuple[int, str]]:
    """返回可用的音频输入设备列表: [(device_index, display_name), ...]。"""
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
        pass
    return devices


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
        max_seconds: int = 120,
        on_level: Callable[[float, float], None] | None = None,
        on_auto_stop: Callable[[], None] | None = None,
    ) -> None:
        self._device_index = device_index
        self._max_seconds = max_seconds
        self._on_level = on_level
        self._on_auto_stop = on_auto_stop

        self._lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._session: _RecordingSession | None = None
        self._close_done = threading.Event()
        self._close_done.set()

    @property
    def is_recording(self) -> bool:
        session = self._session
        return session is not None and session.active

    def set_device(self, device_index: int | None) -> None:
        self._device_index = device_index

    def _make_callback(self, session: _RecordingSession):
        on_level = self._on_level
        on_auto_stop = self._on_auto_stop
        max_seconds = self._max_seconds

        def _callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if not session.active:
                return
            mono = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()
            session.chunks.append(mono)

            now = time.monotonic()
            elapsed = now - session.start_ts

            if on_level is not None and (now - session.last_level_ts >= _LEVEL_EMIT_INTERVAL_SEC):
                session.last_level_ts = now
                if mono.size:
                    # np.dot 避免创建临时平方数组，降低实时回调分配开销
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

    def _open_stream(self, callback) -> tuple[sd.InputStream, int]:
        try:
            stream = sd.InputStream(
                samplerate=TARGET_SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=320,
                device=self._device_index,
                callback=callback,
            )
            return stream, TARGET_SAMPLE_RATE
        except Exception:
            dev_info = sd.query_devices(self._device_index, kind="input")
            chosen_sr = int(dev_info.get("default_samplerate", 44100))
            stream = sd.InputStream(
                samplerate=chosen_sr,
                channels=1,
                dtype="float32",
                blocksize=max(256, chosen_sr // 50),
                device=self._device_index,
                callback=callback,
            )
            return stream, chosen_sr

    def start(self) -> None:
        self._close_done.wait(timeout=0.6)
        with self._lock:
            if self._session is not None and self._session.active:
                return
            session = _RecordingSession(sample_rate=TARGET_SAMPLE_RATE, start_ts=time.monotonic())
            callback = self._make_callback(session)
            stream, chosen_sr = self._open_stream(callback)
            session.sample_rate = chosen_sr
            session.start_ts = time.monotonic()
            self._session = session
            self._stream = stream
            stream.start()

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

        # 取快照拷贝，防止最后一次正在退出的回调与 concatenate 并发迭代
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
