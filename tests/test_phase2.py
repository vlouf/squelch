"""Phase 2: alerts matching, Q&A context, re-transcription alignment, plugins + notes + summary flow."""

import asyncio

from squelch.config import Config
from squelch.events import EventBus
from squelch.plugins.alerts import find, parse_words
from squelch.qa import build_context, retrieve
from squelch.refine import chunk_segments, distribute
from squelch.session import MeetingManager
from squelch.store import Store


def test_alert_matching_tolerates_asr_spelling():
    words = parse_words("Valentin, S3CAR, ocean pol, Bob")
    assert find(words, "thanks Valentine for that")[0][0] == "valentin"
    assert find(words, "the s3car results") == [("s3car", "s3car")]
    assert find(words, "on the Ocean Pol cruise") == [("ocean pol", "ocean pol")]
    assert find(words, "a valid point") == []           # too far from "valentin"
    assert find(words, "Rob said") == []                 # short words must match exactly
    assert find(words, "ask Bob") == [("bob", "bob")]


def test_distribute_keeps_line_structure():
    lines = ["okay so we know of course that people", "always weigh the economy", "thanks for having me"]
    new = "Okay. So we know, of course, that people always weigh the economy. Thanks for having me.".split()
    out = distribute(lines, new)
    assert out == ["Okay. So we know, of course, that people", "always weigh the economy.", "Thanks for having me."]


def test_chunks_cut_at_pauses():
    segs = [{"t0": t, "t1": t + 3} for t in (0, 3.2, 6.4, 9.6, 14, 17.2)]
    chunks = chunk_segments(segs)
    assert [len(c) for c in chunks] == [4, 2]  # 9.6 s run, then a 1.4 s pause starts a new stretch


def _seg(t, text, source="system"):
    return {"t0": t, "t1": t + 5, "text": text, "source": source}


def test_qa_context_has_notes_retrieval_and_recent():
    segs = [_seg(i * 10, f"filler talk number {i}") for i in range(60)]
    segs[3]["text"] = "the radar calibration budget is forty thousand dollars"
    notes = [{"t0": 0, "t1": 240, "text": "- budget discussed"}]
    ctx = build_context(segs, notes, "What was the calibration budget?", recent_minutes=2)
    assert "Running notes" in ctx and "budget discussed" in ctx
    assert "forty thousand dollars" in ctx            # retrieved from 9 minutes earlier
    assert "filler talk number 59" in ctx             # recent, word for word
    assert "filler talk number 20" not in ctx         # old and irrelevant: left out
    assert retrieve(segs, "nothing matches xyz") == []


class StubASR:
    status = {"type": "asr.status", "state": "ready"}

    def start(self): ...
    def load(self, *a): ...
    def close(self): ...


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def stream(self, messages, **kw):
        self.calls.append(kw["purpose"])
        reply = {"notes": "- budget agreed at 40k",
                 "summary": ("Summary: Budget agreed.\nDecisions:\n- 40k budget\n"
                             "Action items:\nNone\nOpen questions:\nNone")}
        for word in reply.get(kw["purpose"], "ok").split(" "):
            yield word + " "

    async def complete(self, messages, **kw):
        return "".join([t async for t in self.stream(messages, **kw)]).strip()

    async def ollama_models(self):
        return []


async def test_notes_then_summary_flow(tmp_path):
    cfg = Config()
    cfg.paths.data_dir = str(tmp_path)
    cfg.llm.notes_minutes = 1
    store = Store(cfg.db_path)
    bus = EventBus()
    bus.bind(asyncio.get_running_loop())
    mgr = MeetingManager(cfg, store, bus)
    mgr.asr = StubASR()
    mgr.llm = FakeLLM()
    mgr.digest.m.llm = mgr.llm
    events = []
    bus.subscribe(events.append)
    mgr.startup()
    m = store.create_meeting("Budget", "en", False)
    for i in range(30):
        store.add_segment(m["id"], "system", i * 5, i * 5 + 4, "we talked about the budget and agreed numbers")
    store.update_meeting(m["id"], ended_at="2026-10-25T10:30:00")

    await mgr.digest.finish(m["id"])
    for _ in range(50):
        await asyncio.sleep(0.02)
        if any(e["type"] == "card.updated" and e.get("done") and e["card"]["type"] == "summary" for e in events):
            break
    notes = store.notes(m["id"])
    assert len(notes) >= 2 and "budget" in notes[0]["text"]
    summary = store.latest_card(m["id"], "summary")
    assert summary and "Decisions" in summary["body"]
    assert "## Summary" in (tmp_path / "exports").glob("*.md").__next__().read_text()  # re-exported
    await mgr.plugins.stop()
    store.close()


def test_alert_from_live_text_gets_its_line_later(tmp_path):
    asyncio.run(_alert_flow(tmp_path))


async def _alert_flow(tmp_path):
    from squelch.plugins import PluginContext
    from squelch.plugins.alerts import AlertsPlugin

    cfg = Config()
    cfg.paths.data_dir = str(tmp_path)
    cfg.plugins.alert_words = "Valentin"
    store = Store(cfg.db_path)
    bus = EventBus()
    mgr = MeetingManager(cfg, store, bus)
    plugin = AlertsPlugin()
    ctx = PluginContext(mgr, plugin)
    m = store.create_meeting("x", "en", False)
    await plugin.on_event({"type": "transcript.partial", "meeting_id": m["id"], "source": "system",
                           "text": "what do you think valentine"}, ctx)
    seg = store.add_segment(m["id"], "system", 12, 14, "what do you think Valentine")
    await plugin.on_event({"type": "transcript.final", "meeting_id": m["id"], "segment": seg}, ctx)
    cards = store.cards(m["id"])
    assert len(cards) == 1                       # one alert, not two
    assert cards[0]["refs"] == [seg["id"]]       # linked to the committed line
    assert cards[0]["title"] == "“Valentin” mentioned at 00:12"  # as typed, with the time
    store.close()


def test_refine_cancel_keeps_progress_and_reports():
    import asyncio
    from types import SimpleNamespace

    from squelch.refine import Refiner

    events: list[dict] = []
    m = SimpleNamespace(bus=SimpleNamespace(publish=events.append, publish_threadsafe=events.append))
    r = Refiner(m)

    def fake_run(meeting_id):
        r._check(meeting_id, 0)           # not cancelled yet: carries on
        assert r.cancel(meeting_id)       # the user presses Cancel
        r._check(meeting_id, 3)           # the next stretch notices, with 3 lines already improved
        return 99                         # never reached

    r._run = fake_run
    assert asyncio.run(r.refine(7)) == 3
    assert events[-1] == {"type": "refine.status", "meeting_id": 7, "state": "cancelled", "changed": 3}
    assert not r._pending and not r._cancel
    assert r.cancel(7) is False           # nothing left to cancel

    # A fresh run after a cancel is not affected by the old request.
    r._run = lambda meeting_id: 5
    assert asyncio.run(r.refine(7)) == 5
    assert events[-1]["state"] == "done"
