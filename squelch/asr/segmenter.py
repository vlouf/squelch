"""
Turns one continuous streaming-ASR stream into partial text and final segments.

The stream is never reset: resetting at each pause throws away the model's
context and drops words at segment starts (measured in phase 0). Streaming
transducer output is not revised once emitted, so tokens can be committed
whenever we like:

  - pause:  no new token for `pause` seconds of audio (kept above the chunk
            size, since tokens only arrive once per chunk). Token timestamps
            can't be used for this: tokens are emitted a chunk or more after
            they are spoken, so the last timestamp always lags the audio.
  - length: a run longer than `max_len` is cut at the last word boundary,
            preferring the end of a sentence.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000


@dataclass
class Final:
    t0: float  # seconds from stream start
    t1: float
    text: str


class Segmenter:
    def __init__(self, recognizer, language: str = "", pause: float = 1.0, chunk_s: float = 0.56,
                 max_len: float = 20.0):
        self.rec = recognizer
        self.stream = recognizer.create_stream()
        if language:
            self.stream.set_option("language", language)
        self.pause = max(pause, chunk_s + 0.4)
        self.max_len = max_len
        self.fed = 0
        self.committed = 0
        self.n_tokens = 0
        self.last_growth = 0.0
        self.last_final: Final | None = None

    @property
    def audio_time(self) -> float:
        return self.fed / SAMPLE_RATE

    def _decode(self) -> tuple[list[str], list[float]]:
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        r = self.rec.get_result_all(self.stream)
        return list(r.tokens), list(r.timestamps)

    def _commit(self, tokens: list[str], ts: list[float], upto: int) -> tuple[list[Final], str]:
        """Commit tokens[committed:upto]. Returns (new finals, punctuation to append to the previous final)."""
        trailing = ""
        # Punctuation that arrives after a pause belongs to the previous segment.
        while (self.last_final is not None and self.committed < upto
               and not tokens[self.committed].startswith(" ")
               and not tokens[self.committed][:1].isalnum()):
            trailing += tokens[self.committed].strip()
            self.committed += 1
        if trailing and self.last_final is not None:
            self.last_final.text += trailing
        new = []
        text = "".join(tokens[self.committed:upto]).strip()
        if text:
            f = Final(ts[self.committed], max(ts[upto - 1], ts[self.committed]), text)
            new.append(f)
            self.last_final = f
        self.committed = upto
        return new, trailing

    def feed(self, samples: np.ndarray) -> tuple[str, list[Final], str]:
        """Returns (uncommitted partial text, new finals, punctuation appended to the previous final)."""
        self.stream.accept_waveform(SAMPLE_RATE, samples)
        self.fed += len(samples)
        tokens, ts = self._decode()
        new: list[Final] = []
        trailing = ""
        n = len(tokens)
        if n > self.n_tokens:
            self.n_tokens = n
            self.last_growth = self.audio_time
        if n > self.committed:
            if self.audio_time - self.last_growth >= self.pause:
                new, trailing = self._commit(tokens, ts, n)
            elif ts[-1] - ts[self.committed] > self.max_len:
                starts = [i for i in range(self.committed + 1, n) if tokens[i].startswith(" ")]
                sentence = [i for i in starts if tokens[i - 1].rstrip().endswith((".", "?", "!"))]
                cut = (sentence or starts or [None])[-1]
                if cut:
                    new, trailing = self._commit(tokens, ts, cut)
        partial = "".join(tokens[self.committed:]).strip()
        return partial, new, trailing

    def finish(self) -> tuple[list[Final], str]:
        self.stream.accept_waveform(SAMPLE_RATE, np.zeros(int(0.66 * SAMPLE_RATE), np.float32))
        self.stream.input_finished()
        tokens, ts = self._decode()
        if len(tokens) > self.committed:
            return self._commit(tokens, ts, len(tokens))
        return [], ""
