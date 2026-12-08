# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Ready-to-paste connection snippets (CONNECT panel and ``epubreader-mcp connect``).

Your own programs come first; the third-party desktop apps are kept at the end
for anyone else who uses them.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from ..config import AppConfig, get_token


def _launcher() -> list[str]:
    exe = shutil.which("epubreader-mcp")
    if exe:
        return [exe, "stdio"]
    return [sys.executable, "-m", "epubreader.mcp.cli", "stdio"]


def snippets(cfg: AppConfig) -> list[tuple[str, str, str]]:
    """(title, language, text) for each target."""
    m = cfg.mcp
    host = "<this-pc-ip>" if m.lan else "127.0.0.1"
    url = f"http://{host}:{m.port}/mcp"
    token = get_token(create=False) if m.lan else ""
    auth_note = "Authorization: Bearer <token from `epubreader-mcp token`>" if m.lan else "no token needed on this PC"
    cmd = _launcher()

    py = f'''# Your own program (DollyAI, Companion, …) — no MCP SDK needed.
# Copy epubreader/mcp/rawclient.py, or use the official `mcp` client.
import os
from epubreader.mcp.rawclient import McpHttpClient

with McpHttpClient("{url}", name="DollyAI",
                   token=os.environ.get("EPUBREADER_MCP_TOKEN", "")) as reader:
    print(reader.call("where_am_i"))
    print(reader.call("read_section"))              # the current section
    reader.call("narrate", {{"action": "start"}})     # needs Narration switched on
'''
    ollama = f'''# Chat with your books through Ollama on your rig
epubreader-mcp chat --model {cfg.ollama.model} --ollama {cfg.ollama.url}
'''
    http_cfg = json.dumps({"mcpServers": {"epubreader": {"type": "http", "url": url,
                           **({"headers": {"Authorization": "Bearer <token>"}} if m.lan else {})}}}, indent=2)
    stdio_cfg = json.dumps({"mcpServers": {"epubreader": {"command": cmd[0], "args": cmd[1:]}}}, indent=2)
    curl = (
        f'curl -s {url} -H "Content-Type: application/json" '
        f'-H "Accept: application/json, text/event-stream"'
        + (' -H "Authorization: Bearer $EPUBREADER_MCP_TOKEN"' if m.lan else "")
        + ' -d \'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
          '"capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}\' -i'
    )
    out = [
        ("Endpoint", "text", f"{url}\n({auth_note}; profile: {m.profile})"
                             + (f"\ntoken: {token}" if token else "")),
        ("Your own program (Python)", "python", py),
        ("Ollama chat", "bat", ollama),
        ("Any MCP client — HTTP", "json", http_cfg),
        ("Any MCP client — stdio", "json", stdio_cfg),
        ("curl handshake", "bash", curl),
        ("Claude Desktop / Claude Code / others", "text",
         "Use the stdio config above in the app's MCP settings, or the HTTP one if it supports remote servers."),
    ]
    return out


def render_text(cfg: AppConfig) -> str:
    parts = []
    for title, _lang, text in snippets(cfg):
        parts.append(f"── {title} " + "─" * max(4, 60 - len(title)))
        parts.append(text.rstrip())
        parts.append("")
    return "\n".join(parts)


def config_dir_hint() -> str:
    from ..config import app_dir

    return str(Path(app_dir()))
