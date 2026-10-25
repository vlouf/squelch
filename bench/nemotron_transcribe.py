# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "sherpa-onnx>=1.13.4",
#     "av>=12",
#     "numpy",
#     "sounddevice",
#     "jiwer",
# ]
# ///
"""
Phase 0 benchmark: transcribe an audio or video file with NVIDIA Nemotron
streaming ASR (INT8, CPU) through sherpa-onnx.

Two modes:

  file mode (default)  Decode the whole file as fast as possible, write a
                       timestamped transcript, report the real-time factor.
  --live               Play the audio through your speakers and print the
                       transcript as it streams, like Squelch would show it.

Examples (from the repo root):

  uv run bench/nemotron_transcribe.py "podcast/podcast - nytimes - daily.mp4"
  uv run bench/nemotron_transcribe.py "podcast/podcast - nytimes - daily.mp4" --live --start 120 --duration 60
  uv run bench/nemotron_transcribe.py "podcast/podcast - nytimes - daily.mp4" --chunk-ms 160
  uv run bench/nemotron_transcribe.py "podcast/podcast - nytimes - daily.mp4" --reference "podcast/transcript - nytimes - daily.txt"
  uv run bench/nemotron_transcribe.py some_french_file.mp3 --model fr

Models are downloaded once into bench/models/ (about 650 MB each).
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
RELEASE_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
MODELS_DIR = Path(__file__).resolve().parent / "models"

# sherpa-onnx pre-converted INT8 packages. The chunk size is baked into each export.
MODELS = {
    "en": {
        "name": "sherpa-onnx-nemotron-speech-streaming-en-0.6b-{chunk}ms-int8-2026-04-25",
        "chunks": (80, 160, 560, 1120),
        "language": None,  # English-only model ignores the language option
    },
    "fr": {
        "name": "sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-{chunk}ms-int8-2026-06-11",
        "chunks": (80, 160, 320, 560, 1120),
        "language": "fr",  # multilingual model, pinned to French
    },
}


# --------------------------------------------------------------------------- #
# Model download
# --------------------------------------------------------------------------- #
def ensure_model(kind: str, chunk_ms: int) -> Path:
    spec = MODELS[kind]
    if chunk_ms not in spec["chunks"]:
        sys.exit(f"--chunk-ms for model '{kind}' must be one of {spec['chunks']}")
    name = spec["name"].format(chunk=chunk_ms)
    model_dir = MODELS_DIR / name
    if (model_dir / "tokens.txt").exists():
        return model_dir

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    archive = MODELS_DIR / f"{name}.tar.bz2"
    url = f"{RELEASE_URL}/{name}.tar.bz2"
    print(f"Downloading {url}")

    last = [-1]

    def progress(blocks: int, block_size: int, total: int) -> None:
        if total > 0:
            done = min(blocks * block_size, total)
            pct = int(100 * done / total)
            if pct // 5 != last[0]:  # update every 5%
                last[0] = pct // 5
                print(f"\r  {done / 1e6:6.0f} / {total / 1e6:.0f} MB", end="", flush=True)

    tmp = archive.with_suffix(".part")
    urllib.request.urlretrieve(url, tmp, reporthook=progress)
    tmp.replace(archive)
    print("\nExtracting...")
    with tarfile.open(archive, "r:bz2") as tar:
        tar.extractall(MODELS_DIR, filter="data")
    archive.unlink()
    return model_dir


def build_recognizer(model_dir: Path, threads: int):
    import sherpa_onnx

    # Feature size (128 mel bins) is read from the model's metadata.
    # Endpoint detection stays off: we never reset the stream (see Segmenter).
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(model_dir / "tokens.txt"),
        encoder=str(model_dir / "encoder.int8.onnx"),
        decoder=str(model_dir / "decoder.int8.onnx"),
        joiner=str(model_dir / "joiner.int8.onnx"),
        num_threads=threads,
        sample_rate=SAMPLE_RATE,
        decoding_method="greedy_search",
        provider="cpu",
    )


# --------------------------------------------------------------------------- #
# Audio loading (any format ffmpeg reads, via PyAV's bundled ffmpeg)
# --------------------------------------------------------------------------- #
def load_audio(path: Path, start: float, duration: float | None) -> np.ndarray:
    import av

    chunks: list[np.ndarray] = []
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        if start > 0:
            container.seek(int(start / stream.time_base), stream=stream)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):  # flush
            chunks.append(out.to_ndarray().reshape(-1))

    audio = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, np.float32)
    # Seeking lands on a keyframe at or before `start`; the trim below is approximate
    # to within a frame, which is fine for listening tests.
    if duration is not None:
        audio = audio[: int(duration * SAMPLE_RATE)]
    return audio


def fmt_ts(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- #
# Decoding
# --------------------------------------------------------------------------- #
class Segmenter:
    """
    Feeds audio into ONE continuous stream and cuts segments at pauses.

    The stream is never reset: resetting at each pause throws away the model's
    context and drops words at segment starts. Streaming transducer output is
    not revised once emitted, so tokens can be committed whenever we like.

    A pause = no new token for `pause` seconds of audio. (Token timestamps can't
    be used for this: the model emits each token a chunk or more after it was
    spoken, so the last timestamp always lags the audio clock.) The pause is
    kept above the chunk size, since tokens can only arrive once per chunk.
    """

    def __init__(self, recognizer, language: str | None, offset: float,
                 pause: float = 1.0, chunk_s: float = 0.56, max_len: float = 20.0):
        self.rec = recognizer
        self.stream = recognizer.create_stream()
        if language:
            self.stream.set_option("language", language)
        self.offset = offset
        self.pause = max(pause, chunk_s + 0.4)
        self.max_len = max_len
        self.fed = 0  # samples fed so far
        self.committed = 0  # number of tokens already in segments
        self.n_tokens = 0
        self.last_growth = 0.0  # audio time when the token count last grew
        self.segments: list[tuple[float, float, str]] = []

    @property
    def audio_time(self) -> float:
        return self.fed / SAMPLE_RATE

    def _decode(self) -> tuple[list[str], list[float]]:
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        r = self.rec.get_result_all(self.stream)
        return list(r.tokens), list(r.timestamps)

    def _commit(self, tokens: list[str], ts: list[float], upto: int) -> list[tuple[float, float, str]]:
        # Punctuation that arrives after a pause belongs to the previous segment.
        while (self.segments and self.committed < upto
               and not tokens[self.committed].startswith(" ")
               and not tokens[self.committed][:1].isalnum()):
            s, e, text = self.segments[-1]
            self.segments[-1] = (s, e, text + tokens[self.committed].strip())
            self.committed += 1
        if self.committed >= upto:
            return []
        text = "".join(tokens[self.committed:upto]).strip()
        new = []
        if text:
            seg = (self.offset + ts[self.committed], self.offset + ts[upto - 1], text)
            self.segments.append(seg)
            new.append(seg)
        self.committed = upto
        return new

    def feed(self, samples: np.ndarray) -> tuple[str, list[tuple[float, float, str]]]:
        """Returns (current uncommitted text, newly committed segments)."""
        self.stream.accept_waveform(SAMPLE_RATE, samples)
        self.fed += len(samples)
        tokens, ts = self._decode()
        new: list[tuple[float, float, str]] = []
        n = len(tokens)
        if n > self.n_tokens:
            self.n_tokens = n
            self.last_growth = self.audio_time
        if n > self.committed:
            if self.audio_time - self.last_growth >= self.pause:
                new = self._commit(tokens, ts, n)
            elif ts[-1] - ts[self.committed] > self.max_len:
                # Long run with no pause: cut at the last word boundary, preferring
                # the end of a sentence, and keep the unfinished word pending.
                starts = [i for i in range(self.committed + 1, n) if tokens[i].startswith(" ")]
                sentence = [i for i in starts if tokens[i - 1].rstrip().endswith((".", "?", "!"))]
                cut = (sentence or starts or [None])[-1]
                if cut:
                    new = self._commit(tokens, ts, cut)
        partial = "".join(tokens[self.committed:]).strip()
        return partial, new

    def finish(self) -> list[tuple[float, float, str]]:
        # Tail padding lets the model emit the last words.
        self.stream.accept_waveform(SAMPLE_RATE, np.zeros(int(0.66 * SAMPLE_RATE), np.float32))
        self.stream.input_finished()
        tokens, ts = self._decode()
        return self._commit(tokens, ts, len(tokens)) if len(tokens) > self.committed else []


def run_file(rec, audio: np.ndarray, language: str | None, offset: float, step: float, pause: float, chunk_s: float):
    seg = Segmenter(rec, language, offset, pause, chunk_s)
    n = int(step * SAMPLE_RATE)
    t0 = time.perf_counter()
    for i in range(0, len(audio), n):
        _, new = seg.feed(audio[i : i + n])
        for s, e, text in new:
            print(f"[{fmt_ts(s)}] {text}")
        if i % (60 * SAMPLE_RATE) < n:  # progress roughly every minute of audio
            done = i / max(len(audio), 1)
            print(f"  ... {done:5.1%} of audio, {time.perf_counter() - t0:6.1f} s elapsed", file=sys.stderr)
    for s, e, text in seg.finish():
        print(f"[{fmt_ts(s)}] {text}")
    return seg.segments, time.perf_counter() - t0


def run_live(rec, audio: np.ndarray, language: str | None, offset: float, step: float, pause: float, chunk_s: float, play: bool):
    """Feed audio at real-time pace (optionally playing it) and redraw the partial in place."""
    seg = Segmenter(rec, language, offset, pause, chunk_s)
    n = int(step * SAMPLE_RATE)
    width = shutil.get_terminal_size((100, 20)).columns - 1
    decode_times: list[float] = []

    player = None
    if play:
        try:
            import sounddevice as sd

            sd.play(audio, SAMPLE_RATE)
            player = sd
        except Exception as e:  # no audio device etc.
            print(f"(playback unavailable: {e}; streaming silently)")

    start = time.perf_counter()
    for i in range(0, len(audio), n):
        # Wait until this block would have been heard in real time.
        target = start + i / SAMPLE_RATE
        delay = target - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        t = time.perf_counter()
        partial, new = seg.feed(audio[i : i + n])
        decode_times.append(time.perf_counter() - t)
        for s, e, text in new:
            print("\r" + " " * width + "\r", end="")
            print(f"[{fmt_ts(s)}] {text}")
        if partial:
            tail = partial[-(width - 4):]
            print("\r" + " " * width + "\r" + f"  … {tail}", end="", flush=True)

    print("\r" + " " * width + "\r", end="")
    for s, e, text in seg.finish():
        print(f"[{fmt_ts(s)}] {text}")
    if player:
        player.stop()

    # The model only runs once a full chunk has arrived; most 100 ms feeds just buffer.
    dt = np.array(decode_times) * 1000
    dt = dt[dt > 5] if (dt > 5).any() else dt
    print(
        f"\nCompute per model chunk: median {np.median(dt):.0f} ms, max {dt.max():.0f} ms "
        f"(must stay well under the chunk size to keep up in real time)"
    )
    return seg.segments


# --------------------------------------------------------------------------- #
# Optional WER against a reference transcript (NYT "The Daily" format)
# --------------------------------------------------------------------------- #
def load_reference(path: Path) -> str:
    """Keeps indented spoken lines, drops speaker-name lines, [STAGE] and ^TAG^ markers."""
    spoken = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or not line[:1].isspace():
            continue  # blank, or an unindented speaker name
        text = re.sub(r"\[[^\]]*\]", " ", line)
        text = re.sub(r"\^[^^]*\^", " ", text)
        spoken.append(text)
    return " ".join(spoken)


def normalise(text: str) -> str:
    text = text.lower().replace("’", "'").replace("—", " ").replace("–", " ")
    text = re.sub(r"[^\w\s']", " ", text)
    text = re.sub(r"\b(uh|um|mm|hmm|mhm)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def report_wer(hyp: str, ref_path: Path) -> None:
    import jiwer

    ref = normalise(load_reference(ref_path))
    hyp = normalise(hyp)
    out = jiwer.process_words(ref, hyp)
    print(
        f"\nWER vs reference: {out.wer:.1%}  "
        f"(sub {out.substitutions}, del {out.deletions}, ins {out.insertions}, "
        f"{len(ref.split())} reference words)"
    )
    print("Note: the reference includes ads/intro differences and the normaliser is rough;")
    print("use this for comparing models on the same file, not as an absolute score.")


# --------------------------------------------------------------------------- #
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("audio", type=Path, help="audio or video file (mp4, mp3, m4a, wav, ...)")
    p.add_argument("--model", choices=MODELS, default="en", help="en = Nemotron EN, fr = Nemotron 3.5 pinned to French")
    p.add_argument("--language", help="override the language option for the multilingual model (e.g. fr, auto)")
    p.add_argument("--chunk-ms", type=int, default=560, help="model chunk size: lower = faster partials, slightly less accurate")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--start", type=float, default=0.0, help="start offset in seconds")
    p.add_argument("--duration", type=float, help="only process this many seconds")
    p.add_argument("--pause", type=float, default=1.0, help="silence (s) that ends a transcript segment")
    p.add_argument("--live", action="store_true", help="stream at real-time speed and play the audio")
    p.add_argument("--no-play", action="store_true", help="with --live, don't play audio")
    p.add_argument("--reference", type=Path, help="reference transcript for a rough WER (whole-file runs only)")
    p.add_argument("--out", type=Path, help="transcript output path (default: next to the input)")
    args = p.parse_args()

    if not args.audio.exists():
        sys.exit(f"Not found: {args.audio}")

    model_dir = ensure_model(args.model, args.chunk_ms)
    language = args.language if args.language is not None else MODELS[args.model]["language"]
    if language == "auto":
        language = ""

    print(f"Model: {model_dir.name}  (threads={args.threads})")
    t = time.perf_counter()
    rec = build_recognizer(model_dir, args.threads)
    print(f"Loaded in {time.perf_counter() - t:.1f} s")

    audio = load_audio(args.audio, args.start, args.duration)
    dur = len(audio) / SAMPLE_RATE
    print(f"Audio: {dur / 60:.1f} min from {fmt_ts(args.start)}\n")

    step = 0.1  # feed 100 ms at a time, like a live capture callback
    if args.live:
        segments = run_live(rec, audio, language, args.start, step, args.pause, args.chunk_ms / 1000, play=not args.no_play)
    else:
        segments, elapsed = run_file(rec, audio, language, args.start, step, args.pause, args.chunk_ms / 1000)
        print(f"\nDecoded {dur:.0f} s of audio in {elapsed:.1f} s  (real-time factor {elapsed / dur:.3f}, "
              f"{dur / elapsed:.0f}x faster than real time)")

    out = args.out or args.audio.with_name(
        f"{args.audio.stem} - nemotron-{args.model}-{args.chunk_ms}ms.txt"
    )
    out.write_text("\n".join(f"[{fmt_ts(s)}] {text}" for s, e, text in segments) + "\n", encoding="utf-8")
    print(f"Transcript written to {out}")

    if args.reference:
        if args.start or args.duration:
            print("(skipping WER: --reference needs the whole file, without --start/--duration)")
        else:
            report_wer(" ".join(text for _, _, text in segments), args.reference)


if __name__ == "__main__":
    main()
