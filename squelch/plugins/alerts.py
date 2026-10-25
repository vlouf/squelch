"""
Name and keyword alerts: when someone on the call says one of your alert words
(your name, a project), post an alert card and tell the page to highlight it
and, optionally, play a sound. No LLM involved.

Matching tolerates speech-recognition spelling: a single word matches with one
edit for words of 5+ letters and two edits for 8+ (Valentin ~ Valentine).
Phrases ("ocean pol") match on normalised text.
"""

from __future__ import annotations

import re
import time

from ..export import ts
from . import Plugin, PluginContext

_WORD = re.compile(r"[\w']+")


def normalise(text: str) -> list[str]:
    return [w.lower().strip("'") for w in _WORD.findall(text)]


def edit_distance(a: str, b: str, limit: int) -> int:
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def parse_words(spec: str) -> list[list[str]]:
    return [normalise(p) for p in spec.split(",") if normalise(p)]


def display_names(spec: str) -> dict[str, str]:
    """normalised alert word -> the word as the user typed it (for card titles)."""
    return {" ".join(normalise(p)): p.strip() for p in spec.split(",") if normalise(p)}


def find(words: list[list[str]], text: str) -> list[tuple[str, str]]:
    """[(alert word as configured, the text that matched)]."""
    toks = normalise(text)
    hits = []
    for kw in words:
        n = len(kw)
        for i in range(len(toks) - n + 1):
            window = toks[i:i + n]
            ok = True
            for k, w in zip(kw, window):
                limit = 2 if len(k) >= 8 else 1 if len(k) >= 5 else 0
                if w != k and (limit == 0 or edit_distance(w, k, limit) > limit):
                    ok = False
                    break
            if ok:
                hits.append((" ".join(kw), " ".join(window)))
                break
    return hits


class AlertsPlugin(Plugin):
    name = "alerts"
    subscribes = {"transcript.partial", "transcript.final"}

    def __init__(self):
        self._recent: dict[tuple[int, str, str], tuple[float, int]] = {}  # key -> (time, card id)

    def enabled(self, cfg) -> bool:
        return cfg.plugins.alerts and bool(cfg.plugins.alert_words.strip())

    async def on_event(self, event: dict, ctx: PluginContext) -> None:
        source = event.get("source") or event.get("segment", {}).get("source")
        if source == "mic" and not ctx.cfg.plugins.alerts_include_mic:
            return
        words = parse_words(ctx.cfg.plugins.alert_words)
        names = display_names(ctx.cfg.plugins.alert_words)
        seg = event.get("segment")
        text = seg["text"] if seg else event.get("text", "")
        meeting_id = event["meeting_id"]
        now = time.monotonic()
        for word, surface in find(words, text):
            key = (meeting_id, source, word)
            # Partials repeat as text grows, the final repeats the partial, and a topic word can
            # come up every few sentences: at most one alert per word per minute.
            last_t, last_card = self._recent.get(key, (-1e9, 0))
            if now - last_t < 60:
                if seg and last_card:  # the line behind an alert raised from live text is now committed
                    card = ctx.store.cards(meeting_id)
                    prev = next((c for c in card if c["id"] == last_card), None)
                    if prev is not None and not prev["refs"]:
                        ctx.update_card(last_card, refs=[seg["id"]], body=text.strip(),
                                        title=f"“{names.get(word, word)}” mentioned at {ts(seg['t0'])}")
                continue
            m = ctx.store.meeting(meeting_id)
            t = seg["t0"] if seg else None
            title = f"“{names.get(word, word)}” mentioned" + (f" at {ts(t)}" if t is not None else "")
            card = ctx.post_card(meeting_id, "alert", title, text.strip(), refs=[seg["id"]] if seg else [])
            self._recent[key] = (now, card["id"])
            ctx.publish({"type": "alert", "meeting_id": meeting_id, "word": names.get(word, word),
                         "surface": surface,
                         "card_id": card["id"], "sound": ctx.cfg.plugins.alert_sound,
                         "live": m is not None and m["ended_at"] is None})
