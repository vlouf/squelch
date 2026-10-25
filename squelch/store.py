"""
SQLite store. One database for all meetings; audio and screenshots live in a
folder per meeting. Written as events happen, so a crash loses at most the
current partial line.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meeting (
    id            INTEGER PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    language      TEXT NOT NULL DEFAULT 'en',
    cloud_allowed INTEGER NOT NULL DEFAULT 0,
    notes         TEXT NOT NULL DEFAULT '',
    export_path   TEXT
);
CREATE TABLE IF NOT EXISTS segment (
    id          INTEGER PRIMARY KEY,
    meeting_id  INTEGER NOT NULL REFERENCES meeting(id) ON DELETE CASCADE,
    source      TEXT NOT NULL,             -- 'mic' | 'system'
    t0          REAL NOT NULL,             -- seconds from meeting start
    t1          REAL NOT NULL,
    text        TEXT NOT NULL,
    asr_text    TEXT NOT NULL,             -- what the model produced, kept for evaluation
    stage       TEXT NOT NULL DEFAULT 'final',   -- 'final' | 'refined'
    edited      INTEGER NOT NULL DEFAULT 0,      -- 1 = user edited; later passes leave it alone
    words       TEXT,                      -- JSON, reserved for word timings
    turn_start  INTEGER NOT NULL DEFAULT 0       -- 1 = a different speaker starts here
);
CREATE INDEX IF NOT EXISTS segment_meeting ON segment(meeting_id, t0);
CREATE TABLE IF NOT EXISTS screenshot (
    id         INTEGER PRIMARY KEY,
    meeting_id INTEGER NOT NULL REFERENCES meeting(id) ON DELETE CASCADE,
    t          REAL NOT NULL,
    path       TEXT NOT NULL,
    region     TEXT,
    ocr_text   TEXT
);
CREATE TABLE IF NOT EXISTS card (
    id         INTEGER PRIMARY KEY,
    meeting_id INTEGER NOT NULL REFERENCES meeting(id) ON DELETE CASCADE,
    plugin     TEXT NOT NULL,
    type       TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    refs       TEXT NOT NULL DEFAULT '[]',
    state      TEXT NOT NULL DEFAULT 'new',  -- 'new' | 'accepted' | 'dismissed'
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS note (
    id         INTEGER PRIMARY KEY,
    meeting_id INTEGER NOT NULL REFERENCES meeting(id) ON DELETE CASCADE,
    t0         REAL NOT NULL,   -- span of transcript these running notes cover
    t1         REAL NOT NULL,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS note_meeting ON note(meeting_id, t0);
CREATE TABLE IF NOT EXISTS llm_call (
    id         INTEGER PRIMARY KEY,
    meeting_id INTEGER REFERENCES meeting(id) ON DELETE SET NULL,
    purpose    TEXT NOT NULL,
    provider   TEXT NOT NULL,
    model      TEXT NOT NULL,
    chars_sent INTEGER NOT NULL,
    at         TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was created (caller holds the lock)."""
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(segment)")}
        if "turn_start" not in cols:
            self._db.execute("ALTER TABLE segment ADD COLUMN turn_start INTEGER NOT NULL DEFAULT 0")

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def _all(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self._all(sql, args)
        return rows[0] if rows else None

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---------------------------------------------------------------- meeting
    def create_meeting(self, title: str, language: str, cloud_allowed: bool) -> dict:
        cur = self._exec(
            "INSERT INTO meeting (title, started_at, language, cloud_allowed) VALUES (?, ?, ?, ?)",
            (title, now(), language, int(cloud_allowed)),
        )
        return self.meeting(cur.lastrowid)

    def meeting(self, meeting_id: int) -> dict | None:
        m = self._one("SELECT * FROM meeting WHERE id = ?", (meeting_id,))
        if m:
            m["cloud_allowed"] = bool(m["cloud_allowed"])
        return m

    def meetings(self, limit: int = 200) -> list[dict]:
        return self._all(
            """SELECT m.id, m.title, m.started_at, m.ended_at, m.language,
                      (SELECT COUNT(*) FROM segment s WHERE s.meeting_id = m.id) AS segments
               FROM meeting m ORDER BY m.id DESC LIMIT ?""",
            (limit,),
        )

    def update_meeting(self, meeting_id: int, **fields) -> dict | None:
        allowed = {"title", "ended_at", "notes", "export_path", "cloud_allowed", "language"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if sets:
            cols = ", ".join(f"{k} = ?" for k in sets)
            vals = tuple(int(v) if isinstance(v, bool) else v for v in sets.values())
            self._exec(f"UPDATE meeting SET {cols} WHERE id = ?", (*vals, meeting_id))
        return self.meeting(meeting_id)

    def delete_meeting(self, meeting_id: int) -> None:
        self._exec("DELETE FROM meeting WHERE id = ?", (meeting_id,))

    # ---------------------------------------------------------------- segment
    def add_segment(self, meeting_id: int, source: str, t0: float, t1: float, text: str,
                    turn_start: bool = False) -> dict:
        cur = self._exec(
            "INSERT INTO segment (meeting_id, source, t0, t1, text, asr_text, turn_start) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (meeting_id, source, t0, t1, text, text, int(turn_start)),
        )
        return self.segment(cur.lastrowid)

    def segment(self, segment_id: int) -> dict | None:
        s = self._one("SELECT * FROM segment WHERE id = ?", (segment_id,))
        if s:
            s["edited"] = bool(s["edited"])
            s["turn_start"] = bool(s["turn_start"])
        return s

    def set_turn_start(self, segment_id: int) -> dict | None:
        self._exec("UPDATE segment SET turn_start = 1 WHERE id = ?", (segment_id,))
        return self.segment(segment_id)

    def split_segment(self, segment_id: int, at: int, t_mid: float) -> tuple[dict, dict] | None:
        """Split a model-written segment at character `at`; the second part starts a new turn.
        User-edited segments are never split (the offsets no longer apply)."""
        seg = self.segment(segment_id)
        if seg is None or seg["edited"] or not (0 < at < len(seg["text"])):
            return None
        first, second = seg["text"][:at].strip(), seg["text"][at:].strip()
        if not first or not second:
            return None
        t_mid = min(max(t_mid, seg["t0"]), seg["t1"])
        a_first, a_second = seg["asr_text"][:at].strip(), seg["asr_text"][at:].strip()
        self._exec("UPDATE segment SET text = ?, asr_text = ?, t1 = ? WHERE id = ?",
                   (first, a_first, t_mid, segment_id))
        cur = self._exec(
            "INSERT INTO segment (meeting_id, source, t0, t1, text, asr_text, turn_start) VALUES (?, ?, ?, ?, ?, ?, 1)",
            (seg["meeting_id"], seg["source"], t_mid, seg["t1"], second, a_second),
        )
        return self.segment(segment_id), self.segment(cur.lastrowid)

    def segments(self, meeting_id: int, since_t: float | None = None) -> list[dict]:
        if since_t is None:
            rows = self._all("SELECT * FROM segment WHERE meeting_id = ? ORDER BY t0, id", (meeting_id,))
        else:
            rows = self._all(
                "SELECT * FROM segment WHERE meeting_id = ? AND t1 >= ? ORDER BY t0, id", (meeting_id, since_t)
            )
        for r in rows:
            r["edited"] = bool(r["edited"])
            r["turn_start"] = bool(r["turn_start"])
        return rows

    def refine_segment(self, segment_id: int, text: str) -> dict | None:
        """Replace model text with the after-meeting pass. Never touches user-edited segments."""
        self._exec("UPDATE segment SET text = ?, stage = 'refined' WHERE id = ? AND edited = 0", (text, segment_id))
        return self.segment(segment_id)

    def edit_segment(self, segment_id: int, text: str) -> dict | None:
        self._exec("UPDATE segment SET text = ?, edited = 1 WHERE id = ?", (text, segment_id))
        return self.segment(segment_id)

    def append_to_segment(self, segment_id: int, suffix: str) -> dict | None:
        """Model output arriving late (punctuation). Skipped for user-edited segments."""
        self._exec(
            "UPDATE segment SET asr_text = asr_text || ?, text = CASE WHEN edited THEN text ELSE text || ? END "
            "WHERE id = ?",
            (suffix, suffix, segment_id),
        )
        return self.segment(segment_id)

    # ------------------------------------------------------------------- card
    def add_card(self, meeting_id: int, plugin: str, type_: str, title: str, body: str = "",
                 refs: list[int] | None = None) -> dict:
        cur = self._exec(
            "INSERT INTO card (meeting_id, plugin, type, title, body, refs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (meeting_id, plugin, type_, title, body, json.dumps(refs or []), now()),
        )
        return self.card(cur.lastrowid)

    def card(self, card_id: int) -> dict | None:
        c = self._one("SELECT * FROM card WHERE id = ?", (card_id,))
        if c:
            c["refs"] = json.loads(c["refs"])
        return c

    def cards(self, meeting_id: int) -> list[dict]:
        rows = self._all("SELECT * FROM card WHERE meeting_id = ? ORDER BY id", (meeting_id,))
        for r in rows:
            r["refs"] = json.loads(r["refs"])
        return rows

    def update_card(self, card_id: int, **fields) -> dict | None:
        allowed = {"title", "body", "state", "refs"}
        sets = {k: (json.dumps(v) if k == "refs" else v) for k, v in fields.items() if k in allowed}
        if sets:
            cols = ", ".join(f"{k} = ?" for k in sets)
            self._exec(f"UPDATE card SET {cols} WHERE id = ?", (*sets.values(), card_id))
        return self.card(card_id)

    # ------------------------------------------------------------ running notes
    def add_note(self, meeting_id: int, t0: float, t1: float, text: str) -> dict:
        cur = self._exec("INSERT INTO note (meeting_id, t0, t1, text, created_at) VALUES (?, ?, ?, ?, ?)",
                         (meeting_id, t0, t1, text, now()))
        return self._one("SELECT * FROM note WHERE id = ?", (cur.lastrowid,))

    def notes(self, meeting_id: int) -> list[dict]:
        return self._all("SELECT * FROM note WHERE meeting_id = ? ORDER BY t0", (meeting_id,))

    def clear_notes(self, meeting_id: int) -> None:
        self._exec("DELETE FROM note WHERE meeting_id = ?", (meeting_id,))

    def latest_card(self, meeting_id: int, type_: str) -> dict | None:
        rows = [c for c in self.cards(meeting_id) if c["type"] == type_ and c["state"] != "dismissed"]
        return rows[-1] if rows else None

    # ---------------------------------------------------------------- llm log
    def log_llm_call(self, meeting_id: int | None, purpose: str, provider: str, model: str, chars: int) -> None:
        self._exec(
            "INSERT INTO llm_call (meeting_id, purpose, provider, model, chars_sent, at) VALUES (?, ?, ?, ?, ?, ?)",
            (meeting_id, purpose, provider, model, chars, now()),
        )

    def llm_calls(self, meeting_id: int) -> list[dict]:
        return self._all("SELECT * FROM llm_call WHERE meeting_id = ? ORDER BY id", (meeting_id,))
