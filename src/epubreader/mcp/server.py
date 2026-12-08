# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""The MCP server: tools registered with the SDK behind the governance layer.

Every call goes through :meth:`Governor.call`, which, in order:

1. identifies the client ("DollyAI 3.1 via http") from the MCP handshake;
2. applies the per-connection rate limit;
3. checks the kill switch and the tool's capability in LLM ACCESS;
4. runs the tool off the event loop (it may wait on the Qt GUI thread);
5. writes one hash-chained audit entry, and updates the client list.

Refusals tell the model what is switched off and not to retry.

Transports:

* **HTTP** — ``http://127.0.0.1:8786/mcp`` (streamable HTTP). Started by the
  desktop and web readers, or headless with ``epubreader-mcp serve``. Host and
  Origin headers are checked on every request; in LAN mode a bearer token is
  required too.
* **stdio** — ``epubreader-mcp stdio``. If a reader is already serving HTTP,
  stdio is bridged to it (one reader, one narrator, one audit log); otherwise a
  headless reader is started in-process.

Works with the ``mcp`` SDK 2.x (``MCPServer``) and 1.x (``FastMCP``).
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Callable, Optional

import anyio

try:  # mcp >= 2
    from mcp.server.mcpserver import Context, MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError as _SdkToolError

    SDK_MAJOR = 2
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Context, FastMCP as _Server  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError as _SdkToolError  # type: ignore[no-redef]

    SDK_MAJOR = 1

from mcp.types import ToolAnnotations

from .. import __version__
from ..config import AppConfig, app_dir, load_config
from .access import AccessStore, Refused
from .audit import AuditLog, ClientRegistry, RateLimiter
from .host import ReaderHost
from .tools import HELP_TEXT, LITE_TOOLS, TOOL_CAPS, ReaderTools, ToolError

APP_ID = "epubreader-mcp"
BRIDGE_HEADER = "x-epubreader-bridge"

INSTRUCTIONS = (
    "Tools for the user's EPUB reader: read and search their books, see where they are, "
    "and — only if the user allows it — turn pages, manage bookmarks, read aloud through "
    "their Voice Appliance, and export audiobooks. Call reader_info first: it lists what "
    "the user has switched on. If a tool is refused, do not retry; tell the user which "
    "switch to turn on in the reader's LLM ACCESS panel."
)

_TITLES = {
    "reader_info": "Reader info and your limits",
    "where_am_i": "Current book and position",
    "list_library": "List library books",
    "book_details": "Book details and sections",
    "read_section": "Read section text",
    "search_book": "Search a book",
    "list_bookmarks": "List bookmarks",
    "add_bookmark": "Add a bookmark",
    "remove_bookmark": "Remove a bookmark",
    "open_book": "Open a book in the reader",
    "go_to": "Turn to a section, bookmark or search hit",
    "narrate": "Read aloud (start/pause/stop)",
    "list_voices": "List narration voices",
    "export_audiobook": "Export an audiobook",
    "export_status": "Audiobook export progress",
}
_READ_ONLY = {"reader_info", "where_am_i", "list_library", "book_details", "read_section", "search_book",
              "list_bookmarks", "list_voices", "export_status"}
_DESTRUCTIVE = {"remove_bookmark"}


