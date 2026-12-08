# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Audit log, client registry and rate limiter for the MCP layer.

* :class:`AuditLog` — append-only JSON lines, each entry hash-chained to the
  previous one, so deleting or editing a line in the middle is detectable
  (``epubreader-mcp log --verify``). Arguments are trimmed; nothing a model
  reads from a book is logged, only what it asked for.
* :class:`ClientRegistry` — who has connected ("DollyAI 3.1 via http"), when,
  how many calls, how many refusals. Persisted to ``clients.json``.
* :class:`RateLimiter` — calls per minute per *connection*. The key is the
  connection itself, not the name a client reports, so a client can't dodge
  the limit by renaming itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_GENESIS = "0" * 64
_MAX_ARG_CHARS = 200


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _trim(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= _MAX_ARG_CHARS else value[:_MAX_ARG_CHARS] + "…"
    if isinstance(value, dict):
        return {str(k)[:40]: _trim(v) for k, v in list(value.items())[:20]}
    if isinstance(value, (list, tuple)):
        return [_trim(v) for v in list(value)[:20]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _trim(str(value))


def _digest(prev: str, entry: dict) -> str:
    body = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((prev + body).encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._last: str | None = None

    def _tail_hash(self) -> str:
        if self._last is not None:
            return self._last
        last = _GENESIS
        try:
            with open(self.path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 8192))
                lines = fh.read().splitlines()
            for raw in reversed(lines):
                try:
                    last = json.loads(raw)["hash"]
                    break
                except (ValueError, KeyError, TypeError):
                    continue
        except OSError:
            pass
        self._last = last
        return last

    def record(self, *, client: str, tool: str, outcome: str, args: Any = None, detail: str = "") -> dict:
        with self._lock:
            entry = {
                "ts": _now(),
                "client": client,
                "tool": tool,
                "outcome": outcome,
                "args": _trim(args or {}),
                "detail": _trim(detail),
            }
            prev = self._tail_hash()
            entry["prev"] = prev
            entry["hash"] = _digest(prev, {k: v for k, v in entry.items() if k != "hash"})
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._last = entry["hash"]
            except OSError:
                # An audit write failure must not turn a completed call into an
                # error; it is surfaced by `doctor` and `log --verify` instead.
                self._last = None
            return entry

    def tail(self, n: int = 50) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for raw in lines[-n:]:
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
        return out

    def verify(self) -> tuple[bool, str]:
        """Check the whole chain. Returns (ok, message)."""
        prev = _GENESIS
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return True, "no audit log yet"
        except OSError as exc:
            return False, f"can't read audit log: {exc}"
        for n, raw in enumerate(lines, start=1):
            try:
                entry = json.loads(raw)
                h = entry.pop("hash")
            except (ValueError, KeyError, AttributeError):
                return False, f"line {n} is not a valid entry"
            if entry.get("prev") != prev or _digest(prev, entry) != h:
                return False, f"chain broken at line {n} — entries were edited or removed"
            prev = h
        return True, f"{len(lines)} entries, chain intact"


class ClientRegistry:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._clients: dict[str, dict] = self._load()
        self._dirty_at = 0.0

    def _load(self) -> dict[str, dict]:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in doc.items() if isinstance(v, dict)} if isinstance(doc, dict) else {}

    def touch(self, label: str, *, transport: str, refused: bool = False) -> None:
        with self._lock:
            rec = self._clients.setdefault(
                label, {"label": label, "transport": transport, "first_seen": _now(), "calls": 0, "refusals": 0}
            )
            rec["last_seen"] = _now()
            rec["transport"] = transport
            rec["calls"] = int(rec.get("calls", 0)) + 1
            if refused:
                rec["refusals"] = int(rec.get("refusals", 0)) + 1
            # Persist at most every few seconds; the GUI reads the live copy.
            if time.monotonic() - self._dirty_at > 3:
                self._save_locked()

    def _save_locked(self) -> None:
        self._dirty_at = time.monotonic()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self._clients, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def flush(self) -> None:
        with self._lock:
            self._save_locked()

    def all(self) -> list[dict]:
        with self._lock:
            if not self._clients:
                self._clients = self._load()
            return sorted((dict(v) for v in self._clients.values()), key=lambda r: r.get("last_seen", ""), reverse=True)


class RateLimiter:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._lock = threading.Lock()
        self._hits: dict[Any, deque] = {}

    def allow(self, key: Any) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            if len(self._hits) > 1000:
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] > 60]:
                    self._hits.pop(k, None)
            return True
