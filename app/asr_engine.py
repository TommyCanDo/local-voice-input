"""基于 sherpa-onnx 的本地 SenseVoice-Small 离线语音识别引擎（严格限定中英输出）。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import numpy as np
import sherpa_onnx

from .config import SENSE_VOICE_DIR
from .runtime import get_logger

log = get_logger("asr")

# 兜底清理可能残留的 SenseVoice 特殊标签（如 <|zh|><|NEUTRAL|><|Speech|><|withitn|>）
_TAG_PATTERN = re.compile(r"<\|[^|]+?\|>")
# 剥离所有日文平/片假名与韩文谚文字符（严格保留中文汉字、英文字母、数字与中英标点）
_JA_KO_SCRIPT_PATTERN = re.compile(
    r"[\u3040-\u30FF\u31F0-\u31FF\uFF65-\uFF9F\u1100-\u11FF\u3130-\u318F\uA960-\uA97F\uAC00-\uD7AF\uD7B0-\uD7FF]+"
)
_VALID_ZH_EN_CONTENT = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")
_MULTI_SPACE_PATTERN = re.compile(r"[ \t]{2,}")
_WARMUP_SILENCE = np.zeros(1600, dtype=np.float32)  # 0.1s 极短热身静音
_BLOCKED_DETECTED_LANGS = {"<|ja|>", "<|ko|>"}


def find_model_files(model_dir: Path = SENSE_VOICE_DIR) -> tuple[Path, Path]:
    """定位 model.int8.onnx（或 model.onnx）与 tokens.txt。"""
    tokens = model_dir / "tokens.txt"
    for name in ("model.int8.onnx", "model.onnx"):
        candidate = model_dir / name
        if candidate.exists() and tokens.exists():
            return candidate, tokens
    raise FileNotFoundError(
        f"未在 {model_dir} 找到 SenseVoice ONNX 模型文件，请先运行 download_model.py 下载。"
    )


def clean_transcript(text: str, detected_lang: str = "") -> str:
    """清理 SenseVoice 标签并过滤日/韩语误识别，仅保留有效中英文内容。"""
    if detected_lang in _BLOCKED_DETECTED_LANGS:
        log.info("已拦截非中英语种误识别 (%s): %s", detected_lang, text)
        return ""
    text = _TAG_PATTERN.sub("", text)
    text = _JA_KO_SCRIPT_PATTERN.sub("", text)
    text = _MULTI_SPACE_PATTERN.sub(" ", text).strip()
    # 如果去除日韩字符后只剩孤立标点（无任何中/英/数字），视为空输出
    if not _VALID_ZH_EN_CONTENT.search(text):
        return ""
    return text


class SenseVoiceEngine:
    def __init__(
        self,
        model_dir: Path = SENSE_VOICE_DIR,
        language: str = "zh",
        use_itn: bool = True,
        num_threads: int = 4,
    ) -> None:
        self._model_dir = model_dir
        self._language = language
        self._use_itn = use_itn
        self._num_threads = num_threads
        self._lock = threading.Lock()
        self._recognizer: sherpa_onnx.OfflineRecognizer | None = None

    @property
    def language(self) -> str:
        return self._language

    def load(self) -> None:
        model_path, tokens_path = find_model_files(self._model_dir)
        lang = "" if self._language == "auto" else self._language
        recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_path),
            tokens=str(tokens_path),
            language=lang,
            use_itn=self._use_itn,
            num_threads=self._num_threads,
            provider="cpu",
            debug=False,
        )
        with self._lock:
            self._recognizer = recognizer

    def _run_stream(self, recognizer: sherpa_onnx.OfflineRecognizer, audio: np.ndarray, sample_rate: int) -> str:
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, audio.astype(np.float32, copy=False))
        recognizer.decode_stream(stream)
        res = stream.result
        detected_lang = getattr(res, "lang", "") or ""
        return clean_transcript(res.text or "", detected_lang=detected_lang)

    def warmup(self) -> None:
        """阻塞式启动热身推理，消除首次按键冷启动卡顿。"""
        with self._lock:
            if self._recognizer is None:
                return
            self._run_stream(self._recognizer, _WARMUP_SILENCE, 16000)

    def try_warmup(self) -> bool:
        """非阻塞热身：如果引擎正忙于推理则立刻跳过，绝不阻塞主识别。"""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._recognizer is None:
                return False
            self._run_stream(self._recognizer, _WARMUP_SILENCE, 16000)
            return True
        finally:
            self._lock.release()

    def reload_language(self, language: str) -> None:
        self._language = language
        self.load()

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        if audio.size == 0:
            return ""
        with self._lock:
            if self._recognizer is None:
                raise RuntimeError("ASR 引擎尚未加载")
            return self._run_stream(self._recognizer, audio, sample_rate)
