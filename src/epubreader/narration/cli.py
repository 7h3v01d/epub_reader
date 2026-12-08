# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""``epubreader-narrate`` — voices, a test phrase, and audiobook export from the shell.

    epubreader-narrate voices
    epubreader-narrate say "Hello from the reader" [-o hello.wav]
    epubreader-narrate export book.epub [--format mp3|m4b|wav] [--out DIR] [--sections 1,2,5]
                                        [--voice am_liam] [--speed 1.0]
"""

from __future__ import annotations

import argparse
import sys
import threading
from dataclasses import replace
from pathlib import Path

from ..config import load_config
from .client import ApplianceError, VoiceApplianceClient


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="epubreader-narrate")
    p.add_argument("--voice", default="")
    p.add_argument("--speed", type=float, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("voices")
    sp = sub.add_parser("say")
    sp.add_argument("text")
    sp.add_argument("-o", "--out", default="say.wav")
    ep = sub.add_parser("export")
    ep.add_argument("book")
    ep.add_argument("--format", default="")
    ep.add_argument("--out", default="")
    ep.add_argument("--sections", default="", help="1-based, comma separated (default: all)")
    args = p.parse_args(argv)

    cfg = load_config()
    voice = cfg.voice
    if args.voice:
        voice = replace(voice, voice=args.voice)
    if args.speed is not None:
        voice = replace(voice, speed=max(0.5, min(2.0, args.speed)))
    client = VoiceApplianceClient(voice)

    try:
        if args.cmd == "voices":
            for v in client.voices():
                print(("* " if v == voice.voice else "  ") + v)
            return 0
        if args.cmd == "say":
            audio = client.synthesize(args.text, want_timings=False)
            Path(args.out).write_bytes(audio.wav)
            print(f"{args.out}: {audio.duration:.1f}s in {audio.elapsed:.2f}s ({voice.voice})")
            return 0
    except ApplianceError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1

    from ..core.book import Book
    from .export import AudiobookExporter, ExportOptions

    sections = None
    if args.sections:
        try:
            sections = tuple(int(s) - 1 for s in args.sections.split(",") if s.strip())
        except ValueError:
            print("--sections takes numbers like 1,2,5", file=sys.stderr)
            return 2
    opts = ExportOptions(
        out_dir=Path(args.out or cfg.export.out_dir).expanduser(),
        fmt=(args.format or cfg.export.fmt).lower(),
        ffmpeg=cfg.export.ffmpeg,
        sections=sections,
    )
    cancel = threading.Event()

    def progress(st: dict) -> None:
        done, total = st.get("done", 0), st.get("total", 0) or 1
        sec = st.get("section", "")
        print(f"\r[{st.get('state', ''):>9}] {done}/{total} sentences  {sec[:40]:<40}", end="", flush=True)

    try:
        with Book.open(args.book) as book:
            exporter = AudiobookExporter(book, client, opts, progress=progress, cancel=cancel)
            result = exporter.run()
    except (ValueError, OSError) as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        cancel.set()
        print("\ncancelled")
        return 130
    print()
    if result.error:
        print(f"✗ {result.error}", file=sys.stderr)
        return 1
    for f in result.files:
        print(f"  {f}")
    print(f"✓ {len(result.files)} file(s) in {result.folder}" + (f" ({result.skipped} already done)" if result.skipped else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
