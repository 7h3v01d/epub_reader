# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""MCP layer: LLM ACCESS, tools, HTTP guard, audit, rate limits, stdio + bridge, SDK compatibility."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("uvicorn")

from epubreader.mcp.access import CAPABILITIES, AccessStore, Refused, parse_policy  # noqa: E402
from epubreader.mcp.audit import AuditLog, RateLimiter  # noqa: E402
from epubreader.mcp.host import LockedHost  # noqa: E402
from epubreader.mcp.rawclient import McpCallError, McpHttpClient  # noqa: E402
from epubreader.mcp.tools import LITE_TOOLS, TOOL_CAPS, ReaderTools, ToolError  # noqa: E402
from epubreader.narration.client import VoiceApplianceClient, VoiceSettings  # noqa: E402
from epubreader.narration.narrator import Narrator  # noqa: E402
from epubreader.session.session import ReaderSession  # noqa: E402
from epubreader.session.storage import MemoryProgressStore  # noqa: E402
from tests.make_fixture_epub import build_story_epub  # noqa: E402

SRC = Path(__file__).resolve().parents[1] / "src"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def home(tmp_path, monkeypatch, appliance):
    """An isolated config folder, a free MCP port and the fake Voice Appliance."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("EPUBREADER_HOME", str(h))
    monkeypatch.setenv("EPUBREADER_MCP_PORT", str(_free_port()))
    monkeypatch.setenv("EPUBREADER_VOICE_URL", appliance.url)
    monkeypatch.delenv("APPDATA", raising=False)
    return h


@pytest.fixture
def reader(home, story_path, appliance):
    session = ReaderSession(MemoryProgressStore())
    session.open(story_path)
    narrator = Narrator(session, VoiceApplianceClient(VoiceSettings(url=appliance.url)))
    host = LockedHost(session, narrator, kind="desktop")
    yield host
    narrator.close()
    session.close()


def _tools(host, home, speaker=True) -> ReaderTools:  # noqa: ANN001
    return ReaderTools(host, AccessStore(home / "access.json"), speaker=lambda: speaker)


# ---- LLM ACCESS ----------------------------------------------------------- #
class TestAccess:
    def test_defaults_are_read_only_and_written_on_first_run(self, tmp_path):
        store = AccessStore(tmp_path / "access.json")
        pol = store.policy()
        assert (tmp_path / "access.json").is_file()
        assert pol.enabled
        assert {k for k in CAPABILITIES if pol.allows(k)} == {"library", "read", "search", "bookmarks"}

    def test_corrupt_file_fails_closed_not_reseeded(self, tmp_path):
        p = tmp_path / "access.json"
        p.write_text("{not json")
        store = AccessStore(p)
        pol = store.policy()
        assert not pol.enabled and not any(pol.capabilities.values()) and pol.problem
        assert p.read_text() == "{not json"  # never silently replaced with defaults

    @pytest.mark.parametrize("doc", [None, [], {}, {"enabled": True}, {"enabled": True, "capabilities": None}])
    def test_wrong_shapes_fail_closed(self, doc):
        pol = parse_policy(doc)
        assert not any(pol.allows(k) for k in CAPABILITIES)

    def test_string_true_is_not_true(self):
        pol = parse_policy({"enabled": "true", "capabilities": {"read": "true", "navigate": 1}})
        assert not pol.enabled
        pol = parse_policy({"enabled": True, "capabilities": {"read": "true", "navigate": 1, "search": True}})
        assert not pol.allows("read") and not pol.allows("navigate") and pol.allows("search")

    def test_external_edit_applies_without_restart(self, tmp_path):
        p = tmp_path / "access.json"
        store = AccessStore(p)
        assert store.policy().allows("read")
        doc = json.loads(p.read_text())
        doc["capabilities"]["read"] = False
        time.sleep(0.01)
        p.write_text(json.dumps(doc) + " ")  # size change guarantees a new signature
        assert not store.policy().allows("read")

    def test_update_after_corruption_starts_from_all_off(self, tmp_path):
        p = tmp_path / "access.json"
        p.write_text("garbage")
        store = AccessStore(p)
        pol = store.update(enabled=True, read=True)
        assert pol.allows("read") and not pol.allows("library") and not pol.allows("search")

    def test_max_chars_clamped(self):
        assert parse_policy({"enabled": True, "capabilities": {}, "max_chars": 10**9}).max_chars == 50000
        assert parse_policy({"enabled": True, "capabilities": {}, "max_chars": True}).max_chars == 6000


# ---- tools ---------------------------------------------------------------- #
class TestTools:
    def test_kill_switch_refuses_everything_but_info(self, reader, home):
        t = _tools(reader, home)
        t.access.update(enabled=False)
        info = t.reader_info()
        assert "switched off" in info["notice"] and "open_book" not in info
        for name, cap in TOOL_CAPS.items():
            if cap is None:
                continue
            with pytest.raises(Refused) as exc:
                t.require(cap)
            assert "Do not retry" in str(exc.value)

    def test_refusal_names_the_switch(self, reader, home):
        t = _tools(reader, home)
        with pytest.raises(Refused, match='"Drive the reader" is switched off'):
            t.require("navigate")

    def test_read_section_pages_cover_whole_text(self, home, tmp_path, appliance):
        long_paras = [f"Sentence number {i} of the long chapter goes here." for i in range(200)]
        p = build_story_epub(tmp_path / "long.epub", [("Long", long_paras)])
        session = ReaderSession(MemoryProgressStore())
        session.open(p)
        host = LockedHost(session, Narrator(session, VoiceApplianceClient(VoiceSettings(url=appliance.url))))
        t = _tools(host, home)
        t.access.update(max_chars=1000)
        pieces, offset = [], 0
        while offset is not None:
            r = t.read_section(section=1, offset=offset)
            assert len(r["text"]) <= 1000
            pieces.append(r["text"])
            offset = r["next_offset"]
        joined = " ".join(pieces)
        for i in (0, 57, 199):
            assert f"Sentence number {i} of" in joined
        assert t.read_section(section=1, max_chars=50)["text"]  # clamped to >= 200, still works
        with pytest.raises(ToolError, match="between 1 and 1"):
            t.read_section(section=2)

    def test_library_scope_and_symlink_escape(self, reader, home, tmp_path):
        lib = tmp_path / "lib"
        outside = tmp_path / "outside"
        lib.mkdir()
        outside.mkdir()
        build_story_epub(lib / "inside.epub")
        secret = build_story_epub(outside / "secret.epub", [("Secret", ["Private words."])])
        try:
            (lib / "link.epub").symlink_to(secret)
        except OSError:
            pytest.skip("symlinks not available")
        t = _tools(reader, home)
        assert t.list_library()["books"] == []  # no folders yet
        t.access.update(folders=[str(lib)])
        books = t.list_library()["books"]
        assert [b["file"] for b in books] == ["inside.epub"]
        from epubreader.mcp.host import book_handle

        with pytest.raises(ToolError, match="No book with id"):
            t.book_details(book_handle(secret.resolve()))

    def test_library_reads_dont_move_the_reader(self, reader, home, tmp_path):
        lib = tmp_path / "lib2"
        lib.mkdir()
        build_story_epub(lib / "other.epub", [("Elsewhere", ["Another book entirely."])])
        t = _tools(reader, home)
        t.access.update(folders=[str(lib)])
        bid = t.list_library()["books"][0]["book_id"]
        assert "Another book entirely." in t.read_section(section=1, book_id=bid)["text"]
        assert reader.session.metadata().title == "The Quiet Harbour"
        with pytest.raises(Refused):
            t.require("navigate")  # opening it in the window needs Drive the reader
        t.access.update(navigate=True)
        t.open_book(bid)
        assert reader.session.metadata().title == "The Quiet Harbour"  # fixture titles every book this way
        assert t.where_am_i()["section_title"] == "Elsewhere"

    def test_go_to_search_hit_highlights_once(self, reader, home):
        t = _tools(reader, home)
        seen = []
        reader.session.on_section(seen.append)
        t.go_to(search="folded", hit=1)
        assert seen[-1].spine_index == 1 and seen[-1].highlight == "folded"
        assert reader.session.current_section().highlight == ""

    def test_go_to_needs_exactly_one_target(self, reader, home):
        t = _tools(reader, home)
        with pytest.raises(ToolError, match="exactly one"):
            t.go_to(section=1, direction="next")
        with pytest.raises(ToolError, match="exactly one"):
            t.go_to()

    def test_narrate_needs_a_speaker(self, reader, home):
        t = _tools(reader, home, speaker=False)
        with pytest.raises(ToolError, match="no reader window"):
            t.narrate("start")
        t2 = _tools(reader, home, speaker=True)
        out = t2.narrate("start", "top", voice="am_liam", speed=1.2)
        assert out["state"] == "playing" and out["voice"] == "am_liam" and out["speed"] == 1.2
        assert out["section"] == 1 and out["sentence"] == 1 and out["now_reading"] == "The Harbour"
        assert t2.narrate("stop")["state"] == "idle"

    def test_bookmarks_round_trip(self, reader, home):
        t = _tools(reader, home)
        added = t.add_bookmark("Chapter start")["added"]
        listed = t.list_bookmarks()["bookmarks"]
        assert [b["label"] for b in listed] == ["Chapter start"]
        t.remove_bookmark(added["bookmark_id"])
        assert t.list_bookmarks()["bookmarks"] == []
        with pytest.raises(ToolError):
            t.remove_bookmark("nope")

    def test_export_goes_to_configured_folder(self, reader, home, tmp_path, monkeypatch):
        from epubreader.config import ExportSettings, update_config

        out = tmp_path / "audiobooks"
        update_config(export=ExportSettings(out_dir=str(out), fmt="wav"))
        t = _tools(reader, home)
        job = t.export_audiobook(sections=[1])["started"]
        for _ in range(100):
            st = t.export_status(job["job_id"])["jobs"][0]
            if st["state"] in ("done", "error", "cancelled"):
                break
            time.sleep(0.1)
        assert st["state"] == "done", st
        assert Path(st["files"][0]).parent.parent == out

    def test_lite_profile(self):
        assert set(LITE_TOOLS) <= set(TOOL_CAPS) and len(LITE_TOOLS) == 6


# ---- audit + rate limit --------------------------------------------------- #
class TestAudit:
    def test_chain_detects_edits_and_removals(self, tmp_path):
        log = AuditLog(tmp_path / "a.jsonl")
        for i in range(5):
            log.record(client="c", tool=f"t{i}", outcome="ok", args={"i": i})
        assert log.verify()[0]
        lines = (tmp_path / "a.jsonl").read_text().splitlines()
        edited = lines[:2] + [lines[2].replace('"t2"', '"tX"')] + lines[3:]
        (tmp_path / "a.jsonl").write_text("\n".join(edited) + "\n")
        assert not AuditLog(tmp_path / "a.jsonl").verify()[0]
        (tmp_path / "a.jsonl").write_text("\n".join(lines[:2] + lines[3:]) + "\n")
        ok, msg = AuditLog(tmp_path / "a.jsonl").verify()
        assert not ok and "line 3" in msg

    def test_chain_continues_across_instances(self, tmp_path):
        AuditLog(tmp_path / "a.jsonl").record(client="c", tool="one", outcome="ok")
        AuditLog(tmp_path / "a.jsonl").record(client="c", tool="two", outcome="ok")
        assert AuditLog(tmp_path / "a.jsonl").verify() == (True, "2 entries, chain intact")

    def test_long_args_trimmed(self, tmp_path):
        e = AuditLog(tmp_path / "a.jsonl").record(client="c", tool="t", outcome="ok", args={"q": "x" * 5000})
        assert len(e["args"]["q"]) < 300

    def test_rate_limit_is_per_connection(self):
        rl = RateLimiter(3)
        assert all(rl.allow("a") for _ in range(3))
        assert not rl.allow("a")
        assert rl.allow("b")


# ---- HTTP: real server, real handshake ------------------------------------ #
@pytest.fixture
def served(reader, home):
    from epubreader.mcp.server import HttpService, McpRuntime

    runtime = McpRuntime(reader, speaker=lambda: True)
    svc = HttpService(runtime)
    assert svc.start(), svc.error
    yield svc, runtime
    svc.stop()


class TestHttp:
    def test_handshake_identity_and_audit(self, served):
        svc, runtime = served
        with McpHttpClient(svc.url, name="DollyAI", version="3.1") as c:
            names = {t["name"] for t in c.list_tools()}
            assert names == set(TOOL_CAPS)
            tools = {t["name"]: t for t in c.list_tools()}
            assert tools["read_section"]["annotations"]["readOnlyHint"] is True
            assert tools["remove_bookmark"]["annotations"]["destructiveHint"] is True
            assert c.call("where_am_i")["title"] == "The Quiet Harbour"
            with pytest.raises(McpCallError, match="Do not retry"):
                c.call("go_to", {"section": 2})
            assert "reader_info first" in c.read_resource("epubreader://help") or "reader_info" in c.read_resource(
                "epubreader://help")
        labels = [r["label"] for r in runtime.clients.all()]
        assert labels == ["DollyAI 3.1 via http"]
        tail = runtime.audit.tail(10)
        assert [e["outcome"] for e in tail][-2:] == ["ok", "refused"]
        assert runtime.audit.verify()[0]

    def test_bad_host_and_origin_rejected(self, served):
        import httpx

        svc, _ = served
        base = f"http://127.0.0.1:{svc.port}"
        r = httpx.post(base + "/mcp", headers={"Host": "evil.example"}, json={})
        assert r.status_code == 400
        r = httpx.post(base + "/mcp", headers={"Origin": "http://evil.example"}, json={})
        assert r.status_code == 403
        assert httpx.get(base + "/api/health").json()["app"] == "epubreader-mcp"

    def test_rate_limit_over_http(self, served):
        svc, runtime = served
        runtime.limiter.per_minute = 3
        with McpHttpClient(svc.url, name="Spammy") as c:
            for _ in range(3):
                c.call("reader_info")
            with pytest.raises(McpCallError, match="too many calls"):
                c.call("reader_info")
        with McpHttpClient(svc.url, name="Spammy") as c2:  # a new connection has its own budget
            c2.call("reader_info")

    def test_tool_errors_are_reported_not_raised(self, served):
        svc, _ = served
        with McpHttpClient(svc.url) as c:
            with pytest.raises(McpCallError, match="between 1 and 3"):
                c.call("read_section", {"section": 99})

    def test_lan_token_required(self, reader, home, monkeypatch):
        from epubreader.config import McpSettings, get_token, load_config, update_config
        from epubreader.mcp.server import HttpService, McpRuntime

        cfg = load_config()
        update_config(mcp=McpSettings(port=cfg.mcp.port, lan=True))
        runtime = McpRuntime(reader)
        svc = HttpService(runtime)
        assert svc.start(), svc.error
        try:
            with pytest.raises(McpCallError, match="401"):
                McpHttpClient(svc.url).initialize()
            with pytest.raises(McpCallError, match="401"):
                McpHttpClient(svc.url, token="wrong-token-wrong-token-wrong").initialize()
            with McpHttpClient(svc.url, token=get_token()) as c:
                assert c.call("reader_info")["app"] == "epubreader"
        finally:
            svc.stop()

    def test_lite_profile_over_http(self, reader, home):
        from dataclasses import replace

        from epubreader.config import load_config
        from epubreader.mcp.server import HttpService, McpRuntime

        cfg = load_config()
        cfg = replace(cfg, mcp=replace(cfg.mcp, profile="lite"))
        svc = HttpService(McpRuntime(reader, config=cfg))
        assert svc.start()
        try:
            with McpHttpClient(svc.url) as c:
                assert {t["name"] for t in c.list_tools()} == set(LITE_TOOLS)
        finally:
            svc.stop()

    def test_official_sdk_client(self, served):
        import anyio
        from mcp import ClientSession

        svc, _ = served

        async def run():
            try:
                from mcp.client.streamable_http import streamable_http_client as transport
            except ImportError:
                from mcp.client.streamable_http import streamablehttp_client as transport
            async with transport(svc.url) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as s:
                    await s.initialize()
                    tools = await s.list_tools()
                    res = await s.call_tool("where_am_i", {})
                    return [t.name for t in tools.tools], res

        names, res = anyio.run(run)
        assert "narrate" in names
        text = "".join(getattr(c, "text", "") for c in res.content)
        assert "The Quiet Harbour" in text


# ---- stdio + bridge -------------------------------------------------------- #
def _stdio_session(env: dict, messages: list[dict], timeout: float = 60) -> list[dict]:
    proc = subprocess.Popen(
        [sys.executable, "-m", "epubreader.mcp.cli", "stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
    )
    replies = []
    try:
        for m in messages:
            proc.stdin.write(json.dumps(m) + "\n")
            proc.stdin.flush()
            if "id" in m:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    doc = json.loads(line)
                    if doc.get("id") == m["id"]:
                        replies.append(doc)
                        break
        proc.stdin.close()
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    return replies


_HANDSHAKE = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "PipeApp", "version": "2"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reader_info", "arguments": {}}},
]


class TestStdio:
    def _env(self, home) -> dict:  # noqa: ANN001
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def test_headless_stdio(self, home):
        replies = _stdio_session(self._env(home), _HANDSHAKE)
        assert replies[0]["result"]["serverInfo"]["name"] == "epubreader"
        text = replies[1]["result"]["content"][0]["text"]
        assert json.loads(text)["reader"] == "headless"

    def test_stdio_bridges_to_running_reader(self, served, home):
        svc, runtime = served
        replies = _stdio_session(self._env(home), _HANDSHAKE)
        info = json.loads(replies[1]["result"]["content"][0]["text"])
        assert info["reader"] == "desktop"  # the running reader answered, not a new headless one
        assert "PipeApp 2 via stdio→http" in [r["label"] for r in runtime.clients.all()]


# ---- config ---------------------------------------------------------------- #
class TestConfig:
    def test_hostile_config_falls_back(self, home):
        from epubreader.config import config_path, load_config

        config_path().write_text(json.dumps({
            "voice": {"speed": "fast", "url": 5}, "mcp": {"port": True, "profile": "huge", "lan": "yes"},
            "export": {"format": "ogg"}, "narration": {"prefetch": 999},
        }))
        cfg = load_config()
        assert cfg.voice.speed == 1.0 and cfg.mcp.profile == "full" and cfg.mcp.lan is False
        assert cfg.export.fmt == "mp3" and cfg.narration.prefetch == 8

    def test_env_overrides_not_written_back(self, home, monkeypatch):
        from epubreader.config import McpSettings, config_path, update_config

        monkeypatch.setenv("EPUBREADER_VOICE", "bf_emma")
        cfg = update_config(mcp=McpSettings(port=9999))
        assert cfg.voice.voice == "bf_emma"
        saved = json.loads(config_path().read_text())
        assert saved["voice"]["voice"] == "af_heart" and saved["mcp"]["port"] == 9999

    def test_token_persistent_and_rotatable(self, home):
        from epubreader.config import get_token, rotate_token

        t1 = get_token()
        assert len(t1) >= 32 and get_token() == t1
        assert rotate_token() != t1
