# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""LLM ACCESS — what connected AI models may do, decided by you.

Stored in ``access.json`` beside the reader's state. Deny-first throughout:

* ``enabled`` is the kill switch. Off = every tool is refused except
  ``reader_info``, which tells the model access is switched off.
* Each capability is a plain on/off. Reading is on by default; anything that
  moves your reader, changes bookmarks, speaks, or writes files is **off** until
  you switch it on.
* ``folders`` is the library scope. A model may list and open books only inside
  these folders (symlinks resolved, so nothing escapes). The book you have open
  is always readable when ``read`` is on — you chose to open it.

The file is re-read whenever it changes on disk, so a switch flipped in the
desktop reader or with ``epubreader-mcp access`` applies at once, even to a
stdio server running in another process. Only those local tools change it:
there is no MCP tool that edits access.

A file that exists but is unreadable, or holds the wrong shape, fails **closed**
(everything off) and is reported — it never falls back to permissive defaults.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

#: Capability → (default, what it allows, label for the GUI).
CAPABILITIES: dict[str, tuple[bool, str, str]] = {
    "library": (True, "list books in your library folders and read their details", "Browse library"),
    "read": (True, "read book text, contents and your position", "Read text"),
    "search": (True, "search inside books", "Search"),
    "bookmarks": (True, "see your bookmarks", "See bookmarks"),
    "annotate": (False, "add or remove bookmarks", "Edit bookmarks"),
    "navigate": (False, "open books and turn pages in your reader", "Drive the reader"),
    "narrate": (False, "start, pause and stop read-aloud and change the voice", "Narration"),
    "export": (False, "render audiobooks to files on this computer", "Audiobook export"),
}
MAX_CHARS_LIMITS = (500, 50000)


class Refused(Exception):
    """A call the user's LLM ACCESS settings don't allow."""

    def __init__(self, message: str, capability: str = "") -> None:
        super().__init__(message)
        self.capability = capability


@dataclass(frozen=True)
class AccessPolicy:
    enabled: bool = True
    capabilities: dict[str, bool] = field(
        default_factory=lambda: {k: v[0] for k, v in CAPABILITIES.items()}
    )
    folders: tuple[str, ...] = ()
    #: Most characters a single read returns (keeps small models' context sane).
    max_chars: int = 6000
    #: Set when the file was unreadable; the policy is then all-off.
    problem: str = ""

    def allows(self, cap: str) -> bool:
        return self.enabled and self.capabilities.get(cap, False) is True

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "capabilities": dict(self.capabilities),
            "folders": list(self.folders),
            "max_chars": self.max_chars,
        }

    def limits_for_llm(self) -> dict:
        """What the model should know before it tries anything."""
        allowed = [k for k in CAPABILITIES if self.allows(k)]
        blocked = [k for k in CAPABILITIES if not self.allows(k)]
        return {
            "access_enabled": self.enabled,
            "allowed": {k: CAPABILITIES[k][1] for k in allowed},
            "switched_off": {k: CAPABILITIES[k][1] for k in blocked},
            "library_folders": list(self.folders) if self.allows("library") else [],
            "max_chars_per_read": self.max_chars,
            "how_to_change": "Only the user can change these, in the reader's LLM ACCESS panel "
                             "or with `epubreader-mcp access`.",
        }

    @classmethod
    def closed(cls, problem: str) -> "AccessPolicy":
        return cls(enabled=False, capabilities={k: False for k in CAPABILITIES}, problem=problem)


def parse_policy(doc: Any) -> AccessPolicy:
    """Validate a policy document. Wrong types fail closed, key by key."""
    if not isinstance(doc, dict):
        return AccessPolicy.closed("access.json is not a JSON object")
    caps_doc = doc.get("capabilities")
    if not isinstance(caps_doc, dict):
        return AccessPolicy.closed("access.json has no capabilities object")
    enabled = doc.get("enabled") is True
    caps = {k: caps_doc.get(k) is True for k in CAPABILITIES}
    folders_doc = doc.get("folders", [])
    folders: list[str] = []
    if isinstance(folders_doc, list):
        for f in folders_doc:
            if isinstance(f, str) and f.strip():
                folders.append(f.strip())
    mc = doc.get("max_chars", 6000)
    if isinstance(mc, bool) or not isinstance(mc, int):
        mc = 6000
    mc = min(MAX_CHARS_LIMITS[1], max(MAX_CHARS_LIMITS[0], mc))
    return AccessPolicy(enabled=enabled, capabilities=caps, folders=tuple(folders), max_chars=mc)


class AccessStore:
    """Loads ``access.json`` and reloads it when it changes."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._sig: tuple | None = None
        self._policy = AccessPolicy()

    def _signature(self) -> tuple | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def policy(self) -> AccessPolicy:
        with self._lock:
            sig = self._signature()
            if sig is None:
                # First run: write the (deny-first) defaults so the user can see them.
                self._policy = AccessPolicy()
                try:
                    self._write(self._policy)
                    self._sig = self._signature()
                except OSError:
                    self._sig = None
                return self._policy
            if sig != self._sig:
                try:
                    doc = json.loads(self.path.read_text(encoding="utf-8"))
                    self._policy = parse_policy(doc)
                except (OSError, ValueError) as exc:
                    self._policy = AccessPolicy.closed(f"access.json is unreadable ({exc})")
                self._sig = sig
            return self._policy

    def save(self, policy: AccessPolicy) -> AccessPolicy:
        with self._lock:
            clean = parse_policy(policy.to_dict())
            self._write(clean)
            self._sig = self._signature()
            self._policy = clean
            return clean

    def update(self, **changes) -> AccessPolicy:  # noqa: ANN003
        """Change top-level fields or capabilities (``navigate=True``)."""
        current = self.policy()
        if current.problem:
            # Rebuilding from a broken file: start from all-off, not defaults.
            current = replace(current, problem="")
        caps = dict(current.capabilities)
        top = {}
        for k, v in changes.items():
            if k in CAPABILITIES:
                caps[k] = bool(v)
            elif k in ("enabled", "folders", "max_chars"):
                top[k] = tuple(v) if k == "folders" else v
            else:
                raise KeyError(f"unknown access setting: {k}")
        return self.save(replace(current, capabilities=caps, **top))

    def _write(self, policy: AccessPolicy) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(policy.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


def refusal(cap: str) -> Refused:
    label = CAPABILITIES[cap][2] if cap in CAPABILITIES else cap
    what = CAPABILITIES[cap][1] if cap in CAPABILITIES else cap
    return Refused(
        f"Refused: the user has not allowed AI models to {what}. "
        f"Do not retry. Tell the user that \"{label}\" is switched off in the reader's "
        f"LLM ACCESS panel (or `epubreader-mcp access {cap} on`) if they want this.",
        capability=cap,
    )


def kill_switch_refusal() -> Refused:
    return Refused(
        "Refused: the user has switched off AI access to the EPUB reader. Do not retry. "
        "Tell the user they can switch it back on in the reader's LLM ACCESS panel "
        "(or `epubreader-mcp access on`).",
        capability="enabled",
    )
