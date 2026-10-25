from squelch import export
from squelch.config import Config
from squelch.store import Store


def test_store_roundtrip_and_edit_lock(tmp_path):
    st = Store(tmp_path / "s.db")
    m = st.create_meeting("Weekly", "en", False)
    a = st.add_segment(m["id"], "system", 0.0, 2.0, "hello there")
    b = st.add_segment(m["id"], "mic", 2.5, 3.0, "hi")
    st.edit_segment(a["id"], "Hello there")
    # late punctuation from the model must not overwrite a user edit
    st.append_to_segment(a["id"], ".")
    st.append_to_segment(b["id"], ".")
    segs = st.segments(m["id"])
    assert segs[0]["text"] == "Hello there" and segs[0]["edited"]
    assert segs[0]["asr_text"] == "hello there."
    assert segs[1]["text"] == "hi."
    st.update_meeting(m["id"], notes="n", cloud_allowed=True)
    assert st.meeting(m["id"])["cloud_allowed"] is True
    c = st.add_card(m["id"], "qa", "answer", "Q?", "A.")
    st.update_card(c["id"], state="accepted")
    assert st.cards(m["id"])[0]["state"] == "accepted"
    st.close()


def test_export_groups_turns_and_paragraphs():
    meeting = {"title": "T", "started_at": "2026-10-25T10:00:00", "language": "en", "notes": "my note"}
    segs = [
        {"source": "system", "t0": 0, "t1": 1, "text": "Hi."},
        {"source": "system", "t0": 1.5, "t1": 2, "text": "How are you?"},
        {"source": "mic", "t0": 3, "t1": 4, "text": "Fine."},
        {"source": "mic", "t0": 10, "t1": 11, "text": "After a gap."},
    ]
    md = export.render(meeting, segs, [{"type": "answer", "state": "new", "title": "Q", "body": "A"}])
    assert "**Them** [00:00]" in md and "Hi. How are you?" in md
    assert "**Me** [00:03]" in md
    assert "Fine.\n\nAfter a gap." in md  # > 4 s gap starts a paragraph
    assert "## Notes" in md and "## Questions asked" in md


def test_config_roundtrip(tmp_path):
    c = Config()
    c.update({"asr": {"language": "fr", "chunk_ms": "160"}, "audio": {"capture_mic": False}, "bogus": {}})
    p = tmp_path / "c.toml"
    c.save(p)
    d = Config.load(p)
    assert d.asr.language == "fr" and d.asr.chunk_ms == 160 and d.audio.capture_mic is False
    assert d.asr_threads >= 1
