"""
ASR engine: a worker process holding the recogniser and one Segmenter per source.

Main process -> worker (in_q):
    ("load", language, chunk_ms)                  preload/switch the model
    ("start", language, chunk_ms, [sources])      new meeting: fresh streams
    ("audio", source, samples)                    16 kHz mono float32
    ("finish",)                                   flush all streams, end meeting
    None                                          shut down

Worker -> main process (out_q), plain dicts:
    {"type": "asr.status", "state": "loading"|"downloading"|"ready"|"error", ...}
    {"type": "partial", "source", "text"}
    {"type": "final", "source", "t0", "t1", "text", "seq", "turn"}
    {"type": "turn", "source", "kind": "mark"|"split", "seq", ...}   speaker change in committed text
    {"type": "amend", "source", "append"}         punctuation for the source's last final
    {"type": "finished"}
"""

from __future__ import annotations

import multiprocessing as mp
import queue
import threading
from collections.abc import Callable
from pathlib import Path

import numpy as np


def _worker(models_dir: str, threads: int, pause: float, max_len: float, speaker_threshold: float,
            in_q, out_q) -> None:
    import signal

    # Ctrl+C in the console reaches every process; the main process decides when we stop.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    from .models import MODELS, build_recognizer, ensure_model, model_chunk_s, model_name
    from .segmenter import Segmenter
    from .speaker import ChangeDetector, build_extractor, ensure_speaker_model

    rec = None
    loaded = ""
    segs: dict[str, Segmenter] = {}
    dets: dict[str, ChangeDetector] = {}
    partials: dict[str, str] = {}
    extractor = None
    extractor_failed = False

    def speaker_extractor():
        nonlocal extractor, extractor_failed
        if extractor is None and not extractor_failed and speaker_threshold > 0:
            try:
                extractor = build_extractor(ensure_speaker_model(Path(models_dir)))
            except Exception as e:  # optional feature: never block transcription
                extractor_failed = True
                out_q.put({"type": "asr.status", "state": "ready", "model": loaded,
                           "warning": f"Speaker-change detection unavailable: {e}"})
        return extractor

    def load(language: str, chunk_ms: int) -> bool:
        nonlocal rec, loaded
        name = model_name(language, chunk_ms)
        if name == loaded and rec is not None:
            return True
        out_q.put({"type": "asr.status", "state": "loading", "model": name})
        last = [-1]

        def progress(p: float) -> None:
            pct = int(p * 100)
            if pct // 2 != last[0]:
                last[0] = pct // 2
                out_q.put({"type": "asr.status", "state": "downloading", "model": name, "progress": p})

        try:
            model_dir = ensure_model(Path(models_dir), language, chunk_ms, progress)
            rec = build_recognizer(model_dir, threads)
            loaded = name
        except Exception as e:  # network, disk, bad model...
            rec, loaded = None, ""
            out_q.put({"type": "asr.status", "state": "error", "model": name, "error": str(e)})
            return False
        out_q.put({"type": "asr.status", "state": "ready", "model": name})
        return True

    def send_finals(source: str, finals, trailing: str) -> None:
        if trailing:
            out_q.put({"type": "amend", "source": source, "append": trailing})
        for f in finals:
            out_q.put({"type": "final", "source": source, "t0": f.t0, "t1": f.t1, "text": f.text,
                       "seq": f.seq, "turn": f.new_turn})

    held = None  # a non-audio message picked up while draining audio; handled next
    while True:
        if held is not None:
            msg, held = held, None
        else:
            msg = in_q.get()
        if msg is None:
            break
        kind = msg[0]
        if kind == "load":
            load(msg[1], msg[2])
        elif kind == "start":
            _, language, chunk_ms, sources = msg
            segs, dets, partials = {}, {}, {}
            if load(language, chunk_ms):
                chunk_s = model_chunk_s(loaded)
                lang_opt = MODELS[language]["language"]
                segs = {s: Segmenter(rec, lang_opt, pause, chunk_s, max_len) for s in sources}
                # Everyone on the call shares the system stream; the mic is only you.
                if "system" in sources and speaker_extractor() is not None:
                    dets["system"] = ChangeDetector(extractor, threshold=speaker_threshold)
        elif kind == "audio":
            # Drain whatever audio is already queued (a backlog after the model loaded,
            # or a slow moment) and feed it per source in one go.
            batch: dict[str, list] = {msg[1]: [msg[2]]}
            for _ in range(600):  # at most ~30 s per source per round, so status stays fresh
                try:
                    nxt = in_q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None or nxt[0] != "audio":
                    held = nxt
                    break
                batch.setdefault(nxt[1], []).append(nxt[2])
            for source, blocks in batch.items():
                seg = segs.get(source)
                if seg is None:
                    continue
                audio = np.concatenate(blocks)
                partial, finals, trailing = seg.feed(audio)
                send_finals(source, finals, trailing)
                det = dets.get(source)
                if det is not None:
                    for t in det.feed(audio):
                        seg.note_change(t)
                if seg.pending_changes:
                    more, actions = seg.resolve_changes()
                    send_finals(source, more, "")
                    for a in actions:
                        out_q.put({"type": "turn", "source": source, **a})
                    partial = seg.partial()
                if partial != partials.get(source, ""):
                    partials[source] = partial
                    out_q.put({"type": "partial", "source": source, "text": partial})
        elif kind == "finish":
            for source, seg in segs.items():
                finals, trailing = seg.finish()
                send_finals(source, finals, trailing)
                more, actions = seg.resolve_changes(force=True)  # changes in the last seconds
                send_finals(source, more, "")
                for a in actions:
                    out_q.put({"type": "turn", "source": source, **a})
                out_q.put({"type": "partial", "source": source, "text": ""})
            segs, dets, partials = {}, {}, {}
            out_q.put({"type": "finished"})


