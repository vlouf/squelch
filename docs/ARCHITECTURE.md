# Squelch v2 architecture

One Python process serves a local web page. Audio is transcribed in the
backend; the browser only displays and edits. The full plan (phases 0 to 4)
is in the "Squelch v2 — Plan & Architecture" doc.

```
 mic ──┐                                   ┌── store (SQLite + Opus files)
       ├─ capture ─> ASR worker process ─> │
system ┘   (threads)   (Nemotron,          ├── event bus ──> WebSocket ──> page
                        1 stream/source)   │        └──> plugins (phase 2)
                                           └── export (Markdown)
```

## Modules

| Module | Role |
| --- | --- |
| `capture/` | `AudioSource` per stream, 16 kHz mono float32. `windows.py` (WASAPI loopback + mic), `linux.py` (`parec`), `file.py` (dev/tests). The base class fills device gaps with silence so both streams keep the wall clock. |
| `asr/segmenter.py` | One continuous recogniser stream per source, never reset (resets drop words). Segments end after `pause` seconds without new tokens, or at a word boundary after `max_segment`. |
| `asr/engine.py` | Worker process (spawn) holding the model; queues in/out. |
| `asr/models.py` | sherpa-onnx Nemotron packages: `en` (EN 0.6B) and `fr` (Nemotron 3.5 pinned to French); downloaded on first use. |
| `session.py` | `MeetingManager`: start/stop, feeds ASR and Opus writers, turns ASR events into segments, edits, notes, Q&A. |
| `store.py` | SQLite schema: `meeting`, `segment`, `screenshot` (phase 3), `card`, `llm_call`. |
| `events.py` | In-process pub/sub; the same events go to the page and, later, plugins. |
| `llm.py` | One client: Ollama (local) or LiteLLM (cloud, only if the meeting allows it). Every call is logged. |
| `server.py` | FastAPI: REST commands, `/ws` events, static page. Token + Host + Origin checks. |
| `web/` | Plain HTML/CSS/JS, no build step. |

## Events

| Event | Payload |
| --- | --- |
| `meeting.started`, `meeting.ended`, `meeting.updated` | meeting (+ sources, export path) |
| `audio.level` | source, rms (about 10/s per source) |
| `asr.status` | loading / downloading / ready / finishing / error |
| `transcript.partial` | source, text (not stored) |
| `transcript.final` | segment |
| `transcript.updated` | segment (late punctuation from the model) |
| `transcript.edited` | segment (user edit; `edited` = true) |
| `card.posted`, `card.updated` | card (Q&A answers stream into `body`) |

## Rules worth keeping

- A segment the user edited is never overwritten by the model (late
  punctuation goes to `asr_text` only) or, later, by the refine pass.
- Partial text is never stored; finals are stored the moment they exist.
- Segment times are seconds from meeting start: source start offset plus the
  token timestamps of that source's stream.
- Nothing leaves the machine unless the meeting has `cloud_allowed` and the
  provider is a cloud one.

## Notes for phase 2+

- Notes are one text field per meeting (`meeting.notes`), autosaved.
- Q&A sends the last `context_minutes` of transcript; phase 2 replaces this
  with a rolling summary plus retrieval.
- The device picker defaults to the system default devices; Windows
  "communications" devices are not detected automatically, pick them in Settings.
