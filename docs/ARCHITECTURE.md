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
| `capture/` | `AudioSource` per stream, 16 kHz mono float32. `windows.py` (WASAPI loopback + mic), `linux.py` (`parec`; mic through PipeWire's WebRTC echo canceller, hosted by `pw-cli`), `file.py` (dev/tests). The base class fills device gaps with silence so both streams keep the wall clock. |
| `asr/segmenter.py` | One continuous recogniser stream per source, never reset (resets drop words). Segments end after `pause` seconds without new tokens, or at a word boundary after `max_segment`. |
| `asr/speaker.py` | Speaker-change detection on the Them stream (not identification): TitaNet-small voice embeddings over 2 s windows every 0.5 s vs. a slow centroid; 3 low windows in a row = change. Snapped to the widest word gap nearby by the segmenter. On a 32-min podcast: 89% of changes found, median error ~0.5 s, ~6 in 10 breaks real. |
| `asr/engine.py` | Worker process (spawn) holding the model; queues in/out; drains backlogs in bulk. |
| `asr/models.py` | sherpa-onnx Nemotron packages: `en` (EN 0.6B) and `fr` (Nemotron 3.5 pinned to French); downloaded on first use. |
| `session.py` | `MeetingManager`: start/stop, feeds ASR and Opus writers, turns ASR events into segments, edits, notes, Q&A; after a meeting: finish running notes → summary (plugin) → re-transcription → re-export. |
| `digest.py` | Running notes: every `notes_minutes` of transcript the LLM writes ≤ 90 words of notes for that stretch. Feeds Q&A and the summary (map-reduce, so long meetings fit small models). Publishes `notes.complete` at the end. |
| `qa.py` | Q&A context: running notes of the earlier parts + up to 3 relevant older passages (BM25-style keyword score, no embeddings) + the last `context_minutes` word for word. |
| `refine.py` | After-meeting re-transcription with Parakeet TDT 0.6B v3 (INT8, CPU; EN/FR). Lines are grouped into 8–25 s stretches cut at pauses, transcribed with context, and the new words handed back to the original lines by word alignment, so line structure, speaker blocks and edits survive. Reads only the needed span of the Opus file. |
| `plugins/` | Plugin host (own queue per plugin, errors contained, LLM budget per minute) and the built-ins: `summary` (on `notes.complete` / `summary.request`) and `alerts` (fuzzy match of alert words on the Them stream; no LLM). |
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
| `transcript.split` | segment (first part) + new (second part, `turn_start` = true): speaker change inside a committed line |
| `card.posted`, `card.updated` | card (types: `answer`, `summary`, `alert`; LLM text streams into `body`) |
| `alert` | word, surface (as transcribed), card id, sound, live |
| `notes.complete` | meeting id, ok: running notes cover the finished meeting |
| `summary.request` | meeting id: the Summarize button |
| `refine.status` | meeting id, state: downloading / loading / running (progress) / done (changed) / error |

## Rules worth keeping

- A segment the user edited is never overwritten by the model (late
  punctuation goes to `asr_text` only) or, later, by the refine pass.
- Partial text is never stored; finals are stored the moment they exist.
- A turn (a block with a label) starts when the source changes, when `turn_start`
  is set (speaker change), or after 60 s of silence. Inside a turn, a paragraph
  starts after a 2 s pause (25+ words), at a pause or full stop once it has 50
  words, and always by 80 words; the page and the export share this rule.
- Segment times are seconds from meeting start: source start offset plus the
  token timestamps of that source's stream.
- Nothing leaves the machine unless the meeting has `cloud_allowed` and the
  provider is a cloud one.

## Plugins

```python
class Plugin:
    name: str
    subscribes: set[str]                       # event types
    def enabled(self, cfg) -> bool: ...
    async def on_event(self, event: dict, ctx: PluginContext) -> None: ...

ctx.store            # read-only: meeting(), segments(), cards(), notes()
ctx.llm              # stream() / complete(), N calls per minute, respects the cloud toggle
ctx.post_card(...)   # -> card.posted
ctx.update_card(...) # -> card.updated
ctx.publish(event)
```

## Notes for later phases

- Notes are one text field per meeting (`meeting.notes`), autosaved.
- The device picker defaults to the system default devices; Windows
  "communications" devices are not detected automatically, pick them in Settings.
