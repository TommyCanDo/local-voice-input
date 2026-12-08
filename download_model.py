"""自动下载并解压 sherpa-onnx SenseVoice-Small (INT8) 离线语音模型。

优先尝试 GitHub Release 官方压缩包，失败时自动回退到 HuggingFace / hf-mirror 单独下载必需文件。
"""

from __future__ import annotations

import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
MODELS_DIR = ROOT_DIR / "models"
MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
TARGET_DIR = MODELS_DIR / MODEL_NAME

GITHUB_ARCHIVE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    f"{MODEL_NAME}.tar.bz2"
)

HF_MIRROR_BASE = (
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
)
HF_OFFICIAL_BASE = (
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
)


def _download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "local-voice-input/0.1"})
    print(f"正在下载: {url}")
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as fh:
        total = int(resp.headers.get("Content-Length", "0") or "0")
        downloaded = 0
        last_pct = -1
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fh.write(chunk)
            downloaded += len(chunk)
            if total > 0:
                pct = int(downloaded * 100 / total)
                if pct >= last_pct + 5:
                    last_pct = pct
                    mb_done = downloaded / (1024 * 1024)
                    mb_total = total / (1024 * 1024)
                    print(f"  进度: {pct:3d}% ({mb_done:.1f} / {mb_total:.1f} MB)", flush=True)
    tmp.replace(dest)


def _is_ready() -> bool:
    model_file = TARGET_DIR / "model.int8.onnx"
    tokens_file = TARGET_DIR / "tokens.txt"
    return (
        model_file.exists()
        and tokens_file.exists()
        and model_file.stat().st_size > 100 * 1024 * 1024
        and tokens_file.stat().st_size > 1000
    )


def ensure_model() -> Path:
    if _is_ready():
        print(f"模型已就绪: {TARGET_DIR}")
        return TARGET_DIR

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    TARGET_DIR.mkdir(parents=True, exist_ok=True)

    # 策略 1 & 2: 优先走 hf-mirror（国内极速）与 huggingface 官方直接下载
    for base in (HF_MIRROR_BASE, HF_OFFICIAL_BASE):
        try:
            _download_file(f"{base}/tokens.txt", TARGET_DIR / "tokens.txt")
            _download_file(f"{base}/model.int8.onnx", TARGET_DIR / "model.int8.onnx")
            # 顺便下载示例音频便于端到端自测（失败忽略）
            for sample in ("zh.wav", "en.wav"):
                try:
                    _download_file(f"{base}/test_wavs/{sample}", TARGET_DIR / "test_wavs" / sample)
                except Exception:
                    pass
            if _is_ready():
                print(f"模型下载完成: {TARGET_DIR}")
                return TARGET_DIR
        except Exception as exc:
            print(f"从 {base} 下载失败 ({exc})，尝试下一个源...", file=sys.stderr)
            shutil.rmtree(TARGET_DIR, ignore_errors=True)
            TARGET_DIR.mkdir(parents=True, exist_ok=True)

    # 策略 3: 回退到 GitHub Release 官方压缩包
    archive_path = MODELS_DIR / f"{MODEL_NAME}.tar.bz2"
    try:
        _download_file(GITHUB_ARCHIVE_URL, archive_path)
        print("正在解压模型压缩包...")
        with tarfile.open(archive_path, "r:bz2") as tar:
            tar.extractall(path=MODELS_DIR, filter="data")
        archive_path.unlink(missing_ok=True)
        if _is_ready():
            print(f"模型下载并解压完成: {TARGET_DIR}")
            return TARGET_DIR
    except Exception as exc:
        print(f"GitHub 下载未成功 ({exc})", file=sys.stderr)
        archive_path.unlink(missing_ok=True)

    raise RuntimeError("所有模型下载源均失败，请检查网络连接或代理设置。")


if __name__ == "__main__":
    ensure_model()
