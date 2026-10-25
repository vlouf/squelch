"""
Linux capture through PipeWire / PulseAudio, using `parec`.

  system: a sink's monitor source (default: @DEFAULT_MONITOR@)
  mic:    an input source        (default: @DEFAULT_SOURCE@)

parec resamples and downmixes for us (16 kHz mono float32), so no
resampling happens in Python. Requires pulseaudio-utils (parec, pactl), which
PipeWire systems provide through pipewire-pulse.
"""

from __future__ import annotations

import shutil
import subprocess
import threading

import numpy as np

from .base import BLOCK, SAMPLE_RATE, AudioCallback, AudioSource


def _pactl(*args: str) -> str:
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=5)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def list_devices() -> list[dict]:
    default_sink = _pactl("get-default-sink").strip()
    default_source = _pactl("get-default-source").strip()
    out = []
    for line in _pactl("list", "sources", "short").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1]
        monitor = name.endswith(".monitor")
        out.append(
            {
                "name": name,
                "kind": "system" if monitor else "mic",
                "default": name == (f"{default_sink}.monitor" if monitor else default_source),
            }
        )
    return out


class ParecSource(AudioSource):
    def __init__(self, name: str, device: str, on_audio: AudioCallback, monitor: bool):
        super().__init__(name, device, on_audio)
        self.monitor = monitor
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None

    def _resolve(self) -> str:
        if self.device:
            for d in list_devices():
                if self.device.lower() in d["name"].lower() and (d["kind"] == "system") == self.monitor:
                    return d["name"]
            raise RuntimeError(f"No {'monitor' if self.monitor else 'input'} source matching '{self.device}'")
        return "@DEFAULT_MONITOR@" if self.monitor else "@DEFAULT_SOURCE@"

    def _open(self) -> None:
        if not shutil.which("parec"):
            raise RuntimeError("parec not found: install pulseaudio-utils (works with PipeWire)")
        device = self._resolve()
        self.device_label = device
        self._proc = subprocess.Popen(
            [
                "parec",
                f"--device={device}",
                "--format=float32le",
                f"--rate={SAMPLE_RATE}",
                "--channels=1",
                "--raw",
                "--latency-msec=50",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._reader = threading.Thread(target=self._read, name=f"parec-{self.name}", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._proc and self._proc.stdout
        nbytes = BLOCK * 4
        while self._running.is_set():
            data = self._proc.stdout.read(nbytes)
            if not data:
                break
            usable = len(data) - len(data) % 4
            self._emit(np.frombuffer(data[:usable], dtype=np.float32))

    def _close(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        if self._reader is not None:
            self._reader.join(timeout=1.0)
            self._reader = None
