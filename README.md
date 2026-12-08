<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
-->

# epubreader

A modular EPUB reading engine with a replaceable UI. The engine parses and
serves EPUB content and knows nothing about any toolkit; a thin frontend layer
adapts it to a concrete UI. **Three frontends ship on the same engine** — a PyQt6 +
QtWebEngine desktop reader, a FastAPI + vanilla-JS web reader, and a terminal reader — which is the
proof that the seam works: a CLI or any other UI drops in the same way.

- **Author:** Leon Priest (<github.com/7h3v01d>)
- **License:** Apache-2.0
- **Target:** Python 3.11.5 on Windows (pure-stdlib engine runs anywhere)

---

## Why it is built this way

The whole point of the layout is that **the UI is a plug, not the machine.** The
engine, the reading session, and the shared rendering transforms are all
Qt-free, standard-library-only Python. The Qt window is one implementation of a
small contract. Replace it and everything below is reused verbatim.

```
epubreader/
  core/        UI-agnostic engine  — parse, validate, serve resources   (stdlib only)
  session/     stateful reading session + JSON progress persistence      (stdlib only)
  render.py    shared theme / stylesheet injection (any frontend reuses) (stdlib only)
  frontend/    ReaderFrontend — the abstract contract (the replaceable seam)
  frontends/
    qt/        the PyQt6 + QtWebEngine desktop reader
    web/       the FastAPI + vanilla-JS web reader
    cli/       the terminal reader (pure standard library)
  narration/   read-aloud via the Voice Appliance + audiobook export      (stdlib only)
  mcp/         MCP server for AI clients: tools, LLM ACCESS, audit, CLI
```

Each layer imports only downward. `core` has **zero** Qt imports; importing the
package does not import PyQt6 at all (the Qt frontend is loaded lazily).

### Features live in the engine, not the UI

Reader features are built once, in the engine or session, so every frontend
inherits them:

- **Full-text search** (`core/search.py`) — `search_book()` walks the spine,
  extracts visible text (script/style/`<title>` excluded), and returns
  `SearchHit`s carrying a spine locator, a section title, a context snippet, and
  an engine-owned **literal locator** for the match: the exact matched text, the
  run of text before it within its block, and that literal's occurrence index.
  A frontend highlights by finding that literal (a plain substring search, no
  regex, no case-folding, no `\b`) at the given occurrence — so engine and
  frontend can never disagree on which occurrence is meant, even across Unicode
  word-boundary or case-folding differences between Python and a browser. The
  session exposes `search()` and `go_to_search_hit()`; the latter navigates and
  carries the one-shot locator on the emitted section. `find_literal()` is the
  reference implementation each frontend mirrors (and the CLI, reusing the same
  extractor, matches it exactly).
- **Bookmarks** (`core/locators.py` + the store) — `Bookmark` wraps a `Locator`
  with a label and timestamp, persisted per book through the same
  `ProgressStore` that holds reading position, so they survive restarts and any
  frontend restores them identically. The session offers
  `add_bookmark()`/`remove_bookmark()`/`bookmarks()`/`go_to_bookmark()`.

A web or CLI frontend gets search and bookmarks for free — it only renders the
results and calls the same session methods the Qt window does.

### The modular hinge

The session emits a **transport-neutral** `RenderedSection` that carries
`section.key` — the resource's path *inside the EPUB archive* — never a URL.
Each frontend maps that key to its own transport:

| Frontend | maps `key` → |
|----------|--------------|
| Qt       | `epub://book/<key>` (custom URL scheme handler) |
| Web      | `/resource/<key>` (an HTTP route) |
| CLI      | direct bytes from `session.book.read_resource(key)` |

That single indirection is what keeps the engine unaware of the UI.

---

## Narration — read-aloud through the Voice Appliance

Both the desktop and the web reader can read the book aloud through your
**Voice Appliance** (default `http://192.168.0.163:8050`, Kokoro). The engine
does the work once, in `narration/`; each frontend is only the speaker.

- **Sentence planning** (`narration/text.py`) splits a section into sentences
  (abbreviations, initials and quotes handled; long sentences split at a clause)
  and gives each one the same **literal locator** search hits use, so the page
  highlights exactly the sentence being read. Footnote markers
  (`<sup>3</sup>`, `epub:type="noteref"`) stay on the page but aren't spoken.
- **Gateway contract** (`narration/client.py`) — `POST /tts?engine=kokoro` with
  `{text, voice, speed, locale: en-AU, mode: narration}`, the same as DollyAI and
  InkHeart, so the appliance's number/date normaliser and pronunciation
  dictionary apply. `X-API-Key` is sent when you set one.