class Governor:
    """Identity, rate limits, access checks and audit around every tool call."""

    def __init__(self, tools: ReaderTools, audit: AuditLog, clients: ClientRegistry, limiter: RateLimiter,
                 on_activity: Callable[[dict], None] | None = None) -> None:
        self.tools = tools
        self.audit = audit
        self.clients = clients
        self.limiter = limiter
        self.on_activity = on_activity

    @staticmethod
    def identify(ctx: Optional[Context]) -> tuple[str, Any]:
        """(label, connection key). The key is the connection, not the name."""
        if ctx is None:
            return "local", "local"
        name, version, transport = "unknown client", "", "stdio"
        try:
            session = ctx.session
            params = getattr(session, "client_params", None)
            info = getattr(params, "clientInfo", None) or getattr(params, "client_info", None)
            if info is not None:
                name = str(getattr(info, "title", None) or getattr(info, "name", "") or name)[:60]
                version = str(getattr(info, "version", "") or "")[:20]
            # mcp 2.x builds a ServerSession per request; its connection is the
            # stable thing. (1.x: the session itself is per connection.)
            key: Any = id(getattr(session, "_connection", None) or session)
        except Exception:  # noqa: BLE001
            key = "unknown"
        headers = None
        try:
            req = ctx.request_context.request
            headers = getattr(req, "headers", None)
        except Exception:  # noqa: BLE001
            headers = None
        if headers is not None:
            transport = "stdio→http" if headers.get(BRIDGE_HEADER) else "http"
            # The server-issued MCP session id identifies the connection over
            # HTTP; a client can't choose it, so renaming itself resets nothing.
            sid = headers.get("mcp-session-id")
            if sid:
                key = ("http", sid)
        label = f"{name} {version}".strip() + f" via {transport}"
        return label, key

    async def call(self, ctx: Optional[Context], name: str, fn: Callable[[], Any], args: dict) -> Any:
        label, key = self.identify(ctx)
        if not self.limiter.allow(key):
            self._log(label, name, "refused", args, "rate limit")
            raise _SdkToolError(
                f"Refused: too many calls (limit {self.limiter.per_minute} per minute). "
                "Wait a minute before trying again."
            )
        try:
            self.tools.require(TOOL_CAPS[name])
            result = await anyio.to_thread.run_sync(fn)
        except Refused as exc:
            self._log(label, name, "refused", args, exc.capability)
            raise _SdkToolError(str(exc)) from None
        except ToolError as exc:
            self._log(label, name, "error", args, str(exc))
            raise _SdkToolError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001
            self._log(label, name, "error", args, f"{type(exc).__name__}: {exc}")
            raise _SdkToolError(f"{name} failed: {exc}") from None
        self._log(label, name, "ok", args, "")
        return result

    def _log(self, label: str, tool: str, outcome: str, args: dict, detail: str) -> None:
        entry = self.audit.record(client=label, tool=tool, outcome=outcome, args=args, detail=detail)
        transport = label.rsplit(" via ", 1)[-1]
        self.clients.touch(label, transport=transport, refused=outcome == "refused")
        if self.on_activity:
            try:
                self.on_activity(entry)
            except Exception:  # noqa: BLE001
                pass


def _make_server(**kw) -> _Server:  # noqa: ANN003
    if SDK_MAJOR >= 2:
        return _Server(name="epubreader", instructions=INSTRUCTIONS, version=__version__)
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        return _Server(name="epubreader", instructions=INSTRUCTIONS,
                       transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
                       **kw)
    except TypeError:
        return _Server(name="epubreader", instructions=INSTRUCTIONS, **kw)


