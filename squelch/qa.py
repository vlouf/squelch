"""
Context for questions about the meeting.

  1. running notes of the earlier parts (compact view of the whole meeting)
  2. up to 3 earlier passages (about a minute each) that share the question's
     words, ranked by a BM25-style score (no embedding model needed)
  3. the last `recent_minutes` word for word
"""

from __future__ import annotations

import math
import re
from collections import Counter

from .digest import transcript_text
from .export import ts

STOP = set("""a an and are as at be but by can could did do does for from had has have how i if in is it its
just like me my of on or so that the their them then there these they this to was we were what when where which
who why will with would you your about any said say says talk talked meeting""".split())


def terms(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-zà-ÿ0-9']+", text.lower()) if w not in STOP and len(w) > 1]


def windows(segs: list[dict], length: float = 60.0) -> list[list[dict]]:
    out: list[list[dict]] = []
    for s in segs:
        if not out or s["t1"] - out[-1][0]["t0"] > length:
            out.append([])
        out[-1].append(s)
    return out


def retrieve(segs: list[dict], question: str, k: int = 3) -> list[list[dict]]:
    q = set(terms(question))
    wins = windows(segs)
    if not q or not wins:
        return []
    docs = [Counter(terms(" ".join(s["text"] for s in w))) for w in wins]
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / n or 1
    df = {t: sum(1 for d in docs if t in d) for t in q}
    scored = []
    for w, d in zip(wins, docs):
        length = sum(d.values()) or 1
        score = 0.0
        for t in q:
            tf = d.get(t, 0)
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
        if score > 0:
            scored.append((score, w))
    top = sorted(scored, key=lambda x: -x[0])[:k]
    return sorted((w for _, w in top), key=lambda w: w[0]["t0"])


def build_context(segs: list[dict], notes: list[dict], question: str, recent_minutes: float) -> str:
    if not segs:
        return "Transcript: (nothing transcribed yet)"
    horizon = segs[-1]["t1"] - recent_minutes * 60
    recent = [s for s in segs if s["t1"] >= horizon]
    older = [s for s in segs if s["t1"] < horizon]
    parts = []
    early_notes = [n for n in notes if n["t0"] < horizon]
    if early_notes:
        parts.append("Running notes of the earlier parts:\n" + "\n".join(
            f"[{ts(n['t0'])}–{ts(n['t1'])}]\n{n['text']}" for n in early_notes))
    found = retrieve(older, question)
    if found:
        parts.append("Earlier passages that may be relevant:\n" + "\n…\n".join(transcript_text(w) for w in found))
    label = f"Last {recent_minutes:g} minutes, word for word" if older else "Transcript"
    parts.append(f"{label}:\n{transcript_text(recent)}")
    return "\n\n".join(parts)
