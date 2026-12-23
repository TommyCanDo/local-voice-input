"""Windows 系统托盘图标与右键配置菜单（内置单线程有序合并队列，杜绝状态乱序与重复刷新）。"""

from __future__ import annotations

import os
import queue
import threading
from typing import Any, Callable, Iterable

import pystray
from PIL import Image, ImageDraw

from . import __version__
from .audio_recorder import list_input_devices
from .config import (
    CONFIG_PATH,
    HOTKEY_LABELS,
    LANGUAGE_LABELS,
    ROOT_DIR,
    AppConfig,
    is_autostart_enabled,
)
from .runtime import AppState
from .text_postprocess import HOTWORDS_PATH


def create_mic_icon(state: AppState = AppState.IDLE) -> Image.Image:
    """绘制清晰简洁的麦克风托盘图标（64x64 抗锯齿）。"""
    palette = {
        AppState.LOADING: ("#64748B", "#FFFFFF"),
        AppState.IDLE: ("#0EA5E9", "#FFFFFF"),
        AppState.RECORDING: ("#EF4444", "#FFFFFF"),
        AppState.TRANSCRIBING: ("#F59E0B", "#FFFFFF"),
    }
    bg, fg = palette.get(state, palette[AppState.IDLE])

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=bg)
    draw.rounded_rectangle((24, 14, 40, 36), radius=8, fill=fg)
    draw.arc((18, 22, 46, 44), start=0, end=180, fill=fg, width=4)
    draw.line((32, 44, 32, 51), fill=fg, width=4)
    draw.line((23, 51, 41, 51), fill=fg, width=4)
    return img


def _make_action(fn: Callable[[Any], None], value: Any) -> Callable[[Any, Any], None]:
    def _cb(_icon, _item) -> None:
        fn(value)

    return _cb


def _make_checked(get_current: Callable[[], Any], value: Any) -> Callable[[Any], bool]:
    def _chk(_item) -> bool:
        return get_current() == value

    return _chk


def _build_radio_items(
    options: Iterable[tuple[Any, str]],
    get_current: Callable[[], Any],
    on_select: Callable[[Any], None],
) -> list[pystray.MenuItem]:
    return [
        pystray.MenuItem(
            label,
            _make_action(on_select, value),
            checked=_make_checked(get_current, value),
            radio=True,
        )
        for value, label in options
    ]


