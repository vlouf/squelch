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

    summary = [c for c in cards if c["type"] == "summary" and c["state"] != "dismissed" and c["body"].strip()]
    if summary:
        out += ["## Summary", "", summary_markdown(summary[-1]["body"]), ""]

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


def summary_markdown(text: str) -> str:
    """'Section:' lines become bold headings with blank lines around them, so Markdown
    doesn't run the sections together (single newlines join lines in a paragraph)."""
    out: list[str] = []
    for raw in text.strip().splitlines():
        line = raw.strip()
        m = re.match(r"^([A-Z][A-Za-z ]{2,30}):\s*(.*)$", line)
        if m:
            out += ["", f"**{m[1]}**", ""] + ([m[2]] if m[2] else [])
        elif line:
            out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def turns(segments: list[dict]) -> list[list[list[dict]]]:
    """Group segments into speaker turns, and turns into paragraphs (same rule as the page)."""
    result: list[list[list[dict]]] = []
    prev = None
    words = 0
    for s in segments:
        if (prev is None or s["source"] != prev["source"] or s.get("turn_start")
                or s["t0"] - prev["t1"] > 60):
            result.append([[s]])
            words = len(s["text"].split())
        elif new_paragraph(prev, s, words):
            result[-1].append([s])
            words = len(s["text"].split())
        else:
            result[-1][-1].append(s)
            words += len(s["text"].split())
        prev = s
    return result


def new_paragraph(prev: dict, seg: dict, words: int) -> bool:
    """Same rule as the page. The model punctuates fast speech sparsely, so pauses
    and length matter as much as full stops."""
    gap = seg["t0"] - prev["t1"]
    sentence_end = prev["text"].rstrip().endswith((".", "?", "!"))
    return (gap > 2 and words >= 25) or (words >= 50 and (sentence_end or gap > 0.6)) or words >= 80


def filename(meeting: dict) -> str:
    started = datetime.fromisoformat(meeting["started_at"])
    slug = re.sub(r"[^\w\- ]", "", meeting["title"] or "meeting").strip().replace(" ", "-")[:60] or "meeting"
    return f"{started:%Y-%m-%d_%H%M}_{slug}.md"


def write(path_dir: Path, meeting: dict, segments: list[dict], cards: list[dict]) -> Path:
    path_dir.mkdir(parents=True, exist_ok=True)
    path = path_dir / filename(meeting)
    path.write_text(render(meeting, segments, cards), encoding="utf-8")
    return path
