"""
Windows capture through WASAPI (PyAudioWPatch).

  system: loopback of an output device (what you hear)
  mic:    a normal WASAPI input device

Device names are matched case-insensitively as substrings, so the settings
page can store a readable name rather than an index that changes with USB
re-plugging.
"""

from __future__ import annotations

import logging

import numpy as np

from .base import AudioCallback, AudioSource, StreamResampler, to_mono

log = logging.getLogger("squelch.capture")


def _pa():
    import pyaudiowpatch as pyaudio

    return pyaudio


def list_devices() -> list[dict]:
    pyaudio = _pa()
    p = pyaudio.PyAudio()
    try:
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_in = wasapi.get("defaultInputDevice", -1)
        try:
            default_loop = p.get_default_wasapi_loopback()["index"]
        except Exception:
            default_loop = -1
        out = []
        for i in range(p.get_device_count()):
            info = p.get_device_info_by_index(i)
            if info["hostApi"] != wasapi["index"] or info["maxInputChannels"] <= 0:
                continue
            loop = bool(info.get("isLoopbackDevice", False))
            out.append(
                {
                    "name": info["name"],
                    "kind": "system" if loop else "mic",
                    "default": i == (default_loop if loop else default_in),
                }
            )
        return out
    finally:
        p.terminate()


class WasapiSource(AudioSource):
    def __init__(self, name: str, device: str, on_audio: AudioCallback, loopback: bool):
        super().__init__(name, device, on_audio)
        self.loopback = loopback
        self._p = None
        self._stream = None
        self._resample: StreamResampler | None = None
        self._channels = 1
        self._int16 = False

    def _find(self, p) -> dict:
        pyaudio = _pa()
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        candidates = []
        for i in range(p.get_device_count()):
            info = p.get_device_info_by_index(i)
            if info["hostApi"] != wasapi["index"] or info["maxInputChannels"] <= 0:
                continue
            if bool(info.get("isLoopbackDevice", False)) != self.loopback:
                continue
            candidates.append(info)

        if self.device:
            for info in candidates:
                if self.device.lower() in info["name"].lower():
                    return info
            raise RuntimeError(f"No {'loopback' if self.loopback else 'input'} device matching '{self.device}'")

        if self.loopback:
            return p.get_default_wasapi_loopback()
        idx = wasapi.get("defaultInputDevice", -1)
        if idx < 0:
            raise RuntimeError("No default microphone")
        return p.get_device_info_by_index(idx)

    def _open(self) -> None:
        pyaudio = _pa()
        self._p = pyaudio.PyAudio()
        info = self._find(self._p)
        self.device_label = info["name"]
        rate = int(info["defaultSampleRate"])
        channels = max(1, int(info["maxInputChannels"]))

        # WASAPI can refuse a format with "Unanticipated host error" (-9999) depending on
        # the driver (virtual surround, Bluetooth hands-free, some USB headsets). Try the
        # device's own float format first, then let PortAudio pick the buffer, then 16-bit.
        attempts = [
            (pyaudio.paFloat32, channels, rate // 10),
            (pyaudio.paFloat32, channels, 0),  # 0 = paFramesPerBufferUnspecified
            (pyaudio.paInt16, channels, 0),
        ]
        if channels > 2:
            attempts.append((pyaudio.paInt16, 2, 0))
        errors = []
        for fmt, ch, fpb in attempts:
            self._channels = ch
            self._int16 = fmt == pyaudio.paInt16
            self._resample = StreamResampler(rate)
            try:
                self._stream = self._p.open(
                    format=fmt,
                    channels=ch,
                    rate=rate,
                    input=True,
                    input_device_index=info["index"],
                    frames_per_buffer=fpb,
                    stream_callback=self._callback,
                )
                self._stream.start_stream()
                if errors:
                    log.info("%s opened with fallback format after: %s", info["name"], "; ".join(errors))
                return
            except OSError as e:
                errors.append(f"{'int16' if self._int16 else 'float32'}/{ch}ch/buffer {fpb or 'auto'}: {e}")
                self._stream = None
        raise RuntimeError(
            f"Windows refused to open '{info['name']}' ({rate} Hz, {channels} ch). Tried: " + "; ".join(errors)
            + ". If it's a Bluetooth headset in a call, or has virtual surround enabled, pick another "
            "output in Settings or turn the enhancement off."
        )

    def _callback(self, in_data, frame_count, time_info, status):
        if self._int16:
            block = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
        else:
            block = np.frombuffer(in_data, dtype=np.float32)
        self._emit(self._resample(to_mono(block, self._channels)))
        return (None, _pa().paContinue)

    def _close(self) -> None:
        if self._stream is not None:
            for fn in (self._stream.stop_stream, self._stream.close):
                try:
                    fn()
                except Exception:
                    pass
            self._stream = None
        # PyAudio.terminate() can hang on some Windows drivers; leave it to process exit.
        self._p = None
