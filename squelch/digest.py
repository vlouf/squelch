"""
Running notes: every few minutes of transcript, the LLM writes a short note
about that stretch. Notes give Q&A a compact view of the whole meeting, and
the end-of-meeting summary is built from them (map-reduce), so long meetings
never overflow a small model's context.

Publishes {"type": "notes.complete", "meeting_id", "ok"} once the last stretch
of a finished meeting is noted (the summary plugin waits for it).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from .export import LABELS, ts
from .llm import LLMError

if TYPE_CHECKING:
    from .session import MeetingManager

log = logging.getLogger("squelch.digest")

NOTES_PROMPT = (
    "You write running notes of a meeting from a raw speech-to-text transcript excerpt "
    "('Me' is the user, 'Them' is everyone else on the call; expect recognition errors).\n"
    "Write 3 to 6 short bullet points covering: topics, facts and numbers, decisions, "
    "requests or tasks (with who, if said), open questions. At most 90 words. "
    "Plain text bullets starting with '- '. No introduction."
)


def transcript_text(segments: list[dict]) -> str:
    return "\n".join(f"[{ts(s['t0'])}] {LABELS.get(s['source'], s['source'])}: {s['text']}" for s in segments)


class Digester:
    def __init__(self, manager: MeetingManager):
        self.m = manager
        self._last_t: dict[int, float] = {}  # meeting -> transcript time covered by notes
        self._busy: dict[int, asyncio.Task] = {}
        self._backoff_until = 0.0

    @property
    def interval(self) -> float:
        return max(1.0, self.m.cfg.llm.notes_minutes) * 60

    def on_final(self, meeting_id: int, t1: float) -> None:
        """Called for each new segment of a live meeting."""
        last = self._last_t.setdefault(meeting_id, 0.0)
        if t1 - last < self.interval or meeting_id in self._busy or time.monotonic() < self._backoff_until:
            return
        self._busy[meeting_id] = asyncio.create_task(self._note(meeting_id, last, t1))

    async def _note(self, meeting_id: int, t0: float, t1: float) -> bool:
        try:
            segs = [s for s in self.m.store.segments(meeting_id) if t0 < s["t1"] <= t1]
            if not segs:
                self._last_t[meeting_id] = t1
                return True
            m = self.m.store.meeting(meeting_id)
            text = await self.m.llm.complete(
                [{"role": "system", "content": NOTES_PROMPT},
                 {"role": "user", "content": transcript_text(segs) + "\n\n---\nNotes (at most 90 words):"}],
                meeting_id=meeting_id, purpose="notes", cloud_allowed=m["cloud_allowed"], max_tokens=250)
            if text:
                self.m.store.add_note(meeting_id, segs[0]["t0"], segs[-1]["t1"], text)
            self._last_t[meeting_id] = t1
            return True
        except LLMError as e:
            log.info("running notes skipped: %s", e)
            self._backoff_until = time.monotonic() + 60  # LLM down: don't retry on every line
            return False
        finally:
            self._busy.pop(meeting_id, None)

    async def finish(self, meeting_id: int) -> None:
        """Note the last stretch of a finished meeting, then announce notes.complete."""
        task = self._busy.get(meeting_id)
        if task:
            await asyncio.gather(task, return_exceptions=True)
        ok = await self.build(meeting_id, only_missing=True)
        self._last_t.pop(meeting_id, None)
        self.m.bus.publish({"type": "notes.complete", "meeting_id": meeting_id, "ok": ok})

    async def build(self, meeting_id: int, only_missing: bool = False) -> bool:
        """Write notes for every not-yet-noted stretch (also used for meetings recorded
        before running notes existed). Returns False if the LLM failed."""
        if not only_missing:
            self.m.store.clear_notes(meeting_id)
        notes = self.m.store.notes(meeting_id)
        covered = notes[-1]["t1"] if notes else 0.0
        segs = [s for s in self.m.store.segments(meeting_id) if s["t1"] > covered]
        if not segs:
            return True
        ok = True
        start = covered
        while segs:
            chunk = [s for s in segs if s["t1"] <= segs[0]["t0"] + self.interval] or segs[:1]
            words = sum(len(s["text"].split()) for s in chunk)
            if words >= 15:
                self._backoff_until = 0.0
                ok = await self._note(meeting_id, start, chunk[-1]["t1"]) and ok
                if not ok:
                    break
            start = chunk[-1]["t1"]
            segs = segs[len(chunk):]
        return ok
