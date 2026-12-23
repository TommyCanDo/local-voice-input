"""本地离线语音输入后台工具主程序。"""

from __future__ import annotations

import ctypes
import threading
import time
import winsound
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import __version__
from .asr_engine import SenseVoiceEngine
from .audio_recorder import AudioRecorder
from .config import HOTKEY_LABELS, LANGUAGE_LABELS, AppConfig, is_autostart_enabled, set_autostart
from .overlay import StatusOverlay
from .runtime import AppState, get_logger, setup_logging
from .text_postprocess import HotwordsProcessor, format_text
from .tray import TrayController
from .win_hotkey import GlobalHotkeyListener
from .win_paste import set_clipboard_text, type_unicode_text
from .win_perf import enable_dpi_awareness, optimize_process_for_low_latency

log = get_logger("main")

MUTEX_NAME = "Local\\AntigravityLocalVoiceInputMutex"
ACTIVATE_EVENT_NAME = "Local\\AntigravityLocalVoiceInputActivateEvent"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
IDLE_PREWARM_SEC = 25.0
MAX_HISTORY_ITEMS = 15

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
_kernel32.CreateMutexW.restype = ctypes.c_void_p
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p]
_kernel32.CreateEventW.restype = ctypes.c_void_p
_kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_wchar_p]
_kernel32.OpenEventW.restype = ctypes.c_void_p
_kernel32.SetEvent.argtypes = [ctypes.c_void_p]
_kernel32.SetEvent.restype = ctypes.c_bool
_kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
_kernel32.WaitForSingleObject.restype = ctypes.c_uint32
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = ctypes.c_bool


def _signal_existing_instance() -> bool:
    """通知已在后台运行的实例弹出无声状态提示，避免用户重复点图标毫无反应。"""
    ev = _kernel32.OpenEventW(EVENT_MODIFY_STATE, False, ACTIVATE_EVENT_NAME)
    if not ev:
        return False
    try:
        return bool(_kernel32.SetEvent(ev))
    finally:
        _kernel32.CloseHandle(ev)

_BEEP_PATTERNS: dict[str, tuple[tuple[int, int], ...]] = {
    "start": ((880, 65),),
    "stop": ((560, 65),),
    "cancel": ((420, 55), (320, 75)),
    "error": ((360, 110),),
}


def _play_beep_async(kind: str, enabled: bool) -> None:
    if not enabled:
        return
    tones = _BEEP_PATTERNS.get(kind)
    if not tones:
        return

    def _run() -> None:
        try:
            for freq, dur in tones:
                winsound.Beep(freq, dur)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


