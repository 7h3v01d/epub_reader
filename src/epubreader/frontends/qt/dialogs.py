# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"""Desktop dialogs: Narration settings, Audiobook export, LLM ACCESS, CONNECT.

They edit the shared ``config.json`` / ``access.json`` and drive the engine
objects (narrator, export jobs, MCP runtime); none of them reimplement any of
that logic.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFont, QGuiApplication
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...config import get_token, load_config, rotate_token, update_config
from ...mcp.access import CAPABILITIES
from ...narration.client import VoiceApplianceClient, VoiceSettings
from ...narration.narrator import NarrationOptions
from . import theme
from .worker import run_async


def _heading(text: str) -> QLabel:
    lab = QLabel(text.upper())
    lab.setStyleSheet(f"color: {theme.TEAL}; font-weight: bold; letter-spacing: 1px; padding-top: 6px;")
    return lab


def _note(text: str, color: str = theme.TEXT) -> QLabel:
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setStyleSheet(f"color: {color}; font-size: 12px;")
    return lab


def _rule() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.HLine)
    f.setStyleSheet(f"color: {theme.BORDER}; background: {theme.BORDER}; max-height: 1px;")
    return f


# ---- narration settings ------------------------------------------------------ #
class NarrationDialog(QDialog):
    """Voice Appliance address, voice, speed and read-aloud behaviour."""

    test_requested = pyqtSignal(object)  # Audio, played by the window

    def __init__(self, narrator, parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.setWindowTitle("Narration — Voice Appliance")
        self.setMinimumWidth(560)
        self.narrator = narrator
        cfg = load_config()
        v, o = cfg.voice, cfg.narration

        lay = QVBoxLayout(self)
        lay.addWidget(_heading("Voice Appliance"))
        form = QFormLayout()
        self.url = QLineEdit(v.url)
        self.key = QLineEdit(v.api_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("only if the appliance has a key set")
        self.engine = QComboBox()
        self.engine.setEditable(True)
        self.engine.addItems(["kokoro", "piper", "chatterbox"])
        self.engine.setCurrentText(v.engine)
        form.addRow("Address", self.url)
        form.addRow("API key", self.key)
        form.addRow("Engine", self.engine)
        lay.addLayout(form)

        lay.addWidget(_heading("Voice"))
        row = QHBoxLayout()
        self.voice = QComboBox()
        self.voice.setEditable(True)
        self.voice.addItem(v.voice)
        self.voice.setCurrentText(v.voice)
        self.voice.setMinimumWidth(220)
        refresh = QPushButton("Load voices")
        refresh.clicked.connect(self._load_voices)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.5, 2.0)
        self.speed.setSingleStep(0.05)
        self.speed.setValue(v.speed)
        self.speed.setPrefix("speed ×")
        row.addWidget(self.voice, 1)
        row.addWidget(refresh)
        row.addWidget(self.speed)
        lay.addLayout(row)
        test_row = QHBoxLayout()
        self.test_btn = QPushButton("▶ Test voice")
        self.test_btn.clicked.connect(self._test)
        self.status = _note("Kokoro blends work too, e.g. af_heart:0.6,am_liam:0.4", theme.TEXT)
        test_row.addWidget(self.test_btn)
        test_row.addWidget(self.status, 1)
        lay.addLayout(test_row)

        lay.addWidget(_heading("Reading aloud"))
        self.auto = QCheckBox("Carry on into the next section")
        self.auto.setChecked(o.auto_advance)
        self.words = QCheckBox("Highlight each word as it's spoken")
        self.words.setChecked(o.word_highlight)
        pf = QHBoxLayout()
        self.prefetch = QSpinBox()
        self.prefetch.setRange(1, 8)
        self.prefetch.setValue(o.prefetch)
        pf.addWidget(QLabel("Prepare"))
        pf.addWidget(self.prefetch)
        pf.addWidget(QLabel("sentences ahead"))
        pf.addStretch(1)
        lay.addWidget(self.auto)
        lay.addWidget(self.words)
        lay.addLayout(pf)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def _voice_settings(self) -> VoiceSettings:
        base = load_config().voice
        return VoiceSettings.from_dict({
            **base.to_dict(),
            "url": self.url.text(), "api_key": self.key.text(), "engine": self.engine.currentText(),
            "voice": self.voice.currentText(), "speed": self.speed.value(),
        })

    def _load_voices(self) -> None:
        client = VoiceApplianceClient(self._voice_settings())
        self.status.setText("Asking the appliance…")

        def done(voices) -> None:  # noqa: ANN001
            cur = self.voice.currentText()
            self.voice.clear()
            self.voice.addItems(voices or [cur])
            self.voice.setCurrentText(cur)
            self.status.setText(f"{len(voices)} voices")
            self.status.setStyleSheet(f"color: {theme.PHOSPHOR}; font-size: 12px;")

        run_async(client.voices, done, self._fail)

    def _test(self) -> None:
        client = VoiceApplianceClient(self._voice_settings())
        self.test_btn.setEnabled(False)
        self.status.setText("Speaking…")

        def done(audio) -> None:  # noqa: ANN001
            self.test_btn.setEnabled(True)
            self.status.setText(f"{audio.duration:.1f}s of audio in {audio.elapsed:.2f}s")
            self.status.setStyleSheet(f"color: {theme.PHOSPHOR}; font-size: 12px;")
            self.test_requested.emit(audio)

        def failed(msg: str) -> None:
            self.test_btn.setEnabled(True)
            self._fail(msg)

        run_async(lambda: client.synthesize("This is how I'll read your books.", want_timings=False), done, failed)

    def _fail(self, msg: str) -> None:
        self.status.setText(msg)
        self.status.setStyleSheet(f"color: {theme.RED}; font-size: 12px;")

    def _save(self) -> None:
        voice = self._voice_settings()
        opts = NarrationOptions(auto_advance=self.auto.isChecked(), word_highlight=self.words.isChecked(),
                                prefetch=self.prefetch.value())
        update_config(voice=voice, narration=opts)
        self.narrator.configure(voice=voice, options=opts)
        self.accept()


# ---- audiobook export -------------------------------------------------------- #
class ExportDialog(QDialog):
    _update = pyqtSignal(dict)

    def __init__(self, book, current_spine: int, titles: list[str], jobs, voice: VoiceSettings,
                 parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.setWindowTitle(f"Export audiobook — {book.metadata.title}")
        self.setMinimumWidth(600)
        self.book_path = Path(book.path)
        self.jobs = jobs
        self.voice = voice
        self.job_id = ""
        cfg = load_config()
        self._ffmpeg = bool(shutil.which(cfg.export.ffmpeg or "ffmpeg") or
                            (cfg.export.ffmpeg and Path(cfg.export.ffmpeg).is_file()))
        n = len(titles)

        lay = QVBoxLayout(self)
        lay.addWidget(_heading("Format"))
        self.fmt = QComboBox()
        self.fmt.addItem("MP3 — a file per chapter, tagged", "mp3")
        self.fmt.addItem("M4B — one audiobook file with chapters", "m4b")
        self.fmt.addItem("WAV — a file per chapter, uncompressed", "wav")
        idx = {"mp3": 0, "m4b": 1, "wav": 2}.get(cfg.export.fmt, 0)
        self.fmt.setCurrentIndex(idx if self._ffmpeg else 2)
        lay.addWidget(self.fmt)
        if not self._ffmpeg:
            lay.addWidget(_note("ffmpeg isn't on PATH, so only WAV is available. Install ffmpeg (or set "
                                "export.ffmpeg in config.json) for MP3 and M4B.", theme.AMBER))
            self.fmt.model().item(0).setEnabled(False)
            self.fmt.model().item(1).setEnabled(False)

        lay.addWidget(_heading("Sections"))
        self.all = QRadioButton(f"Whole book ({n} section{'' if n == 1 else 's'})")
        self.cur = QRadioButton(f"Current section — {titles[current_spine] if titles else ''}")
        self.rng = QRadioButton("Range")
        self.all.setChecked(True)
        rl = QHBoxLayout()
        self.r_from = QSpinBox()
        self.r_to = QSpinBox()
        for sb in (self.r_from, self.r_to):
            sb.setRange(1, max(1, n))
        self.r_from.setValue(current_spine + 1)
        self.r_to.setValue(n)
        rl.addWidget(self.rng)
        rl.addWidget(self.r_from)
        rl.addWidget(QLabel("to"))
        rl.addWidget(self.r_to)
        rl.addStretch(1)
        lay.addWidget(self.all)
        lay.addWidget(self.cur)
        lay.addLayout(rl)

        lay.addWidget(_heading("Output"))
        ol = QHBoxLayout()
        self.out = QLineEdit(cfg.export.out_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        ol.addWidget(self.out, 1)
        ol.addWidget(browse)
        lay.addLayout(ol)
        lay.addWidget(_note(f"Voice: {voice.voice} · speed ×{voice.speed:g} · {voice.engine} at {voice.url}. "
                            "Finished chapters are skipped if you run the same export again."))

        lay.addWidget(_rule())
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.setFormat("%p%")
        self.progress.setValue(0)
        self.state = _note("Ready.")
        lay.addWidget(self.progress)
        lay.addWidget(self.state)

        bl = QHBoxLayout()
        self.start_btn = QPushButton("Start export")
        self.start_btn.clicked.connect(self._start)
        self.cancel_btn = QPushButton("Cancel export")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.open_btn = QPushButton("Open folder")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_folder)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        bl.addWidget(self.start_btn)
        bl.addWidget(self.cancel_btn)
        bl.addWidget(self.open_btn)
        bl.addStretch(1)
        bl.addWidget(close)
        lay.addLayout(bl)

        self._folder = ""
        self._update.connect(self._on_update)
        self._current = current_spine

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Export folder", str(Path(self.out.text()).expanduser()))
        if d:
            self.out.setText(d)

    def _sections(self):  # noqa: ANN202
        if self.cur.isChecked():
            return (self._current,)
        if self.rng.isChecked():
            a, b = sorted((self.r_from.value(), self.r_to.value()))
            return tuple(range(a - 1, b))
        return None

    def _start(self) -> None:
        from ...mcp.host import export_options

        fmt = self.fmt.currentData()
        try:
            opts = export_options(self.out.text(), fmt, load_config().export.ffmpeg, self._sections())
            job = self.jobs.start(self.book_path, opts, self.voice, on_update=self._update.emit)
        except (RuntimeError, ValueError) as exc:
            self.state.setText(str(exc))
            self.state.setStyleSheet(f"color: {theme.RED}; font-size: 12px;")
            return
        self.job_id = job["job_id"]
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.state.setText("Starting…")

    def _cancel(self) -> None:
        if self.job_id:
            self.jobs.cancel(self.job_id)
            self.state.setText("Cancelling after the current sentence…")

    def _on_update(self, job: dict) -> None:
        total, done = job.get("total") or 0, job.get("done") or 0
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(done)
        self._folder = job.get("folder") or self._folder
        st = job.get("state")
        sec = job.get("section", "")
        color = theme.TEXT
        if st in ("running", "planning"):
            text = f"{st.capitalize()} — {sec} ({done}/{total} sentences)"
        elif st == "encoding":
            text = "Encoding the audiobook…"
        elif st == "done":
            text, color = f"Done — {len(job.get('files', []))} file(s) in {self._folder}", theme.PHOSPHOR
        elif st == "cancelled":
            text, color = "Cancelled. Finished chapters were kept.", theme.AMBER
        elif st == "error":
            text, color = f"Error: {job.get('error', '')}", theme.RED
        else:
            text = st or ""
        self.state.setText(text)
        self.state.setStyleSheet(f"color: {color}; font-size: 12px;")
        finished = st in ("done", "cancelled", "error")
        self.start_btn.setEnabled(finished)
        self.cancel_btn.setEnabled(not finished)
        self.open_btn.setEnabled(bool(self._folder))

    def _open_folder(self) -> None:
        if self._folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._folder))