def build_server(gov: Governor, profile: str = "full") -> _Server:
    """Register the tools (all, or the lite set) with the SDK."""
    tools = gov.tools
    server = _make_server()
    names = set(LITE_TOOLS) if profile == "lite" else set(TOOL_CAPS)

    def reg(name: str, description: str):  # noqa: ANN202
        def deco(fn):  # noqa: ANN001, ANN202
            if name not in names:
                return fn
            ann = ToolAnnotations(
                title=_TITLES[name],
                readOnlyHint=name in _READ_ONLY,
                destructiveHint=name in _DESTRUCTIVE,
                idempotentHint=name in _READ_ONLY,
                openWorldHint=name in ("narrate", "list_voices", "export_audiobook"),
            )
            return server.tool(name=name, title=_TITLES[name], description=description, annotations=ann)(fn)
        return deco

    @reg("reader_info", "What the reader is, which book is open, and what the user allows you to do. Call first.")
    async def reader_info(ctx: Context) -> dict:
        return await gov.call(ctx, "reader_info", tools.reader_info, {})

    @reg("where_am_i", "The book open in the reader, the current section and progress, and narration state.")
    async def where_am_i(ctx: Context) -> dict:
        return await gov.call(ctx, "where_am_i", tools.where_am_i, {})

    @reg("list_library", "List EPUB books in the user's allowed library folders, with ids for the other tools.")
    async def list_library(ctx: Context, query: str = "", limit: int = 50) -> dict:
        return await gov.call(ctx, "list_library", lambda: tools.list_library(query, limit),
                              {"query": query, "limit": limit})

    @reg("book_details", "Title, authors, description and numbered sections of a book "
                         "(omit book_id for the book open in the reader).")
    async def book_details(ctx: Context, book_id: str = "") -> dict:
        return await gov.call(ctx, "book_details", lambda: tools.book_details(book_id), {"book_id": book_id})

    @reg("read_section", "Plain text of a section (1 = first). Omit section for the reader's current section. "
                         "Long sections come in pages: pass next_offset as offset to continue.")
    async def read_section(ctx: Context, section: Optional[int] = None, book_id: str = "", offset: int = 0,
                           max_chars: Optional[int] = None) -> dict:
        return await gov.call(ctx, "read_section", lambda: tools.read_section(section, book_id, offset, max_chars),
                              {"section": section, "book_id": book_id, "offset": offset})

    @reg("search_book", "Find text in a book. Returns section numbers and snippets.")
    async def search_book(ctx: Context, query: str, book_id: str = "", case_sensitive: bool = False,
                          whole_word: bool = False, limit: int = 20) -> dict:
        return await gov.call(ctx, "search_book",
                              lambda: tools.search_book(query, book_id, case_sensitive, whole_word, limit),
                              {"query": query, "book_id": book_id})

    @reg("list_bookmarks", "The user's bookmarks in a book (omit book_id for the open book).")
    async def list_bookmarks(ctx: Context, book_id: str = "") -> dict:
        return await gov.call(ctx, "list_bookmarks", lambda: tools.list_bookmarks(book_id), {"book_id": book_id})

    @reg("add_bookmark", "Bookmark the reader's current position, with an optional label.")
    async def add_bookmark(ctx: Context, label: str = "") -> dict:
        return await gov.call(ctx, "add_bookmark", lambda: tools.add_bookmark(label), {"label": label})

    @reg("remove_bookmark", "Delete one bookmark from the open book.")
    async def remove_bookmark(ctx: Context, bookmark_id: str) -> dict:
        return await gov.call(ctx, "remove_bookmark", lambda: tools.remove_bookmark(bookmark_id),
                              {"bookmark_id": bookmark_id})

    @reg("open_book", "Open a library book in the reader (resumes where the user left off).")
    async def open_book(ctx: Context, book_id: str) -> dict:
        return await gov.call(ctx, "open_book", lambda: tools.open_book(book_id), {"book_id": book_id})

    @reg("go_to", "Move the reader. Give exactly one of: section (1 = first), direction ('next' or 'prev'), "
                  "bookmark_id, or search (+ hit number) to jump to and highlight a search hit.")
    async def go_to(ctx: Context, section: Optional[int] = None, direction: str = "", bookmark_id: str = "",
                    search: str = "", hit: int = 1) -> dict:
        return await gov.call(ctx, "go_to", lambda: tools.go_to(section, direction, bookmark_id, search, hit),
                              {"section": section, "direction": direction, "bookmark_id": bookmark_id,
                               "search": search, "hit": hit})

    @reg("narrate", "Read the open book aloud through the user's Voice Appliance. action: start, pause, resume, "
                    "stop, skip_forward, skip_back or status. start_from: 'position' (where the user is) or "
                    "'top' of the section. Optional voice and speed (0.5-2.0) change the narration voice.")
    async def narrate(ctx: Context, action: str = "start", start_from: str = "position", voice: str = "",
                      speed: Optional[float] = None) -> dict:
        return await gov.call(ctx, "narrate", lambda: tools.narrate(action, start_from, voice, speed),
                              {"action": action, "start_from": start_from, "voice": voice, "speed": speed})

    @reg("list_voices", "Voices the Voice Appliance offers for narration, and the current one.")
    async def list_voices(ctx: Context) -> dict:
        return await gov.call(ctx, "list_voices", tools.list_voices, {})

    @reg("export_audiobook", "Render a book (or some sections) to audiobook files in the user's export folder. "
                             "format: mp3 (a file per chapter), m4b (one file with chapters) or wav. "
                             "Runs in the background.")
    async def export_audiobook(ctx: Context, book_id: str = "", format: str = "",  # noqa: A002
                               sections: Optional[list[int]] = None) -> dict:
        return await gov.call(ctx, "export_audiobook", lambda: tools.export_audiobook(book_id, format, sections),
                              {"book_id": book_id, "format": format, "sections": sections})

    @reg("export_status", "Progress of audiobook exports; cancel=true with a job_id stops one.")
    async def export_status(ctx: Context, job_id: str = "", cancel: bool = False) -> dict:
        return await gov.call(ctx, "export_status", lambda: tools.export_status(job_id, cancel),
                              {"job_id": job_id, "cancel": cancel})

    @server.resource("epubreader://help", name="help", title="How to use the epubreader tools",
                     mime_type="text/plain")
    def help_resource() -> str:
        return HELP_TEXT

    @server.prompt(name="summarise_section", title="Summarise where I am")
    def summarise_section() -> str:
        return ("Use where_am_i, then read_section for the current section (follow next_offset until done). "
                "Summarise it in a few short paragraphs without spoiling later sections.")

    @server.prompt(name="read_to_me", title="Read the book to me")
    def read_to_me() -> str:
        return ("Call reader_info. If narration is allowed and a speaker is attached, call "
                "narrate(action='start', start_from='position'). Otherwise tell me what to switch on.")

    @server.prompt(name="quiz_me", title="Quiz me on what I've read")
    def quiz_me() -> str:
        return ("Use where_am_i and read_section to read the sections up to my current one, then ask me five "
                "short questions about them, one at a time, and tell me how I did.")

    return server


