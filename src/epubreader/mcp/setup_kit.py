# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Ready-to-paste connection snippets.

One source for ``epubreader-mcp connect [target]``, the desktop CONNECT dialog
and the web reader's CONNECT panel. Each snippet has an ``id`` (the CLI
target), a ``title``, a ``lang``, the ``body`` to paste, and a one-line
``note`` saying when to use it:

======  ==========================  =========================================
id      title                       use it for
======  ==========================  =========================================
url     MCP URL                     apps that ask for a server URL
json    MCP app config (HTTP)       ``mcpServers`` JSON pointing at the URL
stdio   MCP app config (stdio)      ``mcpServers`` JSON for apps that launch servers
ollama  Local Ollama chat           ``epubreader-mcp chat`` on your rig
python  Your own Python             your programs (DollyAI, Companion, …)
curl    curl handshake              checking the endpoint by hand
======  ==========================  =========================================

The token is masked unless ``reveal`` is set.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ..config import AppConfig, get_token

TARGETS = ["url", "json", "stdio", "ollama", "python", "curl"]


def _token(cfg: AppConfig, reveal: bool) -> str:
    if not cfg.mcp.lan:
        return ""
    tok = get_token(create=False)
    if not tok:
        return "<run: epubreader-mcp token>"
    return tok if reveal else tok[:4] + "…" + tok[-2:]


def _source_tree() -> Path | None:
    """The ``src`` folder when running from a checkout (…/src/epubreader/…)."""
    src = Path(__file__).resolve().parents[2]
    if src.name == "src" and (src.parent / "pyproject.toml").is_file():
        return src
    return None


def stdio_entry() -> dict:
    """``{"command", "args"[, "env"]}`` that starts ``epubreader-mcp stdio``."""
    entry: dict = {
        "command": sys.executable.replace("\\", "/"),
        "args": ["-m", "epubreader.mcp", "stdio"],
    }
    src = _source_tree()
    if src is not None:
        # From a project folder: point Python at src, so the app can start the
        # server whatever folder it launches it from (harmless after pip install -e).
        entry["env"] = {"PYTHONPATH": str(src).replace("\\", "/")}
    return entry


def snippets(cfg: AppConfig, reveal: bool = True) -> list[dict]:
    m = cfg.mcp
    host = "<this-pc-ip>" if m.lan else "127.0.0.1"
    url = f"http://{host}:{m.port}/mcp"
    tok = _token(cfg, reveal)
    http_entry: dict = {"url": url}
    if tok:
        http_entry["headers"] = {"Authorization": f"Bearer {tok}"}

    return [
        {
            "id": "url", "title": "MCP URL", "lang": "text",
            "body": url + (f"\nAuthorization: Bearer {tok}" if tok else ""),
            "note": "Streamable HTTP endpoint. Paste into any MCP app that asks for a server URL"
                    + (" and add the Authorization header." if tok else "."),
        },
        {
            "id": "json", "title": "MCP app config (HTTP)", "lang": "json",
            "body": json.dumps({"mcpServers": {"epubreader": http_entry}}, indent=2),
            "note": "The common `mcpServers` JSON shape, pointing at the URL above. Most MCP apps accept "
                    "this, sometimes with `\"type\": \"http\"` or `\"streamable-http\"` added.",
        },
        {
            "id": "stdio", "title": "MCP app config (stdio)", "lang": "json",
            "body": json.dumps({"mcpServers": {"epubreader": stdio_entry()}}, indent=2),
            "note": "For apps that launch servers themselves. If a reader is already open it bridges to "
                    "it (one shared reader); otherwise it starts a headless one.",
        },
        {
            "id": "ollama", "title": "Local Ollama chat", "lang": "shell",
            "body": f"ollama pull {cfg.ollama.model}\n"
                    f"epubreader-mcp chat --model {cfg.ollama.model} --ollama {cfg.ollama.url}",
            "note": "Chat with a local model that reads and drives the reader. Nothing leaves your network.",
        },
        {
            "id": "python", "title": "Your own Python", "lang": "python",
            "body": _python_snippet(url, tok),
            "note": "rawclient.py needs only httpx: copy it into DollyAI, Companion or any program.",
        },
        {
            "id": "curl", "title": "curl handshake", "lang": "shell",
            "body": _curl_snippet(url, tok),
            "note": "Checks the endpoint by hand. `epubreader-mcp doctor` does this and more.",
        },
    ]


def _python_snippet(url: str, tok: str) -> str:
    token_arg = f', token="{tok}"' if tok else ""
    return (
        "from epubreader.mcp.rawclient import McpHttpClient\n\n"
        f'with McpHttpClient("{url}", name="DollyAI"{token_arg}) as reader:\n'
        '    print(reader.call("where_am_i"))\n'
        '    print(reader.call("read_section"))          # the current section\n'
        '    reader.call("narrate", {"action": "start"})  # needs Narration switched on'
    )


def _curl_snippet(url: str, tok: str) -> str:
    h = f" -H 'Authorization: Bearer {tok}'" if tok else ""
    return (
        f"curl -i{h} -H 'Content-Type: application/json' "
        "-H 'Accept: application/json, text/event-stream' \\\n"
        "  -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":"
        "\"2025-06-18\",\"capabilities\":{},\"clientInfo\":{\"name\":\"curl\",\"version\":\"1\"}}}' \\\n"
        f"  {url}"
    )


def render_text(cfg: AppConfig, target: str | None = None, reveal: bool = True) -> str:
    items = snippets(cfg, reveal)
    if target:
        items = [s for s in items if s["id"] == target]
        if not items:
            raise SystemExit(f"Unknown target '{target}'. Choose from: {', '.join(TARGETS)}")
    return "\n\n".join(f"── {s['title']} ({s['id']})\n{s['body']}\n   {s['note']}" for s in items)
