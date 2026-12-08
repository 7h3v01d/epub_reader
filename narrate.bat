@echo off
REM SPDX-License-Identifier: Apache-2.0
REM Narration: narrate.bat voices | say "text" | export book.epub [--format mp3|m4b|wav]
setlocal
cd /d "%~dp0"

if exist .venv\Scripts\python.exe (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

set "PYTHONPATH=%~dp0src"
"%PY%" -m epubreader.narration.cli %*
endlocal