# ---- LLM ACCESS ---------------------------------------------------------------- #
class AccessDialog(QDialog):
    """Kill switch, per-capability toggles, library scope, clients and activity."""

    def __init__(self, runtime, parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.setWindowTitle("LLM ACCESS — what AI models may do")
        self.setMinimumSize(760, 640)
        self.runtime = runtime
        self.store = runtime.access
        pol = self.store.policy()

        lay = QVBoxLayout(self)
        tabs = QTabWidget()
        lay.addWidget(tabs)

        # -- permissions
        perm = QWidget()
        pl = QVBoxLayout(perm)
        self.kill = QCheckBox("Allow AI models to use the reader")
        f = QFont(self.kill.font())
        f.setBold(True)
        self.kill.setFont(f)
        self.kill.setChecked(pol.enabled)
        self.kill.toggled.connect(lambda v: self._set(enabled=v))
        pl.addWidget(self.kill)
        pl.addWidget(_note("Off = every tool is refused and the model is told AI access is switched off. "
                           "Changes apply immediately, to every connected app."))
        if pol.problem:
            pl.addWidget(_note(f"access.json problem: {pol.problem}. Everything is off until you change a "
                               "setting here, which rewrites the file.", theme.RED))
        pl.addWidget(_rule())
        grid = QGridLayout()
        self.boxes: dict[str, QCheckBox] = {}
        for r, (cap, (_default, what, label)) in enumerate(CAPABILITIES.items()):
            box = QCheckBox(label)
            box.setChecked(pol.capabilities.get(cap, False))
            box.toggled.connect(lambda v, c=cap: self._set(**{c: v}))
            self.boxes[cap] = box
            grid.addWidget(box, r, 0)
            grid.addWidget(_note(what[0].upper() + what[1:] + "."), r, 1)
        grid.setColumnStretch(1, 1)
        pl.addLayout(grid)
        pl.addWidget(_rule())
        pl.addWidget(_heading("Library folders"))
        pl.addWidget(_note("Models can list and open books only inside these folders. With none, only the "
                           "book you have open is available."))
        fl = QHBoxLayout()
        self.folders = QListWidget()
        self.folders.addItems(pol.folders)
        self.folders.setMaximumHeight(110)
        fb = QVBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self._add_folder)
        rem = QPushButton("Remove")
        rem.clicked.connect(self._remove_folder)
        fb.addWidget(add)
        fb.addWidget(rem)
        fb.addStretch(1)
        fl.addWidget(self.folders, 1)
        fl.addLayout(fb)
        pl.addLayout(fl)
        ml = QHBoxLayout()
        self.max_chars = QSpinBox()
        self.max_chars.setRange(500, 50000)
        self.max_chars.setSingleStep(500)
        self.max_chars.setValue(pol.max_chars)
        self.max_chars.valueChanged.connect(lambda v: self._set(max_chars=int(v)))
        ml.addWidget(QLabel("Most characters per read"))
        ml.addWidget(self.max_chars)
        ml.addStretch(1)
        pl.addLayout(ml)
        pl.addStretch(1)
        tabs.addTab(perm, "PERMISSIONS")

        # -- clients
        cw = QWidget()
        cl = QVBoxLayout(cw)
        self.clients = QTableWidget(0, 4)
        self.clients.setHorizontalHeaderLabels(["Client", "Calls", "Refused", "Last seen (UTC)"])
        self.clients.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.clients.verticalHeader().setVisible(False)
        self.clients.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        cl.addWidget(self.clients)
        tabs.addTab(cw, "CLIENTS")

        # -- activity
        aw = QWidget()
        al = QVBoxLayout(aw)
        self.activity = QTableWidget(0, 4)
        self.activity.setHorizontalHeaderLabels(["Time (UTC)", "Tool", "Result", "Client"])
        self.activity.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.activity.verticalHeader().setVisible(False)
        self.activity.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        al.addWidget(self.activity)
        self.chain = _note("")
        al.addWidget(self.chain)
        tabs.addTab(aw, "ACTIVITY")

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        close.accepted.connect(self.accept)
        lay.addWidget(close)

        self._refresh()
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    def _set(self, **changes) -> None:  # noqa: ANN003
        self.store.update(**changes)

    def _add_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Add library folder", str(Path.home()))
        if not d:
            return
        p = str(Path(d).resolve())
        folders = list(self.store.policy().folders)
        if p not in folders:
            folders.append(p)
            self._set(folders=folders)
            self.folders.addItem(p)

    def _remove_folder(self) -> None:
        item = self.folders.currentItem()
        if item is None:
            return
        folders = [f for f in self.store.policy().folders if f != item.text()]
        self._set(folders=folders)
        self.folders.takeItem(self.folders.row(item))

    def _refresh(self) -> None:
        rows = self.runtime.clients.all()
        self.clients.setRowCount(len(rows))
        for r, c in enumerate(rows):
            vals = [c.get("label", ""), str(c.get("calls", 0)), str(c.get("refusals", 0)),
                    (c.get("last_seen", "") or "").replace("T", " ")[:19]]
            for k, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if k == 2 and c.get("refusals"):
                    item.setForeground(Qt.GlobalColor.yellow)
                self.clients.setItem(r, k, item)
        entries = list(reversed(self.runtime.audit.tail(200)))
        self.activity.setRowCount(len(entries))
        colors = {"ok": theme.PHOSPHOR, "refused": theme.AMBER, "error": theme.RED}
        from PyQt6.QtGui import QColor

        for r, e in enumerate(entries):
            vals = [(e.get("ts", "") or "").replace("T", " ")[:19], e.get("tool", ""),
                    e.get("outcome", "") + (f" — {e['detail']}" if e.get("detail") else ""), e.get("client", "")]
            for k, v in enumerate(vals):
                item = QTableWidgetItem(str(v))
                if k == 2:
                    item.setForeground(QColor(colors.get(e.get("outcome"), theme.TEXT)))
                self.activity.setItem(r, k, item)
        self.activity.resizeColumnsToContents()
        ok, msg = self.runtime.audit.verify()
        self.chain.setText(("Audit chain: " if ok else "Audit chain BROKEN: ") + msg)
        self.chain.setStyleSheet(f"color: {theme.PHOSPHOR if ok else theme.RED}; font-size: 12px;")


