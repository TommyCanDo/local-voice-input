"""Windows 低级键盘钩子 (WH_KEYBOARD_LL)：常驻无锁分发队列 + 漏 KEYUP 自愈机制。"""

from __future__ import annotations

import ctypes
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable

from .runtime import get_logger

log = get_logger("hotkey")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012

VK_ESCAPE = 0x1B
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_RCONTROL = 0xA3
VK_F8 = 0x77
VK_F9 = 0x78
VK_OEM_3 = 0xC0  # ` / ~ 键

LLKHF_INJECTED = 0x10

# Windows 键盘长按重复间隔最长约 500ms；若两次 DOWN 间隔超过该阈值，
# 说明中间漏掉了 KEYUP（例如锁屏/UAC 弹窗），自动复位防卡死。
_STALE_KEY_DOWN_SEC = 0.65

_SINGLE_KEY_VKS: dict[str, int] = {
    "ralt": VK_RMENU,
    "rctrl": VK_RCONTROL,
    "f8": VK_F8,
    "f9": VK_F9,
}

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p

user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT

user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL

user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class GlobalHotkeyListener:
    """监听全局单键/组合键 Toggle 触发，并在录音中支持 Esc 取消。

    关键特性：
    - 拦截并吞掉单键触发键（如右 Alt），防止 Windows 激活顶部菜单栏抢走输入框焦点。
    - 回调内仅做 O(1) SimpleQueue 入队（<0.01ms），彻底避免被系统超时摘钩或频繁建线程。
    - 具备漏 KEYUP 自愈能力，避免锁屏/UAC 弹窗后热键失灵。
    """

    def __init__(
        self,
        hotkey: str,
        on_toggle: Callable[[], None],
        on_cancel: Callable[[], None],
        is_recording_fn: Callable[[], bool],
        debounce_sec: float = 0.25,
    ) -> None:
        self._hotkey = hotkey
        self._on_toggle = on_toggle
        self._on_cancel = on_cancel
        self._is_recording_fn = is_recording_fn
        self._debounce_sec = debounce_sec

        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._dispatch_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._thread_id: int = 0
        self._hook_id: int | None = None
        self._hook_proc: HOOKPROC | None = None
        self._ready = threading.Event()
        self._key_is_down = False
        self._last_down_msg_ts = 0.0
        self._last_trigger_ts = 0.0

    def set_hotkey(self, hotkey: str) -> None:
        self._hotkey = hotkey
        self._key_is_down = False

    def start(self) -> None:
        if self._hook_thread and self._hook_thread.is_alive():
            return
        self._ready.clear()
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop, name="HotkeyDispatchThread", daemon=True
        )
        self._dispatch_thread.start()
        self._hook_thread = threading.Thread(
            target=self._run_loop, name="HotkeyHookThread", daemon=True
        )
        self._hook_thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)
        self._dispatch_queue.put("stop")
        if self._dispatch_thread and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=1.0)
        self._hook_thread = None
        self._dispatch_thread = None
        self._thread_id = 0

    def _dispatch_loop(self) -> None:
        while True:
            ev = self._dispatch_queue.get()
            if ev == "stop":
                return
            try:
                if ev == "toggle":
                    self._on_toggle()
                elif ev == "cancel":
                    self._on_cancel()
            except Exception:
                log.exception("处理热键事件 %s 时发生异常", ev)

    def _handle_key_down(self, now: float | None = None) -> bool:
        """处理触发键 DOWN 事件（含长按过滤、漏 KEYUP 自愈与防抖），返回是否触发。"""
        ts = time.monotonic() if now is None else now
        if self._key_is_down:
            if ts - self._last_down_msg_ts <= _STALE_KEY_DOWN_SEC:
                # 正常长按自动重复，刷新时间戳并忽略
                self._last_down_msg_ts = ts
                return False
            # 间隔过长说明前一次 KEYUP 丢失，自动复位
            self._key_is_down = False

        self._key_is_down = True
        self._last_down_msg_ts = ts
        if ts - self._last_trigger_ts >= self._debounce_sec:
            self._last_trigger_ts = ts
            self._dispatch_queue.put("toggle")
            return True
        return False

    @staticmethod
    def _alt_is_pressed() -> bool:
        return bool(
            (user32.GetAsyncKeyState(VK_LMENU) & 0x8000)
            or (user32.GetAsyncKeyState(VK_RMENU) & 0x8000)
        )

    def _low_level_handler(self, n_code: int, w_param: int, l_param: int) -> int:
        if n_code >= 0:
            kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            if not (kb.flags & LLKHF_INJECTED):
                vk = kb.vkCode
                is_down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                is_up = w_param in (WM_KEYUP, WM_SYSKEYUP)

                if vk == VK_ESCAPE and is_down and self._is_recording_fn():
                    self._dispatch_queue.put("cancel")
                    return 1

                target_vk = _SINGLE_KEY_VKS.get(self._hotkey)
                if target_vk is not None and vk == target_vk:
                    if is_down:
                        self._handle_key_down()
                        return 1
                    if is_up:
                        self._key_is_down = False
                        return 1

                if self._hotkey == "alt_grave" and vk == VK_OEM_3:
                    if is_down and self._alt_is_pressed():
                        self._handle_key_down()
                        return 1
                    if is_up and self._key_is_down:
                        self._key_is_down = False
                        return 1

        return user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)

    def _run_loop(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        self._hook_proc = HOOKPROC(self._low_level_handler)
        self._hook_id = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, None, 0)
        self._ready.set()

        if not self._hook_id:
            log.error("SetWindowsHookExW 注册键盘钩子失败")
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_id:
                user32.UnhookWindowsHookEx(self._hook_id)
                self._hook_id = None