- **Word-by-word highlight** — `POST /tts/timed` returns word timings when the
  appliance offers it; otherwise the client remembers that, uses `/tts`, and
  words are timed in proportion to the audio. If the normaliser changed the word
  count ("$5" → "five dollars"), the same proportional timing is used.
- **Prefetch + auto-advance** (`narration/narrator.py`) — audio for the next few
  sentences is fetched while one plays, across the page turn into the next
  section. Turning the page yourself (TOC, search, Prev/Next) moves narration
  with you; a theme change doesn't restart it; opening another book stops it.
- **When the rig is off** — a circuit breaker stops every sentence waiting on a
  connect timeout; narration stops with a clear message. A sentence the voice
  refuses is skipped, not fatal.

**Desktop:** `▶ Read aloud` on the toolbar (F5 play/pause, Shift+F5 stop,
Ctrl+←/→ sentence). *Read aloud → Narration settings…* sets the address, key,
engine, voice (Load voices / Test voice), speed, auto-advance and word highlight.
Playback is QtMultimedia, from memory.

**Web:** `▶ Read aloud` in the toolbar (space to play/pause) and a **Voice** tab
in the sidebar. The browser plays the audio; the server proxies the appliance,
so its key never reaches the page. The first ▶ click unlocks audio in that tab.

### Audiobook export

*Read aloud → Export audiobook…* (desktop), `narrate.bat export book.epub`, or
the `export_audiobook` MCP tool render sections to:

| Format | Output |
|--------|--------|
| `mp3`  | a tagged file per chapter (title, album, artist, track) + `playlist.m3u` |
| `m4b`  | one audiobook file with a chapter per section |
| `wav`  | a file per chapter (no ffmpeg needed) |

Sentences get short gaps, paragraphs and headings longer ones. A
`manifest.json` records finished chapters (and the voice/speed used), so running
the same export again skips them; files are written as `.part` and renamed when
complete, so a cancel never leaves a half-file. MP3/M4B need `ffmpeg` on PATH
(or `export.ffmpeg` in `config.json`).

```bat
narrate.bat voices
narrate.bat say "Testing the narrator" -o test.wav
narrate.bat export "C:\Books\book.epub" --format m4b --voice am_liam --sections 1,2,3
```

---

## MCP server — the reader as tools for your AI programs

While the desktop or web reader is open it serves MCP at
**`http://127.0.0.1:8786/mcp`** (streamable HTTP), in the same style as
RADIO//MCP, Isobar, Docket and jukebox-mcp. DollyAI, Companion or any MCP client
can read and search your books, see where you are, and — if you allow it — turn
pages, manage bookmarks, start narration and export audiobooks.

| Tool | Needs | What it does |
|------|-------|--------------|
| `reader_info` | — | the reader, open book, and the user's limits. Call first. |
| `where_am_i` | read | book, section, progress, narration state |
| `list_library` | library | books in your allowed folders, with ids |
| `book_details` | read | title, authors, numbered sections |
| `read_section` | read | section text in pages (`next_offset`) |
| `search_book` | search | hits with section numbers and snippets |
| `list_bookmarks` | bookmarks | your bookmarks |
| `add_bookmark` / `remove_bookmark` | annotate | change bookmarks |
| `open_book` | navigate | open a library book in the reader |
| `go_to` | navigate | section, next/prev, bookmark, or search hit (highlighted) |
| `narrate` | narrate | start / pause / resume / stop / skip; voice and speed |
| `list_voices` | narrate | the appliance's voices |
| `export_audiobook` / `export_status` | export | background audiobook export to your export folder |

Plus an `epubreader://help` resource and `summarise_section`, `read_to_me` and
`quiz_me` prompts. The **lite profile** (6 tools: `reader_info`, `where_am_i`,
`read_section`, `search_book`, `go_to`, `narrate`) suits small local models.

### LLM ACCESS (deny-first)

*AI → LLM ACCESS…* in the desktop reader, or `mcp.bat access`:

- a **kill switch**, and a switch per capability. Reading, searching, browsing
  the library and seeing bookmarks are on by default; **driving the reader,
  editing bookmarks, narration and export are off** until you turn them on;
