# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""App configuration: ``config.json`` beside the reader's ``state.json``.

One JSON file holds the Voice Appliance, narration, audiobook export, MCP and
Ollama settings. Every frontend and the ``epubreader-mcp`` CLI read the same
file, so a voice picked in the desktop reader is the one the web reader and an
AI client hear too.

Values are validated on load: a wrong type or an out-of-range number falls
back to its default rather than crashing the reader. Environment variables
override the file (handy for a one-off test):

==============================  =============================
``EPUBREADER_HOME``             config folder
``EPUBREADER_VOICE_URL``        Voice Appliance base URL
``EPUBREADER_VOICE_KEY``        Voice Appliance API key
``EPUBREADER_VOICE``            voice name
``EPUBREADER_MCP_PORT``         MCP HTTP port
``EPUBREADER_OLLAMA_URL``       Ollama base URL
``EPUBREADER_OLLAMA_MODEL``     Ollama model for ``chat``
==============================  =============================
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .narration.client import VoiceSettings
from .narration.narrator import NarrationOptions

APP_NAME = "epubreader"
MCP_PORT = 8786
OLLAMA_URL = "http://192.168.0.163:11434"
OLLAMA_MODEL = "qwen3:8b"
EXPORT_FORMATS = ("mp3", "m4b", "wav")

_lock = threading.Lock()


def app_dir() -> Path:
    """Per-user folder (Windows: %APPDATA%\\epubreader; else ~/.config/epubreader)."""
    override = os.environ.get("EPUBREADER_HOME")
    if override:
        return Path(override)
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".config"
    return root / APP_NAME


def state_path() -> Path:
    return app_dir() / "state.json"


def config_path() -> Path:
    return app_dir() / "config.json"


@dataclass(frozen=True)
class McpSettings:
    host: str = "127.0.0.1"
    port: int = MCP_PORT
    #: Listen on the LAN (0.0.0.0) with a bearer token. Off = this PC only.
    lan: bool = False
    #: "full" or "lite" (a short tool list for small local models).
    profile: str = "full"
    #: Calls per minute allowed from one connected client.
    rate_limit: int = 120
    #: Start the MCP server when the desktop or web reader starts.
    autostart: bool = True

    @property
    def bind_host(self) -> str:
        return "0.0.0.0" if self.lan else self.host

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"


@dataclass(frozen=True)
class ExportSettings:
    out_dir: str = "~/Music/Audiobooks"
    fmt: str = "mp3"
    ffmpeg: str = ""


@dataclass(frozen=True)
class OllamaSettings:
    url: str = OLLAMA_URL
    model: str = OLLAMA_MODEL


@dataclass(frozen=True)
class AppConfig:
    voice: VoiceSettings = field(default_factory=VoiceSettings)
    narration: NarrationOptions = field(default_factory=NarrationOptions)
    export: ExportSettings = field(default_factory=ExportSettings)
    mcp: McpSettings = field(default_factory=McpSettings)
    ollama: OllamaSettings = field(default_factory=OllamaSettings)

    def to_dict(self) -> dict:
        return {
            "_comment": "epubreader settings. Edit here or in the reader; env vars override.",
            "voice": self.voice.to_dict(),
            "narration": self.narration.to_dict(),
            "export": {"out_dir": self.export.out_dir, "format": self.export.fmt, "ffmpeg": self.export.ffmpeg},
            "mcp": {
                "host": self.mcp.host,
                "port": self.mcp.port,
                "lan": self.mcp.lan,
                "profile": self.mcp.profile,
                "rate_limit": self.mcp.rate_limit,
                "autostart": self.mcp.autostart,
            },
            "ollama": {"url": self.ollama.url, "model": self.ollama.model},
        }


def _section(doc: Any, key: str) -> dict:
    v = doc.get(key) if isinstance(doc, dict) else None
    return v if isinstance(v, dict) else {}


def _str(d: dict, key: str, default: str) -> str:
    v = d.get(key, default)
    return v.strip() if isinstance(v, str) and v.strip() else default


def _bool(d: dict, key: str, default: bool) -> bool:
    v = d.get(key, default)
    return v if isinstance(v, bool) else default


