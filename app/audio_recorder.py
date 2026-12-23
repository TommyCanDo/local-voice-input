"""麦克风录音模块：独立会话隔离、零阻塞关流、按名称抗重启漂移与跨 HostAPI (MME→WASAPI→DirectSound) 自动自愈。"""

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
_STALL_WATCHDOG_SEC = 0.85  # 若打开流 0.85s 内 0 帧回调，跨音频接口自动自愈重连

_FALLBACK_HOSTAPI_ORDER = ("Windows WASAPI", "Windows DirectSound", "MME")
_MENU_HOSTAPI_KEYWORDS = ("WASAPI", "MME", "DirectSound")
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
    """重新初始化底层 PortAudio，解决重启后或热插拔导致的设备表过期。"""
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


def _find_default_input_for_hostapi(api_keyword: str) -> tuple[int, str] | None:
    """查找指定 HostAPI（如 'Windows WASAPI' / 'Windows DirectSound'）的默认输入设备。"""
    try:
        for api in sd.query_hostapis():
            api_name = str(api.get("name", ""))
            if api_keyword.lower() not in api_name.lower():
                continue
            def_idx = int(api.get("default_input_device", -1))
            if def_idx >= 0:
                return def_idx, api_name
    except Exception:
        pass
    return None


def list_input_devices(refresh: bool = False) -> list[tuple[int, str]]:
    """返回可用的音频输入设备列表（包含 MME 与 WASAPI，便于绕开 Win10 MME 挂起）。"""
    if refresh:
        reinit_audio_backend()
    devices: list[tuple[int, str]] = []
    try:
        hostapis = sd.query_hostapis()
        all_devs = sd.query_devices()
        seen_labels: set[str] = set()
        # 优先列出 MME 与 Windows WASAPI，避免 WDM-KS 兼容性问题与过多重复项
        for api_idx, api in enumerate(hostapis):
            api_name = str(api.get("name", ""))
            if not any(k in api_name for k in ("MME", "WASAPI")):
                continue
            short_api = "WASAPI" if "WASAPI" in api_name else "MME"
            for idx, dev in enumerate(all_devs):
                if dev.get("hostapi") != api_idx or dev.get("max_input_channels", 0) <= 0:
                    continue
                name = str(dev.get("name", f"Device {idx}")).strip()
                if "声音映射器" in name or "Sound Mapper" in name:
                    continue
                label = f"{name} ({short_api})"
                if label in seen_labels:
                    continue
                seen_labels.add(label)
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

        # 若 MME 曾挂起，记住本次会话自动切换成功的 HostAPI（如 "Windows WASAPI"）
        self._preferred_hostapi: str | None = None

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
        self._preferred_hostapi = None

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

    def _open_specific_device(
        self,
        dev_idx: int | None,
        callback,
        prefer_native_format: bool = False,
    ) -> tuple[sd.InputStream, int]:
        dev_info = sd.query_devices(dev_idx, kind="input")
        native_sr = int(dev_info.get("default_samplerate", 44100))
        max_ch = int(dev_info.get("max_input_channels", 1))
        native_ch = min(2, max(1, max_ch))

        # 构造打开尝试顺序：WASAPI/回退优先原生格式，MME 默认优先 16kHz 单声道低开销
        attempts: list[tuple[int, int]] = []
        if prefer_native_format:
            attempts.extend([(native_sr, native_ch), (native_sr, 1), (TARGET_SAMPLE_RATE, 1)])
        else:
            attempts.extend([(TARGET_SAMPLE_RATE, 1), (native_sr, 1), (native_sr, native_ch)])

        last_err: Exception | None = None
        seen: set[tuple[int, int]] = set()
        for sr, ch in attempts:
            if (sr, ch) in seen:
                continue
            seen.add((sr, ch))
            try:
                stream = sd.InputStream(
                    samplerate=sr,
                    channels=ch,
                    dtype="float32",
                    blocksize=0,
                    device=dev_idx,
                    callback=callback,
                )
                return stream, sr
            except Exception as exc:
                last_err = exc
        raise last_err or RuntimeError("无法打开麦克风输入流")

    def _open_stream(self, callback) -> tuple[sd.InputStream, int]:
        # 若用户未指定具体设备且上次已自适应切换到 WASAPI/DirectSound，直接沿用该稳定接口
        if self._device_index is None and self._device_name is None and self._preferred_hostapi:
            found = _find_default_input_for_hostapi(self._preferred_hostapi)
            if found is not None:
                dev_idx, _ = found
                return self._open_specific_device(dev_idx, callback, prefer_native_format=True)

        dev_idx = resolve_device_index(self._device_index, self._device_name)
        is_wasapi = bool(self._device_name and "WASAPI" in self._device_name)
        return self._open_specific_device(dev_idx, callback, prefer_native_format=is_wasapi)

    def _cancel_watchdog_locked(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

    def _close_stream_detached(self, stream: sd.InputStream) -> None:
        """后台异步释放卡死的旧流，绝不阻塞看门狗重连。"""
        try:
            stream.abort()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    def _watchdog_recover(self, expected_session: _RecordingSession) -> None:
        """若 0.85s 内 0 帧回调（典型 Win10 MME 驱动假死），不等待旧流，直接跨 HostAPI 切到 WASAPI/DirectSound。"""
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

        log.warning(
            "检测到麦克风流 %.2fs 内 0 帧回调（Win10 MME 驱动可能挂起），正在跨接口自动切换至 WASAPI/DirectSound...",
            _STALL_WATCHDOG_SEC,
        )

        # 卡死的 MME 流放到独立线程异步关，防止 close() 自身死锁卡住重连
        if stalled_stream is not None:
            threading.Thread(
                target=self._close_stream_detached,
                args=(stalled_stream,),
                name="StalledAudioClose",
                daemon=True,
            ).start()

        callback = self._make_callback(expected_session)
        for api_kw in _FALLBACK_HOSTAPI_ORDER:
            if self._session is not expected_session or not expected_session.active:
                return
            found = _find_default_input_for_hostapi(api_kw)
            if found is None:
                continue
            dev_idx, api_name = found
            try:
                new_stream, chosen_sr = self._open_specific_device(
                    dev_idx, callback, prefer_native_format=True
                )
            except Exception as exc:
                log.warning("尝试回退接口 %s 失败: %s", api_name, exc)
                continue

            with self._lock:
                if self._session is not expected_session or not expected_session.active:
                    self._close_stream_detached(new_stream)
                    return
                expected_session.sample_rate = chosen_sr
                expected_session.start_ts = time.monotonic()
                self._stream = new_stream
                new_stream.start()

            # 给新接口 0.45s 观察是否真的开始推送音频帧
            time.sleep(0.45)
            if expected_session.frames_received > 0:
                self._preferred_hostapi = api_name
                log.info(
                    "麦克风跨接口自愈成功！已切换至 %s (device=%d, sr=%dHz, frames=%d)",
                    api_name,
                    dev_idx,
                    chosen_sr,
                    expected_session.frames_received,
                )
                return

            log.warning("回退接口 %s 仍 0 帧回调，继续尝试下一个音频接口...", api_name)
            with self._lock:
                if self._stream is new_stream:
                    self._stream = None
            threading.Thread(
                target=self._close_stream_detached,
                args=(new_stream,),
                daemon=True,
            ).start()

        log.error("所有音频接口 (WASAPI/DirectSound/MME) 均 0 帧回调，请检查系统默认麦克风或是否硬件静音")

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
                log.warning("首次打开麦克风失败，正在刷新 PortAudio 并尝试 WASAPI/默认设备...")
                reinit_audio_backend()
                found = _find_default_input_for_hostapi("Windows WASAPI")
                dev_idx = found[0] if found else None
                stream, chosen_sr = self._open_specific_device(
                    dev_idx, callback, prefer_native_format=True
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
