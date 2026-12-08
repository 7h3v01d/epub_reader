# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""The narrator: read-aloud state, prefetching and auto-advance, toolkit-free.

A :class:`Narrator` sits beside a :class:`ReaderSession`. It plans the current
section into utterances, asks the Voice Appliance for audio a few sentences
ahead, and hands finished :class:`Clip` values to whichever frontend is playing
them. Frontends own only the speaker and the highlight:

    clip = narrator.clip(gen)        # worker/HTTP thread — waits for audio
    ... play clip.audio.wav, step the word highlight through clip.marks ...
    narrator.advance(gen)            # session-owner thread, when playback ends

``advance`` must run on the thread that owns the session (the Qt GUI thread,
or under the web frontend's lock), because reaching the end of a section turns
the page with ``session.next_section()``, and that re-renders the view.

Every start, stop, voice change or jump bumps ``generation``; a frontend that
holds a clip from an older generation simply drops it, so a slow synthesis
finishing after a stop can never start talking.
"""

from __future__ import annotations

import concurrent.futures as cf
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..session.session import ReaderSession, RenderedSection
from .client import ApplianceError, ApplianceUnavailable, Audio, VoiceApplianceClient, VoiceSettings
from .text import Utterance, plan_section, start_index_for_progress, word_marks

IDLE, PLAYING, PAUSED, ERROR = "idle", "playing", "paused", "error"

StateListener = Callable[[dict], None]


class _Stale(Exception):
    pass


@dataclass(frozen=True)
class NarrationOptions:
    auto_advance: bool = True
    word_highlight: bool = True
    prefetch: int = 3

    @classmethod
    def from_dict(cls, data) -> "NarrationOptions":  # noqa: ANN001
        d = data if isinstance(data, dict) else {}
        try:
            prefetch = int(d.get("prefetch", 3))
        except (TypeError, ValueError):
            prefetch = 3
        return cls(
            auto_advance=d.get("auto_advance", True) is True,
            word_highlight=d.get("word_highlight", True) is True,
            prefetch=min(8, max(1, prefetch)),
        )

    def to_dict(self) -> dict:
        return {
            "auto_advance": self.auto_advance,
            "word_highlight": self.word_highlight,
            "prefetch": self.prefetch,
        }


@dataclass(frozen=True)
class Clip:
    """Audio for one utterance, plus everything needed to highlight it."""

    generation: int
    spine_index: int
    index: int
    total: int
    utterance: Utterance
    audio: Optional[Audio]
    marks: list = field(default_factory=list)
    #: Set when this sentence couldn't be voiced but narration may continue.
    error: str = ""

    def to_dict(self, *, audio_url: str = "") -> dict:
        return {
            "generation": self.generation,
            "spine_index": self.spine_index,
            "index": self.index,
            "total": self.total,
            "utterance": self.utterance.to_dict(),
            "duration": self.audio.duration if self.audio else 0.0,
            "marks": self.marks,
            "audio_url": audio_url,
            "error": self.error,
        }


class Narrator:
    """Read-aloud controller for one :class:`ReaderSession`."""

    _PLAN_CACHE = 4

    def __init__(
        self,
        session: ReaderSession,
        client: VoiceApplianceClient,
        options: NarrationOptions | None = None,
    ) -> None:
        self._session = session
        self._client = client
        self._options = options or NarrationOptions()
        self._lock = threading.RLock()
        self._pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="narrate")
        self._listeners: list[StateListener] = []
        self._state = IDLE
        self._error = ""
        self._generation = 0
        self._spine = 0
        self._index = 0
        self._book_id = ""
        self._plans: dict[tuple[str, int], list[Utterance]] = {}
        self._futures: dict[tuple[int, int, int], cf.Future] = {}
        self._self_nav = False
        self._closed = False
        session.on_section(self._on_section)

    # ---- listeners ------------------------------------------------------- #
    def on_change(self, fn: StateListener) -> None:
        """Called (from any thread) whenever narration state changes."""
        self._listeners.append(fn)

    def _emit(self) -> None:
        snapshot = self.state()
        for fn in list(self._listeners):
            try:
                fn(snapshot)
            except Exception:  # noqa: BLE001 - a listener must not break narration
                pass

    # ---- configuration --------------------------------------------------- #
    @property
    def client(self) -> VoiceApplianceClient:
        return self._client

    @property
    def options(self) -> NarrationOptions:
        return self._options

    def configure(
        self,
        *,
        voice: VoiceSettings | None = None,
        options: NarrationOptions | None = None,
    ) -> None:
        """Change voice/options. Audio already fetched for the old voice is dropped."""
        with self._lock:
            voice_changed = voice is not None and voice != self._client.settings
            if voice is not None:
                self._client.configure(voice)
            if options is not None:
                self._options = options
            if voice_changed and self._state in (PLAYING, PAUSED):
                self._bump()
                self._schedule()
        self._emit()

    # ---- state ----------------------------------------------------------- #
    @property
    def generation(self) -> int:
        return self._generation

    @property
    def is_active(self) -> bool:
        return self._state in (PLAYING, PAUSED)

    def state(self) -> dict:
        with self._lock:
            plan = self._current_plan()
            utt = plan[self._index] if plan and 0 <= self._index < len(plan) else None
            st = self._client.settings
            return {
                "state": self._state,
                "generation": self._generation,
                "spine_index": self._spine,
                "index": self._index,
                "total": len(plan) if plan else 0,
                "text": utt.text if utt and self.is_active else "",
                "error": self._error,
                "voice": st.voice,
                "speed": st.speed,
                "engine": st.engine,
                "appliance": st.url,
                **self._options.to_dict(),
            }

    # ---- control (call on the session-owner thread) ---------------------- #
    def start(self, *, where: str | int = "position", spine_index: Optional[int] = None) -> dict:
        """Start reading the current section.

        ``where`` is ``"position"`` (the sentence nearest the saved scroll
        position), ``"top"`` (start of the section) or an utterance index.
        """
        with self._lock:
            if not self._session.is_open:
                raise ApplianceError("no book is open", code="no_book")
            section = self._session.current_section()
            spine = section.spine_index if spine_index is None else spine_index
            self._book_id = self._session.book.book_id
            plan = self._plan(spine)
            if not plan:
                raise ApplianceError("there's nothing to read aloud in this section", code="empty")
            if isinstance(where, int):
                idx = min(max(0, where), len(plan) - 1)
            elif where == "top":
                idx = 0
            else:
                progress = section.progress if section and section.spine_index == spine else 0.0
                idx = start_index_for_progress(plan, progress)
            self._spine, self._index = spine, idx
            self._error = ""
            self._state = PLAYING
            self._bump()
            self._schedule()
        self._emit()
        return self.state()

    def pause(self) -> dict:
        with self._lock:
            if self._state == PLAYING:
                self._state = PAUSED
        self._emit()
        return self.state()

    def resume(self) -> dict:
        """Continue after a pause; from idle or error, start at the saved position."""
        with self._lock:
            paused = self._state == PAUSED
            if paused:
                self._state = PLAYING
        if not paused:
            return self.state() if self._state == PLAYING else self.start()
        self._emit()
        return self.state()

    def stop(self) -> dict:
        with self._lock:
            self._state = IDLE
            self._error = ""
            self._bump()
        self._emit()
        return self.state()

    def skip(self, delta: int) -> dict:
        """Jump ``delta`` sentences within the section (clamped)."""
        with self._lock:
            plan = self._current_plan()
            if not plan or not self.is_active:
                return self.state()
            self._index = min(max(0, self._index + delta), len(plan) - 1)
            self._bump()
            self._schedule()
        self._emit()
        return self.state()

    def advance(self, generation: int) -> bool:
        """The clip for ``generation`` finished. Returns whether reading continues."""
        with self._lock:
            if generation != self._generation or self._state not in (PLAYING, PAUSED):
                return False
            plan = self._current_plan()
            if self._index + 1 < len(plan):
                self._index += 1
                self._schedule()
                result = True
            else:
                result = self._next_section_locked()
        self._emit()
        return result

    def _next_section_locked(self) -> bool:
        session = self._session
        spine = self._spine
        while self._options.auto_advance and spine + 1 < len(session.book.spine):
            spine += 1
            if self._plan(spine):
                self._self_nav = True
                try:
                    session.go_to_spine(spine)
                finally:
                    self._self_nav = False
                self._spine, self._index = spine, 0
                self._schedule()
                return True
        self._state = IDLE
        self._bump()
        return False

    # ---- clips (any thread) --------------------------------------------- #
    def clip(self, generation: int, timeout: float = 120.0) -> Optional[Clip]:
        """Audio for the current sentence of ``generation`` (waits for it).

        Returns ``None`` when ``generation`` is stale or narration stopped, or
        when the appliance is unreachable (state becomes ``error``).
        """
        with self._lock:
            if generation != self._generation or self._state not in (PLAYING, PAUSED):
                return None
            spine, idx = self._spine, self._index
            plan = self._current_plan()
            if not plan or idx >= len(plan):
                return None
            utt = plan[idx]
            fut = self._future(generation, spine, idx, utt)
            self._schedule()
        try:
            audio: Audio = self._wait(fut, generation, timeout)
        except _Stale:
            return None
        except ApplianceUnavailable as exc:
            self._fail(generation, str(exc))
            return None
        except ApplianceError as exc:
            if exc.retryable:
                self._fail(generation, str(exc))
                return None
            # One unspeakable sentence shouldn't end the chapter: skip it.
            return Clip(generation, spine, idx, len(plan), utt, None, [], error=str(exc))
        except cf.TimeoutError:
            self._fail(generation, "the Voice Appliance took too long to answer")
            return None
        except cf.CancelledError:
            return None
        except Exception as exc:  # noqa: BLE001
            self._fail(generation, f"narration failed: {exc}")
            return None
        marks = (
            word_marks(utt, audio.duration, audio.words)
            if self._options.word_highlight
            else []
        )
        return Clip(generation, spine, idx, len(plan), utt, audio, marks)

    def _wait(self, fut: cf.Future, generation: int, timeout: float) -> Audio:
        """Wait for audio, giving up early if narration moves on meanwhile."""
        import time

        deadline = time.monotonic() + timeout
        while True:
            try:
                return fut.result(timeout=0.2)
            except cf.TimeoutError:
                if generation != self._generation:
                    raise _Stale() from None
                if time.monotonic() >= deadline:
                    raise

    def _fail(self, generation: int, message: str) -> None:
        with self._lock:
            if generation != self._generation:
                return
            self._state = ERROR
            self._error = message
            self._bump()
        self._emit()

    # ---- session events -------------------------------------------------- #
    def _on_section(self, section: RenderedSection) -> None:
        # A page turn the narrator didn't make (TOC click, search jump, model
        # navigation) moves narration with it; a re-render of the same section
        # (theme change) leaves it alone. A different book stops it.
        if self._self_nav:
            return
        with self._lock:
            if not self.is_active:
                return
            if not self._session.is_open or self._session.book.book_id != self._book_id:
                self._state = IDLE
                self._bump()
                restart = False
            elif section.spine_index != self._spine:
                restart = True
            else:
                return
        if restart:
            try:
                self.start(where="top", spine_index=section.spine_index)
            except ApplianceError as exc:
                self._fail(self._generation, str(exc))
        else:
            self._emit()

    # ---- internals ------------------------------------------------------- #
    def _bump(self) -> None:
        self._generation += 1
        for key, fut in list(self._futures.items()):
            fut.cancel()
        self._futures.clear()

    def _plan(self, spine: int) -> list[Utterance]:
        key = (self._session.book.book_id, spine)
        plan = self._plans.get(key)
        if plan is None:
            plan = plan_section(self._session.book, spine)
            self._plans[key] = plan
            while len(self._plans) > self._PLAN_CACHE:
                self._plans.pop(next(iter(self._plans)))
        return plan

    def _current_plan(self) -> list[Utterance]:
        if not self._session.is_open:
            return []
        try:
            return self._plan(self._spine)
        except Exception:  # noqa: BLE001
            return []

    def _future(self, generation: int, spine: int, idx: int, utt: Utterance) -> cf.Future:
        key = (generation, spine, idx)
        fut = self._futures.get(key)
        if fut is None:
            want = self._options.word_highlight
            fut = self._pool.submit(self._client.synthesize, utt.speech, want_timings=want)
            self._futures[key] = fut
        return fut

    def _schedule(self) -> None:
        """Keep audio for the next few sentences in flight (across a page turn)."""
        if self._state not in (PLAYING, PAUSED) or self._closed:
            return
        gen = self._generation
        # Drop finished/irrelevant futures behind the reading position.
        for key in [k for k in self._futures if k[0] == gen and (k[1], k[2]) < (self._spine, self._index)]:
            self._futures.pop(key).cancel()
        spine, idx = self._spine, self._index
        remaining = self._options.prefetch + 1
        while remaining > 0:
            plan = self._plan(spine)
            if idx < len(plan):
                self._future(gen, spine, idx, plan[idx])
                idx += 1
                remaining -= 1
                continue
            if not self._options.auto_advance or spine + 1 >= len(self._session.book.spine):
                break
            spine, idx = spine + 1, 0

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._state = IDLE
            self._bump()
        self._pool.shutdown(wait=False, cancel_futures=True)


__all__ = [
    "Clip",
    "IDLE",
    "PAUSED",
    "PLAYING",
    "ERROR",
    "NarrationOptions",
    "Narrator",
]
