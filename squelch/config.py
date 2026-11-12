"""
Squelch configuration, persisted as TOML.

Locations:
  Windows: %APPDATA%\\Squelch\\config.toml
  Linux:   ~/.config/squelch/config.toml   (or $XDG_CONFIG_HOME)

Data (database, audio, exports) lives under [paths].data_dir, by default
~/Documents/Squelch.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Squelch"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "squelch"
    return base


def config_path() -> Path:
    return config_dir() / "config.toml"


@dataclass
class AudioConfig:
    # Device names as listed by the capture backend; "" = system default.
    mic_device: str = ""
    system_device: str = ""
    capture_mic: bool = True
    capture_system: bool = True
    echo_cancel: bool = True  # Linux: remove the speakers' sound from the mic (PipeWire WebRTC AEC)
    save_audio: bool = True  # Ogg/Opus per stream, for the after-meeting pass


@dataclass
class ASRConfig:
    language: str = "en"  # default for new meetings: "en" or "fr"
    chunk_ms: int = 560  # model chunk size: 80, 160, 560, 1120 (fr also 320)
    threads: int = 0  # per decoder; 0 = automatic (a quarter of the CPU threads, 1 to 4)
    pause: float = 1.0  # seconds without new words that ends a segment
    max_segment: float = 15.0  # seconds; longer runs are split at a word boundary
    speaker_changes: bool = True  # new block when the speaker on the call changes
    speaker_threshold: float = 0.5  # voice similarity below this = someone else (higher = more breaks)
    models_dir: str = ""  # "" = <data_dir>/models


@dataclass
class LLMConfig:
    provider: str = "ollama"  # "ollama" (local) or "litellm" (cloud, opt-in per meeting)
    model: str = ""  # "" = first model Ollama reports
    ollama_url: str = "http://localhost:11434"
    max_tokens: int = 400  # safety cap; the prompt asks for 60 words
    temperature: float = 0.2
    context_minutes: float = 5.0  # recent transcript sent word for word with a question
    notes_minutes: float = 4.0  # running notes: one short LLM summary per this much transcript
    calls_per_minute: int = 6  # budget for plugins (summary, notes, alerts...); Q&A is not limited


@dataclass
class PluginsConfig:
    summary: bool = True  # summary card when a meeting ends
    alerts: bool = True  # highlight + notify when someone on the call says an alert word
    alert_words: str = ""  # comma-separated, e.g. "Valentin, S3CAR, OceanPOL"
    alert_sound: bool = True
    alerts_include_mic: bool = False  # also match what you say yourself


@dataclass
class RefineConfig:
    enabled: bool = True  # re-transcribe saved audio with a larger model after each meeting
    threads: int = 0  # 0 = half the CPU threads


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"  # keep local; the token check assumes it
    port: int = 8765
    open_browser: bool = True


@dataclass
class PathsConfig:
    data_dir: str = ""  # "" = ~/Documents/Squelch


@dataclass
class Config:
    audio: AudioConfig = field(default_factory=AudioConfig)
    asr: ASRConfig = field(default_factory=ASRConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    refine: RefineConfig = field(default_factory=RefineConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)

    # ------------------------------------------------------------------ paths
    @property
    def data_dir(self) -> Path:
        return Path(self.paths.data_dir).expanduser() if self.paths.data_dir else Path.home() / "Documents" / "Squelch"

    @property
    def models_dir(self) -> Path:
        return Path(self.asr.models_dir).expanduser() if self.asr.models_dir else self.data_dir / "models"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "squelch.db"

    @property
    def asr_threads(self) -> int:
        if self.asr.threads > 0:
            return self.asr.threads
        return max(1, min(4, (os.cpu_count() or 4) // 4))

    @property
    def refine_threads(self) -> int:
        return self.refine.threads if self.refine.threads > 0 else max(1, (os.cpu_count() or 4) // 2)

    def meeting_dir(self, meeting_id: int) -> Path:
        return self.data_dir / "meetings" / f"{meeting_id:05d}"

    # --------------------------------------------------------------- persist
    def to_dict(self) -> dict:
        return asdict(self)

    def update(self, data: dict) -> None:
        """Merge a nested dict (e.g. from the settings page) into this config, ignoring unknown keys."""
        for section in fields(self):
            if section.name not in data or not isinstance(data[section.name], dict):
                continue
            target = getattr(self, section.name)
            for f in fields(target):
                if f.name in data[section.name]:
                    value = data[section.name][f.name]
                    current = getattr(target, f.name)
                    try:
                        value = type(current)(value)
                    except (TypeError, ValueError):
                        continue
                    setattr(target, f.name, value)

    def save(self, path: Path | None = None) -> None:
        """Write only the settings that differ from the defaults, so improved defaults
        in later versions reach you instead of being pinned by an old file."""
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        defaults = Config().to_dict()
        lines = ["# Squelch configuration: only settings you changed are listed.",
                 "# Anything missing uses the built-in default.", "",
                 "[meta]", f"version = {CONFIG_VERSION}", ""]
        for section, values in self.to_dict().items():
            changed = {k: v for k, v in values.items() if v != defaults[section][k]}
            if not changed:
                continue
            lines.append(f"[{section}]")
            for key, value in changed.items():
                lines.append(f"{key} = {_toml_value(value)}")
            lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or config_path()
        cfg = cls()
        if path.exists():
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8"))
                if data.get("meta", {}).get("version", 0) < 1:
                    _drop_v0_defaults(data)
                cfg.update(data)
            except Exception as e:  # corrupt file: keep defaults, don't crash
                print(f"Warning: could not read {path}: {e}", file=sys.stderr)
        return cfg


CONFIG_VERSION = 1

# Version-0 files (first v2 builds) stored every setting. Values equal to the defaults
# of that time were not choices, so drop them and let the current defaults apply.
_V0_DEFAULTS = {
    ("asr", "max_segment"): 20.0,
    ("llm", "max_tokens"): 800,
    ("llm", "temperature"): 0.3,
    ("llm", "context_minutes"): 10.0,
}


def _drop_v0_defaults(data: dict) -> None:
    for (section, key), old in _V0_DEFAULTS.items():
        if data.get(section, {}).get(key) == old:
            del data[section][key]


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    s = str(value).replace("\\", "/") if isinstance(value, Path) else str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