class ASREngine:
    def __init__(self, models_dir: Path, threads: int, pause: float, max_len: float,
                 on_event: Callable[[dict], None], speaker_threshold: float = 0.5):
        self._ctx = mp.get_context("spawn")  # same behaviour on Windows and Linux
        self._in = self._ctx.Queue()
        self._out = self._ctx.Queue()
        self._args = (str(models_dir), threads, pause, max_len, speaker_threshold)
        self._on_event = on_event
        self._proc = None
        self._reader: threading.Thread | None = None
        self._finished = threading.Event()
        self.status: dict = {"type": "asr.status", "state": "stopped"}

    def start(self) -> None:
        self._proc = self._ctx.Process(target=_worker, args=(*self._args, self._in, self._out),
                                       name="squelch-asr", daemon=True)
        self._proc.start()
        self._reader = threading.Thread(target=self._read, name="asr-reader", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while True:
            try:
                ev = self._out.get(timeout=0.5)
            except queue.Empty:
                if self._proc is None or not self._proc.is_alive():
                    if self._proc is not None:
                        self.status = {"type": "asr.status", "state": "error", "error": "ASR worker exited"}
                        self._on_event(self.status)
                    return
                continue
            if ev.get("type") == "asr.status":
                self.status = ev
            if ev.get("type") == "finished":
                self._finished.set()
            self._on_event(ev)

    # --------------------------------------------------------------- commands
    def load(self, language: str, chunk_ms: int) -> None:
        self._in.put(("load", language, chunk_ms))

    def begin(self, language: str, chunk_ms: int, sources: list[str]) -> None:
        self._finished.clear()
        self._in.put(("start", language, chunk_ms, list(sources)))

    def feed(self, source: str, samples: np.ndarray) -> None:
        self._in.put(("audio", source, samples))

    def finish(self, timeout: float = 30.0) -> bool:
        """Flush all streams; blocks until the worker has emitted the last finals."""
        self._finished.clear()
        if self._proc is None or not self._proc.is_alive():
            return False
        self._in.put(("finish",))
        waited = 0.0
        while waited < timeout:
            if self._finished.wait(0.5):
                return True
            waited += 0.5
            if self._proc is None or not self._proc.is_alive():
                return False
        return False

    def backlog(self) -> int:
        try:
            return self._in.qsize()
        except NotImplementedError:  # macOS
            return 0

    def close(self) -> None:
        if self._proc is None:
            return
        self._in.put(None)
        self._proc.join(timeout=3)
        if self._proc.is_alive():
            self._proc.terminate()
        self._proc = None
