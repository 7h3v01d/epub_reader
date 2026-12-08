# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Turn a book section into a list of speakable utterances.

Every :class:`Utterance` carries two views of the same sentence:

* ``text`` — the raw characters exactly as they appear in the section's visible
  text, plus a **literal locator** (``prefix`` + ``locator_ordinal``) built the
  same way search hits are. A frontend finds and highlights the sentence with a
  plain substring search, so engine and renderer can't disagree about which
  occurrence is being read.
* ``speech`` — what is sent to the voice: whitespace collapsed, with footnote
  reference markers (``<sup>3</sup>``, ``epub:type="noteref"``) left out so the
  narrator doesn't read "the war ended three" in the middle of a sentence.

``words`` gives the character spans of each spoken word inside ``text`` so a
frontend can step a word highlight through the sentence as audio plays.

Pure standard library; no toolkit, no network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING

from ..core.search import _BLOCK_TAGS, _SKIP_TAGS, _TEXT_MEDIA

if TYPE_CHECKING:
    from ..core.book import Book

_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
# Soft cap on a single utterance; longer sentences are split at a clause break
# so the first audio arrives quickly and a word highlight never lags far.
MAX_UTTERANCE_CHARS = 320
_PREFIX_LEN = 40

_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "st", "prof", "sr", "jr", "vs", "etc", "e.g", "i.e",
    "mt", "capt", "col", "gen", "lt", "sgt", "rev", "no", "vol", "fig", "ch",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}

# Sentence boundary: terminal punctuation, optional closing quotes/brackets,
# whitespace, then something that can start a sentence.
_BOUNDARY = re.compile(r"[.!?…]+[\"'”’»)\]]*(\s+)(?=[\"'“‘«(\[]?[A-Z0-9À-Þ])")
_CLAUSE = re.compile(r"[;:—–]\s+|,\s+")
_HAS_WORD = re.compile(r"\w")


@dataclass(frozen=True)
class Utterance:
    """One sentence (or clause) to speak, located within its section."""

    index: int
    spine_index: int
    text: str
    speech: str
    prefix: str
    locator_ordinal: int
    #: (start, end) of each spoken word inside ``text``.
    words: tuple[tuple[int, int], ...] = field(default_factory=tuple)
    #: The utterance is a heading or ends its block — longer pause after it.
    heading: bool = False
    block_end: bool = False

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "spine_index": self.spine_index,
            "text": self.text,
            "speech": self.speech,
            "prefix": self.prefix,
            "locator_ordinal": self.locator_ordinal,
            "words": [list(w) for w in self.words],
            "heading": self.heading,
            "block_end": self.block_end,
        }