# ---- CONNECT ---------------------------------------------------------------------- #
class ConnectDialog(QDialog):
    """MCP server status, LAN/profile settings and copy-paste snippets."""

    def __init__(self, service, restart_cb, parent=None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.setWindowTitle("CONNECT — use the reader from your programs")
        self.setMinimumSize(780, 600)
        self.service = service
        self.restart_cb = restart_cb
        cfg = load_config()

        lay = QVBoxLayout(self)
        self.status = QLabel()
        lay.addWidget(self.status)
        row = QHBoxLayout()
        self.lan = QCheckBox("LAN access")
        self.lan.setToolTip("Let other computers on your network connect. A bearer token is then required.")
        self.lan.setChecked(cfg.mcp.lan)
        self.profile = QComboBox()
        self.profile.addItem("Full tool set", "full")
        self.profile.addItem("Lite — 6 tools for small models", "lite")
        self.profile.setCurrentIndex(0 if cfg.mcp.profile == "full" else 1)
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(cfg.mcp.port)
        apply_btn = QPushButton("Apply && restart server")
        apply_btn.clicked.connect(self._apply)
        row.addWidget(self.lan)
        row.addStretch(1)
        row.addWidget(QLabel("port"))
        row.addWidget(self.port)
        row.addWidget(self.profile)
        row.addWidget(apply_btn)
        lay.addLayout(row)
        trow = QHBoxLayout()
        self.token = QLineEdit(get_token(create=False) if cfg.mcp.lan else "")
        self.token.setReadOnly(True)
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("no token needed while the server is on this PC only")
        show = QPushButton("Show token")
        show.setCheckable(True)
        show.toggled.connect(self._toggle_reveal)
        copy_tok = QPushButton("Copy token")
        copy_tok.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.token.text()))
        rot = QPushButton("New token")
        rot.clicked.connect(self._rotate)
        trow.addWidget(QLabel("Token"))
        trow.addWidget(self.token, 1)
        trow.addWidget(show)
        trow.addWidget(copy_tok)
        trow.addWidget(rot)
        lay.addLayout(trow)

        self._reveal = False
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabBar().setElideMode(Qt.TextElideMode.ElideNone)
        lay.addWidget(self.tabs, 1)
        self._fill_snippets()
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        lay.addWidget(close)
        self._show_status()

    def _fill_snippets(self) -> None:
        from ...mcp.setup_kit import snippets

        cfg = load_config()
        shown = snippets(cfg, reveal=self._reveal)
        real = {x["id"]: x["body"] for x in snippets(cfg, reveal=True)}
        current = self.tabs.currentIndex()
        self.tabs.clear()
        for x in shown:
            w = QWidget()
            wl = QVBoxLayout(w)
            box = QPlainTextEdit(x["body"])
            box.setReadOnly(True)
            box.setFont(QFont("JetBrains Mono", 10))
            box.setStyleSheet(f"background: {theme.PANEL}; border: 1px solid {theme.BORDER};")
            note = _note(x["note"])
            bar = QHBoxLayout()
            bar.addWidget(note, 1)
            btn = QPushButton("Copy")
            # Copy the real token even while it's masked on screen.
            btn.clicked.connect(lambda _=False, t=real[x["id"]]: QGuiApplication.clipboard().setText(t))
            bar.addWidget(btn, 0, Qt.AlignmentFlag.AlignTop)
            wl.addWidget(box, 1)
            wl.addLayout(bar)
            self.tabs.addTab(w, x["title"].upper())
        if 0 <= current < self.tabs.count():
            self.tabs.setCurrentIndex(current)

    def _show_status(self) -> None:
        s = self.service
        if s is not None and s.running:
            text = f"● MCP server running — {s.url}" + ("  (LAN, token required)" if s.token else "  (this PC only)")
            color = theme.PHOSPHOR
        else:
            err = s.error if s is not None else "not started"
            text, color = f"○ MCP server not running — {err}", theme.AMBER
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-weight: bold;")

    def _toggle_reveal(self, on: bool) -> None:
        self._reveal = on
        self.token.setEchoMode(QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password)
        self._fill_snippets()

    def _rotate(self) -> None:
        self.token.setText(rotate_token())
        self._apply()

    def _apply(self) -> None:
        cfg = load_config()
        mcp = replace(cfg.mcp, lan=self.lan.isChecked(), profile=self.profile.currentData(), port=self.port.value())
        update_config(mcp=mcp)
        if mcp.lan:
            self.token.setText(get_token())
        self.service = self.restart_cb()
        self._fill_snippets()
        self._show_status()


def open_path(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", path])  # noqa: S603,S607
