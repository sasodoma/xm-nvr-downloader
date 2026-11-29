#!/usr/bin/env python3
"""
NVR Downloader - desktop GUI for downloading recordings from a Xiongmai/XMEye NVR over the LAN.

    python xmdl_gui.py

Built on xmdl.py (protocol client, download queue, MP4 conversion). Needs PySide6; the
password can be remembered in Windows Credential Manager via `keyring` (optional).
"""
from __future__ import annotations

import datetime as dt
import os
import socket
import sys
import threading
import time

from PySide6.QtCore import QDateTime, QObject, QPointF, QSettings, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDockWidget, QFileDialog, QFormLayout,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QTabWidget,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import xmdl  # noqa: E402
from gui_timeline import Timeline  # noqa: E402

try:
    import keyring
except Exception:      # optional
    keyring = None

APP_NAME = "NVR Downloader"
KEYRING_SERVICE = "xmdl NVR Downloader"
TIME_FMT = xmdl.TIME_FMT
EVENTS = [("All events", "*"), ("Regular", "R"), ("Motion", "M"), ("Alarm", "A"), ("Manual", "H")]
PER_CONN_MBS = 1.0           # measured: ~1.04 MB/s per connection with live view on the NVR screen
TRIMMED_MBS = 0.43           # time-ranged requests are served ~2.5x slower

TIP = "Tip: close XMEye and leave the NVR's own monitor on the playback page for faster downloads."
TIP_LONG = ("XMEye's connections count toward the NVR's limit of 10. Live view on the NVR's own monitor "
            "slows every download: about 7.8 MB/s with 8 connections, against 9.6 MB/s when the "
            "monitor shows the playback page with nothing playing.")


def fmt_dur(sec: float) -> str:
    sec = int(max(sec, 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def friendly_error(e: BaseException, host="", port=0) -> str:
    msg = str(e)
    if isinstance(e, xmdl.DVRIPError):
        if "login failed" in msg:
            if "205" in msg:
                return ("The NVR has locked this account after too many wrong passwords. "
                        "Wait for the lock to expire (often 30 minutes) or restart the NVR.")
            if any(c in msg for c in ("106", "203")):
                return "Wrong user name or password."
            return f"The NVR refused the login: {msg}"
        return msg
    if isinstance(e, (socket.timeout, TimeoutError)):
        return f"No answer from {host}:{port} (timed out). Is the NVR on and the address right?"
    if isinstance(e, ConnectionRefusedError):
        return f"{host}:{port} refused the connection. Check the port (DVRIP is 34567)."
    if isinstance(e, OSError):
        return f"Network error talking to {host}:{port}: {e.strerror or msg}"
    return msg or e.__class__.__name__


def make_icon() -> QIcon:
    pm = QPixmap(256, 256)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(4, 4)
    p.setBrush(QColor(52, 101, 164))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 10, 56, 44, 10, 10)
    p.setBrush(QColor(255, 255, 255))
    p.drawPolygon(QPolygonF([QPointF(25, 20), QPointF(25, 44), QPointF(45, 32)]))
    p.end()
    return QIcon(pm)


class Bridge(QObject):
    """Runs callables on the UI thread: bridge.call.emit(fn, arg) from any thread."""
    call = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, Qt.QueuedConnection)

    @staticmethod
    def _run(fn, arg):
        fn(arg)


class SortItem(QTreeWidgetItem):
    """Tree item that sorts by a per-column key stored in UserRole."""

    def __lt__(self, other):
        col = self.treeWidget().sortColumn() if self.treeWidget() else 0
        a, b = self.data(col, Qt.UserRole), other.data(col, Qt.UserRole)
        if a is not None and b is not None:
            try:
                return a < b
            except TypeError:
                pass
        return self.text(col) < other.text(col)


