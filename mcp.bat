@echo off
REM SPDX-License-Identifier: Apache-2.0
REM MCP tools: mcp.bat doctor | connect | chat | access | tools | clients | log | token | serve | stdio
setlocal
cd /d "%~dp0"

if exist .venv\Scripts\python.exe (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

set "PYTHONPATH=%~dp0src"
"%PY%" -m epubreader.mcp.cli %*
endlocal
