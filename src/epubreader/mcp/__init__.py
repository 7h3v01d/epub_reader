# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""MCP server for the reader: tools, LLM ACCESS, audit, transports and CLI.

* :mod:`.access`    — LLM ACCESS (kill switch, capabilities, library folders).
* :mod:`.audit`     — hash-chained audit log, client list, rate limiter.
* :mod:`.host`      — the reader the tools drive, library, export jobs.
* :mod:`.tools`     — what each tool does (plain Python).
* :mod:`.server`    — SDK registration, governance, HTTP/stdio transports.
* :mod:`.bridge`    — stdio → HTTP relay to a running reader.
* :mod:`.rawclient` — a small MCP-over-HTTP client for your own programs.
* :mod:`.cli`       — ``epubreader-mcp``.

Nothing here is imported by the engine; the SDK is only needed to serve.
"""
