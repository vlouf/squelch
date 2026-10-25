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

    def accept_waveform(self, sr, samples):
        self.samples += len(samples)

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
        return False

    def decode_stream(self, s):
        pass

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