class VoiceInputApp:
    def __init__(self) -> None:
        self.config = AppConfig.load()
        self._state = AppState.LOADING
        self._state_lock = threading.Lock()
        self._history_lock = threading.Lock()
        self._history: list[str] = []
        self._last_infer_ts: float = 0.0
        self._pending_language: str | None = None
        self._stop_event = threading.Event()
        self._activate_handle = _kernel32.CreateEventW(None, False, False, ACTIVATE_EVENT_NAME)
        # 单线程串行执行所有引擎任务（加载 / 推理 / 语言重载），彻底杜绝并发竞争
        self._asr_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ASRWorker")

        self.overlay = StatusOverlay(enabled=self.config.overlay_enabled)
        self.hotwords = HotwordsProcessor()
        self.engine = SenseVoiceEngine(
            language=self.config.language,
            use_itn=self.config.use_itn,
            num_threads=self.config.num_threads,
        )
        self.recorder = AudioRecorder(
            device_index=self.config.device_index,
            device_name=self.config.device_name,
            max_seconds=self.config.max_record_seconds,
            on_level=self.overlay.update_level,
            on_auto_stop=self._on_max_duration_reached,
        )
        self.hotkey = GlobalHotkeyListener(
            hotkey=self.config.hotkey,
            on_toggle=self.toggle_recording,
            on_cancel=self.cancel_recording,
            is_recording_fn=lambda: self._state == AppState.RECORDING,
        )
        self.tray = TrayController(
            config=self.config,
            get_state=lambda: self._state,
            get_history=self._get_history_snapshot,
            on_toggle_recording=self.toggle_recording,
            on_select_hotkey=self._on_select_hotkey,
            on_select_language=self._on_select_language,
            on_select_device=self._on_select_device,
            on_toggle_option=self._on_toggle_option,
            on_toggle_autostart=self._on_toggle_autostart,
            on_copy_history=self._on_copy_history,
            on_quit=self.quit,
        )

    def _get_history_snapshot(self) -> list[str]:
        with self._history_lock:
            return list(self._history)

    def _set_state(self, new_state: AppState) -> None:
        self._state = new_state
        self.tray.update_state(new_state)

    def _on_max_duration_reached(self) -> None:
        if self._state == AppState.RECORDING:
            log.info("达到最长录音时长 (%ds)，自动结束并识别", self.config.max_record_seconds)
            self.toggle_recording()

    def _load_model_worker(self) -> None:
        try:
            t0 = time.perf_counter()
            log.info("正在加载 SenseVoice-Small (INT8) 模型 (threads=%d)...", self.config.num_threads)
            self.engine.load()
            self.engine.warmup()
            self._last_infer_ts = time.monotonic()
            log.info("模型加载并预热完成，耗时 %.2fs", time.perf_counter() - t0)
            with self._state_lock:
                self._set_state(AppState.IDLE)
                pending = self._consume_pending_language_locked()
            self.hotkey.start()
            hk = HOTKEY_LABELS.get(self.config.hotkey, self.config.hotkey)
            self.overlay.show_notice(f"语音输入已就绪 · 按 {hk} 说话", duration_ms=1800)
            if pending is not None:
                self._asr_executor.submit(self._reload_language_worker)
        except Exception:
            log.exception("模型加载失败")
            self.overlay.show_notice("模型加载失败，请检查模型文件", duration_ms=3500)

    def toggle_recording(self) -> None:
        audio: np.ndarray | None = None
        elapsed = 0.0

        with self._state_lock:
            if self._state == AppState.LOADING:
                self.overlay.show_notice("模型正在加载，请稍候...", duration_ms=1200)
                return
            if self._state == AppState.TRANSCRIBING:
                return

            if self._state == AppState.IDLE:
                try:
                    self.recorder.start()
                except Exception:
                    log.exception("无法打开麦克风 (device=%s)", self.config.device_index)
                    _play_beep_async("error", self.config.beep_enabled)
                    self.overlay.show_notice("无法打开麦克风，请在托盘切换设备", duration_ms=2200)
                    return

                self._set_state(AppState.RECORDING)
                hk = HOTKEY_LABELS.get(self.config.hotkey, self.config.hotkey)
                self.overlay.show_recording(hk)
                _play_beep_async("start", self.config.beep_enabled)
                if time.monotonic() - self._last_infer_ts > IDLE_PREWARM_SEC:
                    self._asr_executor.submit(self._idle_prewarm)
                log.debug("开始录音")
                return

            if self._state == AppState.RECORDING:
                audio, elapsed = self.recorder.stop()
                self._set_state(AppState.TRANSCRIBING)
                self.overlay.show_transcribing()
                _play_beep_async("stop", self.config.beep_enabled)
                log.debug("停止录音，时长 %.2fs", elapsed)

        if audio is not None:
            self._asr_executor.submit(self._transcribe_and_paste, audio, elapsed)

    def _idle_prewarm(self) -> None:
        if self._state != AppState.RECORDING:
            return
        try:
            if self.engine.try_warmup():
                self._last_infer_ts = time.monotonic()
        except Exception:
            pass

    def cancel_recording(self) -> None:
        with self._state_lock:
            if self._state != AppState.RECORDING:
                return
            self.recorder.cancel()
            self._set_state(AppState.IDLE)
            pending = self._consume_pending_language_locked()
        _play_beep_async("cancel", self.config.beep_enabled)
        self.overlay.show_notice("已取消本次录音", duration_ms=1000)
        log.debug("已取消录音")
        if pending is not None:
            self._asr_executor.submit(self._reload_language_worker)

    def _process_transcript(self, raw_text: str) -> str:
        text = raw_text
        if text:
            if self.config.hotwords_enabled:
                text = self.hotwords.apply(text)
            if self.config.smart_format_enabled:
                text = format_text(text)
        return text

    def _transcribe_and_paste(self, audio: np.ndarray, elapsed: float) -> None:
        pending_lang: str | None = None
        try:
            if audio.size == 0 and elapsed >= 0.50:
                log.warning("本次录音 (%.2fs) 未收到任何音频帧，请检查麦克风权限或设备", elapsed)
                self.overlay.show_notice("麦克风无音频输入，请右键刷新设备", duration_ms=2200)
                return

            if elapsed < 0.30 or audio.size < 4000:
                self.overlay.show_notice("录音太短，已忽略", duration_ms=1100)
                return

            peak = float(np.max(np.abs(audio)))
            if peak < 0.0035:
                self.overlay.show_notice("未检测到清晰语音", duration_ms=1200)
                return

            t0 = time.perf_counter()
            raw_text = self.engine.transcribe(audio, sample_rate=16000)
            self._last_infer_ts = time.monotonic()
            text = self._process_transcript(raw_text)
            dt_ms = (time.perf_counter() - t0) * 1000
            log.info("识别完成 (%.0fms, audio=%.2fs): %s", dt_ms, elapsed, text)

            if not text:
                self.overlay.hide()
                return

            # 绝对优先：直接无剪贴板上屏，随后立刻隐藏底部提示条
            ok = type_unicode_text(text, wait_modifiers=self.hotkey.needs_modifier_release_wait)
            self.overlay.hide()
            if not ok:
                log.warning("SendInput 自动上屏未完全发送")
                self.overlay.show_notice("自动上屏受阻，请在托盘历史中复制", duration_ms=1600)

            with self._history_lock:
                self._history.insert(0, text)
                del self._history[MAX_HISTORY_ITEMS:]
            self.tray.refresh_menu()
        except Exception:
            log.exception("语音识别或上屏异常")
            _play_beep_async("error", self.config.beep_enabled)
            self.overlay.show_notice("识别出错，请查看 logs/app.log", duration_ms=1800)
        finally:
            with self._state_lock:
                if self._state == AppState.TRANSCRIBING:
                    self._set_state(AppState.IDLE)
                pending_lang = self._consume_pending_language_locked()

        if pending_lang is not None:
            self._asr_executor.submit(self._reload_language_worker)

    def _consume_pending_language_locked(self) -> str | None:
        """必须在持有 _state_lock 且处于 IDLE 时检查：若有待切换语言则转为 LOADING 并返回。"""
        if self._state != AppState.IDLE:
            return None
        target = self._pending_language
        if target is None or target == self.engine.language:
            self._pending_language = None
            return None
        self._set_state(AppState.LOADING)
        return target

    def _reload_language_worker(self) -> None:
        while True:
            with self._state_lock:
                target = self._pending_language
                if target is None or target == self.engine.language:
                    self._pending_language = None
                    if self._state == AppState.LOADING:
                        self._set_state(AppState.IDLE)
                    return
                self._pending_language = None

            try:
                log.info("切换识别语言至 %s...", target)
                self.engine.reload_language(target)
                self.engine.warmup()
                self._last_infer_ts = time.monotonic()
                label = LANGUAGE_LABELS.get(target, target)
                self.overlay.show_notice(f"识别语言：{label}", duration_ms=1400)
            except Exception:
                log.exception("切换识别语言失败 (%s)", target)
                self.overlay.show_notice("切换语言失败，请查看日志", duration_ms=1800)

    def _on_select_hotkey(self, hotkey: str) -> None:
        self.config.hotkey = hotkey
        self.config.save()
        self.hotkey.set_hotkey(hotkey)
        label = HOTKEY_LABELS.get(hotkey, hotkey)
        self.overlay.set_hotkey_label(label)
        self.tray.update_state(self._state)
        self.tray.refresh_menu()
        self.overlay.show_notice(f"快捷键已切换为 {label}", duration_ms=1400)

    def _on_select_language(self, language: str) -> None:
        if self.config.language == language and self._pending_language is None:
            return
        self.config.language = language
        self.config.save()
        self.tray.refresh_menu()

        should_schedule = False
        with self._state_lock:
            self._pending_language = language
            if self._state == AppState.IDLE:
                self._set_state(AppState.LOADING)
                should_schedule = True

        if should_schedule:
            self._asr_executor.submit(self._reload_language_worker)

    def _on_select_device(self, device_info: tuple[int | None, str | None]) -> None:
        device_index, device_name = device_info
        self.config.device_index = device_index
        self.config.device_name = device_name
        self.config.save()
        self.recorder.set_device(device_index, device_name)
        self.tray.refresh_menu()
        self.overlay.show_notice("已切换麦克风设备", duration_ms=1200)

    def _on_toggle_option(self, field: str) -> None:
        current = bool(getattr(self.config, field))
        setattr(self.config, field, not current)
        self.config.save()
        if field == "overlay_enabled":
            self.overlay.set_enabled(self.config.overlay_enabled)
        self.tray.refresh_menu()

    def _on_toggle_autostart(self) -> None:
        new_val = not is_autostart_enabled()
        set_autostart(new_val)
        self.tray.refresh_menu()
        self.overlay.show_notice(
            "已开启开机自启" if new_val else "已关闭开机自启", duration_ms=1300
        )

    def _on_copy_history(self, text: str) -> None:
        set_clipboard_text(text)
        self.overlay.show_notice("已复制历史文本到剪贴板", duration_ms=1200)

    def _activate_listener_loop(self) -> None:
        """监听重复启动信号：用户再次点击图标时在底部无声提示已在后台运行。"""
        ev = self._activate_handle
        if not ev:
            return
        while not self._stop_event.is_set():
            rc = _kernel32.WaitForSingleObject(ev, 500)
            if self._stop_event.is_set():
                return
            if rc == WAIT_OBJECT_0:
                hk = HOTKEY_LABELS.get(self.config.hotkey, self.config.hotkey)
                self.overlay.show_notice(
                    f"已在后台运行（右下角托盘）· 按 {hk} 说话",
                    duration_ms=2200,
                    force=True,
                )

    def quit(self) -> None:
        log.info("正在退出本地语音输入工具...")
        self._stop_event.set()
        if self._activate_handle:
            _kernel32.SetEvent(self._activate_handle)
            _kernel32.CloseHandle(self._activate_handle)
            self._activate_handle = None
        self.hotkey.stop()
        self.recorder.cancel()
        self._asr_executor.shutdown(wait=False, cancel_futures=True)
        self.tray.stop()
        self.overlay.quit()

    def run(self) -> None:
        def _on_ui_ready() -> None:
            self.tray.start()
            threading.Thread(
                target=self._activate_listener_loop, name="ActivateEventThread", daemon=True
            ).start()
            self._asr_executor.submit(self._load_model_worker)

        self.overlay.run_mainloop(on_ready=_on_ui_ready)


def main() -> int:
    setup_logging()
    enable_dpi_awareness()
    eco_ok, prio_ok = optimize_process_for_low_latency()
    log.info("本地语音输入 v%s 启动优化完成: EcoQoS禁用=%s, AboveNormal=%s", __version__, eco_ok, prio_ok)

    mutex = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _signal_existing_instance()
        if mutex:
            _kernel32.CloseHandle(mutex)
        return 0

    try:
        app = VoiceInputApp()
        app.run()
    finally:
        if mutex:
            _kernel32.CloseHandle(mutex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
