# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""CONNECT snippets: URL, HTTP JSON and stdio JSON are distinct, correct and usable."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("mcp")

from epubreader.config import McpSettings, get_token, load_config, update_config  # noqa: E402
from epubreader.mcp.setup_kit import TARGETS, render_text, snippets  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("EPUBREADER_HOME", str(tmp_path))
    monkeypatch.delenv("EPUBREADER_MCP_PORT", raising=False)
    return tmp_path


def _by_id(cfg, reveal=True):  # noqa: ANN001, ANN202
    return {s["id"]: s for s in snippets(cfg, reveal)}


def test_targets_titles_and_notes(home):
    items = snippets(load_config())
    assert [s["id"] for s in items] == TARGETS
    titles = {s["id"]: s["title"] for s in items}
    assert titles["url"] == "MCP URL"
    assert titles["json"] == "MCP app config (HTTP)"
    assert titles["stdio"] == "MCP app config (stdio)"
    assert len(set(titles.values())) == len(titles)  # no two tabs look alike
    assert all(s["note"] and s["body"] for s in items)


def test_http_json_points_at_url(home):
    s = _by_id(load_config())
    doc = json.loads(s["json"]["body"])
    assert doc == {"mcpServers": {"epubreader": {"url": "http://127.0.0.1:8786/mcp"}}}
    assert s["url"]["body"] == "http://127.0.0.1:8786/mcp"


def test_stdio_json_launches_the_server(home):
    entry = json.loads(_by_id(load_config())["stdio"]["body"])["mcpServers"]["epubreader"]
    assert entry["command"] == sys.executable.replace("\\", "/")
    assert entry["args"] == ["-m", "epubreader.mcp", "stdio"]
    # Run exactly what the snippet says, from an unrelated folder, and handshake.
    env = {**os.environ, **entry.get("env", {}), "EPUBREADER_HOME": str(home)}
    proc = subprocess.run(
        [entry["command"], *entry["args"]],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "snippet-test", "version": "1"}}}) + "\n",
        capture_output=True, text=True, env=env, cwd=str(home), timeout=60,
    )
    reply = json.loads(proc.stdout.splitlines()[0])
    assert reply["result"]["serverInfo"]["name"] == "epubreader"


def test_lan_token_masked_unless_revealed(home):
    update_config(mcp=McpSettings(lan=True))
    tok = get_token()
    cfg = load_config()
    shown = _by_id(cfg, reveal=False)
    real = _by_id(cfg, reveal=True)
    assert tok not in json.dumps([s["body"] for s in shown.values()])
    assert json.loads(real["json"]["body"])["mcpServers"]["epubreader"]["headers"] == {
        "Authorization": f"Bearer {tok}"}
    assert "<this-pc-ip>" in real["url"]["body"] and f"Bearer {tok}" in real["url"]["body"]
    assert f'token="{tok}"' in real["python"]["body"]


def test_cli_connect_target(home, capsys):
    from epubreader.mcp.cli import main

    assert main(["connect", "stdio"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("── MCP app config (stdio) (stdio)") and '"epubreader.mcp"' in out
    with pytest.raises(SystemExit, match="Choose from: url, json, stdio"):
        render_text(load_config(), "nope")


def test_web_connect_route(home, story_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from epubreader.frontends.web.frontend import WebFrontend
    from epubreader.frontends.web.server import create_app
    from epubreader.session.session import ReaderSession
    from epubreader.session.storage import MemoryProgressStore

    fe = WebFrontend(ReaderSession(MemoryProgressStore()))
    with TestClient(create_app(fe)) as client:
        j = client.get("/api/connect").json()
    assert j["running"] is False and j["auth"] is False
    assert [s["title"] for s in j["snippets"]][:3] == ["MCP URL", "MCP app config (HTTP)", "MCP app config (stdio)"]
