"""
Audio capture: a "mic" and a "system" source, each delivering 16 kHz mono float32.
"""

from __future__ import annotations

import sys

from .base import SAMPLE_RATE, AudioCallback, AudioSource
from .file import FileSource


def list_devices() -> list[dict]:
    """[{name, kind: "mic"|"system", default: bool}] for the current platform."""
    try:
        if sys.platform == "win32":
            from .windows import list_devices as _list
        elif sys.platform.startswith("linux"):
            from .linux import list_devices as _list
        else:
            return []
        return _list()
    except Exception:
        return []


def make_source(kind: str, device: str, on_audio: AudioCallback) -> AudioSource:
    """kind: "mic" or "system"."""
    if sys.platform == "win32":
        from .windows import WasapiSource

        return WasapiSource(kind, device, on_audio, loopback=(kind == "system"))
    if sys.platform.startswith("linux"):
        from .linux import ParecSource

        return ParecSource(kind, device, on_audio, monitor=(kind == "system"))
    raise NotImplementedError(f"Audio capture is not implemented for {sys.platform} yet")


__all__ = ["SAMPLE_RATE", "AudioCallback", "AudioSource", "FileSource", "list_devices", "make_source"]
