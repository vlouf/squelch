# Squelch

Local meeting transcription. Squelch listens to your microphone and to what
your computer plays (the call), transcribes both live with a streaming speech
model, and shows the transcript in a browser tab where you can correct it,
take notes and ask questions about the meeting. Everything runs on your
machine by default.

> v2 is a rewrite. The terminal UI of v1 is gone; see `docs/ARCHITECTURE.md`.

## What it does

- **Both sides of the call**: your mic is labelled **Me**, system audio **Them**.
  When the voice on the call changes, a new Them block starts (speaker-change
  detection, not identification; a 40 MB model downloaded on first use).
- **Live text within about a second**: NVIDIA Nemotron streaming models (INT8,
  CPU) through sherpa-onnx. English, or French for French meetings.
- **Edit in place**: click any line to correct it. Edits are kept, marked,
  and never overwritten.
- **Saved as you go**: SQLite plus the audio of each meeting (Ogg/Opus), so a
  crash loses at most the line being spoken.
- **Ask about the meeting**: questions go to a local LLM (Ollama) by default;
  cloud models are an explicit per-meeting opt-in. Answers draw on running
  notes of the whole meeting, the most relevant earlier passages, and the last
  few minutes word for word.
- **Alerts**: when someone on the call says your name or another alert word,
  the line is highlighted, an alert card appears and (optionally) a chime plays.
- **After the meeting**: a summary (decisions, action items, open questions),
  then the transcript is re-transcribed with a larger model (Parakeet v3,
  490 MB download once) for punctuation and accuracy; your edits are kept.
  Both are also available for past meetings (Summarize, Improve transcript).
- **Markdown export** when you stop: notes, questions and the transcript.

## Platforms

| Platform | Capture | Notes |
| --- | --- | --- |
| Windows 10/11 | WASAPI (PyAudioWPatch): loopback + mic | |
| Linux | PipeWire/PulseAudio via `parec` | needs `pulseaudio-utils` (`sudo dnf install pulseaudio-utils`); on PipeWire the mic goes through its WebRTC echo canceller so speaker sound doesn't show up as "Me" |
| macOS | not yet | |

## Install

Python 3.11+.

```bash
git clone https://github.com/vlouf/squelch.git
cd squelch
uv venv && uv pip install -e ".[dev]"     # or: python -m venv .venv && pip install -e ".[dev]"
```

Optional: `pip install -e ".[cloud]"` for cloud LLMs (LiteLLM), and
[Ollama](https://ollama.com) with a model (`ollama pull llama3.1:8b`) for local Q&A.

## Run

```bash
squelch
```

This starts a local server on `127.0.0.1:8765` and opens the page. The URL
carries a per-launch access token; if you close the tab, use the link printed
in the terminal. The first meeting downloads the speech model (about 460 MB for
English, once).

Other commands:

```bash
squelch --devices                                 # list microphones and outputs
squelch --source-file podcast.mp4                 # dev: play a file as "Them"
squelch --source-file a.mp4 --mic-file b.wav      # dev: simulate both sides
python bench/nemotron_transcribe.py file.mp4      # phase 0 benchmark script
pytest                                            # tests
```

## Settings and data

Settings are on the page (Settings), stored in
`%APPDATA%\Squelch\config.toml` on Windows or `~/.config/squelch/config.toml`
on Linux. Meetings, audio, exports and models live in `~/Documents/Squelch`.

| Setting | Default | |
| --- | --- | --- |
| Latency | 560 ms chunks | 160 ms is faster and slightly less accurate |
| Pause that ends a line | 1.0 s | |
| Capture mic / system | on / on | a headset avoids the mic picking up the call |
| LLM | Ollama, first local model | |

## Security

The server only listens on 127.0.0.1. Every API call and the WebSocket need
the per-launch token and must come from the page's own origin, so other
websites open in your browser cannot read your meetings.

## Acknowledgments

Built with [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), NVIDIA
Nemotron speech models, [FastAPI](https://fastapi.tiangolo.com),
[PyAV](https://pyav.org) and [Ollama](https://ollama.com).

Developed with the assistance of Claude (Anthropic).
