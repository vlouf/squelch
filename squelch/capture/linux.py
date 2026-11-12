"""
Linux capture through PipeWire / PulseAudio, using `parec`.

  system: a sink's monitor source (default: @DEFAULT_MONITOR@)
  mic:    an input source        (default: @DEFAULT_SOURCE@)

parec resamples and downmixes for us (16 kHz mono float32), so no
resampling happens in Python. Requires pulseaudio-utils (parec, pactl), which
PipeWire systems provide through pipewire-pulse.

Echo cancellation: with speakers rather than a headset, the mic hears the call
and "Me" repeats what "Them" said. Unlike Windows, nothing in the Linux mic path
removes that, so on PipeWire the mic is captured through the WebRTC echo
canceller (libpipewire-module-echo-cancel in monitor mode: the reference is the
output's monitor, so playback is left alone). A `pw-cli` process hosts the
module for the length of the meeting; if it cannot start, the raw mic is used.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import signal
import subprocess
import threading
import time

import numpy as np

from .base import BLOCK, SAMPLE_RATE, AudioCallback, AudioSource

log = logging.getLogger(__name__)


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


def _resolve(device: str, monitor: bool) -> str:
    """Full source name for a configured device ("" = default)."""
    if device:
        for d in list_devices():
            if device.lower() in d["name"].lower() and (d["kind"] == "system") == monitor:
                return d["name"]
        raise RuntimeError(f"No {'monitor' if monitor else 'input'} source matching '{device}'")
    return "@DEFAULT_MONITOR@" if monitor else "@DEFAULT_SOURCE@"


def _die_with_parent() -> None:
    # Runs in the child before exec: take pw-cli down if Squelch dies without cleaning up.
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


class EchoCanceller:
    """PipeWire WebRTC echo canceller: `mic` minus what `sink` plays, as a new source."""

    def __init__(self, mic: str, sink: str):
        self.mic = mic
        self.sink = sink
        self.source = f"squelch_aec_{os.getpid()}"
        self._proc: subprocess.Popen | None = None

    def start(self) -> str:
        if not shutil.which("pw-cli"):
            raise RuntimeError("pw-cli not found (PipeWire tools)")
        if "PipeWire" not in _pactl("info"):
            raise RuntimeError("the sound server is not PipeWire")
        n = self.source
        args = (
            "{ library.name = aec/libspa-aec-webrtc monitor.mode = true"
            " audio.channels = 1 audio.position = [ MONO ]"
            f' capture.props = {{ node.name = {n}_mic target.object = "{self.mic}"'
            "   node.passive = true node.dont-reconnect = true }"
            f' sink.props = {{ node.name = {n}_ref target.object = "{self.sink}"'
            "   node.passive = true node.dont-reconnect = true }"
            f' source.props = {{ node.name = {n} node.description = "Squelch mic (echo-cancelled)"'
            "   priority.session = 0 priority.driver = 0 } }"
        )
        self._proc = subprocess.Popen(
            ["pw-cli", "-m", "load-module", "libpipewire-module-echo-cancel", args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=_die_with_parent,
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                break
            if any(line.split("\t")[1:2] == [n] for line in _pactl("list", "sources", "short").splitlines()):
                return n
            time.sleep(0.1)
        self.stop()
        raise RuntimeError("the PipeWire echo-cancel module did not start")

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None


class ParecSource(AudioSource):
    def __init__(self, name: str, device: str, on_audio: AudioCallback, monitor: bool,
                 echo_cancel: bool = False, reference: str = ""):
        super().__init__(name, device, on_audio)
        self.monitor = monitor
        self.echo_cancel = echo_cancel and not monitor
        self.reference = reference  # configured system device: the output whose sound to remove
        self._aec: EchoCanceller | None = None
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None

    def _start_aec(self, device: str) -> str:
        mic = _pactl("get-default-source").strip() if device.startswith("@") else device
        ref = _resolve(self.reference, monitor=True)
        sink = _pactl("get-default-sink").strip() if ref.startswith("@") else ref.removesuffix(".monitor")
        if not mic or not sink:
            raise RuntimeError("could not resolve the mic or output device")
        self._aec = EchoCanceller(mic, sink)
        source = self._aec.start()
        self.device_label = f"{mic} (echo-cancelled)"
        return source

    def _open(self) -> None:
        if not shutil.which("parec"):
            raise RuntimeError("parec not found: install pulseaudio-utils (works with PipeWire)")
        device = _resolve(self.device, self.monitor)
        self.device_label = device
        if self.echo_cancel:
            try:
                device = self._start_aec(device)
            except Exception as e:
                log.warning("echo cancellation unavailable, using the raw mic: %s", e)
                self._aec = None
        self._proc = subprocess.Popen(
            [
                "parec",
                f"--device={device}",
                # Distinct names: PipeWire restores a stream's target by client name,
                # and two streams both called "parec" can end up on the same device.
                f"--client-name=squelch-{self.name}",
                f"--stream-name=squelch-{self.name}",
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
        if self._aec is not None:
            self._aec.stop()
            self._aec = None
