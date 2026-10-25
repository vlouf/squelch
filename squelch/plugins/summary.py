"""
End-of-meeting summary.

Runs on notes.complete (after the running notes have caught up with the end of
the meeting) or on summary.request (the "Summarize" button). Short meetings are
summarised from the transcript itself; longer ones from the running notes, so a
two-hour meeting still fits a small model's context.
"""

from __future__ import annotations

import time

from ..digest import transcript_text
from ..export import ts
from ..llm import LLMError
from . import Plugin, PluginContext

SUMMARY_PROMPT = (
    "You summarise a meeting for the user ('Me'); 'Them' is everyone else on the call. "
    "The input is a raw speech-to-text transcript or running notes, with recognition errors.\n"
    "Write exactly these four sections, in this order, plain text:\n"
    "Summary: two or three sentences.\n"
    "Decisions:\n- one line each\n"
    "Action items:\n- who: what (who only if it was said)\n"
    "Open questions:\n- one line each\n"
    "Write 'None' under a section with nothing in it. At most 200 words in total. "
    "Use only what the input says; do not invent owners, dates or numbers."
)

DIRECT_LIMIT_CHARS = 14000  # below this, summarise the transcript itself


class SummaryPlugin(Plugin):
    name = "summary"
    subscribes = {"notes.complete", "summary.request"}

    def enabled(self, cfg) -> bool:
        return cfg.plugins.summary

    async def on_event(self, event: dict, ctx: PluginContext) -> None:
        if event["type"] == "notes.complete" and not event.get("ok", True):
            # Notes failed (LLM unavailable): try anyway from the transcript; the card will say why if it fails.
            pass
        await self.summarise(event["meeting_id"], ctx)

    async def summarise(self, meeting_id: int, ctx: PluginContext) -> None:
        m = ctx.store.meeting(meeting_id)
        segs = ctx.store.segments(meeting_id)
        if m is None or sum(len(s["text"].split()) for s in segs) < 40:
            return  # nothing worth summarising
        transcript = transcript_text(segs)
        if len(transcript) <= DIRECT_LIMIT_CHARS:
            source = f"Transcript:\n\n{transcript}"
        else:
            notes = ctx.store.notes(meeting_id)
            source = "Running notes, in order:\n\n" + "\n\n".join(
                f"[{ts(n['t0'])}–{ts(n['t1'])}]\n{n['text']}" for n in notes)
            if not notes:
                source = ("Transcript (start and end only; the meeting was long):\n\n"
                          f"{transcript[:7000]}\n…\n{transcript[-7000:]}")
        for old in ctx.store.cards(meeting_id):  # a new summary replaces earlier ones
            if old["type"] == "summary" and old["state"] != "dismissed":
                ctx.update_card(old["id"], state="dismissed")
        card = ctx.post_card(meeting_id, "summary", "Meeting summary", "")
        body, last = "", 0.0
        try:
            async for tok in ctx.llm.stream(
                [{"role": "system", "content": SUMMARY_PROMPT},
                 {"role": "user", "content": source + "\n\n---\nWrite the four sections now (at most 200 words)."}],
                meeting_id=meeting_id, purpose="summary", cloud_allowed=m["cloud_allowed"], max_tokens=500,
            ):
                body += tok
                if time.monotonic() - last > 0.2:
                    last = time.monotonic()
                    ctx.update_card(card["id"], done=False, body=body)
            from ..llm import clean

            ctx.update_card(card["id"], body=clean(body))
        except LLMError as e:
            ctx.update_card(card["id"], body=f"⚠ Could not summarise: {e}")
