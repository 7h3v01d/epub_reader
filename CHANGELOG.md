<!--
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
-->

# Changelog

## 0.11.1 — 2026-12-08

### Changed — CONNECT
- Snippets now follow one clear set: **MCP URL**, **MCP app config (HTTP)**,
  **MCP app config (stdio)**, Local Ollama chat, Your own Python, curl
  handshake — each with a note saying when to use it. (The desktop tabs used
  to shorten both JSON configs to "Any MCP client".)
- The stdio config is generated for this machine: your Python,
  `-m epubreader.mcp stdio`, and `PYTHONPATH` when running from the project
  folder. `python -m epubreader.mcp` now works.
- `epubreader-mcp connect [url|json|stdio|ollama|python|curl]` prints one
  snippet; `--hide-token` masks the LAN token.
- LAN token masked on screen until *Show token*; *Copy* copies the real one.
- Web reader: new **AI** sidebar tab with the CONNECT panel and server status
  (`GET /api/connect`).

## 0.11.0 — 2026-12-08

### Added — narration through the Voice Appliance
- `narration/` engine package (stdlib only): sentence planner with literal
  locators, Voice Appliance client (`/tts`, `/tts/timed`, `/voices`, `/health`,
  API key, circuit breaker), and a `Narrator` with prefetch and auto-advance.
- Desktop: ▶ Read aloud / ■ on the toolbar, *Read aloud* menu (F5, Shift+F5,
  Ctrl+←/→), Narration settings dialog with Load voices and Test voice.
  QtMultimedia playback from memory; sentence + word highlight via the CSS
  Custom Highlight API in the application world (book scripts stay off).
- Web: ▶ Read aloud / ■, a Voice tab (voice, speed, auto-advance, word
  highlight, sentence skip), `/api/narration*` routes. The browser plays the
  audio; the server proxies the appliance.
- Shared `narration/highlight.js` used by both frontends.

### Added — audiobook export
- MP3 (tagged, per chapter), M4B (one file with chapters) and WAV, with
  sentence/paragraph/heading pauses, resumable `manifest.json`, `.part` files,
  cancel. Desktop dialog, `epubreader-narrate export`, and the
  `export_audiobook` MCP tool.

### Added — MCP server
- Streamable HTTP on port 8786 while the desktop or web reader is open; stdio
  with a bridge to the running reader; headless `epubreader-mcp serve`.
- 15 tools (lite profile: 6), an `epubreader://help` resource, 3 prompts,
  tool titles and read-only/destructive annotations.
- LLM ACCESS: kill switch, per-capability switches (driving, bookmarks,
  narration and export off by default), library folder scope (symlink-safe),
  per-read character cap; fails closed on a broken `access.json`.
- Hash-chained audit log, client list, per-connection rate limit, Host/Origin
  checks, bearer token in LAN mode.
- `epubreader-mcp doctor | connect | chat | access | tools | clients | log |
  token | config`; desktop LLM ACCESS and CONNECT dialogs.
- `mcp/rawclient.py`: a dependency-light MCP client for your own programs.
- Works with the `mcp` SDK 2.x and 1.x.

### Changed
- `config.json` (voice, narration, export, MCP, Ollama) beside `state.json`;
  `EPUBREADER_HOME` and other env overrides.
- `setup_venv.bat` installs the desktop requirements too and does an editable
  install, so `epubreader-mcp` / `epubreader-narrate` exist in `.venv\Scripts`.
  New `mcp.bat` and `narrate.bat`.
- Web shell reloads the page only when the section actually changes (a new
  revision), so polling and narration never blank it.
- Qt theme: styled checkboxes, radio buttons, inputs, progress bars, tabs,
  tables and menus.
- `ReaderSession.store` exposes the shared progress store.
