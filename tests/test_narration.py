# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Narration engine: sentence planning, the appliance client, the narrator, export."""

from __future__ import annotations

import json
import shutil
import socket
import threading
import wave

import pytest

from epubreader.core.book import Book
from epubreader.core.search import extract_text, find_literal
from epubreader.narration.client import (
    ApplianceError,
    ApplianceUnavailable,
    VoiceApplianceClient,
    VoiceSettings,
)
from epubreader.narration.export import AudiobookExporter, ExportOptions, safe_name
from epubreader.narration.narrator import ERROR, IDLE, PAUSED, PLAYING, NarrationOptions, Narrator
from epubreader.narration.text import plan_section, plan_text, start_index_for_progress, word_marks
from epubreader.session.session import ReaderSession
from epubreader.session.storage import MemoryProgressStore
from tests.fake_appliance import FakeAppliance
from tests.make_fixture_epub import build_story_epub


def _client(fake: FakeAppliance, **kw) -> VoiceApplianceClient:  # noqa: ANN003
    return VoiceApplianceClient(VoiceSettings(url=fake.url, **kw), cooldown=0.5)


# ---- planning ------------------------------------------------------------- #
class TestPlanning:
    HTML = (
        b"<html><body><h1>Chapter One</h1>"
        b"<p>Mr. Smith went to Washington. He said, \"Hello there!\" Then he left.<sup>3</sup> "
        b"The U.S. was\nbig.</p>"
        b"<p>It costs $5 <a epub:type=\"noteref\" href=\"#n1\">1</a>today.</p>"
        b"<p>Hello there!</p><p>Hello there!</p></body></html>"
    )

    def test_sentences_respect_abbreviations_and_blocks(self):
        texts = [u.text for u in plan_text(self.HTML)]
        assert texts[:4] == [
            "Chapter One",
            "Mr. Smith went to Washington.",
            'He said, "Hello there!"',
            "Then he left.",
        ]
        assert "The U.S. was\nbig." in texts

    def test_footnote_markers_are_not_spoken(self):
        plan = plan_text(self.HTML)
        costs = next(u for u in plan if u.text.startswith("It costs"))
        assert costs.speech == "It costs $5 today."
        assert [costs.text[a:b] for a, b in costs.words] == ["It", "costs", "$5", "today."]
        assert all("3" not in u.speech for u in plan)

    def test_whitespace_collapsed_for_speech_only(self):
        u = next(u for u in plan_text(self.HTML) if u.text.startswith("The U.S."))
        assert u.speech == "The U.S. was big."
        assert "\n" in u.text

    def test_literal_locator_finds_each_repeated_sentence(self):
        # The engine's own reference finder must land every utterance on itself,
        # including identical sentences that occur several times.
        plan = plan_text(self.HTML)
        text = extract_text(self.HTML)
        seen = set()
        for u in plan:
            pos = find_literal(text, u.prefix, u.text, u.locator_ordinal)
            assert pos >= 0 and text[pos:pos + len(u.text)] == u.text
            seen.add(pos)
        assert len(seen) == len(plan)

    def test_headings_and_paragraph_ends_are_flagged(self):
        plan = plan_text(self.HTML)
        assert plan[0].heading and plan[0].block_end
        assert not plan[1].block_end
        assert next(u for u in plan if u.text.startswith("The U.S.")).block_end

    def test_long_sentence_is_split_at_a_clause(self):
        long = ("word " * 60).strip() + ", " + ("more " * 60).strip() + "."
        plan = plan_text(f"<p>{long}</p>".encode())
        assert len(plan) >= 2
        assert all(len(u.text) <= 330 for u in plan)

    def test_script_and_style_never_spoken(self):
        plan = plan_text(b"<p>Visible.</p><script>alert('x')</script><style>p{}</style>")
        assert [u.speech for u in plan] == ["Visible."]

    def test_start_index_for_progress(self, story_path):
        with Book.open(story_path) as book:
            plan = plan_section(book, 0)
        assert start_index_for_progress(plan, 0.0) == 0
        assert start_index_for_progress(plan, 1.0) == plan[-1].index
        assert 0 < start_index_for_progress(plan, 0.6) <= plan[-1].index


