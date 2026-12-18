"""Windows 原生文字直出上屏（KEYEVENTF_UNICODE，不占用剪贴板）与按需剪贴板工具。"""

from __future__ import annotations

import ctypes
import struct
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_RETURN = 0x0D
VK_MENU_MASK = 0xE8  # Windows 官方未分配保留键（AutoHotkey/PowerToys 同款，用于阻止单按 Alt 激活菜单栏）
VK_MENU = 0x12

# 专属 SendInput 签名（ASCII "LVIP"），供键盘钩子精准忽略本程序自身发出的按键，
# 同时放行 Mouse without Borders / Synergy 等软 KVM 转发过来的注入按键。
SELF_INPUT_EXTRA_INFO = 0x4C564950
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3

_MODIFIER_VKS = (VK_MENU, VK_LMENU, VK_RMENU, VK_CONTROL, VK_LCONTROL, VK_RCONTROL)
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


_INPUT_SIZE = ctypes.sizeof(INPUT)

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p


def get_clipboard_text() -> str | None:
    """读取当前剪贴板纯文本（仅用于测试或诊断，语音上屏不会调用）。"""
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return None
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return None


def set_clipboard_text(text: str) -> bool:
    """将 UTF-16 文本写入 Windows 剪贴板（仅在用户手动点击历史记录复制时使用）。"""
    encoded = (text + "\0").encode("utf-16-le")
    for _ in range(8):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
                if not h_mem:
                    return False
                ptr = kernel32.GlobalLock(h_mem)
                if not ptr:
                    kernel32.GlobalFree(h_mem)
                    return False
                ctypes.memmove(ptr, encoded, len(encoded))
                kernel32.GlobalUnlock(h_mem)
                if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                    kernel32.GlobalFree(h_mem)
                    return False
                return True
            finally:
                user32.CloseClipboard()
        time.sleep(0.02)
    return False


def _wait_modifiers_released(timeout_sec: float = 0.25) -> None:
    """仅用于组合键模式：等待物理 Alt/Ctrl 松开，避免文字被当成组合快捷键。"""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in _MODIFIER_VKS):
            return
        time.sleep(0.01)


def _make_unicode_input(code_unit: int, key_up: bool = False) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = KEYBDINPUT(
        wVk=0,
        wScan=code_unit,
        dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0),
        time=0,
        dwExtraInfo=SELF_INPUT_EXTRA_INFO,
    )
    return inp


def _make_vk_input(vk: int, key_up: bool = False) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = KEYBDINPUT(
        wVk=vk,
        wScan=0,
        dwFlags=KEYEVENTF_KEYUP if key_up else 0,
        time=0,
        dwExtraInfo=SELF_INPUT_EXTRA_INFO,
    )
    return inp


def send_menu_mask_key() -> bool:
    """发送无害占位键 0xE8，阻止 Chrome/Windows 在松开 Alt 时激活顶部或右上角菜单栏。"""
    events = (INPUT * 2)(
        _make_vk_input(VK_MENU_MASK, key_up=False),
        _make_vk_input(VK_MENU_MASK, key_up=True),
    )
    return user32.SendInput(2, events, _INPUT_SIZE) == 2


def type_unicode_text(text: str, chunk_chars: int = 128, wait_modifiers: bool = False) -> bool:
    """使用 Win32 SendInput + KEYEVENTF_UNICODE 直接将文本键入当前光标处。

    完全不访问、不修改 Windows 剪贴板，也不会污染 Win+V 剪贴板历史。
    """
    if not text:
        return True

    if wait_modifiers:
        _wait_modifiers_released()

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_u16 = normalized.encode("utf-16-le")
    code_units = struct.unpack(f"<{len(raw_u16) // 2}H", raw_u16)

    events: list[INPUT] = []
    for cu in code_units:
        if cu == 0x000A:
            events.append(_make_vk_input(VK_RETURN, key_up=False))
            events.append(_make_vk_input(VK_RETURN, key_up=True))
        else:
            events.append(_make_unicode_input(cu, key_up=False))
            events.append(_make_unicode_input(cu, key_up=True))

    batch_size = max(2, chunk_chars * 2)
    for start in range(0, len(events), batch_size):
        batch = events[start : start + batch_size]
        arr = (INPUT * len(batch))(*batch)
        if user32.SendInput(len(batch), arr, _INPUT_SIZE) != len(batch):
            return False
        if start + batch_size < len(events):
            time.sleep(0.002)
    return True
