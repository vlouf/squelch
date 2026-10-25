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
        {"source": "mic", "t0": 3, "t1": 4, "text": "Fine" + " word" * 30},
        {"source": "mic", "t0": 10, "t1": 11, "text": "After a gap."},
        {"source": "system", "t0": 12, "t1": 13, "text": "Speaker A."},
        {"source": "system", "t0": 13.2, "t1": 14, "text": "Speaker B.", "turn_start": True},
    ]
    md = export.render(meeting, segs, [{"type": "answer", "state": "new", "title": "Q", "body": "A"}])
    assert "**Them** [00:00]" in md and "Hi. How are you?" in md
    assert "**Me** [00:03]" in md
    assert "word\n\nAfter a gap." in md  # a 6 s gap after 25+ words starts a paragraph
    assert md.count("**Them**") == 3  # the speaker change starts a new block
    assert "## Notes" in md and "## Questions asked" in md


def test_config_roundtrip(tmp_path):
    c = Config()
    c.update({"asr": {"language": "fr", "chunk_ms": "160"}, "audio": {"capture_mic": False}, "bogus": {}})
    p = tmp_path / "c.toml"
    c.save(p)
    d = Config.load(p)
    assert d.asr.language == "fr" and d.asr.chunk_ms == 160 and d.audio.capture_mic is False
    assert d.asr_threads >= 1


def test_config_saves_only_changes_and_migrates_v0(tmp_path):
    p = tmp_path / "c.toml"
    Config().save(p)
    assert "[asr]" not in p.read_text()  # nothing changed, nothing pinned
    # a version-0 file pinned every default of its time
    p.write_text('[asr]\nmax_segment = 20.0\npause = 1.5\n[llm]\nmax_tokens = 800\nmodel = "qwen3:8b"\n')
    c = Config.load(p)
    assert c.asr.max_segment == Config().asr.max_segment  # old default dropped
    assert c.llm.max_tokens == Config().llm.max_tokens
    assert c.asr.pause == 1.5 and c.llm.model == "qwen3:8b"  # real choices kept
