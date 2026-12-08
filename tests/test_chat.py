# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""`epubreader-mcp chat`: an Ollama tool-calling loop against the reader's MCP tools."""

from __future__ import annotations

import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("mcp")


class FakeOllama:
    """First reply asks for where_am_i; second reply answers from the tool result."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: ANN002
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append(body)
                tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
                if not tool_msgs:
                    msg = {"role": "assistant", "content": "",
                           "tool_calls": [{"function": {"name": "where_am_i", "arguments": {}}}]}
                else:
                    title = json.loads(tool_msgs[-1]["content"])["title"]
                    msg = {"role": "assistant", "content": f"You're reading {title}."}
                data = json.dumps({"message": msg}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_chat_round_trip(tmp_path, monkeypatch, capsys, story_path, appliance):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("EPUBREADER_HOME", str(tmp_path))
    monkeypatch.setenv("EPUBREADER_MCP_PORT", str(port))
    monkeypatch.setenv("EPUBREADER_VOICE_URL", appliance.url)
    # The headless reader shares the state file; open the book there first so it resumes.
    from epubreader.mcp import server as srv

    real = srv.headless_host

    def host_with_book():
        h = real()
        h.session.open(story_path)
        return h

    monkeypatch.setattr(srv, "headless_host", host_with_book)
    fake = FakeOllama()
    monkeypatch.setattr("sys.stdin", io.StringIO("where am I?\n\n"))
    from epubreader.mcp.cli import main

    assert main(["chat", "--ollama", fake.url, "--model", "qwen3:8b"]) == 0
    out = capsys.readouterr().out
    assert "⚙ where_am_i" in out and "You're reading The Quiet Harbour." in out
    first = fake.seen[0]
    assert first["model"] == "qwen3:8b" and {t["function"]["name"] for t in first["tools"]} >= {"read_section"}
    fake.server.shutdown()
