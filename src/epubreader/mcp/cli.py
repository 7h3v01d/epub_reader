# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""``epubreader-mcp`` — run, connect, check and govern the reader's MCP server.

    epubreader-mcp stdio                  for apps that launch MCP servers (bridges to a running reader)
    epubreader-mcp serve [book.epub]      headless reader with MCP over HTTP (port 8786)
    epubreader-mcp doctor                 check install, server, Voice Appliance, Ollama, audit log
    epubreader-mcp connect [target]       setup snippets: url | json | stdio | ollama | python | curl
    epubreader-mcp chat                   chat with your books through Ollama on your rig
    epubreader-mcp access [...]           show or change LLM ACCESS
    epubreader-mcp tools | clients | log [--verify] | token [--rotate] | config
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

from .. import __version__
from ..config import app_dir, config_path, get_token, load_config, rotate_token
from .access import CAPABILITIES, AccessStore

OK, WARN, FAIL = "✓", "!", "✗"


def _out(s: str = "") -> None:
    try:
        print(s)
    except UnicodeEncodeError:
        print(s.encode("ascii", "replace").decode())


def _access() -> AccessStore:
    return AccessStore(app_dir() / "access.json")


# ---- access ------------------------------------------------------------------ #
def cmd_access(args: argparse.Namespace) -> int:
    store = _access()
    words = args.words
    on = {"on": True, "yes": True, "true": True, "off": False, "no": False, "false": False}
    try:
        if not words:
            pass
        elif len(words) == 1 and words[0] in on:
            store.update(enabled=on[words[0]])
        elif len(words) == 2 and words[0] in CAPABILITIES and words[1] in on:
            store.update(**{words[0]: on[words[1]]})
        elif words[0] == "folders" and len(words) >= 2:
            pol = store.policy()
            folders = list(pol.folders)
            if words[1] == "add" and len(words) == 3:
                p = str(Path(words[2]).expanduser().resolve())
                if not Path(p).is_dir():
                    _out(f"{FAIL} not a folder: {p}")
                    return 2
                if p not in folders:
                    folders.append(p)
            elif words[1] == "remove" and len(words) == 3:
                p = str(Path(words[2]).expanduser().resolve())
                folders = [f for f in folders if f not in (words[2], p)]
            else:
                raise ValueError
            store.update(folders=folders)
        elif words[0] == "max_chars" and len(words) == 2 and words[1].isdigit():
            store.update(max_chars=int(words[1]))
        else:
            raise ValueError
    except (ValueError, KeyError):
        _out("usage: epubreader-mcp access [on|off] | <capability> on|off | folders add|remove <path> | "
             "max_chars <n>")
        _out("capabilities: " + ", ".join(CAPABILITIES))
        return 2
    pol = store.policy()
    _out(f"LLM ACCESS ({store.path})")
    if pol.problem:
        _out(f"  {FAIL} {pol.problem} — everything is off until it's fixed or rewritten here")
    _out(f"  AI access: {'ON' if pol.enabled else 'OFF (kill switch)'}")
    for k, (_d, what, label) in CAPABILITIES.items():
        mark = "on " if pol.capabilities.get(k) else "off"
        _out(f"  [{mark}] {k:<10} {label} — {what}")
    _out("  library folders: " + (", ".join(pol.folders) if pol.folders else "(none — only the open book)"))
    _out(f"  max characters per read: {pol.max_chars}")
    return 0


# ---- info commands ------------------------------------------------------------ #
def cmd_tools(_args: argparse.Namespace) -> int:
    from .tools import LITE_TOOLS, TOOL_CAPS

    cfg = load_config()
    pol = _access().policy()
    _out(f"Tools (profile: {cfg.mcp.profile}; lite = {', '.join(LITE_TOOLS)})")
    for name, cap in TOOL_CAPS.items():
        allowed = cap is None or pol.allows(cap)
        lite = "lite" if name in LITE_TOOLS else "    "
        _out(f"  {OK if allowed else '·'} {name:<17} {lite}  needs: {cap or '—'}")
    return 0


