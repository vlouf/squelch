"""
After-meeting re-transcription with NVIDIA Parakeet TDT 0.6B v3 (offline, INT8,
CPU, English and French among 25 languages) over the saved Opus audio.

Transcribing line by line damages line edges (the live timestamps are not
precise enough), so consecutive lines are grouped into 8-25 s stretches cut at
pauses, each stretch is transcribed with full context, and the new words are
handed back to the original lines by aligning the two texts word by word. The
line structure, speaker blocks and timings stay; user-edited lines are never
touched (the store enforces it).

Measured on a podcast: punctuation and capitals restored, no lost or doubled
words at line edges, ~0.11x real time on 2 CPU threads.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
import tarfile
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from .asr.models import RELEASE_URL

if TYPE_CHECKING:
    from .session import MeetingManager

log = logging.getLogger("squelch.refine")

MODEL = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
SR = 16000


class Cancelled(Exception):
    """The user cancelled the re-transcription; `changed` lines were already improved."""

    def __init__(self, changed: int = 0):
        super().__init__("cancelled")
        self.changed = changed


def _norm(w: str) -> str:
    return re.sub(r"[^\w']", "", w.lower())


def chunk_segments(segs: list[dict], min_len: float = 8.0, max_len: float = 25.0) -> list[list[dict]]:
    """Consecutive lines grouped into stretches, cut at gaps >= 0.5 s once >= min_len long."""
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    for s in segs:
        if cur:
            span = s["t1"] - cur[0]["t0"]
            gap = s["t0"] - cur[-1]["t1"]
            if span > max_len or (gap >= 0.5 and cur[-1]["t1"] - cur[0]["t0"] >= min_len) or gap > 5:
                chunks.append(cur)
                cur = []
        cur.append(s)
    if cur:
        chunks.append(cur)
    return chunks


def distribute(lines: list[str], new_words: list[str]) -> list[str]:
    """Split new_words across the old lines by aligning them with the old words."""
    old, owner = [], []
    for k, line in enumerate(lines):
        for w in line.split():
            old.append(_norm(w))
            owner.append(k)
    if not old:
        return [" ".join(new_words)] + [""] * (len(lines) - 1)
    sm = difflib.SequenceMatcher(None, old, [_norm(w) for w in new_words], autojunk=False)
    assign: list[int | None] = [None] * len(new_words)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("equal", "replace") and i2 > i1:
            for j in range(j1, j2):
                assign[j] = owner[min(i1 + (j - j1) * (i2 - i1) // max(j2 - j1, 1), i2 - 1)]
    last = None  # inserted words go with the previous word's line (or the next one's)
    for j in range(len(assign)):
        if assign[j] is None:
            assign[j] = last
        last = assign[j]
    nxt = None
    for j in reversed(range(len(assign))):
        if assign[j] is None:
            assign[j] = nxt if nxt is not None else 0
        nxt = assign[j]
    out: list[list[str]] = [[] for _ in lines]
    for w, k in zip(new_words, assign):
        out[k].append(w)
    return [" ".join(ws) for ws in out]


class Refiner:
    def __init__(self, manager: MeetingManager):
        self.m = manager
        self._rec = None
        self._lock = asyncio.Lock()
        self.running: int | None = None
        self._pending: set[int] = set()    # meetings queued or running
        self._cancel: set[int] = set()     # meetings the user asked to stop

    def cancel(self, meeting_id: int) -> bool:
        """Ask a queued or running re-transcription to stop. Lines already improved are kept."""
        if meeting_id in self._pending:
            self._cancel.add(meeting_id)
            return True
        return False

    def _check(self, meeting_id: int, changed: int = 0) -> None:
        if meeting_id in self._cancel:
            raise Cancelled(changed)

    def _status(self, meeting_id: int, state: str, **kw) -> None:
        self.m.bus.publish_threadsafe({"type": "refine.status", "meeting_id": meeting_id, "state": state, **kw})

    def _ensure_model(self, meeting_id: int) -> Path:
        d = self.m.cfg.models_dir / MODEL
        if (d / "tokens.txt").exists():
            return d
        d.parent.mkdir(parents=True, exist_ok=True)
        part = d.parent / f"{MODEL}.tar.bz2.part"
        last = [-1]

        def hook(blocks: int, size: int, total: int) -> None:
            self._check(meeting_id)
            if total > 0:
                pct = min(100, blocks * size * 100 // total)
                if pct // 5 != last[0]:
                    last[0] = pct // 5
                    self._status(meeting_id, "downloading", progress=pct / 100)

        try:
            urllib.request.urlretrieve(f"{RELEASE_URL}/{MODEL}.tar.bz2", part, reporthook=hook)
        except Cancelled:
            part.unlink(missing_ok=True)
            raise
        with tarfile.open(part, "r:bz2") as tar:
            tar.extractall(d.parent, filter="data")
        part.unlink()
        return d

    def _recognizer(self, meeting_id: int):
        if self._rec is None:
            import sherpa_onnx

            d = self._ensure_model(meeting_id)
            self._status(meeting_id, "loading")
            self._rec = sherpa_onnx.OfflineRecognizer.from_transducer(
                str(d / "encoder.int8.onnx"), str(d / "decoder.int8.onnx"), str(d / "joiner.int8.onnx"),
                str(d / "tokens.txt"), num_threads=self.m.cfg.refine_threads, model_type="nemo_transducer")
        return self._rec

    async def refine(self, meeting_id: int) -> int:
        """Re-transcribe a finished meeting. Returns the number of lines changed."""
        self._cancel.discard(meeting_id)
        self._pending.add(meeting_id)
        try:
            async with self._lock:
                self.running = meeting_id
                try:
                    self._check(meeting_id)  # cancelled while waiting for an earlier job
                    changed = await asyncio.to_thread(self._run, meeting_id)
                except Cancelled as c:
                    self.m.bus.publish({"type": "refine.status", "meeting_id": meeting_id,
                                        "state": "cancelled", "changed": c.changed})
                    return c.changed
                except Exception as e:
                    log.exception("re-transcription failed")
                    self._status(meeting_id, "error", error=str(e))
                    return 0
                finally:
                    self.running = None
        finally:
            self._pending.discard(meeting_id)
            self._cancel.discard(meeting_id)
        self.m.bus.publish({"type": "refine.status", "meeting_id": meeting_id, "state": "done",
                            "changed": changed})
        return changed

    def _run(self, meeting_id: int) -> int:
        import soundfile as sf

        mdir = self.m.cfg.meeting_dir(meeting_id)
        jobs = []
        for source in ("system", "mic"):
            path = mdir / f"{source}.ogg"
            segs = [s for s in self.m.store.segments(meeting_id) if s["source"] == source]
            if path.exists() and segs:
                jobs.append((source, path, chunk_segments(segs)))
        if not jobs:
            self._status(meeting_id, "error", error="No saved audio for this meeting (audio saving was off).")
            return 0
        rec = self._recognizer(meeting_id)
        total = sum(len(c) for _, _, cs in jobs for c in cs) or 1
        done = changed = 0
        for source, path, chunks in jobs:
            f = sf.SoundFile(str(path))
            sr = f.samplerate
            for ch in chunks:
                try:
                    self._check(meeting_id, changed)
                except Cancelled:
                    f.close()
                    raise
                a = max(0.0, ch[0]["t0"] - 0.4)
                b = ch[-1]["t1"] + 0.8
                x = _read_span(f, int(a * sr), int(b * sr))
                if x.size < sr * 0.3:
                    done += len(ch)
                    continue
                st = rec.create_stream()
                st.accept_waveform(sr, x)
                rec.decode_stream(st)
                new = st.result.text.split()
                if new:
                    for seg, text in zip(ch, distribute([s["text"] for s in ch], new)):
                        if text and text != seg["text"] and not seg["edited"]:
                            updated = self.m.store.refine_segment(seg["id"], text)
                            if updated and not updated["edited"]:
                                changed += 1
                                self.m.bus.publish_threadsafe({"type": "transcript.updated",
                                                               "meeting_id": meeting_id, "segment": updated})
                done += len(ch)
                self._status(meeting_id, "running", progress=done / total)
            f.close()
        return changed


def _read_span(f, start: int, stop: int):
    """Read frames [start, stop) as mono float32 without loading the whole file."""
    import numpy as np

    start = min(start, f.frames)
    f.seek(start)
    x = f.read(max(0, min(stop, f.frames) - start), dtype="float32", always_2d=True)
    return np.ascontiguousarray(x.mean(axis=1) if x.shape[1] > 1 else x[:, 0])