# ---- assembly --------------------------------------------------------------- #
class McpRuntime:
    """Everything one reader process needs to serve MCP."""

    def __init__(self, host: Optional[ReaderHost], *, config: AppConfig | None = None,
                 speaker: Callable[[], bool] | None = None,
                 on_activity: Callable[[dict], None] | None = None) -> None:
        self.config = config or load_config()
        base = app_dir()
        self.access = AccessStore(base / "access.json")
        self.audit = AuditLog(base / "mcp_audit.jsonl")
        self.clients = ClientRegistry(base / "mcp_clients.json")
        self.tools = ReaderTools(host, self.access, speaker=speaker, config=load_config)
        self.limiter = RateLimiter(self.config.mcp.rate_limit)
        self.governor = Governor(self.tools, self.audit, self.clients, self.limiter, on_activity)
        self.server = build_server(self.governor, self.config.mcp.profile)


def accepted_hosts(bind_host: str) -> set[str]:
    from ..frontends.web.frontend import accepted_hosts as _hosts

    return _hosts(bind_host)


def build_http_app(runtime: McpRuntime, *, token: str = "", bind_host: str = "127.0.0.1"):  # noqa: ANN201
    """The Starlette app: /mcp plus /api/health, behind Host/Origin/token checks."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    server = runtime.server
    if SDK_MAJOR >= 2:
        from mcp.server.transport_security import TransportSecuritySettings

        app = server.streamable_http_app(
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            host=bind_host,
        )
    else:
        app = server.streamable_http_app()

    allowed = accepted_hosts(bind_host)
    kind = runtime.tools.host.kind if runtime.tools.host else "none"

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"app": APP_ID, "version": __version__, "reader": kind, "pid": os.getpid(),
                             "sdk": SDK_MAJOR, "token_required": bool(token)})

    app.router.routes.append(Route("/api/health", health, methods=["GET"]))

    class Guard:
        def __init__(self, inner) -> None:  # noqa: ANN001
            self.inner = inner

        async def __call__(self, scope, receive, send):  # noqa: ANN001
            if scope["type"] != "http":
                return await self.inner(scope, receive, send)
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            host = headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
            if host not in allowed:
                return await JSONResponse({"error": "bad host"}, status_code=400)(scope, receive, send)
            origin = headers.get("origin")
            if origin:
                from urllib.parse import urlparse

                if (urlparse(origin).hostname or "").lower() not in allowed:
                    return await JSONResponse({"error": "bad origin"}, status_code=403)(scope, receive, send)
            path = scope.get("path", "")
            if token and path.startswith("/mcp"):
                import hmac

                got = headers.get("authorization", "")
                if not hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                    return await JSONResponse(
                        {"error": "missing or bad token — see `epubreader-mcp token`"}, status_code=401
                    )(scope, receive, send)
            return await self.inner(scope, receive, send)

    return Guard(app), app


class HttpService:
    """Runs the MCP HTTP server on a background thread (desktop / web reader)."""

    def __init__(self, runtime: McpRuntime) -> None:
        self.runtime = runtime
        cfg = runtime.config.mcp
        self.port = cfg.port
        self.bind = cfg.bind_host
        self.token = ""
        if cfg.lan:
            from ..config import get_token

            self.token = get_token()
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self.error = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._server and self._server.started)

    def start(self) -> bool:
        import socket

        import uvicorn

        probe = socket.socket()
        try:
            # Not on Windows: there SO_REUSEADDR lets a bind succeed on a port
            # another program is listening on, which would hide the clash.
            if sys.platform != "win32":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((self.bind, self.port))
        except OSError as exc:
            self.error = f"port {self.port} is in use ({exc}); is another reader already serving MCP?"
            return False
        finally:
            probe.close()
        app, _ = build_http_app(self.runtime, token=self.token, bind_host=self.bind)
        # log_config=None: uvicorn must not touch sys.stdout, which is None
        # under pythonw.exe (the desktop reader has no console).
        config = uvicorn.Config(app, host=self.bind, port=self.port, log_config=None, access_log=False,
                                lifespan="on")
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._thread = threading.Thread(target=self._server.run, name="mcp-http", daemon=True)
        self._thread.start()
        for _ in range(100):
            if self._server.started or not self._thread.is_alive():
                break
            threading.Event().wait(0.05)
        if not self._server.started:
            self.error = "the MCP server didn't start"
            return False
        self.error = ""
        return True

    def stop(self, timeout: float = 5.0) -> bool:
        if self._server is None:
            return True
        self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout)
        stopped = not (self._thread and self._thread.is_alive())
        self.runtime.clients.flush()
        return stopped


# ---- standalone entry points ----------------------------------------------- #
def headless_host() -> ReaderHost:
    from ..narration.client import VoiceApplianceClient
    from ..narration.narrator import Narrator
    from ..session.session import ReaderSession
    from ..session.storage import JsonProgressStore
    from ..config import state_path
    from .host import LockedHost

    cfg = load_config()
    session = ReaderSession(JsonProgressStore(state_path()))
    narrator = Narrator(session, VoiceApplianceClient(cfg.voice), cfg.narration)
    return LockedHost(session, narrator, kind="headless")


def find_running(port: int, timeout: float = 1.0) -> Optional[dict]:
    """Health of an epubreader MCP server already on ``port``, or None."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            doc = json.loads(resp.read(65536))
    except Exception:  # noqa: BLE001
        return None
    return doc if isinstance(doc, dict) and doc.get("app") == APP_ID else None