- **library folders** — models can list and open books only inside these
  (symlinks resolved, so a link can't lead outside). With none, only the book
  you have open is available;
- a cap on characters per read.

Changes apply immediately, even to a stdio server in another process. There's
no MCP tool that changes access. A refused call tells the model what's switched
off and not to retry. A broken `access.json` turns everything **off** (and says
so); it is never silently replaced with defaults.

Every call is recorded in a hash-chained audit log (`mcp.bat log --verify`) and
the CLIENTS / ACTIVITY tabs show each app by name ("DollyAI 3.1 via http").
Calls are rate-limited per connection (120/min by default).

### Connecting

*AI → CONNECT…* in the desktop reader, the **AI** tab in the web reader, and
`mcp.bat connect [target]` all show the same six snippets, each with a note
saying when to use it:

| Target | Title | Use it for |
|--------|-------|------------|
| `url` | MCP URL | apps that ask for a server URL — `http://127.0.0.1:8786/mcp` |
| `json` | MCP app config (HTTP) | `mcpServers` JSON pointing at that URL (the reader must be open, or `mcp.bat serve`) |
| `stdio` | MCP app config (stdio) | `mcpServers` JSON for apps that launch the server themselves |
| `ollama` | Local Ollama chat | `epubreader-mcp chat` on your rig |
| `python` | Your own Python | DollyAI, Companion, … via `rawclient.py` (httpx only) |
| `curl` | curl handshake | checking the endpoint by hand |

```json
{ "mcpServers": { "epubreader": { "url": "http://127.0.0.1:8786/mcp" } } }
```

```json
{ "mcpServers": { "epubreader": {
    "command": "G:/Projects/epub-reader/.venv/Scripts/python.exe",
    "args": ["-m", "epubreader.mcp", "stdio"],
    "env": { "PYTHONPATH": "G:/Projects/epub-reader/src" } } } }
```

The stdio snippet is generated for your machine (your Python, your folder).
With stdio, if a reader is already open the server bridges to it, so everyone
shares one reader, narrator and audit log; otherwise it starts a headless one.
In LAN mode the token is masked on screen until you press *Show token*; *Copy*
always copies the real one.

```python
from epubreader.mcp.rawclient import McpHttpClient   # httpx only; copy it anywhere

with McpHttpClient("http://127.0.0.1:8786/mcp", name="DollyAI") as reader:
    print(reader.call("where_am_i"))
    reader.call("narrate", {"action": "start"})
```

- **Headless** — `mcp.bat serve [book.epub]` serves MCP with no window (reading,
  search and export work; narration needs a reader window to play audio).
- **LAN** — tick *LAN access* in CONNECT (or `"lan": true` in `config.json`). The
  server then listens on all interfaces and requires a bearer token
  (`mcp.bat token`). Host and Origin headers are checked on every request.

```bat
mcp.bat doctor      :: install, server, MCP handshake, Voice Appliance, Ollama, audit chain
mcp.bat chat        :: chat with your books through Ollama on your rig (qwen3:8b)
mcp.bat access narrate on
mcp.bat access folders add "D:\Books"
mcp.bat connect stdio   :: one snippet: url | json | stdio | ollama | python | curl
mcp.bat tools | clients | log | token | config
```

### config.json

Beside `state.json` (`%APPDATA%\epubreader\`). Edited from the reader's dialogs
or by hand; bad values fall back to defaults.

```json
{
  "voice":     {"url": "http://192.168.0.163:8050", "api_key": "", "engine": "kokoro",
                "voice": "af_heart", "speed": 1.0, "locale": "en-AU", "mode": "narration"},
  "narration": {"auto_advance": true, "word_highlight": true, "prefetch": 3},
  "export":    {"out_dir": "~/Music/Audiobooks", "format": "mp3", "ffmpeg": ""},
  "mcp":       {"host": "127.0.0.1", "port": 8786, "lan": false, "profile": "full",
                "rate_limit": 120, "autostart": true},
  "ollama":    {"url": "http://192.168.0.163:11434", "model": "qwen3:8b"}
}
```

Environment overrides: `EPUBREADER_VOICE_URL`, `EPUBREADER_VOICE_KEY`,
`EPUBREADER_VOICE`, `EPUBREADER_MCP_PORT`, `EPUBREADER_OLLAMA_URL`,
`EPUBREADER_OLLAMA_MODEL`, `EPUBREADER_HOME`.

---

## Installing

The project is a proper package (`pyproject.toml`, `src/` layout). The engine and
terminal reader have no third-party dependencies; the GUI and web frontends pull
their toolkits in as extras:

```bash
pip install .            # engine + terminal reader (epubreader-cli), no deps
pip install .[qt]        # + PyQt6 desktop reader (epubreader)
pip install .[web]       # + FastAPI web reader (epubreader-web)
pip install .[mcp]       # MCP server only (epubreader-mcp); qt and web include it
pip install .[dev]       # + test tooling
```

Installing provides console entry points (`epubreader-cli`, `epubreader-web`, and
the `epubreader` GUI), so the `PYTHONPATH=src` form below is only needed when
running from a checkout without installing.

## Running it (Windows)

**Desktop (PyQt6):**

```bat
setup_venv.bat        :: creates .venv, installs both frontends' deps + pytest
run.bat               :: launches the desktop reader
run.bat "C:\path\to\book.epub"   :: launch and open a book straight away
```

**Web (FastAPI):**

```bat
run_web.bat                       :: serves at http://127.0.0.1:8000
run_web.bat "C:\path\to\book.epub"
```

In the web reader you can also open a book from the browser — click **Open** to
pick an `.epub`, or drag one anywhere onto the window. The file is uploaded to
the local server, written to a private temp file, and opened through the same
engine; the previous upload's temp file is cleaned up automatically.

**Terminal (pure standard library, no dependencies):**

```bat
run_cli.bat "C:\path\to\book.epub"
```

```bash
export PYTHONPATH=src
python -m epubreader.frontends.cli.app book.epub [--width N] [--no-color]
```

The terminal reader takes commands (`n`/`p` to turn sections, `t` for contents,
`/text` to search, `j <n>` to jump to a hit, `b` to bookmark, `h` for help). It
reuses the engine's own text extractor, so its search matching is identical to
the engine's. All three readers share one state file, so a book's position and
bookmarks follow you between the desktop, web, and terminal.

From any shell, without the .bat helpers:

```bash
export PYTHONPATH=src                          # set PYTHONPATH=src  on Windows
python main.py [book.epub]                      # desktop
python -m epubreader.frontends.web.app [book.epub] [--host H --port P]   # web
```

Reading position and bookmarks live in one JSON state file, so a book bookmarked
in the desktop reader shows the same bookmarks in the web reader.

## Running the tests

```bash
python -m pytest      # pyproject sets pythonpath = src, so no PYTHONPATH needed
```

The engine, session, frontend contract, the web routes, and the terminal reader
are covered by a fast, headless suite (227 tests; the web tests use FastAPI's
`TestClient` and the CLI's command handler is a pure function, so neither needs a
browser or a terminal). The Qt window is exercised by hand — it needs a display
and the QtWebEngine binaries — so it is intentionally left out of the suite. The
web tests skip themselves automatically if FastAPI isn't installed.

Narration, export and MCP tests run against a stand-in Voice Appliance
(`tests/fake_appliance.py`, same `/tts`, `/tts/timed`, `/voices`, `/health`
contract) and a real MCP server over HTTP and stdio, with both the official SDK
client and the bundled `rawclient`. The suite passes on the `mcp` SDK 2.x and 1.x.

---

## The web frontend, as the worked example

`frontends/web/` is the reference for adding any HTTP UI, and shows the seam is
real rather than aspirational:

1. `WebFrontend` subclasses `ReaderFrontend` — the **same** contract the Qt
   window implements. Its `display_*` callbacks record the latest state into a
   view-model; the HTTP routes serialise that on demand. (Push contract meets
   pull transport: a request that calls `session.next_section()` triggers
   `display_section` synchronously, and the same response returns the result.)
2. `GET /resource/<key>` is the `key → transport` mapping: it serves
   `session.book.read_resource(key)` through `render.inject_stylesheet(...)` for
   HTML, so relative links inside the book resolve correctly because the URL
   path mirrors the archive path exactly.
3. Navigation, search, and bookmark endpoints just call the corresponding
   session methods. No parsing, position tracking, or persistence is
   reimplemented — those are the engine's job, shared across every frontend.

A `find`-based search highlight and scroll-driven progress reporting are wired
through the same one-shot `highlight` field and `report_progress` the Qt view
uses. To add a CLI next, the pattern is identical: implement the five methods,
map `key` to direct bytes.

### The contract

```python
class ReaderFrontend:
    def display_section(self, section: RenderedSection) -> None: ...
    def display_toc(self, toc: tuple[NavPoint, ...]) -> None: ...
    def display_metadata(self, metadata: Metadata) -> None: ...
    def report_error(self, message: str) -> None: ...
    def run(self) -> int: ...
```

Two callback channels are kept deliberately separate:

- **`on_book_opened`** fires once per book → rebuild metadata and the TOC.
- **`on_section`** fires on every page turn *and* on settings changes → render
  only the section.

Keeping them apart means a theme change or a page turn never clears and rebuilds
the TOC tree underneath a user who has expanded or selected a node.

---

## Security posture (deny-first)

- **One choke point.** Every byte a frontend serves comes through
  `Book.read_resource(key)`, which only returns entries whose canonicalised key
  is present in the archive's own namelist. Path-traversal keys never resolve.
- **Sandboxed Qt renderer.** The reader runs an off-the-record QtWebEngine
  profile (no disk cache) behind:
  - a custom `epub://` scheme handler (the *only* way content loads);
  - a request interceptor with a fixed allow-list (`epub`, `data`, `blob`,
    `about`, `qrc`, `chrome`) that blocks everything else — no network, no
    `file://`;
  - a hardened page with JavaScript **off by default** (opt-in per book via the
    toolbar), and remote content, local file access, plugins, and screen capture
    all disabled.
- **Sandboxed web renderer.** Book content is served into a `sandbox`ed
  `<iframe>` (`allow-same-origin` so the shell can read scroll position and run
  `find`), and every `/resource` response carries a strict Content-Security-Policy
  (`default-src 'none'`; same-origin images/CSS/fonts and `data:` only). Because
  the iframe shares an origin with the reader shell, the web frontend **never**
  runs book JavaScript (`script-src 'none'`, no `allow-scripts`) — otherwise a
  book script could reach the parent document and the control-plane API. The
  `allow_scripts` setting affects only the desktop renderer, which is an
  isolated, network-blocked native profile with no parent to escape to.
- **Fail-closed script permission.** Opening any book resets scripts off, so a
  trusted book's opt-in can never be inherited by an unrelated (hostile) one.
- **Local control plane has a trust boundary.** The web server issues a
  per-launch capability token that the shell must present on every `/api/`
  request, validates the `Host` header (anti-DNS-rebinding), and rejects
  cross-origin state-changing requests — these stay enforced for a remote bind
  too. A non-loopback bind is refused unless `--allow-remote` is passed, and even
  then is treated as convenience rather than authentication (the token is
  embedded in the served page). The HTTP surface has no server-side file-open
  route; the browser only uploads book bytes.
- **Hostile-archive budgets.** Before the zip is parsed, the archive's file size
  and its central directory are bounded and the directory's entries are counted
  by walking it directly (the EOCD's declared count is never trusted), so a lying
  header can't force a `ZipInfo` allocation per member. Members are then bounded
  for count, per-member and total uncompressed size, and compression ratio; every
  resource read is streamed under a size cap. Uploads stream straight to disk
  under a size cap, cleaned up in a `finally`. A book with no readable spine
  document is rejected at open rather than failing later at render time.
- **Content-addressed, fixed-size identity.** A book's storage id is
  `epub:` + SHA-256 over the archive's bytes (mixing in the normalized
  identifier) — always ~69 chars. The publisher-controlled `dc:identifier` is
  never used as a storage key directly, so a hostile multi-megabyte identifier
  can't bloat the state file; and scroll-driven progress writes are throttled
  (with a flush on navigation, bookmark, and close) so persistence isn't rewritten
  on every scroll event.
- **Remote bind stays pinned.** For a wildcard bind (`0.0.0.0`) the machine's
  real interface addresses are resolved and accepted as `Host`, so a LAN client
  using the actual IP works while arbitrary Host values are still refused.
- **Untrusted persistence.** The state file is treated as untrusted input at
  every level: a corrupt or wrong-typed document is quarantined, and individual
  fields (a hostile `spine_index`, a non-string `theme`) are coerced rather than
  crashing startup. Bookmark writes are atomic per-bookmark under a cross-process
  lock, so a desktop and a web reader adding bookmarks concurrently keep both.
- **No script-based progress.** Reading position is read from scroll geometry —
  the view's own in Qt, the iframe's in the browser — so progress tracking never
  requires running book scripts.

The default stance is closed throughout.

---

## Layout notes

- `src/` layout; every source file carries an SPDX Apache-2.0 header.
- Persistence is JSON (progress + settings + bookmarks) written via a locked,
  atomic read-modify-write, shared safely across frontends.
- The engine has no third-party dependencies. The desktop frontend needs
  `requirements.txt` (PyQt6); the web frontend needs `requirements-web.txt`
  (FastAPI + uvicorn). Neither is required to use the other.
