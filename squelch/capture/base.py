"""
Audio source interface.

Every source delivers 16 kHz mono float32 blocks to a callback, tagged with
its name ("mic" or "system"). Sample count is the clock: the N-th sample a
source delivers is at N / 16000 seconds after that source started.

Live devices can stop delivering audio (Windows loopback sends nothing while
nothing is playing). A pump thread fills such gaps with silence so the sample
clock keeps pace with the wall clock, the two streams stay aligned, and the
recogniser sees the pause that ends a segment.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable

import numpy as np

SAMPLE_RATE = 16000
BLOCK = SAMPLE_RATE // 10  # 100 ms

AudioCallback = Callable[[str, np.ndarray], None]


class AudioSource(ABC):
    #: True for real devices (gap filling against the wall clock); False for files.
    realtime: bool = True

    def __init__(self, name: str, device: str, on_audio: AudioCallback):
        self.name = name
        self.device = device
        self.on_audio = on_audio
        self.device_label = device or "default"
        self._lock = threading.Lock()
        self._samples_out = 0
        self._t0 = 0.0
        self._running = threading.Event()
        self._pump_thread: threading.Thread | None = None

    # ---------------------------------------------------------------- public
    def start(self) -> None:
        self._samples_out = 0
        self._t0 = time.monotonic()
        self._running.set()
        self._open()
        if self.realtime:
            self._pump_thread = threading.Thread(target=self._pump, name=f"pump-{self.name}", daemon=True)
            self._pump_thread.start()

    def stop(self) -> None:
        self._running.clear()
        try:
            self._close()
        finally:
            if self._pump_thread:
                self._pump_thread.join(timeout=1.0)
                self._pump_thread = None

    @property
    def seconds(self) -> float:
        return self._samples_out / SAMPLE_RATE

    # ------------------------------------------------------- for subclasses
    @abstractmethod
    def _open(self) -> None: ...

    @abstractmethod
    def _close(self) -> None: ...

    def _emit(self, audio: np.ndarray) -> None:
        """Deliver resampled 16 kHz mono float32 audio (any length)."""
        if not self._running.is_set() or audio.size == 0:
            return
        with self._lock:
            if self.realtime:
                self._fill_gap(allow_ahead=audio.size)
            self._samples_out += audio.size
            self.on_audio(self.name, audio.astype(np.float32, copy=False))

    # -------------------------------------------------------------- internal
    def _fill_gap(self, allow_ahead: int = 0) -> None:
        """Emit silence if the device has fallen more than 300 ms behind the wall clock."""
        expected = int((time.monotonic() - self._t0) * SAMPLE_RATE)
        missing = expected - self._samples_out - allow_ahead
        if missing > 3 * BLOCK:
            # Keep 100 ms of slack so normal callback jitter never inserts silence.
            missing -= BLOCK
            self._samples_out += missing
            self.on_audio(self.name, np.zeros(missing, np.float32))

    def _pump(self) -> None:
        while self._running.is_set():
            time.sleep(0.1)
            with self._lock:
                if self._running.is_set():
                    self._fill_gap()


def to_mono(block: np.ndarray, channels: int) -> np.ndarray:
    if channels > 1:
        return block.reshape(-1, channels).mean(axis=1)
    return block


class StreamResampler:
    """Continuous resampling to 16 kHz (no seams between blocks, anti-aliased)."""

    def __init__(self, rate_in: int):
        self.rate_in = rate_in
        self._r = None
        if rate_in != SAMPLE_RATE:
            import soxr

            self._r = soxr.ResampleStream(rate_in, SAMPLE_RATE, 1, dtype="float32", quality="HQ")

    def __call__(self, mono: np.ndarray) -> np.ndarray:
        mono = np.ascontiguousarray(mono, dtype=np.float32)
        return mono if self._r is None else self._r.resample_chunk(mono)
