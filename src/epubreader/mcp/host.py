# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""The reader an MCP server drives, plus the library and export jobs.

:class:`ReaderHost` is the seam between MCP tools and a running reader. Tools
never touch a frontend directly; they ask the host to run a function on the
thread that owns the session:

* :class:`LockedHost` — the web reader and the headless ``epubreader-mcp
  serve`` reader: functions run under the frontend's lock.
* ``frontends.qt.mcp_bridge.QtHost`` — the desktop reader: functions are
  marshalled onto the Qt GUI thread.

:class:`Library` lists books inside the user's allowed folders (symlinks
resolved, so a link can't lead outside them). :class:`BookShelf` keeps a few
library books open for reading *without* disturbing the reader window.
:class:`ExportJobs` runs audiobook exports in the background, one at a time.
"""

from __future__ import annotations

import hashlib
import itertools
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.book import Book
from ..narration.client import VoiceApplianceClient, VoiceSettings
from ..narration.export import AudiobookExporter, ExportOptions
from ..narration.narrator import Narrator
from ..session.session import ReaderSession


class HostUnavailable(Exception):
    pass


class ReaderHost:
    """A running reader as seen by the MCP tools."""

    kind = "headless"

    def __init__(self, session: ReaderSession, narrator: Narrator) -> None:
        self.session = session
        self.narrator = narrator

    def invoke(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        raise NotImplementedError

    def open_book(self, path: str | Path) -> None:
        """Open ``path`` in the reader. Parsing happens on the caller's thread."""
        book = Book.open(path)
        try:
            self.invoke(lambda: self._adopt(book))
        except Exception:
            book.close()
            raise

    def _adopt(self, book: Book) -> None:
        self.session.adopt_book(book)


