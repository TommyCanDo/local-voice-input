"""Windows 全局热键监听：WH_KEYBOARD_LL 主钩子 + GetAsyncKeyState 自动无缝兜底。

特性：
- 显式传入当前进程模块句柄 GetModuleHandleW(None)，兼容各版本 Windows 10/11。
- 钩子回调仅做 O(1) SimpleQueue 入队（<0.01ms），避免系统超时摘钩或频繁建线程。
- 具备漏 KEYUP 自愈能力，避免锁屏/UAC 弹窗后热键失灵。
- 当钩子注册失败、被安全软件静默屏蔽、或前台为管理员权限窗口时，
  轻量级 GetAsyncKeyState 边沿检测线程会自动无缝接管，确保所有快捷键可用。
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable

from .runtime import get_logger
from .win_paste import SELF_INPUT_EXTRA_INFO, send_menu_mask_key

log = get_logger("hotkey")

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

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

# Windows 键盘长按重复间隔最长约 500ms；若两次 DOWN 间隔超过该阈值，
# 说明中间漏掉了 KEYUP（例如锁屏/UAC 弹窗），自动复位防卡死。
_STALE_KEY_DOWN_SEC = 0.65

# 兜底轮询间隔（10ms 保证在用户手指松开右 Alt 前抢发 MenuMaskKey）与等待主钩子优先响应窗口
_POLL_INTERVAL_SEC = 0.010
_HOOK_GRACE_ALIVE_SEC = 0.060
_HOOK_GRACE_UNVERIFIED_SEC = 0.030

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

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = ctypes.c_void_p

_user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = LRESULT

_user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL

_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL

_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL

_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short

_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = ctypes.c_void_p


def _is_vk_down(vk: int) -> bool:
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


class GlobalHotkeyListener:
    """监听全局单键/组合键 Toggle 触发，并在录音中支持 Esc 取消。"""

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
        self._poll_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._dispatch_queue: queue.SimpleQueue[str] = queue.SimpleQueue()

        self._thread_id: int = 0
        self._hook_id: int | None = None
        self._hook_proc: HOOKPROC | None = None
        self._ready = threading.Event()

        # 主钩子与兜底线程共享的防抖/去重状态
        self._trigger_lock = threading.Lock()
        self._key_is_down = False
        self._last_down_msg_ts = 0.0
        self._last_trigger_ts = 0.0
        self._last_hook_toggle_ts = 0.0
        self._last_hook_delegated_ts = 0.0
        self._last_cancel_ts = 0.0
        self._hook_ever_received = False
        self._hook_degraded = False
        self._fallback_logged = False

    @property
    def needs_modifier_release_wait(self) -> bool:
        """组合键模式或兜底模式下的单键修饰键（右 Alt/右 Ctrl），发字前需等物理键松开。"""
        if self._hotkey == "alt_grave":
            return True
        if self._hotkey in ("ralt", "rctrl") and (self._hook_id is None or self._hook_degraded):
            return True
        return False

    def set_hotkey(self, hotkey: str) -> None:
        self._hotkey = hotkey
        self._key_is_down = False

    def start(self) -> None:
        if self._hook_thread and self._hook_thread.is_alive():
            return
        self._stop_event.clear()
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

        # 启动极轻量兜底监控线程：主钩子正常时零干扰；若钩子在 Win10 失败/被拦则自动接管
        self._poll_thread = threading.Thread(
            target=self._fallback_poll_loop, name="HotkeyFallbackThread", daemon=True
        )
        self._poll_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=1.0)
        self._dispatch_queue.put("stop")
        if self._dispatch_thread and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=1.0)
        self._hook_thread = None
        self._poll_thread = None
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

    def _emit_toggle(self, ts: float, from_hook: bool) -> bool:
        with self._trigger_lock:
            if ts - self._last_trigger_ts < self._debounce_sec:
                return False
            self._last_trigger_ts = ts
            if from_hook:
                self._last_hook_toggle_ts = ts
        self._dispatch_queue.put("toggle")
        return True

    def _emit_cancel(self, ts: float) -> bool:
        with self._trigger_lock:
            if ts - self._last_cancel_ts < 0.20:
                return False
            self._last_cancel_ts = ts
        self._dispatch_queue.put("cancel")
        return True

    def _handle_key_down(self, now: float | None = None) -> bool:
        """处理主钩子的触发键 DOWN 事件（含长按过滤、漏 KEYUP 自愈与防抖）。"""
        ts = time.monotonic() if now is None else now
        if self._key_is_down:
            if ts - self._last_down_msg_ts <= _STALE_KEY_DOWN_SEC:
                self._last_down_msg_ts = ts
                return False
            self._key_is_down = False

        self._key_is_down = True
        self._last_down_msg_ts = ts
        return self._emit_toggle(ts, from_hook=True)

    def _is_target_hotkey_pressed(self) -> bool:
        hk = self._hotkey
        target_vk = _SINGLE_KEY_VKS.get(hk)
        if target_vk is not None:
            return _is_vk_down(target_vk)
        if hk == "alt_grave":
            return _is_vk_down(VK_OEM_3) and (_is_vk_down(VK_LMENU) or _is_vk_down(VK_RMENU))
        return False

    def _fallback_poll_loop(self) -> None:
        """兼容兜底线程：若主钩子不可用或被安全软件/UIPI 拦截，自动接管热键触发。"""
        prev_hotkey_down = False
        pending_down_ts: float | None = None
        prev_esc_down = False
        pending_esc_ts: float | None = None

        while not self._stop_event.wait(_POLL_INTERVAL_SEC):
            try:
                now = time.monotonic()
                hook_usable = (self._hook_id is not None) and (not self._hook_degraded)
                grace_sec = _HOOK_GRACE_ALIVE_SEC if self._hook_ever_received else _HOOK_GRACE_UNVERIFIED_SEC

                # 1. 目标热键边沿检测（无论快按松开还是按住，主钩子未响应都会在手指抬起前接管）
                cur_down = self._is_target_hotkey_pressed()
                if cur_down and not prev_hotkey_down:
                    if not hook_usable:
                        self._trigger_fallback_toggle(now)
                    else:
                        pending_down_ts = now

                if pending_down_ts is not None:
                    # 若主钩子已处理或已明确让渡给下游软 KVM（如 Mouse without Borders），绝不重复/误触发
                    if (
                        self._last_hook_toggle_ts >= pending_down_ts - 0.15
                        or self._last_hook_delegated_ts >= pending_down_ts - 0.25
                    ):
                        pending_down_ts = None
                    elif now - pending_down_ts >= grace_sec:
                        # 确认主钩子未收到事件（被杀软/Win10 静默屏蔽），降级为立即响应模式
                        self._hook_degraded = True
                        self._trigger_fallback_toggle(now)
                        pending_down_ts = None

                prev_hotkey_down = cur_down

                # 2. 录音中 Esc 取消兜底
                if self._is_recording_fn():
                    cur_esc = _is_vk_down(VK_ESCAPE)
                    if cur_esc and not prev_esc_down:
                        if not hook_usable:
                            self._emit_cancel(now)
                        else:
                            pending_esc_ts = now
                    elif pending_esc_ts is not None and now - pending_esc_ts >= grace_sec:
                        if self._is_recording_fn():
                            self._emit_cancel(now)
                        pending_esc_ts = None
                    prev_esc_down = cur_esc
                else:
                    prev_esc_down = False
                    pending_esc_ts = None
            except Exception:
                log.exception("热键兜底轮询异常")

    def _trigger_fallback_toggle(self, ts: float) -> bool:
        # 兜底模式下无法吞掉右 Alt，立即在手指松开前发 0xE8 占位键阻止 Chrome 激活菜单栏抢焦点
        if self._hotkey in ("ralt", "alt_grave"):
            send_menu_mask_key()
        fired = self._emit_toggle(ts, from_hook=False)
        if fired and not self._fallback_logged:
            self._fallback_logged = True
            log.info(
                "热键已由兼容兜底模式触发 (hotkey=%s, hook_id=%s, degraded=%s)",
                self._hotkey,
                self._hook_id is not None,
                self._hook_degraded,
            )
        return fired

    @staticmethod
    def _alt_is_pressed() -> bool:
        return _is_vk_down(VK_LMENU) or _is_vk_down(VK_RMENU)

    def _delegate_to_next_hook(self, n_code: int, w_param: int, l_param: int) -> int:
        """先询问下游钩子（如 Mouse without Borders）：若下游返回非零则表示已被远程转发。"""
        res = _user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)
        if res != 0:
            self._last_hook_delegated_ts = time.monotonic()
        return res

    def _low_level_handler(self, n_code: int, w_param: int, l_param: int) -> int:
        try:
            if n_code >= 0:
                self._hook_ever_received = True
                if self._hook_degraded:
                    self._hook_degraded = False
                kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                # 仅忽略本程序自身 SendInput 发出的事件（保留 Mouse without Borders 等软 KVM 转发的按键）
                if kb.dwExtraInfo != SELF_INPUT_EXTRA_INFO:
                    vk = kb.vkCode
                    is_down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    is_up = w_param in (WM_KEYUP, WM_SYSKEYUP)

                    if vk == VK_ESCAPE and is_down and self._is_recording_fn():
                        next_res = self._delegate_to_next_hook(n_code, w_param, l_param)
                        if next_res != 0:
                            return next_res
                        self._emit_cancel(time.monotonic())
                        return 1

                    target_vk = _SINGLE_KEY_VKS.get(self._hotkey)
                    if target_vk is not None and vk == target_vk:
                        # 关键：先透传给下游钩子。若 Mouse without Borders 正在控制副机，
                        # 它会转发该键并返回 1，此时主机直接退让不截胡；否则返回 0，由本机吞掉并触发。
                        next_res = self._delegate_to_next_hook(n_code, w_param, l_param)
                        if next_res != 0:
                            if is_up:
                                self._key_is_down = False
                            return next_res
                        if is_down:
                            self._handle_key_down()
                            return 1
                        if is_up:
                            self._key_is_down = False
                            return 1

                    if self._hotkey == "alt_grave" and vk == VK_OEM_3:
                        if is_down and self._alt_is_pressed():
                            next_res = self._delegate_to_next_hook(n_code, w_param, l_param)
                            if next_res != 0:
                                return next_res
                            self._handle_key_down()
                            return 1
                        if is_up and self._key_is_down:
                            next_res = self._delegate_to_next_hook(n_code, w_param, l_param)
                            self._key_is_down = False
                            return next_res if next_res != 0 else 1
        except Exception:
            log.exception("WH_KEYBOARD_LL 回调异常")

        return _user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)

    def _install_hook(self) -> int | None:
        hmod = _kernel32.GetModuleHandleW(None)
        hook_id = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, hmod, 0)
        if hook_id:
            log.info("WH_KEYBOARD_LL 键盘钩子注册成功 (hMod=0x%X)", hmod or 0)
            return hook_id

        err1 = ctypes.get_last_error()
        hook_id = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, None, 0)
        if hook_id:
            log.info("WH_KEYBOARD_LL 键盘钩子注册成功 (hMod=None, 首次错误码=%d)", err1)
            return hook_id

        err2 = ctypes.get_last_error()
        log.warning(
            "WH_KEYBOARD_LL 注册失败 (err_hmod=%d, err_null=%d)，自动启用兼容兜底监听模式",
            err1,
            err2,
        )
        return None

    def _run_loop(self) -> None:
        self._thread_id = _kernel32.GetCurrentThreadId()
        self._hook_proc = HOOKPROC(self._low_level_handler)
        self._hook_id = self._install_hook()
        self._ready.set()

        if not self._hook_id:
            return

        msg = wintypes.MSG()
        try:
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_id:
                _user32.UnhookWindowsHookEx(self._hook_id)
                self._hook_id = None
