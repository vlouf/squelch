"""
Streaming ASR model registry and download (sherpa-onnx INT8 packages of
NVIDIA Nemotron). Each package has its chunk size baked in at export.
"""

from __future__ import annotations

import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

RELEASE_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"

MODELS = {
    "en": {
        "name": "sherpa-onnx-nemotron-speech-streaming-en-0.6b-{chunk}ms-int8-2026-04-25",
        "chunks": (80, 160, 560, 1120),
        "language": "",  # English-only model ignores the option
    },
    "fr": {
        "name": "sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-{chunk}ms-int8-2026-06-11",
        "chunks": (80, 160, 320, 560, 1120),
        "language": "fr",  # multilingual model pinned to French
    },
}


def model_name(language: str, chunk_ms: int) -> str:
    spec = MODELS[language]
    if chunk_ms not in spec["chunks"]:
        # Fall back to the nearest available chunk size rather than failing a meeting.
        chunk_ms = min(spec["chunks"], key=lambda c: abs(c - chunk_ms))
    return spec["name"].format(chunk=chunk_ms)


def model_chunk_s(name: str) -> float:
    for part in name.split("-"):
        if part.endswith("ms") and part[:-2].isdigit():
            return int(part[:-2]) / 1000
    return 0.56


def ensure_model(models_dir: Path, language: str, chunk_ms: int,
                 progress: Callable[[float], None] | None = None) -> Path:
    """Return the model directory, downloading and extracting it on first use."""
    name = model_name(language, chunk_ms)
    model_dir = models_dir / name
    if (model_dir / "tokens.txt").exists():
        return model_dir

    models_dir.mkdir(parents=True, exist_ok=True)
    part = models_dir / f"{name}.tar.bz2.part"
    archive = models_dir / f"{name}.tar.bz2"

    def hook(blocks: int, block_size: int, total: int) -> None:
        if progress and total > 0:
            progress(min(1.0, blocks * block_size / total))

    urllib.request.urlretrieve(f"{RELEASE_URL}/{name}.tar.bz2", part, reporthook=hook)
    part.replace(archive)
    with tarfile.open(archive, "r:bz2") as tar:
        tar.extractall(models_dir, filter="data")
    archive.unlink()
    return model_dir


def build_recognizer(model_dir: Path, threads: int):
    import sherpa_onnx

    # Feature size is read from the model metadata. Endpoint detection stays off:
    # the stream is never reset (see Segmenter).
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(model_dir / "tokens.txt"),
        encoder=str(model_dir / "encoder.int8.onnx"),
        decoder=str(model_dir / "decoder.int8.onnx"),
        joiner=str(model_dir / "joiner.int8.onnx"),
        num_threads=threads,
        sample_rate=16000,
        decoding_method="greedy_search",
        provider="cpu",
    )
