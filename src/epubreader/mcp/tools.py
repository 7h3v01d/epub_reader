# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""What each MCP tool does — plain Python, no MCP SDK in here.

:class:`ReaderTools` implements every tool as an ordinary method returning a
JSON-able dict. ``server.py`` wraps them with the governance layer (kill
switch, capability checks, rate limit, audit, client identity) and registers
them with the SDK, which keeps this file easy to test and to read.

Sections are numbered from 1, the way a person (or a model) talks about them;
``book_details`` lists them with titles.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from .. import __version__
from ..core.book import Book
from ..core.search import extract_text, search_book, section_titles
from ..narration.client import ApplianceError, VoiceSettings
from .access import AccessPolicy, AccessStore, kill_switch_refusal, refusal
from .host import BookShelf, ExportJobs, Library, ReaderHost, export_options


class ToolError(Exception):
    """A failed call with a message meant for the model (and the user)."""


#: Tool name → capability it needs (None = always allowed).
TOOL_CAPS: dict[str, Optional[str]] = {
    "reader_info": None,
    "list_library": "library",
    "book_details": "read",
    "read_section": "read",
    "search_book": "search",
    "where_am_i": "read",
    "list_bookmarks": "bookmarks",
    "add_bookmark": "annotate",
    "remove_bookmark": "annotate",
    "open_book": "navigate",
    "go_to": "navigate",
    "narrate": "narrate",
    "list_voices": "narrate",
    "export_audiobook": "export",
    "export_status": "export",
}
LITE_TOOLS = ("reader_info", "where_am_i", "read_section", "search_book", "go_to", "narrate")


def _section_text(book: Book, spine_index: int) -> str:
    item = book.spine[spine_index]
    data = book.read_resource(item.key).data
    raw = extract_text(data)
    paras = [" ".join(p.split()) for p in raw.split("\n")]
    return "\n\n".join(p for p in paras if p)


def _authors(book: Book) -> list[str]:
    return list(book.metadata.creators)