def _int(d: dict, key: str, default: int, lo: int, hi: int) -> int:
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return default
    return int(min(hi, max(lo, v)))


def parse_config(doc: Any) -> AppConfig:
    m = _section(doc, "mcp")
    e = _section(doc, "export")
    o = _section(doc, "ollama")
    profile = _str(m, "profile", "full").lower()
    fmt = _str(e, "format", "mp3").lower()
    cfg = AppConfig(
        voice=VoiceSettings.from_dict(_section(doc, "voice")),
        narration=NarrationOptions.from_dict(_section(doc, "narration")),
        export=ExportSettings(
            out_dir=_str(e, "out_dir", ExportSettings.out_dir),
            fmt=fmt if fmt in EXPORT_FORMATS else "mp3",
            ffmpeg=_str(e, "ffmpeg", ""),
        ),
        mcp=McpSettings(
            host=_str(m, "host", "127.0.0.1"),
            port=_int(m, "port", MCP_PORT, 1024, 65535),
            lan=_bool(m, "lan", False),
            profile=profile if profile in ("full", "lite") else "full",
            rate_limit=_int(m, "rate_limit", 120, 1, 10000),
            autostart=_bool(m, "autostart", True),
        ),
        ollama=OllamaSettings(url=_str(o, "url", OLLAMA_URL).rstrip("/"), model=_str(o, "model", OLLAMA_MODEL)),
    )
    return _env_overrides(cfg)


def _env_overrides(cfg: AppConfig) -> AppConfig:
    env = os.environ
    voice = cfg.voice
    if env.get("EPUBREADER_VOICE_URL"):
        voice = VoiceSettings.from_dict({**voice.to_dict(), "url": env["EPUBREADER_VOICE_URL"]})
    if env.get("EPUBREADER_VOICE_KEY"):
        voice = replace(voice, api_key=env["EPUBREADER_VOICE_KEY"])
    if env.get("EPUBREADER_VOICE"):
        voice = replace(voice, voice=env["EPUBREADER_VOICE"])
    mcp = cfg.mcp
    port = env.get("EPUBREADER_MCP_PORT", "")
    if port.isdigit() and 1024 <= int(port) <= 65535:
        mcp = replace(mcp, port=int(port))
    ollama = cfg.ollama
    if env.get("EPUBREADER_OLLAMA_URL"):
        ollama = replace(ollama, url=env["EPUBREADER_OLLAMA_URL"].rstrip("/"))
    if env.get("EPUBREADER_OLLAMA_MODEL"):
        ollama = replace(ollama, model=env["EPUBREADER_OLLAMA_MODEL"])
    return replace(cfg, voice=voice, mcp=mcp, ollama=ollama)


def load_config(path: Path | None = None) -> AppConfig:
    """Read config.json, creating it with defaults on first run."""
    path = path or config_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        cfg = AppConfig()
        try:
            save_config(cfg, path)
        except OSError:
            pass
        return _env_overrides(cfg)
    except (OSError, ValueError):
        doc = {}
    return parse_config(doc)


def save_config(cfg: AppConfig, path: Path | None = None) -> None:
    """Write atomically. Environment overrides are not baked into the file."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def update_config(**sections) -> AppConfig:  # noqa: ANN003
    """Load, replace whole sections (e.g. ``voice=VoiceSettings(...)``), save."""
    path = config_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    # Re-parse without env overrides so they never leak into the file.
    saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("EPUBREADER_") and k != "EPUBREADER_HOME"}
    try:
        cfg = parse_config(doc)
    finally:
        os.environ.update(saved_env)
    cfg = replace(cfg, **sections)
    save_config(cfg, path)
    return _env_overrides(cfg)


# ---- MCP bearer token (kept out of config.json) ---------------------------- #
def token_path() -> Path:
    return app_dir() / "mcp_token"


def get_token(*, create: bool = True) -> str:
    """The persistent MCP bearer token (generated on first use)."""
    p = token_path()
    try:
        tok = p.read_text(encoding="utf-8").strip()
        if len(tok) >= 24:
            return tok
    except OSError:
        pass
    if not create:
        return ""
    return rotate_token()


def rotate_token() -> str:
    p = token_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(tok, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    return tok
