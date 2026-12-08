# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Lets MCP tools drive the desktop reader safely.

MCP calls arrive on server threads, but the session, the web view and every
widget belong to the GUI thread. :class:`QtHost` marshals each tool function
onto the GUI thread through a queued signal and waits for its result, so a
model turning the page goes through exactly the same code as a click does.
"""

from __future__ import annotations

import concurrent.futures as cf
import threading
from typing import Any, Callable

from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from ...mcp.host import HostUnavailable, ReaderHost


class _GuiInvoker(QObject):
    run = pyqtSignal(object, object)  # fn, future

    def __init__(self) -> None:
        super().__init__()
        self.run.connect(self._run, Qt.ConnectionType.QueuedConnection)

    @pyqtSlot(object, object)
    def _run(self, fn: Callable[[], Any], fut: cf.Future) -> None:
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn())
        except BaseException as exc:  # noqa: BLE001
            fut.set_exception(exc)


class QtHost(ReaderHost):
    kind = "desktop"

    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__(window.session, window.narrator)
        self._window = window
        self._invoker = _GuiInvoker()  # created on the GUI thread → lives there
        self._gui_thread = threading.current_thread()

    def invoke(self, fn: Callable[[], Any], timeout: float = 30.0) -> Any:
        if threading.current_thread() is self._gui_thread:
            return fn()
        fut: cf.Future = cf.Future()
        self._invoker.run.emit(fn, fut)
        try:
            return fut.result(timeout=timeout)
        except cf.TimeoutError:
            fut.cancel()
            raise HostUnavailable("the desktop reader didn't respond (is a dialog open?)") from None

    def _adopt(self, book) -> None:  # noqa: ANN001
        self._window.adopt_book_from_ai(book)
