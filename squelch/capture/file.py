"""
File source: plays an audio/video file as if it were a live stream.

Used for development and tests (`squelch --source-file podcast.mp4`). Any
format FFmpeg reads works, through PyAV's bundled FFmpeg.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np

from .base import BLOCK, SAMPLE_RATE, AudioCallback, AudioSource


def load_audio(path: Path, start: float = 0.0, duration: float | None = None) -> np.ndarray:
    import av

    chunks: list[np.ndarray] = []
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        if start > 0:
            container.seek(int(start / stream.time_base), stream=stream)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
            if duration is not None and sum(c.size for c in chunks) > (duration + 1) * SAMPLE_RATE:
                break
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    audio = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)
    if duration is not None:
        audio = audio[: int(duration * SAMPLE_RATE)]
    return audio


class FileSource(AudioSource):
    realtime = False

    def __init__(self, name: str, path: str, on_audio: AudioCallback, speed: float = 1.0,
                 start: float = 0.0, duration: float | None = None):
        super().__init__(name, path, on_audio)
        self.path = Path(path)
        self.speed = speed
        self.start_s = start
        self.duration = duration
        self.device_label = self.path.name
        self._thread: threading.Thread | None = None
        self.finished = threading.Event()

    def _open(self) -> None:
        audio = load_audio(self.path, self.start_s, self.duration)
        self.finished.clear()
        self._thread = threading.Thread(target=self._play, args=(audio,), name=f"file-{self.name}", daemon=True)
        self._thread.start()

    def _play(self, audio: np.ndarray) -> None:
        t0 = time.monotonic()
        for i in range(0, audio.size, BLOCK):
            if not self._running.is_set():
                break
            if self.speed > 0:
                delay = t0 + i / SAMPLE_RATE / self.speed - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            self._emit(audio[i : i + BLOCK])
        self.finished.set()

    def _close(self) -> None:
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