class TestWordMarks:
    def test_matching_counts_map_one_to_one(self):
        u = plan_text(b"<p>One two three.</p>")[0]
        timed = [{"word": w, "start": i * 0.2, "end": i * 0.2 + 0.2} for i, w in enumerate(["One", "two", "three."])]
        marks = word_marks(u, 1.0, timed)
        assert [(m["t"], m["s"], m["x"]) for m in marks] == [(0.0, 0, 3), (0.2, 4, 7), (0.4, 8, 14)]

    def test_normaliser_changing_word_count_falls_back_to_proportional(self):
        u = plan_text(b"<p>It costs $5 today.</p>")[0]
        timed = [{"word": w, "start": i * 0.2, "end": i * 0.2 + 0.2}
                 for i, w in enumerate(["It", "costs", "five", "dollars", "today."])]
        marks = word_marks(u, 2.0, timed)
        assert len(marks) == 4
        assert marks[0]["t"] == 0.0 and marks[-1]["e"] == pytest.approx(1.0, abs=0.01)
        assert all(a["e"] <= b["t"] + 1e-6 for a, b in zip(marks, marks[1:]))

    def test_no_timings_spreads_over_duration(self):
        u = plan_text(b"<p>Alpha beta gamma.</p>")[0]
        marks = word_marks(u, 3.0, None)
        assert len(marks) == 3 and marks[0]["t"] > 0 and marks[-1]["e"] <= 3.0

    def test_garbage_timings_are_ignored(self):
        u = plan_text(b"<p>Alpha beta.</p>")[0]
        marks = word_marks(u, 1.0, [{"word": "x", "start": "nan?", "end": None}, "junk"])
        assert len(marks) == 2