class ReaderTools:
    def __init__(
        self,
        host: Optional[ReaderHost],
        access: AccessStore,
        *,
        library: Library | None = None,
        shelf: BookShelf | None = None,
        jobs: ExportJobs | None = None,
        config: Callable[[], Any] | None = None,
        speaker: Callable[[], bool] | None = None,
    ) -> None:
        from ..config import load_config

        self.host = host
        self.access = access
        self.library = library or Library()
        self.shelf = shelf or BookShelf()
        self.jobs = jobs or ExportJobs()
        self._config = config or load_config
        self._speaker = speaker or (lambda: host is not None and host.kind == "desktop")

    # ---- shared helpers -------------------------------------------------- #
    def policy(self) -> AccessPolicy:
        return self.access.policy()

    def require(self, cap: Optional[str]) -> AccessPolicy:
        pol = self.policy()
        if cap is None:
            return pol
        if not pol.enabled:
            raise kill_switch_refusal()
        if not pol.allows(cap):
            raise refusal(cap)
        return pol

    def _host(self) -> ReaderHost:
        if self.host is None:
            raise ToolError("no reader is running")
        return self.host

    def _current_book(self) -> Book:
        host = self._host()
        book = host.invoke(lambda: host.session.book if host.session.is_open else None)
        if book is None:
            raise ToolError("No book is open in the reader. Use list_library and open_book, "
                            "or ask the user to open one.")
        return book

    def _book(self, book_id: str | None) -> tuple[Book, bool]:
        """(book, is_current). ``book_id`` empty/"current" = the reader's book."""
        if not book_id or book_id == "current":
            return self._current_book(), True
        pol = self.require("library")
        entry = self.library.resolve(pol.folders, book_id)
        if entry is None:
            raise ToolError(f"No book with id {book_id!r} in the allowed library folders. "
                            "Call list_library for valid ids.")
        if self.host is not None:
            cur = self.host.invoke(lambda: self.host.session.book if self.host.session.is_open else None)
            if cur is not None and Path(cur.path).resolve() == entry.path:
                return cur, True
        try:
            return self.shelf.get(entry.path), False
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Couldn't open {entry.path.name}: {exc}") from exc

    @staticmethod
    def _spine_for(book: Book, section: Optional[int], default: int) -> int:
        if section is None:
            return default
        if isinstance(section, bool) or not isinstance(section, int):
            raise ToolError("section must be a whole number (1 = first section)")
        if not 1 <= section <= len(book.spine):
            raise ToolError(f"section must be between 1 and {len(book.spine)}")
        return section - 1

    def _speaker_attached(self) -> bool:
        try:
            return bool(self._speaker())
        except Exception:  # noqa: BLE001
            return False

    # ---- tools ----------------------------------------------------------- #
    def reader_info(self) -> dict:
        pol = self.policy()
        cfg = self._config()
        info: dict[str, Any] = {
            "app": "epubreader",
            "version": __version__,
            "reader": self.host.kind if self.host else "none",
            "user_limits": pol.limits_for_llm(),
            "narration": {
                "voice_appliance": cfg.voice.url,
                "engine": cfg.voice.engine,
                "voice": cfg.voice.voice,
                "speaker_attached": self._speaker_attached(),
            },
            "tips": [
                "Sections are numbered from 1; book_details lists them with titles.",
                "read_section returns text in pages; pass next_offset back to continue.",
                "Omit book_id to work with the book open in the reader.",
            ],
        }
        if pol.problem:
            info["access_problem"] = pol.problem
        if not pol.enabled:
            info["notice"] = "AI access is switched off by the user. Every other tool will be refused."
            return info
        if self.host is not None and pol.allows("read"):
            info["open_book"] = self.host.invoke(self._position_locked)
        return info

    def _position_locked(self) -> Optional[dict]:
        host = self._host()
        s = host.session
        if not s.is_open:
            return None
        book = s.book
        titles = section_titles(book)
        loc = s.locator()
        idx = loc.spine_index
        return {
            "title": book.metadata.title,
            "authors": _authors(book),
            "section": idx + 1,
            "section_title": titles.get(book.spine[idx].key, ""),
            "total_sections": len(book.spine),
            "progress_in_section": round(loc.progress, 3),
            "progress_in_book": round((idx + loc.progress) / max(1, len(book.spine)), 3),
        }

    def where_am_i(self) -> dict:
        host = self._host()
        pos = host.invoke(self._position_locked)
        if pos is None:
            return {"open_book": None, "message": "No book is open in the reader."}
        nar = host.narrator.state()
        pos["narration"] = {k: nar[k] for k in ("state", "voice", "speed") if k in nar}
        if nar.get("state") in ("playing", "paused"):
            pos["narration"]["now_reading"] = nar.get("text", "")
        if nar.get("error"):
            pos["narration"]["error"] = nar["error"]
        return pos

    def list_library(self, query: str = "", limit: int = 50) -> dict:
        pol = self.policy()
        if not pol.folders:
            return {"books": [], "message": "The user hasn't added any library folders in LLM ACCESS, "
                                            "so only the book open in the reader is available."}
        limit = max(1, min(200, int(limit)))
        entries = sorted(self.library.scan(pol.folders).values(), key=lambda e: e.path.name.lower())
        q = (query or "").strip().lower()
        out = []
        for e in entries:
            title, creators = self.library.known_title(e)
            hay = f"{e.path.name} {title} {' '.join(creators)}".lower()
            if q and q not in hay:
                continue
            out.append(e)
        total = len(out)
        books = [self.library.describe(e, self.shelf) for e in out[:limit]]
        return {"books": books, "total": total, "showing": len(books)}

    def book_details(self, book_id: str = "") -> dict:
        book, current = self._book(book_id)
        titles = section_titles(book)
        meta = book.metadata
        sections = [
            {"section": i + 1, "title": titles.get(item.key, "")}
            for i, item in enumerate(book.spine)
        ]
        return {
            "title": meta.title,
            "authors": _authors(book),
            "language": meta.language,
            "publisher": meta.publisher,
            "description": (meta.description or "")[:1500],
            "open_in_reader": current,
            "total_sections": len(sections),
            "sections": sections,
        }

    def read_section(self, section: Optional[int] = None, book_id: str = "", offset: int = 0,
                     max_chars: Optional[int] = None) -> dict:
        pol = self.policy()
        book, current = self._book(book_id)
        default = 0
        if current:
            default = self._host().invoke(lambda: self._host().session.locator().spine_index)
        idx = self._spine_for(book, section, default)
        text = _section_text(book, idx)
        cap = pol.max_chars if max_chars is None else max(200, min(pol.max_chars, int(max_chars)))
        offset = max(0, int(offset))
        chunk = text[offset:offset + cap]
        # End on a sentence or paragraph boundary when one is close, so the next
        # page doesn't start mid-sentence.
        if offset + cap < len(text):
            cut = max(chunk.rfind("\n\n"), chunk.rfind(". "))
            if cut > cap * 0.6:
                chunk = chunk[:cut + 1]
        nxt = offset + len(chunk)
        titles = section_titles(book)
        return {
            "book": book.metadata.title,
            "section": idx + 1,
            "section_title": titles.get(book.spine[idx].key, ""),
            "total_sections": len(book.spine),
            "offset": offset,
            "next_offset": nxt if nxt < len(text) else None,
            "section_chars": len(text),
            "text": chunk.strip(),
        }

    def search_book(self, query: str, book_id: str = "", case_sensitive: bool = False,
                    whole_word: bool = False, limit: int = 20) -> dict:
        if not (query or "").strip():
            raise ToolError("query is empty")
        book, _current = self._book(book_id)
        limit = max(1, min(100, int(limit)))
        hits = search_book(book, query, case_sensitive=bool(case_sensitive), whole_word=bool(whole_word),
                           max_results=limit + 1)
        titles = section_titles(book)
        return {
            "book": book.metadata.title,
            "query": query,
            "hits": [
                {"hit": n, "section": h.spine_index + 1, "section_title": titles.get(h.key, ""),
                 "snippet": h.snippet}
                for n, h in enumerate(hits[:limit], start=1)
            ],
            "more": len(hits) > limit,
            "tip": "go_to(search=..., hit=n) jumps the reader to a hit and highlights it.",
        }

    def list_bookmarks(self, book_id: str = "") -> dict:
        book, current = self._book(book_id)
        host = self._host() if current else None
        if current:
            marks = host.invoke(host.session.bookmarks)
        elif self.host is not None:
            marks = self.host.session.store.get_bookmarks(book.book_id)
        else:
            marks = []
        titles = section_titles(book)
        return {
            "book": book.metadata.title,
            "bookmarks": [
                {"bookmark_id": b.id, "label": b.label, "section": b.locator.spine_index + 1,
                 "section_title": titles.get(book.spine[b.locator.spine_index].key, "")
                 if b.locator.spine_index < len(book.spine) else "",
                 "created": b.created_at}
                for b in marks
            ],
        }

    def add_bookmark(self, label: str = "") -> dict:
        host = self._host()
        self._current_book()
        label = (label or "").strip()[:200]
        b = host.invoke(lambda: host.session.add_bookmark(label))
        return {"added": {"bookmark_id": b.id, "label": b.label, "section": b.locator.spine_index + 1}}

    def remove_bookmark(self, bookmark_id: str) -> dict:
        host = self._host()
        self._current_book()
        ok = host.invoke(lambda: host.session.remove_bookmark(str(bookmark_id)))
        if not ok:
            raise ToolError(f"No bookmark {bookmark_id!r} in the open book (see list_bookmarks).")
        return {"removed": bookmark_id}

    def open_book(self, book_id: str) -> dict:
        pol = self.require("library")
        host = self._host()
        entry = self.library.resolve(pol.folders, book_id)
        if entry is None:
            raise ToolError(f"No book with id {book_id!r} in the allowed library folders.")
        try:
            host.open_book(entry.path)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Couldn't open {entry.path.name}: {exc}") from exc
        return {"opened": host.invoke(self._position_locked)}

    def go_to(self, section: Optional[int] = None, direction: str = "", bookmark_id: str = "",
              search: str = "", hit: int = 1) -> dict:
        host = self._host()
        book = self._current_book()
        given = sum(bool(x) for x in (section is not None, direction, bookmark_id, search))
        if given != 1:
            raise ToolError("Give exactly one of: section, direction ('next'/'prev'), bookmark_id, search.")
        if section is not None:
            idx = self._spine_for(book, section, 0)
            host.invoke(lambda: host.session.go_to_spine(idx))
        elif direction:
            d = direction.strip().lower()
            if d not in ("next", "prev", "previous", "back", "forward"):
                raise ToolError("direction must be 'next' or 'prev'")
            moved = host.invoke(
                host.session.next_section if d in ("next", "forward") else host.session.prev_section
            )
            if not moved:
                raise ToolError("Already at the " + ("last" if d in ("next", "forward") else "first") + " section.")
        elif bookmark_id:
            def go_bm():
                m = next((b for b in host.session.bookmarks() if b.id == bookmark_id), None)
                if m is None:
                    return False
                host.session.go_to_bookmark(m)
                return True
            if not host.invoke(go_bm):
                raise ToolError(f"No bookmark {bookmark_id!r} in the open book.")
        else:
            self.require("search")
            hits = search_book(book, search, max_results=max(1, int(hit)) + 1)
            n = int(hit)
            if not 1 <= n <= len(hits):
                raise ToolError(f"Only {len(hits)} hit(s) for {search!r}.")
            target = hits[n - 1]
            host.invoke(lambda: host.session.go_to_search_hit(target))
        return {"now_at": host.invoke(self._position_locked)}

    def narrate(self, action: str = "start", start_from: str = "position", voice: str = "",
                speed: Optional[float] = None) -> dict:
        host = self._host()
        nar = host.narrator
        a = (action or "start").strip().lower()
        actions = ("start", "pause", "resume", "stop", "skip_forward", "skip_back", "status")
        if a not in actions:
            raise ToolError(f"action must be one of: {', '.join(actions)}")
        if voice or speed is not None:
            st = nar.client.settings
            nv = VoiceSettings.from_dict({**st.to_dict(), **({"voice": voice} if voice else {}),
                                          **({"speed": speed} if speed is not None else {})})
            nar.configure(voice=nv)
        if a in ("start", "resume") and not self._speaker_attached():
            raise ToolError("There's no reader window open to play audio. Ask the user to open the "
                            "desktop or web reader first.")
        if a == "start":
            self._current_book()
            where = start_from if start_from in ("position", "top") else "position"
            try:
                state = host.invoke(lambda: nar.start(where=where))
            except ApplianceError as exc:
                raise ToolError(str(exc)) from exc
        elif a == "pause":
            state = host.invoke(nar.pause)
        elif a == "resume":
            state = host.invoke(nar.resume)
        elif a == "stop":
            state = host.invoke(nar.stop)
        elif a == "skip_forward":
            state = host.invoke(lambda: nar.skip(1))
        elif a == "skip_back":
            state = host.invoke(lambda: nar.skip(-1))
        else:
            state = nar.state()
        keep = ("state", "voice", "speed", "spine_index", "index", "total", "text", "error", "auto_advance")
        out = {k: state.get(k) for k in keep}
        out["section"] = (out.pop("spine_index") or 0) + 1
        out["sentence"] = (out.pop("index") or 0) + 1
        out["sentences_in_section"] = out.pop("total")
        out["now_reading"] = out.pop("text")
        return out

    def list_voices(self) -> dict:
        host = self._host()
        try:
            voices = host.narrator.client.voices()
        except ApplianceError as exc:
            raise ToolError(str(exc)) from exc
        st = host.narrator.client.settings
        return {"engine": st.engine, "current": st.voice, "voices": voices}

    def export_audiobook(self, book_id: str = "", format: str = "", sections: Optional[list[int]] = None) -> dict:  # noqa: A002
        cfg = self._config()
        book, _current = self._book(book_id)
        fmt = (format or cfg.export.fmt).lower()
        if fmt not in ("mp3", "m4b", "wav"):
            raise ToolError("format must be mp3, m4b or wav")
        spine = None
        if sections:
            spine = tuple(self._spine_for(book, int(s), 0) for s in sections)
        voice = self.host.narrator.client.settings if self.host else cfg.voice
        try:
            job = self.jobs.start(Path(book.path), export_options(cfg.export.out_dir, fmt, cfg.export.ffmpeg, spine),
                                  voice)
        except (RuntimeError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        return {"started": job, "output_folder": str(Path(cfg.export.out_dir).expanduser()),
                "tip": "Check progress with export_status."}

    def export_status(self, job_id: str = "", cancel: bool = False) -> dict:
        if cancel:
            if not job_id:
                raise ToolError("give the job_id to cancel")
            if not self.jobs.cancel(job_id):
                raise ToolError(f"no export job {job_id!r}")
        return {"jobs": self.jobs.status(job_id or None)}


HELP_TEXT = """\
epubreader MCP — a quick guide for models

Start with reader_info: it says what the user allows, which book is open and
whether a speaker is attached for narration.

Reading
  where_am_i                     the open book, section and narration state
  book_details(book_id?)         title, authors, numbered sections
  read_section(section?, offset?) section text in pages; follow next_offset
  search_book(query, book_id?)   hits with section numbers and snippets

Library (only inside folders the user allowed)
  list_library(query?)           books with ids; pass book_id to the tools above
  open_book(book_id)             open it in the reader (needs "Drive the reader")

Driving the reader (off unless the user switched it on)
  go_to(section | direction | bookmark_id | search+hit)
  narrate(action=start|pause|resume|stop|skip_forward|skip_back, start_from=position|top)
  list_voices, add_bookmark, remove_bookmark
  export_audiobook(book_id?, format=mp3|m4b|wav), export_status(job_id?, cancel?)

If a tool is refused, don't retry: tell the user which switch to turn on.
"""