def cmd_clients(_args: argparse.Namespace) -> int:
    from .audit import ClientRegistry

    rows = ClientRegistry(app_dir() / "mcp_clients.json").all()
    if not rows:
        _out("No clients have connected yet.")
        return 0
    for r in rows:
        _out(f"  {r.get('label', '?'):<45} calls {r.get('calls', 0):>5}  refused {r.get('refusals', 0):>4}  "
             f"last {r.get('last_seen', '')}")
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    from .audit import AuditLog

    log = AuditLog(app_dir() / "mcp_audit.jsonl")
    if args.verify:
        ok, msg = log.verify()
        _out(f"{OK if ok else FAIL} {msg}")
        return 0 if ok else 1
    for e in log.tail(args.n):
        mark = {"ok": OK, "refused": WARN}.get(e.get("outcome"), FAIL)
        _out(f"  {e.get('ts', '')}  {mark} {e.get('tool', ''):<16} {e.get('client', '')}"
             + (f"  — {e.get('detail')}" if e.get("detail") else ""))
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    tok = rotate_token() if args.rotate else get_token()
    _out(tok)
    if args.rotate:
        _out("(rotated — restart the reader and update your clients)", )
    return 0


def cmd_config(_args: argparse.Namespace) -> int:
    cfg = load_config()
    _out(f"config: {config_path()}")
    _out(json.dumps(cfg.to_dict(), indent=2))
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    from .setup_kit import render_text

    _out(render_text(load_config(), args.target or None, reveal=not args.hide_token))
    return 0