class _NarrationExtractor(HTMLParser):
    """Produce the same visible text as the search extractor, plus structure.

    Alongside the text it records where blocks start and end (so sentences never
    span paragraphs), which blocks are headings, and character ranges that are
    present on the page but should not be spoken (footnote markers).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.length = 0
        self.breaks: list[int] = [0]
        self.heading_ranges: list[tuple[int, int]] = []
        self.silent: list[tuple[int, int]] = []
        self._skip = 0
        self._heading_start: list[int] = []
        # Stack of (tag, is_silent, start) for elements we may silence.
        self._stack: list[tuple[str, bool, int]] = []
        self._silent_depth = 0

    def _emit(self, s: str) -> None:
        self.parts.append(s)
        self.length += len(s)

    def _break(self) -> None:
        self._emit("\n")
        self.breaks.append(self.length)

    def handle_starttag(self, tag, attrs) -> None:  # noqa: ANN001
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if tag in _BLOCK_TAGS:
            self._break()
        if tag in _HEADING_TAGS:
            self._heading_start.append(self.length)
        a = {k.lower(): (v or "") for k, v in attrs}
        etype = (a.get("epub:type", "") + " " + a.get("role", "")).lower()
        silent = (
            "noteref" in etype
            or "pagebreak" in etype
            or "doc-noteref" in etype
            or "doc-pagebreak" in etype
            or tag in {"sup", "rt", "rp"}
            or (tag == "aside" and ("footnote" in etype or "endnote" in etype))
        )
        self._stack.append((tag, silent, self.length))
        if silent:
            self._silent_depth += 1

    def handle_startendtag(self, tag, attrs) -> None:  # noqa: ANN001
        if tag in _BLOCK_TAGS:
            self._break()

    def handle_endtag(self, tag) -> None:
        if tag in _SKIP_TAGS:
            if self._skip > 0:
                self._skip -= 1
            return
        # Pop the matching element (tolerate sloppy markup).
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                _, silent, start = self._stack.pop(i)
                if silent:
                    self._silent_depth -= 1
                    if self.length > start:
                        self.silent.append((start, self.length))
                break
        if tag in _HEADING_TAGS and self._heading_start:
            self.heading_ranges.append((self._heading_start.pop(), self.length))
        if tag in _BLOCK_TAGS:
            self._break()

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            self._emit(data)

    def result(self) -> str:
        self.breaks.append(self.length)
        return "".join(self.parts)


def _is_abbreviation(block: str, punct_pos: int) -> bool:
    """True when the full stop at ``punct_pos`` ends an abbreviation or initial."""
    m = re.search(r"([\w.]+)$", block[:punct_pos])
    if not m:
        return False
    word = m.group(1).lower().rstrip(".")
    if word in _ABBREVIATIONS:
        return True
    # Single initials ("J. R. R. Tolkien") and dotted acronyms ("U.S.").
    return len(word) == 1 and word.isalpha() or bool(re.fullmatch(r"(\w\.)+\w", word))


def _split_sentences(block: str) -> list[tuple[int, int]]:
    """Return (start, end) spans of sentences within one block's text."""
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _BOUNDARY.finditer(block):
        punct = m.start()
        if block[punct] == "." and _is_abbreviation(block, punct):
            continue
        end = m.start(1)
        spans.append((start, end))
        start = m.end(1)
    spans.append((start, len(block)))
    out: list[tuple[int, int]] = []
    for s, e in spans:
        out.extend(_split_long(block, s, e))
    return out


def _split_long(block: str, s: int, e: int) -> list[tuple[int, int]]:
    if e - s <= MAX_UTTERANCE_CHARS:
        return [(s, e)]
    # Prefer a clause break nearest the middle; fall back to a space.
    mid = s + (e - s) // 2
    best = None
    for m in _CLAUSE.finditer(block, s + 40, e - 40):
        if best is None or abs(m.end() - mid) < abs(best[1] - mid):
            best = (m.start() + 1, m.end())
    if best is None:
        sp = block.rfind(" ", s, mid + 1)
        if sp <= s:
            sp = block.find(" ", mid, e)
        if sp <= s or sp < 0:
            return [(s, e)]
        best = (sp, sp + 1)
    return _split_long(block, s, best[0]) + _split_long(block, best[1], e)


def _strip_span(text: str, s: int, e: int) -> tuple[int, int]:
    while s < e and text[s].isspace():
        s += 1
    while e > s and text[e - 1].isspace():
        e -= 1
    return s, e


def _literal_ordinal(text: str, start: int, end: int) -> tuple[str, int]:
    """Prefix (within the block) and occurrence index of prefix+match in text."""
    block_start = text.rfind("\n", 0, start) + 1
    prefix = text[max(block_start, start - _PREFIX_LEN):start]
    locator = prefix + text[start:end]
    lit_start = start - len(prefix)
    ordinal, i = 0, text.find(locator)
    while 0 <= i < lit_start:
        ordinal += 1
        i = text.find(locator, i + 1)
    return prefix, ordinal


