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
    save_audio: bool = True  # Ogg/Opus per stream, for the after-meeting pass


@dataclass
class ASRConfig:
    language: str = "en"  # default for new meetings: "en" or "fr"
    chunk_ms: int = 560  # model chunk size: 80, 160, 560, 1120 (fr also 320)
    threads: int = 0  # per decoder; 0 = automatic (a quarter of the CPU threads, 1 to 4)
    pause: float = 1.0  # seconds without new words that ends a segment
    max_segment: float = 20.0  # seconds; longer runs are split at a word boundary
    models_dir: str = ""  # "" = <data_dir>/models


@dataclass
class LLMConfig:
    provider: str = "ollama"  # "ollama" (local) or "litellm" (cloud, opt-in per meeting)
    model: str = ""  # "" = first model Ollama reports
    ollama_url: str = "http://localhost:11434"
    max_tokens: int = 800
    temperature: float = 0.3
    context_minutes: float = 10.0  # transcript sent with a question (phase 2 adds retrieval)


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
        path = path or config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Squelch configuration", ""]
        for section, values in self.to_dict().items():
            lines.append(f"[{section}]")
            for key, value in values.items():
                lines.append(f"{key} = {_toml_value(value)}")
            lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or config_path()
        cfg = cls()
        if path.exists():
            try:
                cfg.update(tomllib.loads(path.read_text(encoding="utf-8")))
            except Exception as e:  # corrupt file: keep defaults, don't crash
                print(f"Warning: could not read {path}: {e}", file=sys.stderr)
        return cfg


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    s = str(value).replace("\\", "/") if isinstance(value, Path) else str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
