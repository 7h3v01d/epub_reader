# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Web reader narration routes: the browser is the speaker."""

from __future__ import annotations

import io
import json
import wave

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from epubreader.frontends.web.frontend import WebFrontend  # noqa: E402
from epubreader.frontends.web.server import create_app  # noqa: E402
from epubreader.narration.client import VoiceApplianceClient, VoiceSettings  # noqa: E402
from epubreader.narration.narrator import Narrator  # noqa: E402
from epubreader.session.session import ReaderSession  # noqa: E402
from epubreader.session.storage import MemoryProgressStore  # noqa: E402


@pytest.fixture
def web(story_path, appliance, tmp_path, monkeypatch):
    monkeypatch.setenv("EPUBREADER_HOME", str(tmp_path / "home"))
    session = ReaderSession(MemoryProgressStore())
    narrator = Narrator(session, VoiceApplianceClient(VoiceSettings(url=appliance.url)))
    fe = WebFrontend(session, narrator)
    fe.open_path(str(story_path))
    with TestClient(create_app(fe)) as client:
        yield fe, client


def _play(client, gen: int) -> dict:  # noqa: ANN001
    clip = client.get(f"/api/narration/clip?gen={gen}").json()
    assert not clip.get("stale"), clip
    audio = client.get(clip["audio_url"])
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(audio.content)) as wf:
        assert wf.getnframes() > 0
    return clip


def test_start_clip_advance_through_sections(web):
    fe, client = web
    st = client.post("/api/narration", json={"action": "start", "where": "top"}).json()["narration"]
    assert st["state"] == "playing"
    gen = st["generation"]
    rev0 = client.get("/api/state").json()["revision"]
    first = _play(client, gen)
    assert first["utterance"]["text"] == "The Harbour" and first["marks"]
    spines = set()
    for _ in range(30):
        r = client.post("/api/narration/advance", json={"generation": gen}).json()
        if r["narration"]["state"] != "playing":
            break
        spines.add(r["narration"]["spine_index"])
        _play(client, gen)
    assert spines == {0, 1, 2}
    assert client.get("/api/state").json()["revision"] > rev0  # shell reloads the page it turned to


def test_stale_generation_clip(web):
    _fe, client = web
    gen = client.post("/api/narration", json={"action": "start"}).json()["narration"]["generation"]
    client.post("/api/narration", json={"action": "stop"})
    assert client.get(f"/api/narration/clip?gen={gen}").json() == {"stale": True}


def test_heartbeat_marks_speaker(web):
    fe, client = web
    assert not fe.speaker_attached()
    client.get("/api/narration")
    assert fe.speaker_attached()


def test_settings_change_voice_and_persist(web, tmp_path):
    fe, client = web
    r = client.post("/api/narration/settings", json={"voice": "bf_emma", "speed": 1.25, "word_highlight": False})
    st = r.json()["narration"]
    assert st["voice"] == "bf_emma" and st["speed"] == 1.25 and st["word_highlight"] is False
    saved = json.loads((tmp_path / "home" / "config.json").read_text())
    assert saved["voice"]["voice"] == "bf_emma" and saved["narration"]["word_highlight"] is False
    assert client.get("/api/narration/voices").json()["voices"] == ["af_heart", "am_liam", "bf_emma"]


def test_audio_route_needs_the_token(story_path, appliance, tmp_path, monkeypatch):
    monkeypatch.setenv("EPUBREADER_HOME", str(tmp_path / "h"))
    session = ReaderSession(MemoryProgressStore())
    fe = WebFrontend(session, Narrator(session, VoiceApplianceClient(VoiceSettings(url=appliance.url))))
    fe.open_path(str(story_path))
    with TestClient(create_app(fe, token="t0k", allowed_hosts={"testserver"})) as client:
        assert client.get("/api/narration").status_code == 403
        assert client.get("/api/narration", headers={"X-API-Token": "t0k"}).status_code == 200


def test_highlight_script_served(web):
    _fe, client = web
    r = client.get("/narration-highlight.js")
    assert r.status_code == 200 and "__epubNarr" in r.text


def test_mcp_and_browser_share_one_lock(web):
    from epubreader.mcp.host import LockedHost

    fe, client = web
    host = LockedHost(fe.session, fe.narrator, lock=fe._lock, kind="web")
    host.invoke(lambda: fe.session.go_to_spine(2))
    assert client.get("/api/state").json()["section"]["spine_index"] == 2


def test_no_narrator_is_a_clear_error(story_path):
    fe = WebFrontend(ReaderSession(MemoryProgressStore()))
    fe.open_path(str(story_path))
    with TestClient(create_app(fe)) as client:
        assert client.post("/api/narration", json={"action": "start"}).status_code == 501