COL_CH, COL_START, COL_END, COL_LEN, COL_SIZE, COL_EVENT, COL_STATUS = range(7)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(make_icon())
        self.settings = QSettings("xmdl", "NVR Downloader")
        self.bridge = Bridge()
        self.files: list[dict] = []            # last search result
        self.rows: dict[str, SortItem] = {}    # FileName -> row
        self.checked: set[str] = set()
        self.status: dict[str, str] = {}       # FileName -> status text (survives new searches)
        self.outputs: dict[str, str] = {}      # FileName -> downloaded file
        self.search_window: tuple[str, str] | None = None
        self.sel_window: tuple[str, str] | None = None
        self.dl: xmdl.Downloader | None = None
        self.dl_thread: threading.Thread | None = None
        self.dl_items: list[xmdl.DownloadItem] = []
        self.samples: list[tuple[float, int]] = []
        self.busy = 0
        self.device: dict | None = None
        self.n_channels = int(self.settings.value("channel_count", 8))

        self._build_ui()
        self._load_settings()
        self.tick = QTimer(self)
        self.tick.setInterval(300)
        self.tick.timeout.connect(self._update_progress)
        self.log(f"{APP_NAME} ready. Enter the NVR password and press Test connection.")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        central = QWidget()
        v = QVBoxLayout(central)

        # connection
        box = QGroupBox("NVR")
        g = QGridLayout(box)
        self.host = QLineEdit()
        self.host.setPlaceholderText("NVR IP, e.g. 192.168.1.10")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.user = QLineEdit()
        self.pw = QLineEdit()
        self.pw.setEchoMode(QLineEdit.Password)
        self.pw.setPlaceholderText("password")
        self.remember = QCheckBox("Remember (Windows Credential Manager)")
        if keyring is None:
            self.remember.setEnabled(False)
            self.remember.setToolTip("Install the 'keyring' package to enable this.")
        self.remember.toggled.connect(self._remember_toggled)
        self.test_btn = QPushButton("Test connection")
        self.test_btn.clicked.connect(self.test_connection)
        self.pw.returnPressed.connect(self.test_connection)
        g.addWidget(QLabel("Host"), 0, 0)
        g.addWidget(self.host, 0, 1)
        g.addWidget(QLabel("Port"), 0, 2)
        g.addWidget(self.port, 0, 3)
        g.addWidget(QLabel("User"), 0, 4)
        g.addWidget(self.user, 0, 5)
        g.addWidget(QLabel("Password"), 0, 6)
        g.addWidget(self.pw, 0, 7)
        g.addWidget(self.test_btn, 0, 8)
        g.addWidget(self.remember, 1, 7, 1, 2)
        self.conn_label = QLabel("Not connected yet.")
        self.conn_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.conn_label.setWordWrap(True)
        g.addWidget(self.conn_label, 1, 0, 1, 7)
        g.setColumnStretch(1, 2)
        g.setColumnStretch(5, 1)
        g.setColumnStretch(7, 2)
        v.addWidget(box)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_recordings_tab(), "Recordings")
        self.tabs.addTab(self._build_device_tab(), "Device tools")
        self.tabs.addTab(self._build_settings_tab(), "Settings")
        v.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        # log dock
        dock = QDockWidget("Log", self)
        dock.setObjectName("logdock")
        dock.setAllowedAreas(Qt.BottomDockWidgetArea | Qt.RightDockWidgetArea)
        w = QWidget()
        lv = QVBoxLayout(w)
        lv.setContentsMargins(4, 4, 4, 4)
        bar = QHBoxLayout()
        self.trace_cb = QCheckBox("Protocol trace (every DVRIP message; passwords are never shown)")
        clear = QPushButton("Clear")
        bar.addWidget(self.trace_cb)
        bar.addStretch(1)
        bar.addWidget(clear)
        lv.addLayout(bar)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(20000)
        self.log_view.setFont(QFont("Consolas", 9))
        clear.clicked.connect(self.log_view.clear)
        lv.addWidget(self.log_view)
        dock.setWidget(w)
        self.addDockWidget(Qt.BottomDockWidgetArea, dock)
        self.resizeDocks([dock], [150], Qt.Vertical)
        self.log_dock = dock
        act = dock.toggleViewAction()
        act.setText("Show log")
        self.menuBar().addMenu("&View").addAction(act)
        about = QAction("About", self)
        about.triggered.connect(self._about)
        self.menuBar().addMenu("&Help").addAction(about)

    def _build_recordings_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        row = QHBoxLayout()
        self.t_from = QDateTimeEdit()
        self.t_to = QDateTimeEdit()
        for e in (self.t_from, self.t_to):
            e.setCalendarPopup(True)
            e.setDisplayFormat("yyyy-MM-dd HH:mm")
        now = QDateTime.currentDateTime()
        self.t_from.setDateTime(QDateTime(now.date(), QTime(0, 0)))
        self.t_to.setDateTime(now)
        row.addWidget(QLabel("From"))
        row.addWidget(self.t_from)
        row.addWidget(QLabel("to"))
        row.addWidget(self.t_to)
        for label, fn in (("Today", self._range_today), ("Yesterday", self._range_yesterday),
                          ("Last 24 h", self._range_24h)):
            b = QPushButton(label)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addSpacing(12)
        row.addWidget(QLabel("Event"))
        self.event = QComboBox()
        for label, code in EVENTS:
            self.event.addItem(label, code)
        row.addWidget(self.event)
        row.addStretch(1)
        self.search_btn = QPushButton("Search")
        self.search_btn.setDefault(True)
        self.search_btn.clicked.connect(self.search)
        row.addWidget(self.search_btn)
        v.addLayout(row)

        self.ch_row = QHBoxLayout()
        self.ch_row.addWidget(QLabel("Channels"))
        self.ch_boxes: list[QCheckBox] = []
        self.ch_holder = QHBoxLayout()
        self.ch_row.addLayout(self.ch_holder)
        self.ch_row.addStretch(1)
        v.addLayout(self.ch_row)

        self.timeline = Timeline()
        self.timeline.selectionChanged.connect(self._timeline_selection)
        self.timeline.fileToggled.connect(self._timeline_toggle)
        self.timeline.setToolTip("")
        v.addWidget(self.timeline)

        row = QHBoxLayout()
        self.sel_label = QLabel("Search, then drag across the timeline to choose a time range "
                                "(drag over several rows for several cameras, or along the time "
                                "axis for all). Wheel zooms, right-drag pans, double-click resets.")
        self.sel_label.setWordWrap(True)
        row.addWidget(self.sel_label, 1)
        self.clear_sel_btn = QPushButton("Clear range")
        self.clear_sel_btn.clicked.connect(self._clear_range)
        self.clear_sel_btn.setEnabled(False)
        all_btn = QPushButton("Check all")
        all_btn.clicked.connect(lambda: self._set_checked({f["FileName"] for f in self.files}))
        none_btn = QPushButton("Check none")
        none_btn.clicked.connect(lambda: self._set_checked(set()))
        row.addWidget(self.clear_sel_btn)
        row.addWidget(all_btn)
        row.addWidget(none_btn)
        v.addLayout(row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Camera", "Start", "End", "Length", "Size", "Event", "Status"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(COL_START, Qt.AscendingOrder)
        self.tree.setUniformRowHeights(True)
        hdr = self.tree.header()
        for c in range(COL_STATUS):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hdr.setStretchLastSection(True)
        self.tree.itemChanged.connect(self._item_changed)
        self.tree.itemDoubleClicked.connect(self._open_output)
        self.tree.setMinimumHeight(150)
        v.addWidget(self.tree, 1)

        self.summary = QLabel("")
        v.addWidget(self.summary)

        dl = QGroupBox("Download")
        dv = QVBoxLayout(dl)
        row = QHBoxLayout()
        row.addWidget(QLabel("Save to"))
        self.out_dir = QLineEdit()
        row.addWidget(self.out_dir, 1)
        b = QPushButton("Browse…")
        b.clicked.connect(self._browse_out)
        row.addWidget(b)
        b = QPushButton("Open folder")
        b.clicked.connect(self._open_out)
        row.addWidget(b)
        dv.addLayout(row)

        row = QHBoxLayout()
        self.mp4_cb = QCheckBox("Convert to MP4")
        self.keep_raw_cb = QCheckBox("Keep raw .h264")
        self.audio_cb = QCheckBox("Audio")
        self.mp4_cb.toggled.connect(lambda on: (self.keep_raw_cb.setEnabled(on), self.audio_cb.setEnabled(on)))
        row.addWidget(self.mp4_cb)
        row.addWidget(self.keep_raw_cb)
        row.addWidget(self.audio_cb)
        row.addSpacing(16)
        row.addWidget(QLabel("Parallel connections"))
        self.jobs = QSpinBox()
        self.jobs.setRange(1, 10)
        self.jobs.setToolTip("The NVR sends ~1 MB/s per connection, so more connections = faster. "
                             "It allows 10 in total, including XMEye and the web UI.")
        self.jobs.valueChanged.connect(self._update_summary)
        row.addWidget(self.jobs)
        row.addStretch(1)
        self.dl_btn = QPushButton("Download checked")
        self.dl_btn.clicked.connect(self.start_download)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_download)
        row.addWidget(self.dl_btn)
        row.addWidget(self.cancel_btn)
        dv.addLayout(row)

        self.pbar = QProgressBar()
        self.pbar.setRange(0, 1000)
        self.pbar.setValue(0)
        self.pbar.setTextVisible(True)
        self.pbar.setFormat("")
        dv.addWidget(self.pbar)
        self.prog_label = QLabel("")
        dv.addWidget(self.prog_label)
        tip = QLabel(TIP)
        tip.setToolTip(TIP_LONG)
        tip.setStyleSheet("color: palette(placeholder-text);")
        dv.addWidget(tip)
        v.addWidget(dl)
        return w

    def _build_device_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        intro = QLabel("These buttons change settings on the NVR. Each one asks before it does anything. "
                       "Settings are changed by reading the whole section, changing one value and "
                       "writing it back, as the NVR expects.")
        intro.setWordWrap(True)
        v.addWidget(intro)
        f = QFormLayout()
        f.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        def line(label, btn_text=None, fn=None):
            h = QHBoxLayout()
            lab = QLabel("–")
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            h.addWidget(lab, 1)
            btn = None
            if btn_text:
                btn = QPushButton(btn_text)
                btn.clicked.connect(fn)
                btn.setEnabled(False)
                h.addWidget(btn)
            f.addRow(label, h)
            return lab, btn

        self.dev_model, _ = line("Device")
        self.dev_clock, self.sync_btn = line("NVR clock", "Sync to this PC…", self.sync_clock)
        self.dev_hs, self.hs_btn = line("High Speed Download", "Turn on…", self.toggle_hs)
        self.dev_cloud, self.cloud_btn = line("Cloud relay (XMEye)", "Turn off…", self.toggle_cloud)
        self.dev_telnet, _ = line("Telnet (port 23)")
        v.addLayout(f)
        row = QHBoxLayout()
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.test_connection)
        row.addWidget(self.refresh_btn)
        row.addStretch(1)
        v.addLayout(row)
        notes = QLabel(
            "• <b>Clock</b>: once the NVR is blocked from the internet, NTP no longer works and its "
            "clock drifts. Sync it now and then.<br>"
            "• <b>High Speed Download</b>: the NVR pauses 10 ms instead of 20 ms after every 32 KB it "
            "sends.<br>"
            "• <b>Cloud relay</b>: off stops the NVR connecting to the XMEye cloud. XMEye then only "
            "works on this LAN. Also block the NVR's internet access on the router.<br>"
            "• <b>Telnet</b> gives root access to anyone on the LAN. This app can't turn it off.")
        notes.setWordWrap(True)
        notes.setTextFormat(Qt.RichText)
        v.addWidget(notes)
        v.addStretch(1)
        return w

    def _build_settings_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        f = QFormLayout()

        h = QHBoxLayout()
        self.ffmpeg = QLineEdit()
        self.ffmpeg.setPlaceholderText("empty = use ffmpeg from PATH")
        self.ffmpeg.editingFinished.connect(self._check_ffmpeg)
        b = QPushButton("Browse…")
        b.clicked.connect(self._browse_ffmpeg)
        h.addWidget(self.ffmpeg, 1)
        h.addWidget(b)
        f.addRow("ffmpeg", h)
        self.ffmpeg_status = QLabel("")
        f.addRow("", self.ffmpeg_status)

        self.trim = QSpinBox()
        self.trim.setMaximumWidth(110)
        self.trim.setRange(0, 100)
        self.trim.setSuffix(" %")
        self.trim.valueChanged.connect(self._update_summary)
        f.addRow("Cut files to the range when\nless than this much is wanted", self.trim)
        note = QLabel("The NVR serves part of a file about 2.5× slower than a whole file, so cutting "
                      "only pays off for a small slice. 0 % = always download whole 15-minute files.")
        note.setWordWrap(True)
        f.addRow("", note)
        self.retries = QSpinBox()
        self.retries.setMaximumWidth(110)
        self.retries.setRange(0, 5)
        f.addRow("Retries per file", self.retries)
        self.overwrite = QCheckBox("Download again even if the file is already in the folder")
        self.overwrite.toggled.connect(self._update_summary)
        f.addRow("Existing files", self.overwrite)

        names = QWidget()
        ng = QGridLayout(names)
        ng.setContentsMargins(0, 0, 0, 0)
        self.name_edits: list[QLineEdit] = []
        for i in range(8):
            e = QLineEdit()
            e.setPlaceholderText(f"Camera {i + 1}")
            e.editingFinished.connect(self._names_changed)
            self.name_edits.append(e)
            ng.addWidget(QLabel(f"{i + 1}"), i // 2, (i % 2) * 2)
            ng.addWidget(e, i // 2, (i % 2) * 2 + 1)
        f.addRow("Camera names", names)

        forget = QPushButton("Forget saved password")
        forget.clicked.connect(lambda: self._forget_password())
        forget.setEnabled(keyring is not None)
        h = QHBoxLayout()
        h.addWidget(forget)
        h.addStretch(1)
        f.addRow("Password", h)
        v.addLayout(f)
        v.addStretch(1)
        return w

    # ------------------------------------------------------------ settings
    def _load_settings(self):
        s = self.settings
        self.host.setText(s.value("host", xmdl.DEFAULT_HOST))
        self.port.setValue(int(s.value("port", xmdl.DEFAULT_PORT)))
        self.user.setText(s.value("user", "admin"))
        self.out_dir.setText(s.value("out_dir", os.path.join(os.path.expanduser("~"), "Videos", "NVR")))
        self.mp4_cb.setChecked(s.value("mp4", True, type=bool))
        self.keep_raw_cb.setChecked(s.value("keep_raw", False, type=bool))
        self.audio_cb.setChecked(s.value("audio", True, type=bool))
        self.jobs.setValue(int(s.value("jobs", 8)))
        self.ffmpeg.setText(s.value("ffmpeg", ""))
        self.trim.setValue(int(s.value("trim_pct", 35)))
        self.retries.setValue(int(s.value("retries", 2)))
        self.overwrite.setChecked(s.value("overwrite", False, type=bool))
        self.trace_cb.setChecked(s.value("trace", False, type=bool))
        names = s.value("names", []) or []
        if isinstance(names, str):
            names = [names]
        for e, n in zip(self.name_edits, names):
            e.setText(n)
        self.event.setCurrentIndex(int(s.value("event_idx", 0)))
        checked = s.value("channels", "0,1,2,3")
        self._make_channel_boxes(self.n_channels, {int(x) for x in str(checked).split(",") if x != ""})
        if s.value("geometry"):
            self.restoreGeometry(s.value("geometry"))
        if s.value("state"):
            self.restoreState(s.value("state"))
        remember = s.value("remember", False, type=bool) and keyring is not None
        self.remember.blockSignals(True)
        self.remember.setChecked(remember)
        self.remember.blockSignals(False)
        if remember:
            try:
                pw = keyring.get_password(KEYRING_SERVICE, self._cred_key())
                if pw is not None:
                    self.pw.setText(pw)
            except Exception as e:
                self.log(f"Could not read the saved password: {e}")
        self._check_ffmpeg()

    def _save_settings(self):
        s = self.settings
        s.setValue("host", self.host.text().strip())
        s.setValue("port", self.port.value())
        s.setValue("user", self.user.text().strip())
        s.setValue("out_dir", self.out_dir.text().strip())
        s.setValue("mp4", self.mp4_cb.isChecked())
        s.setValue("keep_raw", self.keep_raw_cb.isChecked())
        s.setValue("audio", self.audio_cb.isChecked())
        s.setValue("jobs", self.jobs.value())
        s.setValue("ffmpeg", self.ffmpeg.text().strip())
        s.setValue("trim_pct", self.trim.value())
        s.setValue("retries", self.retries.value())
        s.setValue("overwrite", self.overwrite.isChecked())
        s.setValue("trace", self.trace_cb.isChecked())
        s.setValue("names", [e.text() for e in self.name_edits])
        s.setValue("event_idx", self.event.currentIndex())
        s.setValue("channels", ",".join(str(i) for i, b in enumerate(self.ch_boxes) if b.isChecked()))
        s.setValue("channel_count", self.n_channels)
        s.setValue("remember", self.remember.isChecked())
        s.setValue("geometry", self.saveGeometry())
        s.setValue("state", self.saveState())
        # The password is never stored here; see _store_password (Credential Manager).

    def _cred_key(self):
        return f"{self.user.text().strip()}@{self.host.text().strip()}:{self.port.value()}"

    def _store_password(self):
        if keyring is None or not self.remember.isChecked():
            return
        try:
            keyring.set_password(KEYRING_SERVICE, self._cred_key(), self.pw.text())
        except Exception as e:
            self.log(f"Could not save the password to Credential Manager: {e}")

    def _remember_toggled(self, on):
        if not on:
            self._forget_password(quiet=True)
        elif self.pw.text():
            self._store_password()

    def _forget_password(self, quiet=False):
        if keyring is None:
            return
        try:
            keyring.delete_password(KEYRING_SERVICE, self._cred_key())
            if not quiet:
                self.log("Saved password removed from Credential Manager.")
        except Exception:
            if not quiet:
                self.log("No saved password for this NVR/user.")
        if not quiet:
            self.remember.blockSignals(True)
            self.remember.setChecked(False)
            self.remember.blockSignals(False)

    def names(self) -> dict[int, str]:
        return {i: (e.text().strip() or f"Camera {i + 1}") for i, e in enumerate(self.name_edits)}

    def _names_changed(self):
        names = self.names()
        for i, b in enumerate(self.ch_boxes):
            b.setText(names.get(i, f"Camera {i + 1}"))
        self.timeline.names = names
        self.timeline.update()
        for fname, it in self.rows.items():
            ch = it.data(COL_CH, Qt.UserRole)
            it.setText(COL_CH, names.get(ch, f"Camera {ch + 1}"))

    def _make_channel_boxes(self, n, checked):
        for b in self.ch_boxes:
            self.ch_holder.removeWidget(b)
            b.deleteLater()
        self.ch_boxes = []
        names = self.names()
        for i in range(n):
            b = QCheckBox(names.get(i, f"Camera {i + 1}"))
            b.setChecked(i in checked)
            self.ch_holder.addWidget(b)
            self.ch_boxes.append(b)
        self.n_channels = n

    # ------------------------------------------------------------- helpers
    def log(self, msg: str):
        self.log_view.appendPlainText(f"{dt.datetime.now():%H:%M:%S}  {msg}")

    def log_threadsafe(self, msg: str):
        self.bridge.call.emit(self.log, msg)

    def client_factory(self):
        host, port = self.host.text().strip(), self.port.value()
        user, pw = self.user.text().strip(), self.pw.text()
        verbose = self.trace_cb.isChecked()
        log = self.log_threadsafe

        def make():
            c = xmdl.Client(host, port, user, pw, timeout=10, verbose=verbose)
            c.log = log
            return c
        return make

    def run_bg(self, fn, done=None, fail=None, what="Working"):
        """Run fn() on a worker thread; done(result) / fail(exc) run on the UI thread."""
        host, port = self.host.text().strip(), self.port.value()
        self._busy(+1)

        def finish_ok(r):
            self._busy(-1)
            if done:
                done(r)

        def finish_err(e):
            self._busy(-1)
            text = friendly_error(e, host, port)
            self.log(f"{what} failed: {text}")
            if fail:
                fail(e)
            else:
                QMessageBox.warning(self, APP_NAME, f"{what} failed.\n\n{text}")

        def target():
            try:
                r = fn()
            except Exception as e:
                self.bridge.call.emit(finish_err, e)
                return
            self.bridge.call.emit(finish_ok, r)
        t = threading.Thread(target=target, daemon=True)
        t.start()
        return t

    def _busy(self, d):
        self.busy += d
        idle = self.busy == 0
        for b in (self.test_btn, self.search_btn, self.refresh_btn):
            b.setEnabled(idle)
        dev = idle and self.device is not None
        for b in (self.sync_btn, self.hs_btn, self.cloud_btn):
            b.setEnabled(dev)
        if d > 0 and self.busy == 1:
            QApplication.setOverrideCursor(Qt.BusyCursor)
        elif d < 0 and idle:
            QApplication.restoreOverrideCursor()

    def _check_conn_fields(self) -> bool:
        if not self.host.text().strip():
            QMessageBox.information(self, APP_NAME, "Enter the NVR's IP address.")
            return False
        return True

    # ---------------------------------------------------------- connection
    def test_connection(self):
        if not self._check_conn_fields():
            return
        make = self.client_factory()
        host, port = self.host.text().strip(), self.port.value()
        self.conn_label.setText(f"Connecting to {host}:{port}…")

        def job():
            info = {}
            with make() as c:
                info["si"] = c.system_info()
                info["pc"] = dt.datetime.now()
                try:
                    info["time"] = c.get_time()
                except Exception as e:
                    info["time_err"] = str(e)
                for key, name in (("net", "NetWork.NetCommon"), ("nat", "NetWork.Nat")):
                    try:
                        info[key] = c.get_config(name)
                    except Exception as e:
                        info[key + "_err"] = str(e)
            info["telnet"] = self._port_open(host, 23)
            return info

        def fail(e):
            self.conn_label.setText(f"<b style='color:#c0392b'>Connection failed:</b> "
                                    f"{friendly_error(e, host, port)}")
        self.run_bg(job, self._show_device, fail, what="Connection test")

    @staticmethod
    def _port_open(host, port) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    def _show_device(self, info):
        self.device = info
        self._store_password()
        si = info["si"]
        model = si.get("HardWare") or si.get("DeviceModel") or "?"
        fw = si.get("SoftWareVersion", "?")
        n = int(si.get("VideoInChannel", 0) or 0) + int(si.get("DigChannel", 0) or 0)
        clock = self._clock_text(info)
        self.conn_label.setText(f"<b style='color:#27ae60'>Connected.</b> {model}, firmware {fw}, "
                                f"{n or '?'} channels. NVR clock {clock}")
        self.log(f"Connected: {model}, firmware {fw}, {n} channels")
        if n and n != self.n_channels:
            checked = {i for i, b in enumerate(self.ch_boxes) if b.isChecked() and i < n}
            self._make_channel_boxes(n, checked or set(range(min(4, n))))
        self.dev_model.setText(f"{model}, firmware {fw}, serial {si.get('SerialNo', '?')}")
        self.dev_clock.setText(clock)
        net = info.get("net")
        if net:
            on = bool(net.get("UseHSDownLoad"))
            self.dev_hs.setText(f"{'On' if on else 'Off'}  (NVR allows {net.get('TCPMaxConn', '?')} connections)")
            self.hs_btn.setText("Turn off…" if on else "Turn on…")
        else:
            self.dev_hs.setText(f"unknown ({info.get('net_err')})")
        nat = info.get("nat")
        if nat:
            on = bool(nat.get("NatEnable"))
            self.dev_cloud.setText(f"{'On' if on else 'Off'}  (server {nat.get('Addr', '?')})")
            self.cloud_btn.setText("Turn off…" if on else "Turn on…")
        else:
            self.dev_cloud.setText(f"unknown ({info.get('nat_err')})")
        self.dev_telnet.setText("<b style='color:#c0392b'>open</b> – anyone on the LAN can log in as root"
                                if info["telnet"] else "closed")
        self.dev_telnet.setTextFormat(Qt.RichText)
        self._busy(0)

    @staticmethod
    def _clock_text(info) -> str:
        t = info.get("time")
        if not t:
            return f"unknown ({info.get('time_err', '')})"
        try:
            nvr = dt.datetime.strptime(t, TIME_FMT)
        except ValueError:
            return str(t)
        d = (nvr - info["pc"]).total_seconds()
        if abs(d) < 2:
            rel = "same as this PC"
        else:
            rel = f"{fmt_dur(abs(d))} {'ahead of' if d > 0 else 'behind'} this PC"
        return f"{t} ({rel})"

    # --------------------------------------------------------- device tools
    def _confirm(self, title, text) -> bool:
        return QMessageBox.question(self, title, text, QMessageBox.Yes | QMessageBox.Cancel,
                                    QMessageBox.Cancel) == QMessageBox.Yes

    def sync_clock(self):
        now = dt.datetime.now()
        cur = self._clock_text(self.device) if self.device else "unknown"
        if not self._confirm("Sync NVR clock",
                             f"Set the NVR's clock to this PC's time ({now:%Y-%m-%d %H:%M:%S})?\n\n"
                             f"NVR clock now: {cur}\n\n"
                             "Recordings made after the change carry the new time. If the clock "
                             "goes back, the NVR can have two recordings covering the same minutes."):
            return
        make = self.client_factory()

        def job():
            with make() as c:
                c.set_time(dt.datetime.now())
            return None
        self.run_bg(job, lambda _: (self.log("NVR clock set to this PC's time."), self.test_connection()),
                    what="Clock sync")

    def _toggle(self, section, key, label, new, why):
        if not self._confirm(label, why):
            return
        make = self.client_factory()

        def job():
            with make() as c:
                return c.set_config_key(section, key, new)

        def done(old):
            self.log(f"{label}: {old} -> {new}")
            self.test_connection()
        self.run_bg(job, done, what=label)

    def toggle_hs(self):
        net = (self.device or {}).get("net") or {}
        new = not bool(net.get("UseHSDownLoad"))
        self._toggle("NetWork.NetCommon", "UseHSDownLoad", "High Speed Download", new,
                     f"Turn {'on' if new else 'off'} High Speed Download on the NVR?\n\n"
                     "This changes NetWork.NetCommon.UseHSDownLoad. With it on, the NVR waits 10 ms "
                     "instead of 20 ms after every 32 KB it sends, so downloads are faster.")

    def toggle_cloud(self):
        nat = (self.device or {}).get("nat") or {}
        new = not bool(nat.get("NatEnable"))
        addr = nat.get("Addr", "its cloud server")
        if new:
            why = (f"Turn the XMEye cloud relay back on?\n\nThe NVR will connect to {addr} again, "
                   "and XMEye traffic from outside your LAN will go through the vendor's servers.")
        else:
            why = (f"Turn the XMEye cloud relay off?\n\nThe NVR stops connecting to {addr}. XMEye "
                   "on phones then only reaches the NVR on this LAN (by IP address), not from "
                   "outside. You can turn it back on here.\n\nAlso block the NVR's internet access "
                   "on the router: this setting alone doesn't stop all outgoing traffic.")
        self._toggle("NetWork.Nat", "NatEnable", "Cloud relay", new, why)

    # --------------------------------------------------------------- search
    def _range_today(self):
        d = QDateTime.currentDateTime().date()
        self.t_from.setDateTime(QDateTime(d, QTime(0, 0)))
        self.t_to.setDateTime(QDateTime.currentDateTime())

    def _range_yesterday(self):
        d = QDateTime.currentDateTime().date().addDays(-1)
        self.t_from.setDateTime(QDateTime(d, QTime(0, 0)))
        self.t_to.setDateTime(QDateTime(d, QTime(23, 59)))

    def _range_24h(self):
        now = QDateTime.currentDateTime()
        self.t_from.setDateTime(now.addSecs(-86400))
        self.t_to.setDateTime(now)

    def search(self):
        if not self._check_conn_fields():
            return
        chs = [i for i, b in enumerate(self.ch_boxes) if b.isChecked()]
        if not chs:
            QMessageBox.information(self, APP_NAME, "Tick at least one camera.")
            return
        b = self.t_from.dateTime().toPython().replace(second=0, microsecond=0)
        e = self.t_to.dateTime().toPython().replace(microsecond=0)
        if e.second == 0:
            e = e.replace(second=59)
        if e <= b:
            QMessageBox.information(self, APP_NAME, "The end of the range must be after the start.")
            return
        bs, es = b.strftime(TIME_FMT), e.strftime(TIME_FMT)
        event = self.event.currentData()
        make = self.client_factory()
        self.summary.setText("Searching…")

        def job():
            out = []
            with make() as c:
                for ch in chs:
                    out += c.query_files(ch, bs, es, event=event)
            return out

        def done(files):
            self._store_password()
            self.show_results(files, b, e, chs)

        self.run_bg(job, done, lambda e_: self.summary.setText("Search failed."), what="Search")

    def show_results(self, files, b, e, chs):
        files.sort(key=lambda f: (f["BeginTime"], f["_channel"]))
        self.files = files
        self.search_window = (b.strftime(TIME_FMT), e.strftime(TIME_FMT))
        self.sel_window = None
        self.clear_sel_btn.setEnabled(False)
        names = self.names()
        tl = []
        for f in files:
            try:
                fb = dt.datetime.strptime(f["BeginTime"], TIME_FMT)
                fe = dt.datetime.strptime(f["EndTime"], TIME_FMT)
            except ValueError:
                continue
            tl.append({"name": f["FileName"], "ch": f["_channel"], "b": fb, "e": fe,
                       "event": xmdl.event_of(f["FileName"]), "size": xmdl.human(xmdl.file_size_bytes(f))})
        self.timeline.set_data(b, e, chs, names, tl)

        self.tree.blockSignals(True)
        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self.rows = {}
        for f in files:
            it = SortItem()
            ch = f["_channel"]
            size = xmdl.file_size_bytes(f)
            fb, fe = f["BeginTime"], f["EndTime"]
            try:
                secs = (dt.datetime.strptime(fe, TIME_FMT) - dt.datetime.strptime(fb, TIME_FMT)).total_seconds()
            except ValueError:
                secs = 0
            it.setText(COL_CH, names.get(ch, f"Camera {ch + 1}"))
            it.setData(COL_CH, Qt.UserRole, ch)
            it.setText(COL_START, fb)
            it.setData(COL_START, Qt.UserRole, fb)
            it.setText(COL_END, fe.split(" ")[-1] if fe[:10] == fb[:10] else fe)
            it.setData(COL_END, Qt.UserRole, fe)
            it.setText(COL_LEN, fmt_dur(secs))
            it.setData(COL_LEN, Qt.UserRole, secs)
            it.setText(COL_SIZE, xmdl.human(size))
            it.setData(COL_SIZE, Qt.UserRole, size)
            it.setTextAlignment(COL_SIZE, Qt.AlignRight | Qt.AlignVCenter)
            it.setText(COL_EVENT, xmdl.event_of(f["FileName"]))
            it.setText(COL_STATUS, self.status.get(f["FileName"], ""))
            it.setToolTip(COL_CH, f["FileName"])
            it.setData(COL_CH, Qt.UserRole + 1, f["FileName"])
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(COL_CH, Qt.Unchecked)
            self.tree.addTopLevelItem(it)
            self.rows[f["FileName"]] = it
        self.tree.setSortingEnabled(True)
        self.tree.blockSignals(False)
        self.checked = set()
        self.timeline.set_checked(self.checked)
        total = sum(xmdl.file_size_bytes(f) for f in files)
        self.log(f"Search {self.search_window[0]} – {self.search_window[1]}, cameras "
                 f"{', '.join(str(c + 1) for c in chs)}: {len(files)} recordings, {xmdl.human(total)}")
        self.sel_label.setText(f"{len(files)} recordings ({xmdl.human(total)}). Drag across the timeline to "
                               "choose a time range, click a bar or tick files in the list.")
        self._update_summary()

    # ------------------------------------------------------------ selection
    def _set_checked(self, names: set[str]):
        self.checked = set(names) & set(self.rows)
        self.tree.blockSignals(True)
        for n, it in self.rows.items():
            it.setCheckState(COL_CH, Qt.Checked if n in self.checked else Qt.Unchecked)
        self.tree.blockSignals(False)
        self.timeline.set_checked(self.checked)
        self._update_summary()

    def _item_changed(self, it, col):
        if col != COL_CH:
            return
        name = it.data(COL_CH, Qt.UserRole + 1)
        if name is None:
            return
        if it.checkState(COL_CH) == Qt.Checked:
            self.checked.add(name)
        else:
            self.checked.discard(name)
        self.timeline.set_checked(self.checked)
        self._update_summary()

    def _timeline_toggle(self, name):
        if name in self.checked:
            self.checked.discard(name)
        else:
            self.checked.add(name)
        self._set_checked(self.checked)
        it = self.rows.get(name)
        if it:
            self.tree.scrollToItem(it)

    def _timeline_selection(self, sel):
        if sel is None:
            self._clear_range()
            return
        s0, s1, chs = sel
        a, b = s0.strftime(TIME_FMT), s1.strftime(TIME_FMT)
        self.sel_window = (a, b)
        self.clear_sel_btn.setEnabled(True)
        hits = {f["FileName"] for f in self.files
                if f["_channel"] in chs and f["EndTime"] > a and f["BeginTime"] < b}
        self._set_checked(hits)
        names = self.names()
        cams = ", ".join(names.get(c, f"Camera {c + 1}") for c in chs)
        span = f"{s0:%Y-%m-%d %H:%M:%S} – {s1:%H:%M:%S}" if s0.date() == s1.date() else \
            f"{s0:%Y-%m-%d %H:%M:%S} – {s1:%Y-%m-%d %H:%M:%S}"
        self.sel_label.setText(f"Range {span} ({fmt_dur((s1 - s0).total_seconds())}) on {cams}: "
                               f"{len(hits)} file(s) checked.")
        first = min((self.rows[n] for n in hits), key=lambda r: r.text(COL_START), default=None)
        if first:
            self.tree.scrollToItem(first)

    def _clear_range(self):
        self.sel_window = None
        self.clear_sel_btn.setEnabled(False)
        self.timeline.sel = None
        self.timeline.update()
        self.sel_label.setText("Range cleared. Drag across the timeline to choose a new one.")
        self._update_summary()

    def _window(self):
        return self.sel_window or self.search_window

    def _plan(self):
        files = [f for f in self.files if f["FileName"] in self.checked]
        want_mp4 = self.mp4_cb.isChecked()
        return xmdl.plan_downloads(files, self.out_dir.text().strip() or ".", window=self._window(),
                                   want_mp4=want_mp4, trim_below=self.trim.value() / 100,
                                   overwrite=self.overwrite.isChecked(), skip_outside=False)

    def _update_summary(self, *_):
        if not self.files:
            self.summary.setText("")
            return
        if not self.checked:
            self.summary.setText("No files checked.")
            return
        items, present = self._plan()
        dl = [i for i in items if not i.convert_only]
        size = sum(i.size_est for i in dl)
        trimmed = sum(1 for i in dl if i.trimmed)
        conns = max(1, min(self.jobs.value(), len(dl)))
        secs = (sum(i.size_est for i in dl if not i.trimmed) / (PER_CONN_MBS * 1048576)
                + sum(i.size_est for i in dl if i.trimmed) / (TRIMMED_MBS * 1048576)) / conns
        parts = [f"{len(self.checked)} checked: {len(dl)} to download, about {xmdl.human(size)}"]
        if dl:
            parts.append(f"roughly {fmt_dur(secs)} with {conns} connection(s)")
        if trimmed:
            parts.append(f"{trimmed} cut to the range")
        if present:
            parts.append(f"{present} already in the folder (skipped)")
        if len(items) - len(dl):
            parts.append(f"{len(items) - len(dl)} already downloaded, only to convert")
        self.summary.setText(" · ".join(parts))

    # ------------------------------------------------------------- download
    def _browse_out(self):
        d = QFileDialog.getExistingDirectory(self, "Save recordings to", self.out_dir.text())
        if d:
            self.out_dir.setText(os.path.normpath(d))
            self._update_summary()

    def _open_out(self):
        d = self.out_dir.text().strip()
        if d and os.path.isdir(d):
            os.startfile(d)

    def _open_output(self, it, _col):
        path = self.outputs.get(it.data(COL_CH, Qt.UserRole + 1))
        if path and os.path.exists(path):
            os.startfile(path)

    def _apply_ffmpeg(self):
        p = self.ffmpeg.text().strip()
        xmdl.FFMPEG_PATH = p or None

    def _check_ffmpeg(self):
        self._apply_ffmpeg()
        p = self.ffmpeg.text().strip()
        found = xmdl.find_ffmpeg()
        if p and not os.path.isfile(p):
            self.ffmpeg_status.setText(f"<span style='color:#c0392b'>{p} does not exist</span>"
                                       + (f"; using {found} from PATH" if found else ""))
        elif found:
            self.ffmpeg_status.setText(f"Using {found}")
        else:
            self.ffmpeg_status.setText("<span style='color:#c0392b'>ffmpeg not found</span>: MP4 "
                                       "conversion needs it. Pick ffmpeg.exe above.")

    def _browse_ffmpeg(self):
        p, _ = QFileDialog.getOpenFileName(self, "Find ffmpeg.exe", "", "ffmpeg (ffmpeg.exe);;Programs (*.exe)")
        if p:
            self.ffmpeg.setText(os.path.normpath(p))
            self._check_ffmpeg()

    def start_download(self):
        if self.dl:
            return
        if not self.checked:
            QMessageBox.information(self, APP_NAME, "No files checked. Drag across the timeline or tick "
                                    "files in the list first.")
            return
        out = self.out_dir.text().strip()
        if not out:
            QMessageBox.information(self, APP_NAME, "Choose a folder to save to.")
            return
        try:
            os.makedirs(out, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Cannot create {out}:\n{e}")
            return
        self._apply_ffmpeg()
        want_mp4 = self.mp4_cb.isChecked()
        if want_mp4 and not xmdl.find_ffmpeg():
            r = QMessageBox.question(self, APP_NAME, "ffmpeg was not found, so the recordings can't be "
                                     "converted to MP4.\n\nDownload the raw .h264 files instead? (You can "
                                     "set the ffmpeg path in Settings and convert later by downloading "
                                     "again: existing raw files are converted, not fetched again.)",
                                     QMessageBox.Yes | QMessageBox.Cancel)
            if r != QMessageBox.Yes:
                return
            want_mp4 = False
        files = [f for f in self.files if f["FileName"] in self.checked]
        items, present = xmdl.plan_downloads(files, out, window=self._window(), want_mp4=want_mp4,
                                             trim_below=self.trim.value() / 100,
                                             overwrite=self.overwrite.isChecked(), skip_outside=False)
        planned = {i.finfo["FileName"] for i in items}
        for f in files:
            if f["FileName"] not in planned:
                self._set_status(f["FileName"], "already in folder")
        if not items:
            self.log(f"All {present} checked file(s) are already in {out}.")
            QMessageBox.information(self, APP_NAME, "All checked files are already in the folder.\n"
                                    "(Tick 'Download again' in Settings to replace them.)")
            return
        self._save_settings()
        make = self.client_factory()
        dl = xmdl.Downloader(make, items, jobs=self.jobs.value(), retries=self.retries.value(),
                             want_mp4=want_mp4, keep_raw=self.keep_raw_cb.isChecked(),
                             audio=self.audio_cb.isChecked(),
                             on_item=lambda it: self.bridge.call.emit(self._item_status, it))
        self.dl, self.dl_items = dl, items
        for it in items:
            self._item_status(it)
        n_dl = sum(1 for i in items if not i.convert_only)
        self.log(f"Download: {n_dl} file(s), ~{xmdl.human(dl.total_bytes)}, up to "
                 f"{min(self.jobs.value(), n_dl)} connection(s), to {out}"
                 + (f"; {present} already there" if present else "")
                 + ("" if want_mp4 else "; raw .h264 only"))
        self.samples = []
        self.dl_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("Cancel")
        self.pbar.setValue(0)
        self.tick.start()

        def job():
            if n_dl:
                # One login first: a wrong password times 8 parallel logins could get the
                # account locked by the NVR.
                with make():
                    pass
            dl.run()
            return dl

        def fail(e):
            for it in items:
                if it.status == "queued":
                    self._set_status(it.finfo["FileName"], "")
            self._download_finished(None, error=e)
        self.dl_thread = self.run_bg(job, self._download_finished, fail, what="Download")

    def _status_text(self, it: xmdl.DownloadItem) -> str:
        s = it.status
        cut = ""
        if it.trimmed:
            cut = f" (part {it.finfo['_start'][11:]}–{it.finfo['_end'][11:]})"
        if s == "queued":
            return ("queued for conversion" if it.convert_only else "queued") + cut
        if s == "downloading":
            pct = 100 * it.received / it.size_est if it.size_est else 0
            return f"downloading {min(pct, 99.9):.0f}% ({xmdl.human(it.received)}){cut}"
        if s == "converting":
            return "converting to MP4…"
        if s == "done":
            return f"✓ {os.path.basename(it.output or '')}"
        if s == "failed":
            return f"✗ {it.error}"
        return s

    def _set_status(self, fname, text):
        self.status[fname] = text
        row = self.rows.get(fname)
        if row:
            row.setText(COL_STATUS, text)
            if text.startswith("✗"):
                row.setForeground(COL_STATUS, QColor(192, 57, 43))
            elif text.startswith("✓"):
                row.setForeground(COL_STATUS, QColor(39, 174, 96))
            else:
                row.setData(COL_STATUS, Qt.ForegroundRole, None)

    def _item_status(self, it: xmdl.DownloadItem):
        fname = it.finfo["FileName"]
        self._set_status(fname, self._status_text(it))
        if it.status == "done" and it.output:
            self.outputs[fname] = it.output
        if it.status == "failed":
            self.log(f"{it.name}: {it.error}")

    def _update_progress(self):
        dl = self.dl
        if not dl:
            return
        now = time.time()
        done, total = dl.done_bytes, dl.total_bytes
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > 5:
            self.samples.pop(0)
        t0, b0 = self.samples[0]
        speed = (done - b0) / (now - t0) if now - t0 > 0.5 else 0
        if total:
            self.pbar.setValue(int(1000 * min(done / total, 1)))
            self.pbar.setFormat(f"{min(100 * done / total, 100):.1f}%")
        finished = sum(1 for i in self.dl_items if i.status in ("done", "failed", "cancelled"))
        parts = [f"{xmdl.human(done)} of {xmdl.human(total)}"]
        if speed > 0:
            parts.append(f"{xmdl.human(speed)}/s")
            if total > done:
                parts.append(f"about {fmt_dur((total - done) / speed)} left")
        parts.append(f"files {finished}/{len(self.dl_items)}")
        converting = sum(1 for i in self.dl_items if i.status == "converting")
        if dl.t_dl_end and converting:
            parts.append(f"converting {converting} file(s) to MP4…")
        else:
            parts.append(f"{dl.live} connection(s)")
        if dl.cancelled:
            parts.append("cancelling…")
        self.prog_label.setText(" · ".join(parts))
        for it in self.dl_items:
            if it.status == "downloading":
                self._set_status(it.finfo["FileName"], self._status_text(it))

    def cancel_download(self):
        if self.dl:
            self.dl.cancel()
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("Cancelling…")
            self.log("Cancelling: stopping all connections. Partly downloaded files are deleted; "
                     "finished raw files are kept and converted on the next run.")

    def _download_finished(self, dl, error=None):
        self.tick.stop()
        self._update_progress()
        d = self.dl
        self.dl = None
        self.dl_thread = None
        self.dl_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("Cancel")
        if d is None:
            return
        if error is not None:
            self.prog_label.setText(f"Download did not start: {friendly_error(error, self.host.text(), self.port.value())}")
            self.pbar.setFormat("")
            return
        from collections import Counter
        c = Counter(i.status for i in d.items)
        el, dl_el = d.elapsed, d.download_elapsed
        avg = d.done_bytes / dl_el if dl_el > 0 else 0
        msg = (f"Finished in {fmt_dur(el)}: {c.get('done', 0)} done"
               + (f", {c['failed']} failed" if c.get("failed") else "")
               + (f", {c['cancelled']} cancelled" if c.get("cancelled") else ""))
        if d.done_bytes:
            msg += f" · downloaded {xmdl.human(d.done_bytes)} in {fmt_dur(dl_el)}, {xmdl.human(avg)}/s"
        n_dl = sum(1 for i in d.items if not i.convert_only)
        jobs = min(d.jobs, n_dl)
        if n_dl and d.refused and d.max_live:
            msg += (f" · the NVR accepted {d.max_live} of {jobs} connections (XMEye or the web UI "
                    "may be using the others)")
        self.prog_label.setText(msg)
        self.log(msg)
        for e in d.errors:
            self.log(f"  error: {e}")
        if c.get("failed") and not d.cancelled:
            QMessageBox.warning(self, APP_NAME, f"{c['failed']} file(s) failed. See the log for details.\n"
                                "Run the download again to retry them: finished files are skipped.")
        self._update_summary()

    # ---------------------------------------------------------------- misc
    def _about(self):
        QMessageBox.about(self, APP_NAME,
                          f"<b>{APP_NAME}</b><br>Downloads recordings from a Xiongmai/XMEye NVR over "
                          "the local network using its DVRIP protocol (TCP 34567), without the cloud.<br><br>"
                          "Built on xmdl.py. The NVR sends about 1 MB/s per connection, so downloads use "
                          "several connections in parallel.")

    def closeEvent(self, ev):
        if self.dl:
            r = QMessageBox.question(self, APP_NAME, "A download is running. Cancel it and quit?",
                                     QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                ev.ignore()
                return
            self.dl.cancel()
            if self.dl_thread:
                self.dl_thread.join(timeout=10)
        self._save_settings()
        ev.accept()


def main():
    app = QApplication(sys.argv)
    if len(sys.argv) == 3 and sys.argv[1] == "--write-icon":     # used by build_gui.ps1
        make_icon().pixmap(256, 256).save(sys.argv[2])
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--diag":           # troubleshooting a packaged build
        with open(sys.argv[2], "w", encoding="utf-8") as fh:
            fh.write(f"python {sys.version}\nfrozen {getattr(sys, 'frozen', False)}\n")
            fh.write(f"keyring {keyring.get_keyring() if keyring else None}\n")
            fh.write(f"ffmpeg {xmdl.find_ffmpeg()}\n")
        return
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("xmdl")
    w = MainWindow()
    if not w.settings.value("geometry"):
        w.resize(1200, 900)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
