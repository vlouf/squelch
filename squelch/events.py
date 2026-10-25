"""
In-process event bus. Events are plain dicts with a "type" key; the same
events go to WebSocket clients and (from phase 2) to plugins.

Event types (see docs/ARCHITECTURE.md):
    meeting.started, meeting.ended, meeting.updated
    audio.level, asr.status
    transcript.partial, transcript.final, transcript.edited, transcript.updated
    card.posted, card.updated
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable

log = logging.getLogger("squelch.events")

Subscriber = Callable[[dict], object]


class EventBus:
    def __init__(self) -> None:
        self._subs: list[Subscriber] = []
        self.loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        self._subs.append(fn)
        return lambda: self._subs.remove(fn) if fn in self._subs else None

    def publish(self, event: dict) -> None:
        """Call from the event-loop thread."""
        for fn in list(self._subs):
            try:
                result = fn(event)
                if inspect.isawaitable(result):
                    asyncio.ensure_future(result)
            except Exception:
                log.exception("subscriber failed on %s", event.get("type"))

    def publish_threadsafe(self, event: dict) -> None:
        """Call from any thread (capture callbacks, ASR reader)."""
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.publish, event)