class LockedHost(ReaderHost):
    """Runs tool functions under a lock (web reader, headless reader)."""

    def __init__(self, session: ReaderSession, narrator: Narrator, lock: threading.RLock | None = None,
                 kind: str = "headless") -> None:
        super().__init__(session, narrator)
        self.lock = lock or threading.RLock()
        self.kind = kind

    def invoke(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        if not self.lock.acquire(timeout=timeout):
            raise HostUnavailable("the reader is busy; try again")
        try:
            return fn()
        finally:
            self.lock.release()


# ---- library --------------------------------------------------------------- #
@dataclass(frozen=True)
class LibraryEntry:
    id: str
    path: Path
    folder: str
    size: int
    mtime: float

    def to_dict(self, title: str = "", creators: list[str] | None = None) -> dict:
        d = {
            "book_id": self.id,
            "file": self.path.name,
            "folder": self.folder,
            "size_mb": round(self.size / 1048576, 2),
        }
        if title:
            d["title"] = title
        if creators:
            d["authors"] = creators
        return d


def book_handle(path: Path) -> str:
    return "b" + hashlib.sha1(str(path).lower().encode("utf-8")).hexdigest()[:10]


class Library:
    MAX_BOOKS = 5000
    MAX_DEPTH = 8
    CACHE_SECONDS = 20.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: tuple[tuple[str, ...], float, dict[str, LibraryEntry]] | None = None
        self._titles: dict[tuple[str, float], tuple[str, list[str]]] = {}

    @staticmethod
    def _roots(folders: tuple[str, ...]) -> list[Path]:
        roots = []
        for f in folders:
            try:
                p = Path(os.path.expandvars(f)).expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            if p.is_dir():
                roots.append(p)
        return roots

    def scan(self, folders: tuple[str, ...], *, fresh: bool = False) -> dict[str, LibraryEntry]:
        with self._lock:
            now = time.monotonic()
            if not fresh and self._cache and self._cache[0] == folders and now - self._cache[1] < self.CACHE_SECONDS:
                return self._cache[2]
            found: dict[str, LibraryEntry] = {}
            for root in self._roots(folders):
                base_depth = len(root.parts)
                for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    if len(Path(dirpath).parts) - base_depth >= self.MAX_DEPTH:
                        dirnames[:] = []
                    for name in filenames:
                        if not name.lower().endswith(".epub"):
                            continue
                        try:
                            real = (Path(dirpath) / name).resolve()
                            real.relative_to(root)  # a symlink pointing outside is skipped
                            st = real.stat()
                        except (OSError, ValueError, RuntimeError):
                            continue
                        entry = LibraryEntry(book_handle(real), real, str(root), st.st_size, st.st_mtime)
                        found[entry.id] = entry
                        if len(found) >= self.MAX_BOOKS:
                            break
                    if len(found) >= self.MAX_BOOKS:
                        break
            self._cache = (folders, now, found)
            return found

    def resolve(self, folders: tuple[str, ...], book_id: str) -> Optional[LibraryEntry]:
        entry = self.scan(folders).get(book_id)
        if entry is None:
            entry = self.scan(folders, fresh=True).get(book_id)
        if entry is None:
            return None
        # Re-check containment at use time (the folder list may have changed).
        for root in self._roots(folders):
            try:
                entry.path.resolve().relative_to(root)
                return entry
            except (OSError, ValueError):
                continue
        return None

    def contains(self, folders: tuple[str, ...], path: Path) -> bool:
        try:
            real = Path(path).resolve()
        except (OSError, RuntimeError):
            return False
        for root in self._roots(folders):
            try:
                real.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def describe(self, entry: LibraryEntry, shelf: "BookShelf") -> dict:
        key = (str(entry.path), entry.mtime)
        cached = self._titles.get(key)
        if cached is None:
            try:
                book = shelf.get(entry.path)
                cached = (book.metadata.title, list(book.metadata.creators))
            except Exception:  # noqa: BLE001 - a broken file still lists by name
                cached = ("", [])
            self._titles[key] = cached
        return entry.to_dict(*cached)

    def known_title(self, entry: LibraryEntry) -> tuple[str, list[str]]:
        return self._titles.get((str(entry.path), entry.mtime), ("", []))


class BookShelf:
    """A few open :class:`Book` handles for library reads (LRU)."""

    def __init__(self, size: int = 4) -> None:
        self._size = size
        self._lock = threading.Lock()
        self._books: OrderedDict[str, Book] = OrderedDict()

    def get(self, path: Path) -> Book:
        key = str(Path(path).resolve())
        with self._lock:
            book = self._books.get(key)
            if book is not None:
                self._books.move_to_end(key)
                return book
        book = Book.open(key)
        with self._lock:
            self._books[key] = book
            while len(self._books) > self._size:
                _, old = self._books.popitem(last=False)
                old.close()
        return book

    def close(self) -> None:
        with self._lock:
            for b in self._books.values():
                b.close()
            self._books.clear()


# ---- export jobs ----------------------------------------------------------- #
class ExportJobs:
    """Background audiobook exports, one running at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._ids = itertools.count(1)

    def busy(self) -> bool:
        with self._lock:
            return any(j["state"] in ("queued", "planning", "running", "encoding") for j in self._jobs.values())

    def start(
        self,
        path: Path,
        options: ExportOptions,
        voice: VoiceSettings,
        *,
        on_update: Callable[[dict], None] | None = None,
    ) -> dict:
        with self._lock:
            if any(j["state"] in ("queued", "planning", "running", "encoding") for j in self._jobs.values()):
                raise RuntimeError("an audiobook export is already running; wait for it or cancel it")
            job_id = f"x{next(self._ids)}"
            job = {
                "job_id": job_id,
                "book": Path(path).name,
                "format": options.fmt,
                "state": "queued",
                "done": 0,
                "total": 0,
                "files": [],
                "error": "",
                "started": time.time(),
            }
            self._jobs[job_id] = job
            cancel = threading.Event()
            self._cancel[job_id] = cancel

        def progress(st: dict) -> None:
            with self._lock:
                job.update({k: v for k, v in st.items() if k in (
                    "state", "done", "total", "files", "error", "section", "folder", "section_number", "sections")})
            if on_update:
                on_update(dict(job))

        def run() -> None:
            try:
                with Book.open(path) as book:
                    exporter = AudiobookExporter(
                        book, VoiceApplianceClient(voice), options, progress=progress, cancel=cancel
                    )
                    result = exporter.run()
                progress({"state": "cancelled" if result.cancelled else ("error" if result.error else "done"),
                          "error": result.error, "files": [str(f) for f in result.files]})
            except Exception as exc:  # noqa: BLE001
                progress({"state": "error", "error": str(exc)})

        threading.Thread(target=run, name=f"export-{job_id}", daemon=True).start()
        return dict(job)

    def status(self, job_id: str | None = None) -> list[dict]:
        with self._lock:
            jobs = [dict(j) for j in self._jobs.values() if job_id in (None, j["job_id"])]
        return sorted(jobs, key=lambda j: j["started"], reverse=True)

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel.get(job_id)
        if ev is None:
            return False
        ev.set()
        return True


def export_options(out_dir: str, fmt: str, ffmpeg: str = "", sections: tuple[int, ...] | None = None) -> ExportOptions:
    return ExportOptions(out_dir=Path(out_dir).expanduser(), fmt=fmt, ffmpeg=ffmpeg, sections=sections)


__all__ = [
    "BookShelf",
    "ExportJobs",
    "HostUnavailable",
    "Library",
    "LibraryEntry",
    "LockedHost",
    "ReaderHost",
    "book_handle",
    "export_options",
]