# ---- doctor ------------------------------------------------------------------- #
def cmd_doctor(_args: argparse.Namespace) -> int:
    import httpx

    problems = 0

    def line(mark: str, text: str, fix: str = "") -> None:
        nonlocal problems
        if mark == FAIL:
            problems += 1
        _out(f"  {mark} {text}")
        if fix:
            _out(f"      → {fix}")

    _out(f"epubreader {__version__} doctor — {sys.executable} (Python {sys.version.split()[0]})")
    _out("Install")
    if sys.version_info < (3, 11):
        line(FAIL, "Python 3.11 or newer is required")
    try:
        from importlib.metadata import version

        import mcp  # noqa: F401

        line(OK, f"mcp SDK {version('mcp')}")
    except Exception:  # noqa: BLE001
        line(FAIL, "the mcp SDK isn't installed", 'pip install -e ".[mcp]"')
    for mod, label, fix in (("uvicorn", "uvicorn", 'pip install -e ".[mcp]"'),
                            ("PyQt6.QtMultimedia", "QtMultimedia (desktop narration)", 'pip install -e ".[qt]"')):
        try:
            __import__(mod)
            line(OK, label)
        except Exception:  # noqa: BLE001
            line(WARN, f"{label} not available", fix)
    ff = shutil.which("ffmpeg")
    line(OK if ff else WARN, f"ffmpeg {'found' if ff else 'not found'}" + (f" ({ff})" if ff else ""),
         "" if ff else "needed only for MP3/M4B audiobook export; WAV works without it")

    _out("Settings")
    cfg = load_config()
    line(OK, f"config {config_path()}")
    pol = _access().policy()
    if pol.problem:
        line(FAIL, f"access.json: {pol.problem}", "fix it, or run `epubreader-mcp access on` to rewrite it")
    else:
        on = [k for k in CAPABILITIES if pol.allows(k)]
        line(OK if pol.enabled else WARN, f"AI access {'on' if pol.enabled else 'OFF'}; allowed: {', '.join(on) or 'nothing'}")
    for f in pol.folders:
        line(OK if Path(f).expanduser().is_dir() else WARN, f"library folder {f}",
             "" if Path(f).expanduser().is_dir() else "folder not found")

    _out("MCP server")
    from .server import find_running

    health = find_running(cfg.mcp.port)
    if health:
        line(OK, f"running on port {cfg.mcp.port} — reader: {health.get('reader')}, v{health.get('version')}, "
                 f"SDK {health.get('sdk')}")
        try:
            from .rawclient import McpHttpClient

            tok = get_token(create=False) if health.get("token_required") else ""
            with McpHttpClient(cfg.mcp.local_url, token=tok, name="epubreader doctor") as c:
                names = [t["name"] for t in c.list_tools()]
            line(OK, f"MCP handshake OK — {len(names)} tools ({cfg.mcp.profile} profile)")
        except Exception as exc:  # noqa: BLE001
            line(FAIL, f"MCP handshake failed: {exc}")
    else:
        try:
            with httpx.Client(timeout=1.5) as h:
                h.get(f"http://127.0.0.1:{cfg.mcp.port}/")
            line(FAIL, f"port {cfg.mcp.port} is used by another program",
                 "change mcp.port in config.json")
        except httpx.HTTPError:
            line(WARN, f"not running on port {cfg.mcp.port}",
                 "start the desktop or web reader, or `epubreader-mcp serve`; stdio clients start one themselves")
    if cfg.mcp.lan:
        line(OK if get_token(create=False) else WARN, "LAN mode — bearer token " +
             ("set" if get_token(create=False) else "will be created on start"))

    _out("Voice Appliance")
    from ..narration.client import ApplianceError, VoiceApplianceClient

    client = VoiceApplianceClient(cfg.voice)
    try:
        h = client.health()
        ready = client.engine_ready(h)
        line(OK if ready is not False else FAIL, f"{cfg.voice.url} reachable; {cfg.voice.engine} "
             + ("ready" if ready else ("not ready" if ready is False else "status unknown")),
             "" if ready is not False else f"enable {cfg.voice.engine} in the appliance's config")
        voices = client.voices()
        if voices:
            line(OK if cfg.voice.voice in voices else WARN,
                 f"{len(voices)} voices; using {cfg.voice.voice}",
                 "" if cfg.voice.voice in voices else f"pick one of: {', '.join(voices[:8])}…")
        t0 = time.monotonic()
        audio = client.synthesize("Testing one, two, three.")
        line(OK, f"spoke a test sentence in {time.monotonic() - t0:.2f}s ({audio.duration:.1f}s of audio); "
                 f"word timings: {'from the voice' if audio.words else 'estimated'}")
    except ApplianceError as exc:
        line(FAIL, str(exc), "check the rig is on and voice.url / voice.api_key in config.json")

    _out("Ollama")
    try:
        with httpx.Client(timeout=4) as h:
            tags = h.get(f"{cfg.ollama.url}/api/tags").json().get("models", [])
            names = [m.get("name", "") for m in tags]
            line(OK, f"{cfg.ollama.url} reachable; {len(names)} models")
            tool_models = []
            for n in names[:30]:
                try:
                    caps = h.post(f"{cfg.ollama.url}/api/show", json={"model": n}).json().get("capabilities", [])
                    if "tools" in caps:
                        tool_models.append(n)
                except httpx.HTTPError:
                    pass
            if cfg.ollama.model in names:
                line(OK if cfg.ollama.model in tool_models or not tool_models else WARN,
                     f"chat model {cfg.ollama.model} installed"
                     + ("" if cfg.ollama.model in tool_models or not tool_models else " but can't call tools"))
            else:
                line(WARN, f"chat model {cfg.ollama.model} not installed", f"ollama pull {cfg.ollama.model}")
            if tool_models:
                line(OK, "models that can call tools: " + ", ".join(tool_models[:10]))
    except (httpx.HTTPError, ValueError) as exc:
        line(WARN, f"Ollama not reachable at {cfg.ollama.url} ({exc})", "only needed for `epubreader-mcp chat`")

    _out("Audit log")
    from .audit import AuditLog

    ok, msg = AuditLog(app_dir() / "mcp_audit.jsonl").verify()
    line(OK if ok else FAIL, msg)
    _out("")
    _out(f"{OK} All good." if not problems else f"{FAIL} {problems} problem(s) found.")
    return 0 if not problems else 1