# ---- client --------------------------------------------------------------- #
class TestClient:
    def test_timed_request_carries_gateway_contract(self, appliance):
        c = _client(appliance, voice="am_liam", speed=1.1)
        audio = c.synthesize("Hello   there\nfriend.")
        req = appliance.requests[-1]
        assert req["path"] == "/tts/timed" and req["query"]["engine"] == ["kokoro"]
        assert req["body"] == {"text": "Hello there friend.", "voice": "am_liam", "speed": 1.1,
                               "locale": "en-AU", "mode": "narration"}
        assert audio.words and [w["word"] for w in audio.words] == ["Hello", "there", "friend."]
        assert audio.duration > 0 and audio.sample_rate == 24000

    def test_falls_back_to_plain_tts_and_remembers(self):
        with FakeAppliance(timed=False) as fake:
            c = _client(fake)
            a1 = c.synthesize("One.")
            a2 = c.synthesize("Two.")
            paths = [r["path"] for r in fake.requests]
        assert paths == ["/tts/timed", "/tts", "/tts"]
        assert a1.words is None and a2.duration > 0
        assert c.timed_supported is False

    def test_api_key_sent(self):
        with FakeAppliance(api_key="s3cret") as fake:
            with pytest.raises(ApplianceError) as exc:
                _client(fake).synthesize("Hi.")
            assert exc.value.code == "unauthorized" and not exc.value.retryable
            assert _client(fake, api_key="s3cret").synthesize("Hi.").duration > 0

    def test_unreachable_trips_breaker(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        c = VoiceApplianceClient(VoiceSettings(url=f"http://127.0.0.1:{port}", connect_timeout=0.5, timeout=1),
                                 cooldown=30)
        with pytest.raises(ApplianceUnavailable):
            c.synthesize("Hi.")
        assert c.is_tripped()
        with pytest.raises(ApplianceUnavailable, match="unreachable a moment ago"):
            c.synthesize("Hi.")

    def test_voices_and_health(self, appliance):
        c = _client(appliance)
        assert c.voices() == ["af_heart", "am_liam", "bf_emma"]
        assert c.engine_ready() is True

    def test_settings_from_hostile_dict_are_clamped(self):
        s = VoiceSettings.from_dict({"url": "rig:8050/", "speed": "fast", "voice": 7, "timeout": float("nan")})
        assert s.url == "http://rig:8050" and s.speed == 1.0 and s.voice == "af_heart" and s.timeout == 60.0
        assert VoiceSettings.from_dict({"speed": 9}).speed == 2.0
        assert VoiceSettings.from_dict(None) == VoiceSettings()


# ---- narrator ------------------------------------------------------------- #
@pytest.fixture
def reading(story_path, appliance):
    session = ReaderSession(MemoryProgressStore())
    session.open(story_path)
    narrator = Narrator(session, _client(appliance), NarrationOptions(prefetch=2))
    yield session, narrator, appliance
    narrator.close()
    session.close()


def _play_all(narrator: Narrator, limit: int = 100) -> list:
    clips = []
    for _ in range(limit):
        gen = narrator.generation
        clip = narrator.clip(gen, timeout=10)
        if clip is None:
            break
        clips.append(clip)
        if not narrator.advance(gen):
            break
    return clips


class TestNarrator:
    def test_reads_section_then_advances_through_book(self, reading):
        session, narrator, _ = reading
        events = []
        narrator.on_change(events.append)
        narrator.start(where="top")
        clips = _play_all(narrator)
        assert [c.utterance.text for c in clips][:3] == [
            "The Harbour", "The tide came in slowly.", "Gulls wheeled over the grey water."
        ]
        assert {c.spine_index for c in clips} == {0, 1, 2}
        assert session.locator().spine_index == 2  # the page turned with the narration
        assert narrator.state()["state"] == IDLE
        assert all(c.marks for c in clips if c.audio)
        assert events[-1]["state"] == IDLE

    def test_no_auto_advance_stops_at_section_end(self, reading):
        session, narrator, _ = reading
        narrator.configure(options=NarrationOptions(auto_advance=False))
        narrator.start(where="top")
        clips = _play_all(narrator)
        assert {c.spine_index for c in clips} == {0}
        assert session.locator().spine_index == 0

    def test_prefetch_requests_ahead_of_playback(self, reading):
        _session, narrator, fake = reading
        narrator.start(where="top")
        narrator.clip(narrator.generation, timeout=10)
        deadline = threading.Event()
        for _ in range(50):
            if len(fake.requests) >= 3:
                break
            deadline.wait(0.05)
        assert len(fake.requests) >= 3  # current + 2 ahead

    def test_stale_generation_is_dropped(self, reading):
        _session, narrator, _ = reading
        narrator.start(where="top")
        old = narrator.generation
        narrator.stop()
        assert narrator.clip(old, timeout=5) is None
        assert narrator.advance(old) is False

    def test_pause_resume_keeps_position(self, reading):
        _session, narrator, _ = reading
        narrator.start(where="top")
        gen = narrator.generation
        narrator.clip(gen, timeout=10)
        narrator.advance(gen)
        narrator.pause()
        assert narrator.state()["state"] == PAUSED
        narrator.resume()
        st = narrator.state()
        assert st["state"] == PLAYING and st["index"] == 1 and st["generation"] == gen

    def test_user_page_turn_moves_narration(self, reading):
        session, narrator, _ = reading
        narrator.start(where="top")
        session.go_to_spine(2)
        st = narrator.state()
        assert st["state"] == PLAYING and st["spine_index"] == 2 and st["index"] == 0

    def test_settings_rerender_does_not_restart(self, reading):
        session, narrator, _ = reading
        narrator.start(where="top")
        gen = narrator.generation
        narrator.clip(gen, timeout=10)
        narrator.advance(gen)
        session.update_settings(session.settings())
        assert narrator.state()["index"] == 1 and narrator.generation == gen

    def test_voice_change_restarts_current_sentence_with_new_voice(self, reading):
        _session, narrator, fake = reading
        narrator.start(where="top")
        gen = narrator.generation
        narrator.clip(gen, timeout=10)
        narrator.configure(voice=VoiceSettings(url=fake.url, voice="bf_emma"))
        assert narrator.generation != gen
        clip = narrator.clip(narrator.generation, timeout=10)
        assert clip.index == 0
        assert fake.requests[-1]["body"]["voice"] in {"bf_emma"} or any(
            r["body"]["voice"] == "bf_emma" for r in fake.requests
        )

    def test_unspeakable_sentence_is_skipped_not_fatal(self, story_path):
        with FakeAppliance(fail_texts=("Gulls",)) as fake:
            session = ReaderSession(MemoryProgressStore())
            session.open(story_path)
            n = Narrator(session, _client(fake), NarrationOptions(auto_advance=False))
            n.start(where="top")
            clips = _play_all(n)
            n.close()
        bad = [c for c in clips if c.error]
        assert len(bad) == 1 and bad[0].audio is None and "can't say that" in bad[0].error
        assert len(clips) == 5

    def test_unreachable_appliance_sets_error_state(self, story_path):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        session = ReaderSession(MemoryProgressStore())
        session.open(story_path)
        client = VoiceApplianceClient(VoiceSettings(url=f"http://127.0.0.1:{port}", timeout=1), cooldown=5)
        n = Narrator(session, client)
        n.start(where="top")
        assert n.clip(n.generation, timeout=10) is None
        st = n.state()
        assert st["state"] == ERROR and "can't reach" in st["error"]
        n.close()

    def test_start_from_position(self, reading):
        session, narrator, _ = reading
        session.report_progress(0.9)
        st = narrator.start(where="position")
        assert st["index"] > 0

    def test_new_book_stops_narration(self, reading, tmp_path):
        session, narrator, _ = reading
        narrator.start(where="top")
        other = build_story_epub(tmp_path / "other.epub", [("Solo", ["Just one line here."])])
        # A different book has a different content hash, so narration stops.
        session.open(other)
        assert narrator.state()["state"] == IDLE


# ---- export --------------------------------------------------------------- #
def _wav_seconds(path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / wf.getframerate()


class TestExport:
    def test_wav_export_writes_chapters_playlist_and_manifest(self, story_path, appliance, tmp_path):
        with Book.open(story_path) as book:
            exp = AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=tmp_path / "out", fmt="wav"))
            result = exp.run()
        assert not result.error, result.error
        names = [f.name for f in result.files]
        assert names == ["01 - The Harbour.wav", "02 - The Letter.wav", "03 - The Crossing.wav"]
        folder = result.folder
        assert folder.name == "The Quiet Harbour"
        assert (folder / "playlist.m3u").read_text().splitlines()[1] == "01 - The Harbour.wav"
        manifest = json.loads((folder / "manifest.json").read_text())
        assert set(manifest["done"]) == {"0", "1", "2"}
        # Sentence audio + gaps: longer than the bare clips.
        assert _wav_seconds(result.files[0]) > 2.0
        assert not list(folder.rglob("*.part")) and not list(folder.glob("epub-audiobook-*"))
        assert exp.status["state"] == "done" and exp.status["done"] == exp.status["total"]

    def test_rerun_skips_finished_chapters(self, story_path, appliance, tmp_path):
        out = tmp_path / "out"
        with Book.open(story_path) as book:
            AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=out, fmt="wav")).run()
            before = len(appliance.requests)
            result = AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=out, fmt="wav")).run()
        assert result.skipped == 3 and len(appliance.requests) == before

    def test_changed_voice_re_renders(self, story_path, appliance, tmp_path):
        out = tmp_path / "out"
        with Book.open(story_path) as book:
            AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=out, fmt="wav")).run()
            result = AudiobookExporter(book, _client(appliance, voice="am_liam"),
                                       ExportOptions(out_dir=out, fmt="wav")).run()
        assert result.skipped == 0

    def test_cancel_leaves_no_partial_files(self, story_path, appliance, tmp_path):
        cancel = threading.Event()
        seen = []

        def progress(st):  # noqa: ANN001
            seen.append(st)
            if st.get("done", 0) >= 2:
                cancel.set()

        with Book.open(story_path) as book:
            result = AudiobookExporter(
                book, _client(appliance), ExportOptions(out_dir=tmp_path / "o", fmt="wav"),
                progress=progress, cancel=cancel,
            ).run()
        assert result.cancelled
        folder = result.folder
        assert not list(folder.rglob("*.part")) and not list(folder.glob("*.wav"))
        assert not list(folder.glob("epub-audiobook-*"))

    def test_section_subset(self, story_path, appliance, tmp_path):
        with Book.open(story_path) as book:
            result = AudiobookExporter(book, _client(appliance),
                                       ExportOptions(out_dir=tmp_path, fmt="wav", sections=(1,))).run()
        assert [f.name for f in result.files] == ["01 - The Letter.wav"]

    def test_unreachable_appliance_reports_error(self, story_path, tmp_path):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        client = VoiceApplianceClient(VoiceSettings(url=f"http://127.0.0.1:{port}", timeout=1))
        with Book.open(story_path) as book:
            result = AudiobookExporter(book, client, ExportOptions(out_dir=tmp_path, fmt="wav")).run()
        assert "can't reach" in result.error and not result.files

    @pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
    def test_mp3_and_m4b(self, story_path, appliance, tmp_path):
        import subprocess

        with Book.open(story_path) as book:
            mp3 = AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=tmp_path / "a", fmt="mp3")).run()
            m4b = AudiobookExporter(book, _client(appliance), ExportOptions(out_dir=tmp_path / "b", fmt="m4b")).run()
        assert [f.suffix for f in mp3.files] == [".mp3"] * 3 and not mp3.error
        assert len(m4b.files) == 1 and m4b.files[0].suffix == ".m4b", m4b.error
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json", str(m4b.files[0])],
            capture_output=True, text=True,
        )
        info = json.loads(probe.stdout)
        assert [c["tags"]["title"] for c in info["chapters"]] == ["The Harbour", "The Letter", "The Crossing"]
        assert info["format"]["tags"]["title"] == "The Quiet Harbour"
        tags = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(mp3.files[1])],
            capture_output=True, text=True).stdout)["format"]["tags"]
        assert tags["title"] == "The Letter" and tags["album"] == "The Quiet Harbour"

    def test_safe_name(self):
        assert safe_name('A/B: "C"?') == "A B C"
        assert safe_name("") == "Untitled"
