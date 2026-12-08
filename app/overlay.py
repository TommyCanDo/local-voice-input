"""轻量级底部悬浮状态胶囊（基于 tkinter + Win32 WS_EX_NOACTIVATE，绝不抢占输入焦点）。"""

from __future__ import annotations

import ctypes
import queue
import tkinter as tk
from ctypes import wintypes
from typing import Callable

user32 = ctypes.windll.user32

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1
MONITOR_DEFAULTTOPRIMARY = 1

TRANSPARENT_KEY = "#010203"
_BAR_WEIGHTS = (0.55, 0.85, 1.0, 0.80, 0.50)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL


def _round_rect(canvas: tk.Canvas, x1: int, y1: int, x2: int, y2: int, r: int, **kwargs) -> int:
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


def _get_active_work_area(fallback_w: int, fallback_h: int) -> tuple[int, int, int, int]:
    """获取当前鼠标所在显示器的工作区 (left, top, right, bottom)，自动避开任务栏。"""
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTOPRIMARY)
        if hmon:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcWork
                if r.right > r.left and r.bottom > r.top:
                    return r.left, r.top, r.right, r.bottom
    return 0, 0, fallback_w, fallback_h


class StatusOverlay:
    """运行在主线程的轻量不抢焦点状态胶囊。跨线程只通过 SimpleQueue 通信，绝对线程安全。"""

    WIDTH = 340
    HEIGHT = 48
    BOTTOM_MARGIN = 28

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled
        self._queue: queue.SimpleQueue[tuple] = queue.SimpleQueue()
        self._root: tk.Tk | None = None
        self._canvas: tk.Canvas | None = None
        self._hwnd: int = 0
        self._visible = False
        self._hide_after_id: str | None = None
        self._state = "idle"
        self._last_sec_shown: int = -1
        self._hint_hotkey = "右 Alt"
        # 预存 (bar_id, x1, x2)，避免每帧查询 canvas.coords 产生额外 Tcl IPC
        self._bars: list[tuple[int, int, int]] = []
        self._dot_id: int = 0
        self._text_id: int = 0
        self._sub_id: int = 0

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self.hide()

    def set_hotkey_label(self, label: str) -> None:
        self._queue.put(("hotkey", label))

    def show_recording(self, hotkey_label: str) -> None:
        if self._enabled:
            self._queue.put(("recording", hotkey_label))

    def update_level(self, level: float, elapsed: float) -> None:
        if self._enabled:
            self._queue.put(("level", level, elapsed))

    def show_transcribing(self) -> None:
        if self._enabled:
            self._queue.put(("transcribing",))

    def show_notice(self, message: str, duration_ms: int = 1600, force: bool = False) -> None:
        if self._enabled or force:
            self._queue.put(("notice", message, duration_ms, force))

    def hide(self) -> None:
        self._queue.put(("hide",))

    def quit(self) -> None:
        self._queue.put(("quit",))

    def _compute_position(self) -> tuple[int, int]:
        fb_w = self._root.winfo_screenwidth() if self._root else 1920
        fb_h = self._root.winfo_screenheight() if self._root else 1080
        left, _top, right, bottom = _get_active_work_area(fb_w, fb_h)
        x = left + (right - left - self.WIDTH) // 2
        y = bottom - self.HEIGHT - self.BOTTOM_MARGIN
        return x, y

    def run_mainloop(self, on_ready: Callable[[], None] | None = None) -> None:
        root = tk.Tk()
        self._root = root
        root.overrideredirect(True)
        root.configure(bg=TRANSPARENT_KEY)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            pass

        x, y = self._compute_position()
        root.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

        canvas = tk.Canvas(
            root,
            width=self.WIDTH,
            height=self.HEIGHT,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill="both", expand=True)
        self._canvas = canvas

        _round_rect(
            canvas,
            2,
            2,
            self.WIDTH - 2,
            self.HEIGHT - 2,
            r=22,
            fill="#18181B",
            outline="#3F3F46",
            width=1,
        )
        self._dot_id = canvas.create_oval(16, 18, 28, 30, fill="#EF4444", outline="")
        self._text_id = canvas.create_text(
            38,
            24,
            anchor="w",
            text="准备就绪",
            fill="#F4F4F5",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self._sub_id = canvas.create_text(
            self.WIDTH - 16,
            24,
            anchor="e",
            text="",
            fill="#A1A1AA",
            font=("Microsoft YaHei UI", 8),
        )

        self._bars = []
        base_x = 166
        for i in range(5):
            bx1 = base_x + i * 7
            bx2 = bx1 + 4
            bar_id = canvas.create_rectangle(
                bx1, 22, bx2, 26, fill="#F87171", outline="", state="hidden"
            )
            self._bars.append((bar_id, bx1, bx2))

        root.update_idletasks()
        self._hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        ex_style = user32.GetWindowLongW(self._hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(
            self._hwnd,
            GWL_EXSTYLE,
            ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
        )
        user32.SetWindowPos(
            self._hwnd,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        self._set_visible(False)

        if on_ready is not None:
            on_ready()

        root.after(80, self._poll_queue)
        root.mainloop()

    def _set_visible(self, visible: bool, force: bool = False) -> None:
        if not self._hwnd:
            return
        if visible and not self._enabled and not force:
            return
        if visible:
            if not self._visible:
                # 仅在从隐藏转为显示时重算当前屏幕居中位置，兼容多显示器与分辨率切换
                x, y = self._compute_position()
                user32.SetWindowPos(
                    self._hwnd,
                    HWND_TOPMOST,
                    x,
                    y,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOACTIVATE,
                )
                user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
                self._visible = True
        else:
            if self._visible:
                user32.ShowWindow(self._hwnd, SW_HIDE)
                self._visible = False

    def _cancel_auto_hide(self) -> None:
        if self._root and self._hide_after_id:
            try:
                self._root.after_cancel(self._hide_after_id)
            except Exception:
                pass
            self._hide_after_id = None

    def _schedule_hide(self, ms: int) -> None:
        self._cancel_auto_hide()
        if self._root:
            self._hide_after_id = self._root.after(ms, lambda: self._set_visible(False))

    def _set_bars_visible(self, show: bool) -> None:
        if not self._canvas:
            return
        st = "normal" if show else "hidden"
        for bar_id, _, _ in self._bars:
            self._canvas.itemconfigure(bar_id, state=st)

    def _update_bars(self, level: float) -> None:
        if not self._canvas:
            return
        cy = 24
        for (bar_id, x1, x2), w in zip(self._bars, _BAR_WEIGHTS):
            half_h = max(2, int(round(2 + min(1.0, level * w) * 11)))
            self._canvas.coords(bar_id, x1, cy - half_h, x2, cy + half_h)

    def _poll_queue(self) -> None:
        if not self._root or not self._canvas:
            return

        latest_level: tuple[float, float] | None = None
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "level":
                    latest_level = (item[1], item[2])
                    continue
                if kind == "hotkey":
                    self._hint_hotkey = item[1]
                elif kind == "recording":
                    self._cancel_auto_hide()
                    self._state = "recording"
                    self._last_sec_shown = 0
                    self._hint_hotkey = item[1]
                    self._canvas.itemconfigure(self._dot_id, fill="#EF4444")
                    self._canvas.itemconfigure(self._text_id, text="录音中 00:00", fill="#F4F4F5")
                    self._canvas.itemconfigure(self._sub_id, text=f"{self._hint_hotkey} 结束 · Esc取消")
                    self._set_bars_visible(True)
                    self._update_bars(0.05)
                    self._set_visible(True)
                elif kind == "transcribing":
                    self._cancel_auto_hide()
                    self._state = "transcribing"
                    self._canvas.itemconfigure(self._dot_id, fill="#F59E0B")
                    self._canvas.itemconfigure(self._text_id, text="正在识别...", fill="#FDE68A")
                    self._canvas.itemconfigure(self._sub_id, text="SenseVoice")
                    self._set_bars_visible(False)
                    self._set_visible(True)
                elif kind == "notice":
                    msg, duration_ms = item[1], item[2]
                    force = bool(item[3]) if len(item) > 3 else False
                    self._state = "notice"
                    self._canvas.itemconfigure(self._dot_id, fill="#94A3B8")
                    self._canvas.itemconfigure(self._text_id, text=msg, fill="#E2E8F0")
                    self._canvas.itemconfigure(self._sub_id, text="")
                    self._set_bars_visible(False)
                    self._set_visible(True, force=force)
                    self._schedule_hide(duration_ms)
                elif kind == "hide":
                    self._cancel_auto_hide()
                    self._state = "idle"
                    self._set_visible(False)
                elif kind == "quit":
                    self._cancel_auto_hide()
                    self._root.destroy()
                    return
        except queue.Empty:
            pass

        if latest_level is not None and self._state == "recording":
            lvl, elapsed = latest_level
            sec = int(elapsed)
            if sec != self._last_sec_shown:
                self._last_sec_shown = sec
                self._canvas.itemconfigure(self._text_id, text=f"录音中 {sec // 60:02d}:{sec % 60:02d}")
            self._update_bars(lvl)

        # 录音/识别时 25ms 高刷跟手，待机时 100ms 极低唤醒以省电防降级
        next_ms = 25 if (self._visible or self._state in ("recording", "transcribing")) else 100
        self._root.after(next_ms, self._poll_queue)
