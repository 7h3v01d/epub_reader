# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Audiobook export: render a book's sections to audio files via the appliance.

Output, in ``<out_dir>/<Book Title>/``:

* ``wav`` — one WAV per section (``01 - Chapter One.wav``) plus ``playlist.m3u``.
* ``mp3`` — the same as MP3 with title/album/artist/track tags (needs ffmpeg).
* ``m4b`` — a single audiobook file with a chapter per section (needs ffmpeg).

A ``manifest.json`` records which sections are finished and with which voice
and speed, so re-running an interrupted export skips the done ones. Files are
written to ``.part`` names and renamed only when complete, so a cancel or a
crash never leaves a half-written file that looks finished.

Sentences get short silences between them, longer ones at paragraph ends and
after headings, so the result breathes like a narrated book rather than a
string of clips. Standard library + an optional ffmpeg on PATH.
"""

from __future__ import annotations

import concurrent.futures as cf
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from ..core.search import section_titles
from .client import ApplianceError, ApplianceUnavailable, VoiceApplianceClient
from .text import Utterance, plan_section

if TYPE_CHECKING:
    from ..core.book import Book

FORMATS = ("wav", "mp3", "m4b")
ProgressFn = Callable[[dict], None]


def find_ffmpeg(configured: str = "") -> Optional[str]:
    if configured and Path(configured).is_file():
        return configured
    return shutil.which("ffmpeg")


def safe_name(text: str, limit: int = 80) -> str:
    """A filename-safe version of a title (letters, digits, spaces, . _ -)."""
    cleaned = re.sub(r"[^\w .\-]", " ", text or "", flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned[:limit].rstrip(" .") or "Untitled")


@dataclass(frozen=True)
class ExportOptions:
    out_dir: Path
    fmt: str = "mp3"
    #: Spine indices to export (None = every section with readable text).
    sections: Optional[tuple[int, ...]] = None
    sentence_gap: float = 0.25
    paragraph_gap: float = 0.6
    heading_gap: float = 1.0
    bitrate: str = "96k"
    ffmpeg: str = ""
    workers: int = 2
    retries: int = 2


@dataclass
class ExportResult:
    folder: Path
    files: list[Path] = field(default_factory=list)
    skipped: int = 0
    cancelled: bool = False
    error: str = ""


class ExportCancelled(Exception):
    pass


class AudiobookExporter:
    """Renders sections to audio. Run :meth:`run` on a worker thread."""

    def __init__(
        self,
        book: "Book",
        client: VoiceApplianceClient,
        options: ExportOptions,
        *,
        progress: ProgressFn | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        if options.fmt not in FORMATS:
            raise ValueError(f"format must be one of {', '.join(FORMATS)}")
        self.book = book
        self.client = client
        self.options = options
        self.cancel = cancel or threading.Event()
        self._progress_fn = progress
        self._status: dict = {"state": "queued", "done": 0, "total": 0, "files": []}
        self._ffmpeg = find_ffmpeg(options.ffmpeg)
        if options.fmt in ("mp3", "m4b") and not self._ffmpeg:
            raise ValueError(
                f"{options.fmt} export needs ffmpeg on PATH (or set export.ffmpeg); "
                "choose wav, or install ffmpeg"
            )

    # ---- progress -------------------------------------------------------- #
    @property
    def status(self) -> dict:
        return dict(self._status)

    def _update(self, **kw) -> None:  # noqa: ANN003
        self._status.update(kw)
        if self._progress_fn:
            try:
                self._progress_fn(dict(self._status))
            except Exception:  # noqa: BLE001
                pass

    # ---- main ------------------------------------------------------------ #
    def run(self) -> ExportResult:
        book, opts = self.book, self.options
        meta = book.metadata
        folder = Path(opts.out_dir).expanduser() / safe_name(meta.title or book.path.stem)
        folder.mkdir(parents=True, exist_ok=True)
        result = ExportResult(folder=folder)
        titles = section_titles(book)
        wanted = opts.sections if opts.sections is not None else tuple(range(len(book.spine)))

        self._update(state="planning", folder=str(folder), format=opts.fmt)
        plans: list[tuple[int, str, list[Utterance]]] = []
        for spine in wanted:
            if not 0 <= spine < len(book.spine):
                continue
            plan = plan_section(book, spine)
            if plan:
                plans.append((spine, titles.get(book.spine[spine].key, f"Section {spine + 1}"), plan))
        if not plans:
            result.error = "no readable text in the chosen sections"
            self._update(state="error", error=result.error)
            return result

        manifest_path = folder / "manifest.json"
        manifest = self._load_manifest(manifest_path)
        voice = self.client.settings
        signature = {"voice": voice.voice, "speed": voice.speed, "engine": voice.engine, "format": opts.fmt}
        if manifest.get("signature") != signature:
            manifest = {"signature": signature, "done": {}}
        total = sum(len(p) for _, _, p in plans)
        self._update(state="running", total=total, done=0, sections=len(plans))

        workdir = Path(tempfile.mkdtemp(prefix="epub-audiobook-", dir=folder))
        chapter_wavs: list[tuple[str, Path, float]] = []
        done = 0
        try:
            for n, (spine, title, plan) in enumerate(plans, start=1):
                stem = f"{n:02d} - {safe_name(title)}"
                final = folder / f"{stem}.{opts.fmt}" if opts.fmt != "m4b" else None
                rec = manifest["done"].get(str(spine))
                if final is not None and rec and final.is_file():
                    result.files.append(final)
                    result.skipped += 1
                    done += len(plan)
                    self._update(done=done, section=title, files=[str(f) for f in result.files])
                    continue
                self._update(section=title, section_number=n)
                wav_path = workdir / f"{stem}.wav"
                duration = self._render_section(plan, wav_path, lambda k: self._update(done=done + k))
                done += len(plan)
                if opts.fmt == "wav":
                    _replace(wav_path, final)
                elif opts.fmt == "mp3":
                    self._encode_mp3(wav_path, final, title, n, len(plans))
                if final is not None:
                    result.files.append(final)
                    manifest["done"][str(spine)] = {"file": final.name, "title": title, "seconds": round(duration, 2)}
                    self._save_manifest(manifest_path, manifest)
                else:
                    chapter_wavs.append((title, wav_path, duration))
                self._update(done=done, files=[str(f) for f in result.files])

            if opts.fmt == "m4b":
                self._update(state="encoding")
                out = folder / f"{safe_name(meta.title or 'Audiobook')}.m4b"
                self._encode_m4b(chapter_wavs, out, workdir)
                result.files.append(out)
            else:
                self._write_playlist(folder, result.files)
            self._update(state="done", files=[str(f) for f in result.files])
        except ExportCancelled:
            result.cancelled = True
            self._update(state="cancelled")
        except (ApplianceError, OSError, subprocess.SubprocessError, ValueError) as exc:
            result.error = str(exc)
            self._update(state="error", error=result.error)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        return result

    # ---- rendering ------------------------------------------------------- #
    def _synth(self, text: str) -> bytes:
        attempt = 0
        while True:
            if self.cancel.is_set():
                raise ExportCancelled()
            try:
                return self.client.synthesize(text, want_timings=False).wav
            except ApplianceUnavailable:
                raise
            except ApplianceError as exc:
                if not exc.retryable or attempt >= self.options.retries:
                    if not exc.retryable:
                        return b""  # unspeakable sentence: leave a gap, carry on
                    raise
                attempt += 1
                time.sleep(1.0 * attempt)

    def _render_section(self, plan: list[Utterance], dest: Path, tick: Callable[[int], None]) -> float:
        opts = self.options
        part = dest.with_suffix(".wav.part")
        writer: Optional[wave.Wave_write] = None
        params = None
        frames_total = 0
        with cf.ThreadPoolExecutor(max_workers=max(1, opts.workers)) as pool:
            # Keep a bounded window in flight so memory stays flat on long chapters.
            window = max(2, opts.workers * 2)
            pending: list[cf.Future] = []
            it = iter(plan)
            done_count = 0
            try:
                for utt in it:
                    pending.append(pool.submit(self._synth, utt.speech))
                    if len(pending) < window:
                        continue
                    writer, params, frames_total = self._drain_one(
                        pending, plan[done_count], writer, params, frames_total, part
                    )
                    done_count += 1
                    tick(done_count)
                while pending:
                    writer, params, frames_total = self._drain_one(
                        pending, plan[done_count], writer, params, frames_total, part
                    )
                    done_count += 1
                    tick(done_count)
            except BaseException:
                for f in pending:
                    f.cancel()
                if writer is not None:
                    writer.close()
                part.unlink(missing_ok=True)
                raise
        if writer is None:
            raise ApplianceError("the appliance returned no audio for this section", code="empty")
        writer.close()
        _replace(part, dest)
        return frames_total / float(params[2])

    def _drain_one(self, pending, utt, writer, params, frames_total, part):  # noqa: ANN001
        fut = pending.pop(0)
        data = fut.result()
        if self.cancel.is_set():
            raise ExportCancelled()
        if not data:
            return writer, params, frames_total
        with wave.open(io.BytesIO(data), "rb") as wf:
            p = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
            frames = wf.readframes(wf.getnframes())
        if writer is None:
            writer = wave.open(str(part), "wb")
            writer.setnchannels(p[0])
            writer.setsampwidth(p[1])
            writer.setframerate(p[2])
            params = p
        elif p != params:
            raise ValueError(
                f"the appliance changed audio format mid-chapter ({params} → {p}); "
                "export can't join them"
            )
        writer.writeframes(frames)
        gap = self.options.heading_gap if utt.heading else (
            self.options.paragraph_gap if utt.block_end else self.options.sentence_gap
        )
        silence = int(params[2] * gap) * params[0] * params[1]
        writer.writeframes(b"\x00" * silence)
        frames_total += len(frames) // (params[0] * params[1]) + int(params[2] * gap)
        return writer, params, frames_total

    # ---- encoding -------------------------------------------------------- #
    def _meta_args(self) -> list[str]:
        meta = self.book.metadata
        artist = ", ".join(meta.creators)
        args = ["-metadata", f"album={meta.title}"]
        if artist:
            args += ["-metadata", f"artist={artist}", "-metadata", f"album_artist={artist}"]
        args += ["-metadata", "genre=Audiobook"]
        return args

    def _ffmpeg_run(self, args: list[str]) -> None:
        cmd = [self._ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args]
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        proc = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
        if proc.returncode != 0:
            raise subprocess.SubprocessError(f"ffmpeg failed: {proc.stderr.strip()[:400]}")

    def _encode_mp3(self, wav: Path, dest: Path, title: str, n: int, total: int) -> None:
        part = dest.with_name(dest.name + ".part")
        self._ffmpeg_run([
            "-i", str(wav), "-codec:a", "libmp3lame", "-b:a", self.options.bitrate,
            *self._meta_args(), "-metadata", f"title={title}", "-metadata", f"track={n}/{total}",
            "-f", "mp3", str(part),
        ])
        _replace(part, dest)
        wav.unlink(missing_ok=True)

    def _encode_m4b(self, chapters: list[tuple[str, Path, float]], dest: Path, workdir: Path) -> None:
        listing = workdir / "concat.txt"
        listing.write_text(
            # Stems come from safe_name(), so they hold no quote characters.
            "".join(f"file '{p.as_posix()}'\n" for _t, p, _d in chapters),
            encoding="utf-8",
        )
        meta_lines = [";FFMETADATA1", f"title={_ffmeta(self.book.metadata.title)}"]
        artist = ", ".join(self.book.metadata.creators)
        if artist:
            meta_lines.append(f"artist={_ffmeta(artist)}")
        t = 0.0
        for title, _p, dur in chapters:
            start, end = int(t * 1000), int((t + dur) * 1000)
            meta_lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", f"title={_ffmeta(title)}"]
            t += dur
        meta_file = workdir / "chapters.txt"
        meta_file.write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
        part = dest.with_name(dest.name + ".part")
        self._ffmpeg_run([
            "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(meta_file),
            "-map_metadata", "1", "-map_chapters", "1", "-map", "0:a",
            "-codec:a", "aac", "-b:a", "64k", *self._meta_args(), "-f", "mp4", str(part),
        ])
        _replace(part, dest)

    # ---- bookkeeping ----------------------------------------------------- #
    @staticmethod
    def _load_manifest(path: Path) -> dict:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(doc, dict) or not isinstance(doc.get("done"), dict):
            return {}
        return doc

    @staticmethod
    def _save_manifest(path: Path, manifest: dict) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _write_playlist(folder: Path, files: list[Path]) -> None:
        lines = ["#EXTM3U"] + [f.name for f in files]
        (folder / "playlist.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _ffmeta(value: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", value or "")


def _replace(src: Path, dest: Path) -> None:
    os.replace(src, dest)