def plan_text(markup: bytes, spine_index: int = 0) -> list[Utterance]:
    """Plan utterances for one XHTML document's bytes."""
    parser = _NarrationExtractor()
    try:
        parser.feed(markup.decode("utf-8", errors="replace"))
        parser.close()
    except Exception:  # noqa: BLE001 - malformed markup shouldn't stop narration
        pass
    text = parser.result()
    silent = parser.silent
    headings = parser.heading_ranges
    breaks = sorted(set(parser.breaks))

    # Splitting and word-finding run over a copy with unspoken markers blanked
    # out, so "left.<sup>3</sup> The" still ends a sentence and "3" never
    # becomes a word; the raw text keeps every character for locating.
    chars = list(text)
    for a, b in silent:
        for k in range(a, min(b, len(chars))):
            if chars[k] != "\n":
                chars[k] = " "
    masked = "".join(chars)

    utterances: list[Utterance] = []
    for b0, b1 in zip(breaks, breaks[1:]):
        block = masked[b0:b1]
        if not _HAS_WORD.search(block):
            continue
        kept = []
        for s, e in _split_sentences(block):
            s, e = _strip_span(block, s, e)
            if e > s:
                kept.append((b0 + s, b0 + e))
        for n, (s, e) in enumerate(kept):
            raw = text[s:e]
            words: list[tuple[int, int]] = []
            spoken: list[str] = []
            pending = ""
            for m in re.finditer(r"\S+", masked[s:e]):
                token = m.group()
                if not _HAS_WORD.search(token):
                    # Punctuation-only token ("—", "…"): spoken, not highlighted.
                    if words:
                        spoken[-1] += " " + token
                    else:
                        pending += token + " "
                    continue
                words.append((m.start(), m.end()))
                spoken.append(pending + token)
                pending = ""
            speech = " ".join(spoken).strip()
            if not _HAS_WORD.search(speech):
                continue
            prefix, ordinal = _literal_ordinal(text, s, e)
            utterances.append(
                Utterance(
                    index=len(utterances),
                    spine_index=spine_index,
                    text=raw,
                    speech=speech,
                    prefix=prefix,
                    locator_ordinal=ordinal,
                    words=tuple(words),
                    heading=any(a <= s < b for a, b in headings),
                    block_end=n == len(kept) - 1,
                )
            )
    return utterances


def plan_section(book: "Book", spine_index: int) -> list[Utterance]:
    """Plan utterances for the spine document at ``spine_index``."""
    item = book.spine[spine_index]
    if not any(item.media_type.startswith(m) for m in _TEXT_MEDIA):
        return []
    resource = book.read_resource(item.key)
    return plan_text(resource.data, spine_index)


def start_index_for_progress(utterances: list[Utterance], progress: float) -> int:
    """Approximate the utterance at a scroll fraction (by character weight)."""
    if not utterances or progress <= 0.02:
        return 0
    total = sum(len(u.text) for u in utterances) or 1
    target = max(0.0, min(1.0, progress)) * total
    acc = 0
    for u in utterances:
        acc += len(u.text)
        if acc >= target:
            return u.index
    return utterances[-1].index


def word_marks(
    utterance: Utterance,
    duration: float,
    timed: list[dict] | None = None,
) -> list[dict]:
    """Time each word of ``utterance`` for highlighting.

    ``timed`` is the voice's own word timing (``[{"word","start","end"}]``).
    When the voice spoke the same number of words as the page shows, times map
    one to one. When its text normaliser changed the count ("$5" → "five
    dollars"), or no timings exist, words are spread over the spoken span in
    proportion to their length — close enough to follow along.
    """
    spans = list(utterance.words)
    if not spans:
        return []
    if timed:
        clean = [
            w for w in timed
            if isinstance(w, dict) and _num(w.get("start")) is not None and _num(w.get("end")) is not None
        ]
        if len(clean) == len(spans):
            return [
                {"t": round(_num(w["start"]), 3), "e": round(_num(w["end"]), 3), "s": a, "x": b}
                for w, (a, b) in zip(clean, spans)
            ]
        if clean:
            t0, t1 = _num(clean[0]["start"]), _num(clean[-1]["end"])
            return _proportional(spans, t0, max(t0, t1))
    lead = min(0.1, duration * 0.05)
    return _proportional(spans, lead, max(lead, duration - lead))


def _proportional(spans: list[tuple[int, int]], t0: float, t1: float) -> list[dict]:
    weights = [max(1, b - a) + 2 for a, b in spans]
    total = float(sum(weights))
    out, t = [], t0
    for (a, b), w in zip(spans, weights):
        dt = (t1 - t0) * w / total
        out.append({"t": round(t, 3), "e": round(t + dt, 3), "s": a, "x": b})
        t += dt
    return out


def _num(v) -> float | None:  # noqa: ANN001
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None
