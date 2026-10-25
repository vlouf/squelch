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
  - speaker change (from speaker.ChangeDetector): snapped to the widest gap
            between words near the estimated time. If that point is not yet
            committed, the text is cut there; if it is, an action asks the
            main process to split (or just mark) the stored segment.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000


@dataclass
class Final:
    t0: float  # seconds from stream start
    t1: float
    text: str
    seq: int = 0  # index of this final within the stream
    new_turn: bool = False  # a different speaker starts here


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
        self.tokens: list[str] = []
        self.ts: list[float] = []
        self.ranges: list[tuple[int, int]] = []  # token range of each final, by seq
        self.new_turn_next = False
        self.pending_changes: list[float] = []

    @property
    def audio_time(self) -> float:
        return self.fed / SAMPLE_RATE

    def _decode(self, force: bool = False) -> None:
        """Run the model on any complete chunks; refresh the token list only if it ran.

        Reading the result copies every token of the meeting so far, so it is
        done once per model chunk rather than once per 100 ms block.
        """
        ran = False
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
            ran = True
        if ran or force:
            r = self.rec.get_result_all(self.stream)
            self.tokens = list(r.tokens)
            self.ts = list(r.timestamps)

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
            a, _ = self.ranges[self.last_final.seq]
            self.ranges[self.last_final.seq] = (a, self.committed)
        new = []
        text = "".join(tokens[self.committed:upto]).strip()
        if text:
            f = Final(ts[self.committed], max(ts[upto - 1], ts[self.committed]), text,
                      seq=len(self.ranges), new_turn=self.new_turn_next)
            self.ranges.append((self.committed, upto))
            self.new_turn_next = False
            new.append(f)
            self.last_final = f
        self.committed = upto
        return new, trailing

    def partial(self) -> str:
        return "".join(self.tokens[self.committed:]).strip()

    # --------------------------------------------------------- speaker changes
    def note_change(self, t: float) -> None:
        self.pending_changes.append(t)

    def _cut_index(self, t: float) -> int | None:
        """Word start nearest t with the widest gap before it (turns happen at pauses)."""
        ts, tokens = self.ts, self.tokens
        lo = bisect.bisect_left(ts, t - 1.0)
        hi = bisect.bisect_right(ts, t + 1.0)
        cands = [i for i in range(max(lo, 1), hi) if tokens[i].startswith(" ")]
        if cands:
            return max(cands, key=lambda i: (round(ts[i] - ts[i - 1], 2), -abs(ts[i] - t)))
        j = bisect.bisect_left(ts, t)
        for i in range(max(j, 1), len(tokens)):
            if ts[i] > t + 3:
                break
            if tokens[i].startswith(" "):
                return i
        return None

    def resolve_changes(self, force: bool = False) -> tuple[list[Final], list[dict]]:
        """Apply pending speaker changes once the words around them have been decoded.

        Returns (new finals, actions for already-committed text). Actions:
          {"kind": "mark", "seq"}                              final `seq` starts a new turn
          {"kind": "split", "seq", "new_seq", "at", "t"}       split final `seq` at char `at`
        """
        finals: list[Final] = []
        actions: list[dict] = []
        keep = []
        for t in self.pending_changes:
            decoded_past = bool(self.ts) and self.ts[-1] >= t + 1.0
            silent = self.audio_time - self.last_growth >= self.pause  # nothing more is coming
            if not force and not decoded_past and not silent and self.audio_time < t + 4.0:
                keep.append(t)
                continue
            cut = self._cut_index(t)
            if cut is None or cut >= self.committed:
                if cut is not None and cut > self.committed:
                    f, _ = self._commit(self.tokens, self.ts, cut)
                    finals += f
                self.new_turn_next = True
                continue
            seq = next((k for k, (a, b) in enumerate(self.ranges) if a <= cut < b), None)
            if seq is None:
                continue
            a, b = self.ranges[seq]
            if cut == a:
                actions.append({"kind": "mark", "seq": seq})
            else:
                at = len("".join(self.tokens[a:cut]).strip())
                new_seq = len(self.ranges)
                self.ranges[seq] = (a, cut)
                self.ranges.append((cut, b))
                if self.last_final is not None and self.last_final.seq == seq:
                    self.last_final = Final(self.ts[cut], self.last_final.t1, "", seq=new_seq)
                actions.append({"kind": "split", "seq": seq, "new_seq": new_seq, "at": at, "t": self.ts[cut]})
        self.pending_changes = keep
        return finals, actions

    def feed(self, samples: np.ndarray) -> tuple[str, list[Final], str]:
        """Feed any amount of audio. Returns (uncommitted partial text, new finals,
        punctuation appended to the previous final).

        Large inputs (a backlog after the model loaded) are walked in 100 ms
        steps so pauses are still detected where they happened.
        """
        new: list[Final] = []
        trailing = ""
        step = SAMPLE_RATE // 10
        for i in range(0, max(len(samples), 1), step):
            part = samples[i : i + step]
            if part.size:
                self.stream.accept_waveform(SAMPLE_RATE, part)
                self.fed += len(part)
            self._decode()
            f, t = self._check()
            new += f
            trailing += t
        return self.partial(), new, trailing

    def _check(self) -> tuple[list[Final], str]:
        tokens, ts = self.tokens, self.ts
        n = len(tokens)
        if n > self.n_tokens:
            self.n_tokens = n
            self.last_growth = self.audio_time
        if n > self.committed:
            if self.audio_time - self.last_growth >= self.pause:
                return self._commit(tokens, ts, n)
            if ts[-1] - ts[self.committed] > self.max_len:
                starts = [i for i in range(self.committed + 1, n) if tokens[i].startswith(" ")]
                sentence = [i for i in starts if tokens[i - 1].rstrip().endswith((".", "?", "!"))]
                cut = (sentence or starts or [None])[-1]
                if cut:
                    return self._commit(tokens, ts, cut)
        return [], ""

    def finish(self) -> tuple[list[Final], str]:
        self.stream.accept_waveform(SAMPLE_RATE, np.zeros(int(0.66 * SAMPLE_RATE), np.float32))
        self.stream.input_finished()
        self._decode(force=True)
        if len(self.tokens) > self.committed:
            return self._commit(self.tokens, self.ts, len(self.tokens))
        return [], ""