def serve_http_blocking(open_book: str = "") -> int:
    """``epubreader-mcp serve``: a headless reader with MCP over HTTP."""
    import uvicorn

    cfg = load_config()
    if find_running(cfg.mcp.port):
        print(f"An epubreader MCP server is already running on port {cfg.mcp.port}.", file=sys.stderr)
        return 1
    host = headless_host()
    if open_book:
        host.session.open(open_book)
    runtime = McpRuntime(host, config=cfg)
    token = ""
    if cfg.mcp.lan:
        from ..config import get_token

        token = get_token()
    app, _ = build_http_app(runtime, token=token, bind_host=cfg.mcp.bind_host)
    print(f"epubreader MCP (headless) on http://{cfg.mcp.bind_host}:{cfg.mcp.port}/mcp "
          f"— profile {cfg.mcp.profile}{', token required' if token else ''}", file=sys.stderr)
    uvicorn.run(app, host=cfg.mcp.bind_host, port=cfg.mcp.port, log_config=None, access_log=False)
    return 0


def serve_stdio(*, allow_bridge: bool = True) -> int:
    """``epubreader-mcp stdio``: bridge to a running reader, or run headless."""
    cfg = load_config()
    if allow_bridge and find_running(cfg.mcp.port):
        from .bridge import run_bridge

        token = ""
        from ..config import get_token

        health = find_running(cfg.mcp.port) or {}
        if health.get("token_required"):
            token = get_token(create=False)
        return run_bridge(f"http://127.0.0.1:{cfg.mcp.port}/mcp", token)
    runtime = McpRuntime(headless_host(), config=cfg)
    anyio.run(runtime.server.run_stdio_async)
    return 0