class TrayController:
    def __init__(
        self,
        config: AppConfig,
        get_state: Callable[[], AppState],
        get_history: Callable[[], list[str]],
        on_toggle_recording: Callable[[], None],
        on_select_hotkey: Callable[[str], None],
        on_select_language: Callable[[str], None],
        on_select_device: Callable[[tuple[int | None, str | None]], None],
        on_toggle_option: Callable[[str], None],
        on_toggle_autostart: Callable[[], None],
        on_copy_history: Callable[[str], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._config = config
        self._get_state = get_state
        self._get_history = get_history
        self._on_toggle_recording = on_toggle_recording
        self._on_select_hotkey = on_select_hotkey
        self._on_select_language = on_select_language
        self._on_select_device = on_select_device
        self._on_toggle_option = on_toggle_option
        self._on_toggle_autostart = on_toggle_autostart
        self._on_copy_history = on_copy_history
        self._on_quit = on_quit

        self._icons = {st: create_mic_icon(st) for st in AppState}
        self._cached_devices: list[tuple[int, str]] = list_input_devices()
        self._tray: pystray.Icon | None = None
        self._work_queue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self._worker: threading.Thread | None = None

    def _refresh_devices(self) -> None:
        self._cached_devices = list_input_devices(refresh=True)
        self.refresh_menu()

    def _build_device_menu(self) -> pystray.Menu:
        options: list[tuple[tuple[int | None, str | None], str]] = [
            ((None, None), "跟随系统默认麦克风"),
            *[((idx, name), name) for idx, name in self._cached_devices],
        ]

        def _is_current_device(val: tuple[int | None, str | None]) -> bool:
            idx, name = val
            if name is None:
                return self._config.device_index is None and self._config.device_name is None
            if self._config.device_name is not None:
                return self._config.device_name == name
            return self._config.device_index == idx

        def _make_dev_checked(val: tuple[int | None, str | None]) -> Callable[[Any], bool]:
            def _chk(_item) -> bool:
                return _is_current_device(val)

            return _chk

        items = [
            pystray.MenuItem(
                label,
                _make_action(self._on_select_device, value),
                checked=_make_dev_checked(value),
                radio=True,
            )
            for value, label in options
        ]
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("刷新麦克风列表", lambda _icon, _item: self._refresh_devices()))
        return pystray.Menu(*items)

    def _build_history_menu(self) -> pystray.Menu:
        history = self._get_history()
        if not history:
            return pystray.Menu(pystray.MenuItem("(暂无识别记录)", None, enabled=False))
        items = [
            pystray.MenuItem(
                text if len(text) <= 26 else text[:25] + "…",
                _make_action(self._on_copy_history, text),
            )
            for text in history[:10]
        ]
        return pystray.Menu(*items)

    def _build_menu(self) -> pystray.Menu:
        def _status_label(_item) -> str:
            st = self._get_state()
            hk = HOTKEY_LABELS.get(self._config.hotkey, self._config.hotkey)
            if st == AppState.LOADING:
                return f"v{__version__} · 正在加载本地模型..."
            if st == AppState.RECORDING:
                return f"● 正在录音 (按 {hk} 结束)"
            if st == AppState.TRANSCRIBING:
                return "正在识别语音..."
            return f"v{__version__} · 就绪 (按 {hk} 开始录音)"

        def _toggle_label(_item) -> str:
            return "停止录音并上屏" if self._get_state() == AppState.RECORDING else "开始录音"

        hotkey_menu = pystray.Menu(
            *_build_radio_items(
                HOTKEY_LABELS.items(),
                get_current=lambda: self._config.hotkey,
                on_select=self._on_select_hotkey,
            )
        )
        language_menu = pystray.Menu(
            *_build_radio_items(
                LANGUAGE_LABELS.items(),
                get_current=lambda: self._config.language,
                on_select=self._on_select_language,
            )
        )

        return pystray.Menu(
            pystray.MenuItem(_status_label, None, enabled=False),
            pystray.MenuItem(_toggle_label, lambda _icon, _item: self._on_toggle_recording(), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("快捷键", hotkey_menu),
            pystray.MenuItem("识别语言", language_menu),
            pystray.MenuItem("麦克风设备", self._build_device_menu()),
            pystray.MenuItem("最近识别 (点击复制)", self._build_history_menu()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "AI 词库纠错 (含中文拼音)",
                lambda _icon, _item: self._on_toggle_option("hotwords_enabled"),
                checked=lambda _item: self._config.hotwords_enabled,
            ),
            pystray.MenuItem(
                "智能排版 (中英空格/短句标点)",
                lambda _icon, _item: self._on_toggle_option("smart_format_enabled"),
                checked=lambda _item: self._config.smart_format_enabled,
            ),
            pystray.MenuItem(
                "底部悬浮提示条",
                lambda _icon, _item: self._on_toggle_option("overlay_enabled"),
                checked=lambda _item: self._config.overlay_enabled,
            ),
            pystray.MenuItem(
                "按键提示音",
                lambda _icon, _item: self._on_toggle_option("beep_enabled"),
                checked=lambda _item: self._config.beep_enabled,
            ),
            pystray.MenuItem(
                "开机自动启动",
                lambda _icon, _item: self._on_toggle_autostart(),
                checked=lambda _item: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开项目目录", lambda _icon, _item: os.startfile(str(ROOT_DIR))),
            pystray.MenuItem(
                "编辑 AI 词库 (hotwords.json)",
                lambda _icon, _item: os.startfile(str(HOTWORDS_PATH)) if HOTWORDS_PATH.exists() else None,
            ),
            pystray.MenuItem(
                "打开配置文件",
                lambda _icon, _item: os.startfile(str(CONFIG_PATH)) if CONFIG_PATH.exists() else None,
            ),
            pystray.MenuItem("退出", lambda _icon, _item: self._on_quit()),
        )

    def _worker_loop(self) -> None:
        while True:
            kind, payload = self._work_queue.get()
            latest_state: AppState | None = payload if kind == "state" else None
            need_menu = kind == "menu"
            should_stop = kind == "stop"

            # 合并同一时刻排队的冗余刷新，仅执行最终状态与一次菜单重建
            while not should_stop:
                try:
                    k, p = self._work_queue.get_nowait()
                except queue.Empty:
                    break
                if k == "stop":
                    should_stop = True
                elif k == "state":
                    latest_state = p
                elif k == "menu":
                    need_menu = True

            if should_stop:
                return

            tray = self._tray
            if not tray:
                continue
            try:
                if latest_state is not None:
                    self._apply_state(tray, latest_state)
                if need_menu:
                    tray.menu = self._build_menu()
                    tray.update_menu()
            except Exception:
                pass

    def _apply_state(self, tray: pystray.Icon, state: AppState) -> None:
        hk = HOTKEY_LABELS.get(self._config.hotkey, self._config.hotkey)
        titles = {
            AppState.LOADING: f"本地语音输入 v{__version__} - 正在加载模型...",
            AppState.IDLE: f"本地语音输入 v{__version__} - 就绪 (按 {hk} 开始/结束)",
            AppState.RECORDING: f"本地语音输入 v{__version__} - 正在录音 (再按 {hk} 结束)",
            AppState.TRANSCRIBING: f"本地语音输入 v{__version__} - 正在识别...",
        }
        tray.icon = self._icons.get(state, self._icons[AppState.IDLE])
        tray.title = titles.get(state, titles[AppState.IDLE])

    def start(self) -> None:
        hk = HOTKEY_LABELS.get(self._config.hotkey, self._config.hotkey)
        self._tray = pystray.Icon(
            name="LocalVoiceInput",
            icon=self._icons[AppState.LOADING],
            title=f"本地语音输入 v{__version__} - 加载中 ({hk})",
            menu=self._build_menu(),
        )
        self._tray.run_detached()
        self._worker = threading.Thread(target=self._worker_loop, name="TrayUpdateThread", daemon=True)
        self._worker.start()

    def update_state(self, state: AppState) -> None:
        """非阻塞有序更新托盘图标与提示文字。"""
        self._work_queue.put(("state", state))

    def refresh_menu(self) -> None:
        """非阻塞有序重建托盘右键菜单。"""
        self._work_queue.put(("menu", None))

    def stop(self) -> None:
        self._work_queue.put(("stop", None))
        if self._tray:
            try:
                self._tray.stop()
            except Exception:
                pass
            self._tray = None
