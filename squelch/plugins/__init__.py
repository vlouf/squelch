"""
Plugin system.

A plugin subscribes to bus events, reads the meeting through a read-only
store, calls the shared LLM within a budget, and posts cards to the page.
Each plugin has its own event queue and task: a slow or failing plugin never
blocks the transcript or the other plugins.

    class MyPlugin(Plugin):
        name = "my-plugin"
        subscribes = {"transcript.final", "meeting.ended"}

        async def on_event(self, event: dict, ctx: PluginContext) -> None:
            ...

Built-in plugins: summary (end of meeting), alerts (name/keyword mentions).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from ..llm import LLMError

if TYPE_CHECKING:
    from ..session import MeetingManager

log = logging.getLogger("squelch.plugins")


class Plugin:
    name: str = "plugin"
    subscribes: set[str] = set()

    def enabled(self, cfg) -> bool:
        return True

    async def on_event(self, event: dict, ctx: PluginContext) -> None:  # pragma: no cover
        raise NotImplementedError


class ReadOnlyStore:
    """What plugins may read."""

    def __init__(self, store):
        self._s = store

    def meeting(self, meeting_id: int) -> dict | None:
        return self._s.meeting(meeting_id)

    def segments(self, meeting_id: int, since_t: float | None = None) -> list[dict]:
        return self._s.segments(meeting_id, since_t)

    def cards(self, meeting_id: int) -> list[dict]:
        return self._s.cards(meeting_id)

    def notes(self, meeting_id: int) -> list[dict]:
        return self._s.notes(meeting_id)


class BudgetedLLM:
    """The shared LLM client, limited to N calls per rolling minute per plugin."""

    def __init__(self, llm, per_minute: int):
        self._llm = llm
        self._per_minute = per_minute
        self._calls: list[float] = []

    def _take(self) -> None:
        now = time.monotonic()
        self._calls = [t for t in self._calls if now - t < 60]
        if len(self._calls) >= self._per_minute:
            raise LLMError("Plugin LLM budget reached for this minute")
        self._calls.append(now)

    def stream(self, messages, **kw):
        self._take()
        return self._llm.stream(messages, **kw)

    async def complete(self, messages, **kw) -> str:
        self._take()
        return await self._llm.complete(messages, **kw)


class PluginContext:
    def __init__(self, manager: MeetingManager, plugin: Plugin):
        self._m = manager
        self.plugin = plugin
        self.cfg = manager.cfg
        self.store = ReadOnlyStore(manager.store)
        self.llm = BudgetedLLM(manager.llm, manager.cfg.llm.calls_per_minute)

    def post_card(self, meeting_id: int, type_: str, title: str, body: str = "",
                  refs: list[int] | None = None) -> dict:
        card = self._m.store.add_card(meeting_id, self.plugin.name, type_, title, body, refs)
        self._m.bus.publish({"type": "card.posted", "card": card})
        return card

    def update_card(self, card_id: int, done: bool = True, **fields) -> dict:
        card = self._m.store.update_card(card_id, **fields)
        self._m.bus.publish({"type": "card.updated", "card": card, "done": done})
        return card

    def publish(self, event: dict) -> None:
        self._m.bus.publish({**event, "plugin": self.plugin.name})


class PluginHost:
    def __init__(self, manager: MeetingManager, plugins: list[Plugin]):
        self.manager = manager
        self.plugins = plugins
        self._queues: dict[str, asyncio.Queue] = {}
        self._tasks: list[asyncio.Task] = []
        self._unsubscribe = None

    def start(self) -> None:
        for p in self.plugins:
            q: asyncio.Queue = asyncio.Queue(maxsize=5000)
            self._queues[p.name] = q
            self._tasks.append(asyncio.create_task(self._run(p, q), name=f"plugin-{p.name}"))
        self._unsubscribe = self.manager.bus.subscribe(self._dispatch)

    async def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
        for t in self._tasks:
            t.cancel()

    def _dispatch(self, event: dict) -> None:
        for p in self.plugins:
            if event.get("type") in p.subscribes and event.get("plugin") != p.name:
                try:
                    self._queues[p.name].put_nowait(event)
                except asyncio.QueueFull:
                    log.warning("plugin %s is not keeping up; dropping %s", p.name, event.get("type"))

    async def _run(self, plugin: Plugin, q: asyncio.Queue) -> None:
        ctx = PluginContext(self.manager, plugin)
        while True:
            event = await q.get()
            if not plugin.enabled(self.manager.cfg):
                continue
            try:
                await plugin.on_event(event, ctx)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("plugin %s failed on %s", plugin.name, event.get("type"))


def builtin_plugins() -> list[Plugin]:
    from .alerts import AlertsPlugin
    from .summary import SummaryPlugin

    return [SummaryPlugin(), AlertsPlugin()]
