"""Segmenter logic with a fake recogniser (no model needed)."""

import numpy as np

from squelch.asr.segmenter import Segmenter


class FakeResult:
    def __init__(self, tokens, timestamps):
        self.tokens = tokens
        self.timestamps = timestamps


class FakeStream:
    def __init__(self):
        self.samples = 0
        self.options = {}
        self.ready = False

    def accept_waveform(self, sr, samples):
        self.samples += len(samples)
        self.ready = True

    def input_finished(self):
        pass

    def set_option(self, k, v):
        self.options[k] = v


class FakeRecognizer:
    """Emits scripted tokens once the stream has received enough audio."""

    def __init__(self, script):
        self.script = script  # list of (available_after_seconds, token, timestamp)

    def create_stream(self):
        return FakeStream()

    def is_ready(self, s):
        return s.ready

    def decode_stream(self, s):
        s.ready = False

    def get_result_all(self, s):
        t = s.samples / 16000
        got = [(tok, ts) for after, tok, ts in self.script if after <= t]
        return FakeResult([g[0] for g in got], [g[1] for g in got])


def feed(seg, seconds):
    finals, partial = [], ""
    for _ in range(int(seconds * 10)):
        partial, new, _trail = seg.feed(np.zeros(1600, np.float32))
        finals += new
    return partial, finals


def test_pause_commits_segment():
    rec = FakeRecognizer([(0.6, " Hello", 0.1), (0.6, " world", 0.4), (1.2, ".", 0.5)])
    seg = Segmenter(rec, pause=1.0, chunk_s=0.56)
    partial, finals = feed(seg, 1.5)
    assert finals == [] and partial == "Hello world."
    partial, finals = feed(seg, 1.0)
    assert [f.text for f in finals] == ["Hello world."]
    assert partial == ""


def test_trailing_punctuation_goes_to_previous_final():
    rec = FakeRecognizer([(0.6, " Yes", 0.1), (3.0, ".", 0.3), (3.0, " Next", 2.9)])
    seg = Segmenter(rec, pause=1.0, chunk_s=0.56)
    _, finals = feed(seg, 2.5)
    assert [f.text for f in finals] == ["Yes"]
    trailing = ""
    for _ in range(25):
        _, new, t = seg.feed(np.zeros(1600, np.float32))
        trailing += t
        finals += new
    assert trailing == "."
    assert finals[0].text == "Yes."
    assert [f.text for f in finals[1:]] == ["Next"]


def test_long_run_cut_at_sentence_boundary_and_never_mid_word():
    script = []
    t = 0.0
    words = ["one", "two", "three.", "four", "fi", "ve"]
    for i in range(60):
        w = words[i % len(words)]
        tok = w if w == "ve" else " " + w  # "fi"+"ve" is one word split in two tokens
        script.append((t + 0.6, tok, t))
        t += 0.45
    rec = FakeRecognizer(script)
    seg = Segmenter(rec, pause=1.0, chunk_s=0.56, max_len=10.0)
    _, finals = feed(seg, 15)
    assert finals, "a long run must be cut"
    assert finals[0].text.endswith("three.")
    for f in finals:
        assert not f.text.endswith(" fi")


def test_finish_flushes_pending():
    rec = FakeRecognizer([(0.6, " Last", 0.1), (0.6, " words", 0.3)])
    seg = Segmenter(rec, pause=1.0, chunk_s=0.56)
    feed(seg, 0.8)
    finals, _ = seg.finish()
    assert [f.text for f in finals] == ["Last words"]


def test_backlog_in_one_call_matches_block_by_block():
    script = [(0.6, " First", 0.1), (0.6, " part", 0.3), (4.0, " second", 3.5), (4.0, " part", 3.8)]
    a = Segmenter(FakeRecognizer(script), pause=1.0, chunk_s=0.56)
    _, fa = feed(a, 7)
    b = Segmenter(FakeRecognizer(script), pause=1.0, chunk_s=0.56)
    _, fb, _ = b.feed(np.zeros(16000 * 7, np.float32))  # 7 s backlog at once
    assert [f.text for f in fa] == [f.text for f in fb] == ["First part", "second part"]


def _words(spec):
    """[(available_after, word, ts)] from 'word@ts' items, each available 0.6 s after it is spoken."""
    return [(ts + 0.6, " " + w, ts) for w, ts in spec]


def test_change_in_uncommitted_text_cuts_there():
    spec = [("one", 0.2), ("two", 0.6), ("three", 1.0), ("four", 1.9), ("five", 2.3), ("six", 2.7)]
    seg = Segmenter(FakeRecognizer(_words(spec)), pause=1.0, chunk_s=0.56)
    feed(seg, 3.3)  # continuous speech, nothing committed yet
    seg.note_change(1.8)
    assert seg.resolve_changes() == ([], [])  # waits for the words after the change
    finals, actions = seg.resolve_changes(force=True)
    assert [f.text for f in finals] == ["one two three"] and actions == []
    _, more = feed(seg, 2.0)
    assert [f.text for f in more] == ["four five six"] and more[0].new_turn


def test_change_in_committed_text_asks_for_split_or_mark():
    spec = [("a", 0.2), ("b", 0.5), ("c", 1.5), ("d", 1.8)]
    seg = Segmenter(FakeRecognizer(_words(spec)), pause=1.0, chunk_s=0.56)
    _, finals = feed(seg, 5)
    assert [f.text for f in finals] == ["a b c d"]
    seg.note_change(1.4)
    _, actions = seg.resolve_changes()
    assert actions == [{"kind": "split", "seq": 0, "new_seq": 1, "at": 3, "t": 1.5}]  # "a b" | "c d"
    seg.note_change(1.5)
    _, actions = seg.resolve_changes()
    assert actions == [{"kind": "mark", "seq": 1}]  # already a boundary


def test_change_detector_finds_voice_switch():
    from squelch.asr.speaker import ChangeDetector

    class FakeExtractor:  # voice A before 10 s, voice B after; embedding depends on window end
        def __init__(self):
            self.t = 0

        def create_stream(self):
            ex = self

            class S:
                def accept_waveform(self, sr, x):
                    ex.last = x

                def input_finished(self):
                    pass
            return S()

        def compute(self, s):
            voice = self.last[-1]  # the test encodes the voice in the sample values
            return [1.0, 0.0] if voice < 0.5 else [0.0, 1.0]

    audio = np.concatenate([np.full(16000 * 10, 0.1, np.float32), np.full(16000 * 10, 0.9, np.float32)])
    det = ChangeDetector(FakeExtractor(), threshold=0.5)
    changes = []
    for i in range(0, audio.size, 1600):
        changes += det.feed(audio[i:i + 1600])
    assert len(changes) == 1 and abs(changes[0] - 10.0) < 1.0