# ---- chat --------------------------------------------------------------------- #
def cmd_chat(args: argparse.Namespace) -> int:
    import httpx

    from .rawclient import McpCallError, McpHttpClient
    from .server import HttpService, McpRuntime, find_running, headless_host

    cfg = load_config()
    model = args.model or cfg.ollama.model
    ollama = (args.ollama or cfg.ollama.url).rstrip("/")
    service = None
    health = find_running(cfg.mcp.port)
    if not health:
        service = HttpService(McpRuntime(headless_host(), config=cfg))
        if not service.start():
            _out(f"{FAIL} couldn't start the MCP server: {service.error}")
            return 1
        health = find_running(cfg.mcp.port) or {}
    tok = get_token(create=False) if health.get("token_required") else ""
    try:
        with McpHttpClient(cfg.mcp.local_url, token=tok, name="epubreader chat") as mcp_client:
            tools = mcp_client.list_tools()
            otools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                        "parameters": t.get("inputSchema", {"type": "object"})}}
                      for t in tools]
            messages = [{"role": "system", "content": (mcp_client.instructions or "") +
                         " Keep answers short. Use the tools to look things up rather than guessing."}]
            _out(f"Chatting with {model} at {ollama} — {len(tools)} reader tools. Empty line or Ctrl+C to quit.")
            with httpx.Client(timeout=300) as h:
                while True:
                    try:
                        text = input("you › ").strip()
                    except (EOFError, KeyboardInterrupt):
                        break
                    if not text:
                        break
                    messages.append({"role": "user", "content": text})
                    for _round in range(8):
                        resp = h.post(f"{ollama}/api/chat", json={"model": model, "messages": messages,
                                                                   "tools": otools, "stream": False})
                        if resp.status_code != 200:
                            _out(f"{FAIL} Ollama: {resp.text[:300]}")
                            break
                        msg = resp.json().get("message", {})
                        messages.append(msg)
                        calls = msg.get("tool_calls") or []
                        if not calls:
                            _out(f"{model} › {msg.get('content', '').strip()}")
                            break
                        for call in calls:
                            fn = call.get("function", {})
                            name, cargs = fn.get("name", ""), fn.get("arguments") or {}
                            if isinstance(cargs, str):
                                try:
                                    cargs = json.loads(cargs)
                                except ValueError:
                                    cargs = {}
                            _out(f"  ⚙ {name}({json.dumps(cargs)[:120]})")
                            try:
                                result = json.dumps(mcp_client.call(name, cargs), ensure_ascii=False)
                            except McpCallError as exc:
                                result = str(exc)
                            messages.append({"role": "tool", "content": result[:12000], "tool_name": name})
    finally:
        if service:
            service.stop()
    return 0


# ---- main ---------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="epubreader-mcp", description="MCP server for the EPUB reader.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("stdio", help="MCP over stdio (bridges to a running reader if there is one)")
    sp = sub.add_parser("serve", help="headless reader with MCP over HTTP")
    sp.add_argument("book", nargs="?", default="")
    sub.add_parser("doctor", help="check everything")
    cn = sub.add_parser("connect", help="setup snippets: url | json | stdio | ollama | python | curl")
    cn.add_argument("target", nargs="?", default="")
    cn.add_argument("--hide-token", action="store_true", help="mask the LAN token")
    cp = sub.add_parser("chat", help="chat with your books through Ollama")
    cp.add_argument("--model", default="")
    cp.add_argument("--ollama", default="")
    ap = sub.add_parser("access", help="show or change LLM ACCESS")
    ap.add_argument("words", nargs="*")
    sub.add_parser("tools", help="list tools and whether they're allowed")
    sub.add_parser("clients", help="clients that have connected")
    lp = sub.add_parser("log", help="recent audit entries")
    lp.add_argument("-n", type=int, default=30)
    lp.add_argument("--verify", action="store_true")
    tp = sub.add_parser("token", help="print (or --rotate) the LAN bearer token")
    tp.add_argument("--rotate", action="store_true")
    sub.add_parser("config", help="show the effective configuration")
    args = p.parse_args(argv)

    if args.cmd in (None, "stdio"):
        from .server import serve_stdio

        return serve_stdio()
    if args.cmd == "serve":
        from .server import serve_http_blocking

        return serve_http_blocking(args.book)
    handlers = {
        "doctor": cmd_doctor, "connect": cmd_connect, "chat": cmd_chat, "access": cmd_access,
        "tools": cmd_tools, "clients": cmd_clients, "log": cmd_log, "token": cmd_token, "config": cmd_config,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
