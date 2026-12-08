# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""stdio → HTTP bridge.

When an app launches ``epubreader-mcp stdio`` while a reader is already serving
MCP over HTTP, the messages are relayed unchanged to that reader. The app's own
``initialize`` (its name and version) reaches the server as-is, so it shows up
in the client list under its real name, marked "via stdio→http", and everyone
shares one reader, one narrator and one audit log.

Each JSON-RPC line from stdin is POSTed to ``/mcp``; JSON or SSE replies are
written back to stdout as lines. Standard library + httpx (already required by
the SDK).
"""

from __future__ import annotations

import json
import sys
import threading

import httpx

from .server import BRIDGE_HEADER


def _sse_messages(text: str):  # noqa: ANN201
    data: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            yield "\n".join(data)
            data = []
    if data:
        yield "\n".join(data)


def run_bridge(url: str, token: str = "", stdin=None, stdout=None) -> int:  # noqa: ANN001
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    session_id: str | None = None
    out_lock = threading.Lock()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        BRIDGE_HEADER: "1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def write(msg: str) -> None:
        with out_lock:
            stdout.write(msg.strip() + "\n")
            stdout.flush()

    with httpx.Client(timeout=httpx.Timeout(300.0, connect=5.0)) as client:
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            h = dict(headers)
            if session_id:
                h["mcp-session-id"] = session_id
            try:
                resp = client.post(url, content=line.encode("utf-8"), headers=h)
            except httpx.HTTPError as exc:
                if isinstance(msg, dict) and "id" in msg:
                    write(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                      "error": {"code": -32000, "message": f"epubreader is not reachable: {exc}"}}))
                continue
            sid = resp.headers.get("mcp-session-id")
            if sid:
                session_id = sid
            if resp.status_code == 202 or not resp.content:
                continue
            ctype = resp.headers.get("content-type", "")
            if "text/event-stream" in ctype:
                for data in _sse_messages(resp.text):
                    write(data)
            elif "json" in ctype:
                write(resp.text)
            elif isinstance(msg, dict) and "id" in msg:
                write(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                  "error": {"code": -32000, "message": f"HTTP {resp.status_code}: {resp.text[:200]}"}}))
        if session_id:
            try:
                client.delete(url, headers={**headers, "mcp-session-id": session_id})
            except httpx.HTTPError:
                pass
    return 0
