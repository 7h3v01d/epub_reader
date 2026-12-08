# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""A tiny MCP-over-HTTP client (httpx only) for ``doctor``, ``chat`` and your own programs.

It speaks just enough of streamable HTTP — initialize, tools/list, tools/call,
resources/read — and copes with both JSON and SSE replies, so it works the same
whichever ``mcp`` SDK version the server runs. Copy it into another project if
you want a dependency-light way to drive the reader::

    with McpHttpClient("http://127.0.0.1:8786/mcp", name="DollyAI") as c:
        print(c.call("where_am_i"))
"""

from __future__ import annotations

import itertools
import json
from typing import Any, Optional

import httpx

PROTOCOL = "2025-06-18"


class McpCallError(Exception):
    pass


class McpHttpClient:
    def __init__(self, url: str, *, token: str = "", name: str = "epubreader-client", version: str = "1.0",
                 timeout: float = 120.0, headers: dict | None = None) -> None:
        self.url = url
        self.name = name
        self.version = version
        self._ids = itertools.count(1)
        self._session: Optional[str] = None
        self._headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        if headers:
            self._headers.update(headers)
        self._http = httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0))
        self.server_info: dict = {}
        self.instructions = ""

    def __enter__(self) -> "McpHttpClient":
        self.initialize()
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        self.close()

    def _post(self, payload: dict) -> Optional[dict]:
        h = dict(self._headers)
        if self._session:
            h["mcp-session-id"] = self._session
        resp = self._http.post(self.url, content=json.dumps(payload).encode(), headers=h)
        if resp.headers.get("mcp-session-id"):
            self._session = resp.headers["mcp-session-id"]
        if resp.status_code == 202:
            return None
        if resp.status_code >= 400:
            raise McpCallError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        ctype = resp.headers.get("content-type", "")
        messages: list[dict] = []
        if "text/event-stream" in ctype:
            buf: list[str] = []
            for line in resp.text.splitlines() + [""]:
                if line.startswith("data:"):
                    buf.append(line[5:].lstrip())
                elif not line.strip() and buf:
                    try:
                        messages.append(json.loads("\n".join(buf)))
                    except ValueError:
                        pass
                    buf = []
        elif resp.content:
            doc = resp.json()
            messages = doc if isinstance(doc, list) else [doc]
        for m in messages:
            if isinstance(m, dict) and m.get("id") == payload.get("id"):
                return m
        return None

    def request(self, method: str, params: dict | None = None) -> Any:
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}
        reply = self._post(msg)
        if reply is None:
            raise McpCallError(f"no reply to {method}")
        if "error" in reply:
            raise McpCallError(reply["error"].get("message", str(reply["error"])))
        return reply.get("result")

    def notify(self, method: str, params: dict | None = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict:
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": self.name, "version": self.version},
        })
        self.server_info = result.get("serverInfo", {}) if isinstance(result, dict) else {}
        self.instructions = (result or {}).get("instructions", "") or ""
        self.notify("notifications/initialized")
        return result

    def list_tools(self) -> list[dict]:
        return self.request("tools/list").get("tools", [])

    def call_raw(self, name: str, arguments: dict | None = None) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def call(self, name: str, arguments: dict | None = None) -> Any:
        """Call a tool; returns its structured result, or text. Raises on tool errors."""
        res = self.call_raw(name, arguments)
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise McpCallError(text or "tool error")
        sc = res.get("structuredContent")
        if isinstance(sc, dict):
            return sc.get("result", sc) if set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except ValueError:
            return text

    def read_resource(self, uri: str) -> str:
        res = self.request("resources/read", {"uri": uri})
        return "\n".join(c.get("text", "") for c in res.get("contents", []))

    def close(self) -> None:
        if self._session:
            try:
                h = dict(self._headers)
                h["mcp-session-id"] = self._session
                self._http.delete(self.url, headers=h)
            except httpx.HTTPError:
                pass
        self._http.close()
