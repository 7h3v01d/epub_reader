# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Desktop speaker for the narrator: QtMultimedia playback + follow-along highlight.

The :class:`Narrator` (engine side) decides *what* to say and fetches audio
ahead of time. This class only:

* waits for the current clip on a worker thread (``ClipFetcher`` on a QThread,
  held in ``_worker_refs`` so neither is collected mid-flight);
* plays it from memory through ``QMediaPlayer``;
* highlights the sentence, and steps a word highlight using the clip's marks;
* tells the narrator when the clip ends (on the GUI thread, where the session
  lives), which may turn the page.

Narrator state changes can arrive from any thread (an MCP call, a prefetch
failure); they're re-emitted as a queued Qt signal before touching widgets.
"""

from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QThread, QTimer, QUrl, pyqtSignal, pyqtSlot

from ...narration.narrator import IDLE, PAUSED, PLAYING, Clip, Narrator
from .view import ReaderView

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer

    HAVE_MULTIMEDIA = True
except ImportError:  # pragma: no cover - depends on the Qt install
    HAVE_MULTIMEDIA = False

_worker_refs: set[tuple["ClipFetcher", QThread]] = set()


class ClipFetcher(QObject):
    """Blocks on ``narrator.clip(gen)`` off the GUI thread."""

    ready = pyqtSignal(object)  # Clip or None

    def __init__(self, narrator: Narrator) -> None:
        super().__init__()
        self._narrator = narrator

    @pyqtSlot(int)
    def fetch(self, generation: int) -> None:
        self.ready.emit(self._narrator.clip(generation))


class NarrationPlayer(QObject):
    """Plays narrator clips in the desktop reader."""

    status = pyqtSignal(str)        # one-line status for the status bar
    state_changed = pyqtSignal(dict)
    _state_from_any_thread = pyqtSignal(dict)
    _request = pyqtSignal(int)

    def __init__(self, narrator: Narrator, view: ReaderView, parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.narrator = narrator
        self.view = view
        self._clip: Optional[Clip] = None
        self._waiting_gen = -1
        self._word = -1
        self._buffer: Optional[QBuffer] = None
        self.available = HAVE_MULTIMEDIA

        thread = QThread()
        thread.setObjectName("narration-fetch")
        fetcher = ClipFetcher(narrator)
        fetcher.moveToThread(thread)
        self._request.connect(fetcher.fetch)
        fetcher.ready.connect(self._on_clip)
        thread.start()
        self._fetch_ref = (fetcher, thread)
        _worker_refs.add(self._fetch_ref)

        if HAVE_MULTIMEDIA:
            self._audio = QAudioOutput(self)
            self._player = QMediaPlayer(self)
            self._player.setAudioOutput(self._audio)
            self._player.mediaStatusChanged.connect(self._on_media_status)
            self._player.errorOccurred.connect(self._on_player_error)
        else:
            self._player = None
        self._ticker = QTimer(self)
        self._ticker.setInterval(40)
        self._ticker.timeout.connect(self._tick)

        self._state_from_any_thread.connect(self._on_state)
        narrator.on_change(self._state_from_any_thread.emit)
        view.section_loaded.connect(self._reapply_highlight)

    # ---- controls (GUI thread) ------------------------------------------- #
    def toggle(self) -> None:
        st = self.narrator.state()["state"]
        if st == PLAYING:
            self.narrator.pause()
        elif st == PAUSED:
            self.narrator.resume()
        else:
            self.start()

    def start(self, where: str = "position") -> None:
        if not self.available:
            self.status.emit("Narration needs QtMultimedia (pip install PyQt6 — it ships with it)")
            return
        try:
            self.narrator.start(where=where)
        except Exception as exc:  # noqa: BLE001
            self.status.emit(f"Narration: {exc}")

    def stop(self) -> None:
        self.narrator.stop()

    def skip(self, delta: int) -> None:
        self.narrator.skip(delta)

    def set_volume(self, value: float) -> None:
        if HAVE_MULTIMEDIA:
            self._audio.setVolume(max(0.0, min(1.0, value)))

    # ---- narrator state -------------------------------------------------- #
    @pyqtSlot(dict)
    def _on_state(self, st: dict) -> None:
        self.state_changed.emit(st)
        state = st.get("state")
        self.view.narrating = state in (PLAYING, PAUSED)
        if state == PLAYING:
            gen = st.get("generation", -1)
            if self._clip is not None and self._clip.generation == gen:
                if self._player and self._player.playbackState() == QMediaPlayer.PlaybackState.PausedState:
                    self._player.play()
                    self._ticker.start()
            elif self._waiting_gen != gen or self._clip is not None:
                self._halt_audio()
                self._request_clip(gen)
            self.status.emit(f"Reading aloud — {st.get('voice')} · section {st.get('spine_index', 0) + 1}, "
                             f"sentence {st.get('index', 0) + 1}/{st.get('total', 0)}")
        elif state == PAUSED:
            if self._player:
                self._player.pause()
            self._ticker.stop()
            self.status.emit("Narration paused")
        else:
            self._halt_audio()
            self._waiting_gen = -1
            self.view.narration_clear()
            if state == "error":
                self.status.emit(f"Narration stopped: {st.get('error', '')}")
            elif state == IDLE:
                self.status.emit("Narration stopped")

    def _request_clip(self, generation: int) -> None:
        self._waiting_gen = generation
        self._request.emit(generation)

    # ---- clips ----------------------------------------------------------- #
    @pyqtSlot(object)
    def _on_clip(self, clip: Optional[Clip]) -> None:
        if clip is None:
            if self._waiting_gen == self.narrator.generation and self.narrator.state()["state"] == PLAYING:
                # Stopped or failed: the state signal carries the reason.
                self._waiting_gen = -1
            return
        if clip.generation != self.narrator.generation or clip.generation != self._waiting_gen:
            return  # stale: narration moved on while this was synthesising
        if self.narrator.state()["state"] not in (PLAYING, PAUSED):
            return
        self._waiting_gen = -1
        self._clip = clip
        self._word = -1
        u = clip.utterance
        self.view.narration_sentence(u.prefix, u.text, u.locator_ordinal)
        if clip.audio is None or self._player is None:
            # Unspeakable sentence: highlight it briefly, then carry on.
            QTimer.singleShot(400, lambda g=clip.generation: self._finished(g))
            return
        self._buffer = QBuffer(self)
        self._buffer.setData(QByteArray(clip.audio.wav))
        self._buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        self._player.setSourceDevice(self._buffer, QUrl("clip.wav"))
        if self.narrator.state()["state"] == PLAYING:
            self._player.play()
            self._ticker.start()

    def _on_media_status(self, status) -> None:  # noqa: ANN001
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self._clip is not None:
            self._finished(self._clip.generation)

    def _on_player_error(self, _err, message: str) -> None:  # noqa: ANN001
        self.status.emit(f"Audio playback error: {message}")
        if self._clip is not None:
            self._finished(self._clip.generation)

    def _finished(self, generation: int) -> None:
        if self._clip is None or self._clip.generation != generation:
            return
        self._ticker.stop()
        self._clip = None
        if self.narrator.advance(generation):
            # advance() may have turned the page; the state signal (queued)
            # requests the next clip, but asking now saves a round trip.
            self._request_clip(self.narrator.generation)

    def _tick(self) -> None:
        clip = self._clip
        if clip is None or not clip.marks or self._player is None:
            return
        t = self._player.position() / 1000.0
        idx = -1
        for i, m in enumerate(clip.marks):
            if m["t"] <= t:
                idx = i
            else:
                break
        if idx != self._word and idx >= 0:
            self._word = idx
            m = clip.marks[idx]
            self.view.narration_word(m["s"], m["x"])

    def _reapply_highlight(self) -> None:
        clip = self._clip
        if clip is not None and self.narrator.is_active:
            u = clip.utterance
            self.view.narration_sentence(u.prefix, u.text, u.locator_ordinal)
            self._word = -1

    def _halt_audio(self) -> None:
        self._ticker.stop()
        self._clip = None
        if self._player is not None:
            self._player.stop()
            self._player.setSourceDevice(None)
        if self._buffer is not None:
            self._buffer.close()
            self._buffer = None

    def shutdown(self) -> None:
        self._halt_audio()
        fetcher, thread = self._fetch_ref
        thread.quit()
        thread.wait(2000)
        _worker_refs.discard(self._fetch_ref)
