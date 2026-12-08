"""基于 sherpa-onnx 的本地 SenseVoice-Small 离线语音识别引擎。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import numpy as np
import sherpa_onnx

from .config import SENSE_VOICE_DIR

# 兜底清理可能残留的 SenseVoice 特殊标签（如 <|zh|><|NEUTRAL|><|Speech|><|withitn|>）
_TAG_PATTERN = re.compile(r"<\|[^|]+?\|>")
_MULTI_SPACE_PATTERN = re.compile(r"[ \t]{2,}")
_WARMUP_SILENCE = np.zeros(1600, dtype=np.float32)  # 0.1s 极短热身静音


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


def clean_transcript(text: str) -> str:
    text = _TAG_PATTERN.sub("", text)
    text = _MULTI_SPACE_PATTERN.sub(" ", text)
    return text.strip()


class SenseVoiceEngine:
    def __init__(
        self,
        model_dir: Path = SENSE_VOICE_DIR,
        language: str = "auto",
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
        return clean_transcript(stream.result.text or "")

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
