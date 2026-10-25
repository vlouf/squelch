"""
Markdown export of a meeting: notes, Q&A cards, then the transcript with
Me/Them labels. Your edits are what gets exported.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

LABELS = {"mic": "Me", "system": "Them"}


def ts(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def render(meeting: dict, segments: list[dict], cards: list[dict]) -> str:
    started = datetime.fromisoformat(meeting["started_at"])
    title = meeting["title"] or "Meeting"
    duration = (segments[-1]["t1"] if segments else 0) / 60
    words = sum(len(s["text"].split()) for s in segments)

    out = [f"# {title}", ""]
    out.append(f"**{started:%A %d %B %Y, %H:%M}** · {duration:.0f} min · {words:,} words · "
               f"{'French' if meeting['language'] == 'fr' else 'English'}")
    out.append("")

    if meeting.get("notes", "").strip():
        out += ["## Notes", "", meeting["notes"].strip(), ""]

    qa = [c for c in cards if c["type"] == "answer" and c["state"] != "dismissed"]
    if qa:
        out += ["## Questions asked", ""]
        for c in qa:
            out += [f"**Q: {c['title']}**", "", c["body"].strip(), ""]

    out += ["## Transcript", ""]
    for turn in turns(segments):
        first = turn[0][0]
        out.append(f"**{LABELS.get(first['source'], first['source'])}** [{ts(first['t0'])}]  ")
        for para in turn:
            out += [" ".join(s["text"] for s in para), ""]
    return "\n".join(out).rstrip() + "\n"


def turns(segments: list[dict]) -> list[list[list[dict]]]:
    """Group segments into speaker turns, and turns into paragraphs (same rule as the page)."""
    result: list[list[list[dict]]] = []
    prev = None
    words = 0
    for s in segments:
        if prev is None or s["source"] != prev["source"] or s["t0"] - prev["t1"] > 60:
            result.append([[s]])
            words = len(s["text"].split())
        elif s["t0"] - prev["t1"] > 4 or (words >= 60 and prev["text"].rstrip().endswith((".", "?", "!"))):
            result[-1].append([s])
            words = len(s["text"].split())
        else:
            result[-1][-1].append(s)
            words += len(s["text"].split())
        prev = s
    return result


def filename(meeting: dict) -> str:
    started = datetime.fromisoformat(meeting["started_at"])
    slug = re.sub(r"[^\w\- ]", "", meeting["title"] or "meeting").strip().replace(" ", "-")[:60] or "meeting"
    return f"{started:%Y-%m-%d_%H%M}_{slug}.md"


def write(path_dir: Path, meeting: dict, segments: list[dict], cards: list[dict]) -> Path:
    path_dir.mkdir(parents=True, exist_ok=True)
    path = path_dir / filename(meeting)
    path.write_text(render(meeting, segments, cards), encoding="utf-8")
    return path
