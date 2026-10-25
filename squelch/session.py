"""
Meeting session: wires capture -> ASR -> store -> event bus, and handles
user actions (edits, notes, questions).

Threads:
  capture threads   call _on_audio (feed ASR, write Opus, publish levels)
  ASR reader thread forwards worker events into the event loop
  event loop        everything that touches the store or the bus
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import numpy as np

from . import export
from .asr import ASREngine
from .capture import AudioSource, FileSource, make_source
from .config import Config
from .events import EventBus
from .llm import SYSTEM_PROMPT, LLMClient, LLMError
from .store import Store, now

log = logging.getLogger("squelch.session")

LABELS = export.LABELS


class MeetingError(RuntimeError):
    pass


class MeetingManager:
    def __init__(self, cfg: Config, store: Store, bus: EventBus, dev_file: dict | None = None):
        self.cfg = cfg
        self.store = store
        self.bus = bus
        self.dev_file = dev_file  # {"path", "speed", "start", "duration"} replaces live capture
        self.llm = LLMClient(cfg.llm, store)
        self.asr = ASREngine(cfg.models_dir, cfg.asr_threads, cfg.asr.pause, cfg.asr.max_segment,
                             self._on_asr_event)
        self.meeting: dict | None = None
        self.sources: dict[str, AudioSource] = {}
        self.offsets: dict[str, float] = {}
        self.writers: dict = {}
        self.last_segment: dict[str, int] = {}
        self._level_at: dict[str, float] = {}
        self._level_acc: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()
        self._t0 = 0.0

    # ------------------------------------------------------------ lifecycle
    def startup(self) -> None:
        self.asr.start()
        self.asr.load(self.cfg.asr.language, self.cfg.asr.chunk_ms)

    async def shutdown(self) -> None:
        if self.meeting is not None:
            try:
                await self.stop_meeting()
            except Exception:
                log.exception("stopping meeting on shutdown")
        self.asr.close()

    def elapsed(self) -> float:
        return time.monotonic() - self._t0 if self.meeting else 0.0

    def state(self) -> dict:
        return {
            "meeting": self.meeting,
            "elapsed": self.elapsed(),
            "sources": {k: s.device_label for k, s in self.sources.items()},
            "asr": self.asr.status,
            "dev_file": self.dev_file["path"] if self.dev_file else None,
            "llm": {"provider": self.cfg.llm.provider, "model": self.cfg.llm.model},
        }

    # --------------------------------------------------------------- start
    async def start_meeting(self, title: str = "", language: str | None = None,
                            cloud_allowed: bool = False) -> dict:
        async with self._lock:
            if self.meeting is not None:
                raise MeetingError("A meeting is already running.")
            language = language or self.cfg.asr.language
            if language not in ("en", "fr"):
                raise MeetingError(f"Unsupported language: {language}")
            title = title.strip() or f"Meeting {time.strftime('%d %b %H:%M')}"

            if self.dev_file:
                kinds = ["system"] + (["mic"] if self.dev_file.get("mic_path") else [])
            else:
                kinds = [k for k, on in (("system", self.cfg.audio.capture_system),
                                         ("mic", self.cfg.audio.capture_mic)) if on]
            if not kinds:
                raise MeetingError("Both mic and system capture are turned off in Settings.")

            m = self.store.create_meeting(title, language, cloud_allowed)
            mdir = self.cfg.meeting_dir(m["id"])
            mdir.mkdir(parents=True, exist_ok=True)
            self.meeting = m
            self.last_segment = {}
            self.asr.begin(language, self.cfg.asr.chunk_ms, kinds)
            self._t0 = time.monotonic()

            errors = []
            for kind in kinds:
                try:
                    src = self._make_source(kind)
                    if self.cfg.audio.save_audio:
                        self.writers[kind] = _open_writer(mdir / f"{kind}.ogg")
                    self.offsets[kind] = time.monotonic() - self._t0
                    self.sources[kind] = src
                    await asyncio.to_thread(src.start)
                except Exception as e:
                    log.exception("could not open %s", kind)
                    errors.append(f"{LABELS[kind]} ({kind}): {e}")
                    self.sources.pop(kind, None)
                    w = self.writers.pop(kind, None)
                    if w:
                        w.close()

            if not self.sources:
                self.meeting = None
                await asyncio.to_thread(self.asr.finish, 10)
                self.store.delete_meeting(m["id"])
                raise MeetingError("No audio source could be opened: " + "; ".join(errors))

            self.bus.publish({"type": "meeting.started", "meeting": m,
                              "sources": {k: s.device_label for k, s in self.sources.items()},
                              "errors": errors})
            if self.dev_file:
                asyncio.create_task(self._stop_when_file_ends(self.sources["system"]))
            return m

    def _make_source(self, kind: str) -> AudioSource:
        if self.dev_file:
            f = self.dev_file
            path = f["mic_path"] if kind == "mic" else f["path"]
            main = kind == "system"
            return FileSource(kind, path, self._on_audio, speed=f.get("speed", 1.0),
                              start=f.get("start", 0.0) if main else 0.0,
                              duration=f.get("duration") if main else None)
        device = self.cfg.audio.mic_device if kind == "mic" else self.cfg.audio.system_device
        return make_source(kind, device, self._on_audio)

    async def _stop_when_file_ends(self, src: FileSource) -> None:
        meeting_id = self.meeting["id"] if self.meeting else None
        while not src.finished.is_set():
            await asyncio.sleep(0.25)
        if self.meeting and self.meeting["id"] == meeting_id:
            await self.stop_meeting()

    # ---------------------------------------------------------------- stop
    async def stop_meeting(self) -> dict:
        async with self._lock:
            m = self.meeting
            if m is None:
                raise MeetingError("No meeting is running.")
            for src in list(self.sources.values()):
                try:
                    await asyncio.to_thread(src.stop)
                except Exception:
                    log.exception("stopping source")
            backlog = self.asr.backlog()
            if backlog > 20:  # more than ~2 s of audio still queued (slow machine)
                self.bus.publish({"type": "asr.status", "state": "finishing", "backlog": backlog})
            flushed = await asyncio.to_thread(self.asr.finish, 600)
            if not flushed:
                log.warning("ASR did not flush within 10 min; the last words may be missing")
            self.bus.publish(self.asr.status)
            await asyncio.sleep(0.05)  # let queued final events land in the store
            for w in self.writers.values():
                try:
                    w.close()
                except Exception:
                    log.exception("closing audio file")
            self.writers.clear()
            self.sources.clear()
            self.offsets.clear()

            self.store.update_meeting(m["id"], ended_at=now())
            path = self.export(m["id"])
            self.meeting = None
            ended = self.store.meeting(m["id"])
            self.bus.publish({"type": "meeting.ended", "meeting": ended, "export_path": str(path)})
            return ended

    def export(self, meeting_id: int) -> Path:
        m = self.store.meeting(meeting_id)
        path = export.write(self.cfg.data_dir / "exports", m, self.store.segments(meeting_id),
                            self.store.cards(meeting_id))
        self.store.update_meeting(meeting_id, export_path=str(path))
        return path

    # ------------------------------------------------------- capture thread
    def _on_audio(self, kind: str, samples: np.ndarray) -> None:
        if self.meeting is None:
            return
        self.asr.feed(kind, samples)
        w = self.writers.get(kind)
        if w is not None:
            try:
                w.write(samples)
            except Exception:
                log.exception("writing %s audio", kind)
                self.writers.pop(kind, None)
        acc = self._level_acc.setdefault(kind, [])
        acc.append(float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0)
        t = time.monotonic()
        if t - self._level_at.get(kind, 0) >= 0.1:
            self._level_at[kind] = t
            rms = max(acc)
            acc.clear()
            self.bus.publish_threadsafe({"type": "audio.level", "source": kind, "rms": rms})

    # ---------------------------------------------------------- ASR events
    def _on_asr_event(self, ev: dict) -> None:  # ASR reader thread
        if self.bus.loop is not None and not self.bus.loop.is_closed():
            self.bus.loop.call_soon_threadsafe(self._handle_asr, ev)

    def _handle_asr(self, ev: dict) -> None:  # event loop
        kind = ev.get("type")
        if kind == "asr.status":
            self.bus.publish(ev)
            return
        m = self.meeting
        if m is None:
            return
        source = ev.get("source", "")
        if kind == "partial":
            self.bus.publish({"type": "transcript.partial", "meeting_id": m["id"], "source": source,
                              "text": ev["text"]})
        elif kind == "final":
            offset = self.offsets.get(source, 0.0)
            seg = self.store.add_segment(m["id"], source, offset + ev["t0"], offset + ev["t1"], ev["text"])
            self.last_segment[source] = seg["id"]
            self.bus.publish({"type": "transcript.final", "meeting_id": m["id"], "segment": seg})
        elif kind == "amend":
            sid = self.last_segment.get(source)
            if sid is not None:
                seg = self.store.append_to_segment(sid, ev["append"])
                self.bus.publish({"type": "transcript.updated", "meeting_id": m["id"], "segment": seg})

    # -------------------------------------------------------- user actions
    def edit_segment(self, segment_id: int, text: str) -> dict:
        seg = self.store.edit_segment(segment_id, text.strip())
        if seg is None:
            raise MeetingError("No such segment.")
        self.bus.publish({"type": "transcript.edited", "meeting_id": seg["meeting_id"], "segment": seg})
        return seg

    def update_meeting(self, meeting_id: int, **fields) -> dict:
        m = self.store.update_meeting(meeting_id, **fields)
        if m is None:
            raise MeetingError("No such meeting.")
        if self.meeting and self.meeting["id"] == meeting_id:
            self.meeting = m
        self.bus.publish({"type": "meeting.updated", "meeting": m})
        return m

    def update_card(self, card_id: int, **fields) -> dict:
        card = self.store.update_card(card_id, **fields)
        if card is None:
            raise MeetingError("No such card.")
        self.bus.publish({"type": "card.updated", "card": card, "done": True})
        return card

    def ask(self, meeting_id: int, question: str) -> dict:
        m = self.store.meeting(meeting_id)
        if m is None:
            raise MeetingError("No such meeting.")
        segs = self.store.segments(meeting_id)
        if segs:
            horizon = segs[-1]["t1"] - self.cfg.llm.context_minutes * 60
            segs = [s for s in segs if s["t1"] >= horizon]
        transcript = "\n".join(f"[{export.ts(s['t0'])}] {LABELS.get(s['source'], s['source'])}: {s['text']}"
                               for s in segs) or "(nothing transcribed yet)"
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Transcript (last {self.cfg.llm.context_minutes:g} minutes):\n\n"
                                        f"{transcript}\n\n---\nQuestion: {question}"},
        ]
        card = self.store.add_card(meeting_id, "qa", "answer", question.strip())
        self.bus.publish({"type": "card.posted", "card": card})
        asyncio.create_task(self._answer(card, messages, m))
        return card

    async def _answer(self, card: dict, messages: list[dict], m: dict) -> None:
        body = ""
        last = 0.0
        try:
            async for tok in self.llm.stream(messages, meeting_id=m["id"], purpose="qa",
                                             cloud_allowed=m["cloud_allowed"]):
                body += tok
                if time.monotonic() - last > 0.15:
                    last = time.monotonic()
                    self.bus.publish({"type": "card.updated", "card": {**card, "body": body}, "done": False})
        except LLMError as e:
            body = (body + "\n\n" if body else "") + f"⚠ {e}"
        except Exception as e:
            log.exception("LLM answer failed")
            body = (body + "\n\n" if body else "") + f"⚠ {type(e).__name__}: {e}"
        card = self.store.update_card(card["id"], body=body)
        self.bus.publish({"type": "card.updated", "card": card, "done": True})


def _open_writer(path: Path):
    import soundfile as sf

    return sf.SoundFile(path, "w", samplerate=16000, channels=1, format="OGG", subtype="OPUS")
