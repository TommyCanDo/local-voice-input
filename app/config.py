"""本地语音输入工具配置与开机自启管理。"""

from __future__ import annotations

import json
import winreg
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
MODELS_DIR = ROOT_DIR / "models"
SENSE_VOICE_DIR = MODELS_DIR / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"

STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APP_NAME = "LocalVoiceInput"

HOTKEY_LABELS: dict[str, str] = {
    "ralt": "右 Alt",
    "rctrl": "右 Ctrl",
    "f8": "F8",
    "f9": "F9",
    "alt_grave": "Alt + `",
}

LANGUAGE_LABELS: dict[str, str] = {
    "zh": "中英混读 (推荐，屏蔽日韩)",
    "en": "英文优先",
    "auto": "自动检测 (仅输出中英)",
}


@dataclass
class AppConfig:
    hotkey: str = "ralt"
    language: str = "zh"  # "zh" | "en" | "auto"
    device_index: int | None = None  # None 表示跟随系统默认麦克风
    device_name: str | None = None  # 按名称匹配，防止 Windows 重启后设备索引号漂移
    beep_enabled: bool = False
    overlay_enabled: bool = True
    hotwords_enabled: bool = True
    smart_format_enabled: bool = True
    max_record_seconds: int = 120
    num_threads: int = 4
    use_itn: bool = True

    @classmethod
    def load(cls) -> "AppConfig":
        if CONFIG_PATH.exists():
            try:
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                valid_fields = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
                cfg = cls(**valid_fields)
                if cfg.hotkey not in HOTKEY_LABELS:
                    cfg.hotkey = "ralt"
                if cfg.language not in LANGUAGE_LABELS:
                    cfg.language = "zh"
                if cfg.num_threads < 1:
                    cfg.num_threads = 4
                return cfg
            except Exception:
                pass
        cfg = cls()
        cfg.save()
        return cfg

    def save(self) -> None:
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(CONFIG_PATH)


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_APP_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    """开启或关闭开机自启（使用 pythonw.exe 无黑框运行 run_app.pyw）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                pythonw = ROOT_DIR / ".venv" / "Scripts" / "pythonw.exe"
                entry = ROOT_DIR / "run_app.pyw"
                cmd = f'"{pythonw}" "{entry}"'
                winreg.SetValueEx(key, STARTUP_APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, STARTUP_APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
