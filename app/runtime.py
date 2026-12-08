"""应用状态枚举与轻量滚动日志配置（无黑框后台运行时也能留存诊断日志）。"""

from __future__ import annotations

import logging
import sys
from enum import Enum
from logging.handlers import RotatingFileHandler

from .config import ROOT_DIR

LOG_DIR = ROOT_DIR / "logs"
LOG_PATH = LOG_DIR / "app.log"


class AppState(str, Enum):
    LOADING = "loading"
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """配置全局滚动文件日志（最大 512KB × 2 份）；有控制台时同步输出。"""
    logger = logging.getLogger("local_voice_input")
    if logger.handlers:
        return logger

    logger.setLevel(level)
    logger.propagate = False
    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            LOG_PATH,
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass

    # 仅当存在真实标准输出流时附加控制台输出（pythonw.exe 下 sys.stdout 为 None）
    if sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)

    return logger


def get_logger(module_name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(f"local_voice_input.{module_name}")
