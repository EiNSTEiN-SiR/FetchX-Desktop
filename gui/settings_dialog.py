"""Options, Scheduler and Speed Limiter dialogs."""

from __future__ import annotations

from typing import Optional, Sequence

from PySide6.QtCore import QTime, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton, QSpinBox, QTabWidget,
    QTimeEdit, QVBoxLayout, QWidget,
)

from core.database import DEFAULT_QUEUE_ID, QueueRecord
from core.ipc_server import IPCServer
from core.video_grabber import find_ffmpeg

from .bridge import CoreBridge
from .widgets import CATEGORIES

UNITS = (("KB/s", 1024), ("MB/s", 1024 * 1024))
POST_ACTIONS = (("Do nothing", "none"), ("Exit FetchX", "exit"), ("Sleep", "sleep"), ("Shut down", "shutdown"))
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class RateEdit(QWidget):
    """Speed limit input: a number plus KB/s | MB/s; 0 means unlimited."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.spin = QSpinBox()
        self.spin.setRange(0, 10_000_000)
        self.spin.setSpecialValueText("Unlimited")
        self.unit = QComboBox()
        for name, _ in UNITS:
            self.unit.addItem(name)
        lay.addWidget(self.spin)
        lay.addWidget(self.unit)
        lay.addStretch(1)

    def set_bytes(self, bps: int) -> None:
        if bps <= 0:
            self.spin.setValue(0)
            return
        if bps >= UNITS[1][1] and bps % UNITS[1][1] == 0:
            self.unit.setCurrentIndex(1)
            self.spin.setValue(bps // UNITS[1][1])
        else:
            self.unit.setCurrentIndex(0)
            self.spin.setValue(max(1, round(bps / UNITS[0][1])))

    def bytes(self) -> int:
        return self.spin.value() * UNITS[self.unit.currentIndex()][1]


def _folder_row(edit: QLineEdit, parent: QWidget) -> QHBoxLayout:
    row = QHBoxLayout()
    btn = QPushButton("Browse…")

    def pick() -> None:
        path = QFileDialog.getExistingDirectory(parent, "Choose folder", edit.text())
        if path:
            edit.setText(path)

    btn.clicked.connect(pick)
    row.addWidget(edit, 1)
    row.addWidget(btn)
    return row


class SettingsDialog(QDialog):
    settings_changed = Signal()

    def __init__(self, bridge: CoreBridge, ipc: Optional[IPCServer] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.bridge, self.db, self.ipc = bridge, bridge.db, ipc
        self.setWindowTitle("Options")
        self.setMinimumSize(560, 440)
        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        g = self.db.get_setting

        # -- General
        general = QWidget()
        f = QFormLayout(general)
        self.dir_edit = QLineEdit(g("download_dir") or "")
        self.dir_edit.setPlaceholderText("Downloads")
        f.addRow("Download folder", _folder_row(self.dir_edit, self))
        self.theme_box = QComboBox()
        for label, value in (("Follow system", "system"), ("Dark", "dark"), ("Light", "light")):
            self.theme_box.addItem(label, value)
        self.theme_box.setCurrentIndex(max(0, self.theme_box.findData(g("theme"))))
        f.addRow("Theme", self.theme_box)
        self.tray_chk = QCheckBox("Keep running in the system tray when the window is closed")
        self.tray_chk.setChecked(bool(g("minimize_to_tray")))
        self.min_chk = QCheckBox("Start minimized")
        self.min_chk.setChecked(bool(g("start_minimized")))
        self.clip_chk = QCheckBox("Watch the clipboard for download links")
        self.clip_chk.setChecked(bool(g("clipboard_monitor")))
        self.float_chk = QCheckBox("Show the floating speed indicator")
        self.float_chk.setChecked(bool(g("floating_widget")))
        self.cat_chk = QCheckBox("Sort downloads into Video / Music / Compressed / Programs / Documents folders")
        self.cat_chk.setChecked(bool(g("category_folders")))
        for w in (self.tray_chk, self.min_chk, self.clip_chk, self.float_chk, self.cat_chk):
            f.addRow("", w)
        self.tabs.addTab(general, "General")

        # -- Connections
        conn = QWidget()
        f = QFormLayout(conn)
        self.conn_box = QComboBox()
        for n in (8, 16, 32):
            self.conn_box.addItem(f"{n} connections per download", n)
        self.conn_box.setCurrentIndex(max(0, self.conn_box.findData(int(g("max_connections") or 8))))
        f.addRow("Default", self.conn_box)
        self.active_spin = QSpinBox()
        self.active_spin.setRange(1, 20)
        self.active_spin.setValue(int(g("max_active_downloads") or 4))
        f.addRow("Simultaneous downloads", self.active_spin)
        self.rate = RateEdit()
        self.rate.set_bytes(int(g("global_speed_limit") or 0))
        f.addRow("Global speed limit", self.rate)
        self.tabs.addTab(conn, "Connections")

        # -- Folders
        folders = QWidget()
        f = QFormLayout(folders)
        note = QLabel("Optional: send a file type to a specific folder instead of a subfolder of the download folder.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        f.addRow(note)
        overrides = g("category_dirs") or {}
        self.cat_edits: dict[str, QLineEdit] = {}
        for cat in (*CATEGORIES, "Other"):
            edit = QLineEdit(overrides.get(cat, ""))
            edit.setPlaceholderText("Automatic")
            self.cat_edits[cat] = edit
            f.addRow(cat, _folder_row(edit, self))
        self.tabs.addTab(folders, "Folders")

        # -- Browser
        browser = QWidget()
        v = QVBoxLayout(browser)
        self.intercept_chk = QCheckBox("Take over downloads started in the browser")
        self.intercept_chk.setChecked(bool(g("intercept_downloads")))
        self.overlay_chk = QCheckBox("Show “Download with FetchX” on videos")
        self.overlay_chk.setChecked(bool(g("video_overlay")))
        self.confirm_chk = QCheckBox("Ask before starting a download from the browser")
        self.confirm_chk.setChecked(bool(g("confirm_browser_downloads")))
        for w in (self.intercept_chk, self.overlay_chk, self.confirm_chk):
            v.addWidget(w)
        f = QFormLayout()
        self.min_size = QSpinBox()
        self.min_size.setRange(0, 100_000)
        self.min_size.setSuffix(" MB")
        self.min_size.setSpecialValueText("Any size")
        self.min_size.setValue(int(g("intercept_min_size") or 0) // (1024 * 1024))
        f.addRow("Only files larger than", self.min_size)
        self.ext_edit = QLineEdit(", ".join(g("intercept_extensions") or []))
        self.ext_edit.setPlaceholderText("All types (or e.g. zip, exe, mp4)")
        f.addRow("File types", self.ext_edit)
        v.addLayout(f)
        v.addWidget(QLabel("Never intercept these sites (one per line)"))
        self.exclude_edit = QPlainTextEdit("\n".join(g("intercept_exclude_domains") or []))
        self.exclude_edit.setFixedHeight(64)
        v.addWidget(self.exclude_edit)
        pair = QGroupBox("Pair the browser extension")
        pv = QVBoxLayout(pair)
        row = QHBoxLayout()
        self.token_edit = QLineEdit(ipc.token if ipc else "")
        self.token_edit.setReadOnly(True)
        copy = QPushButton("Copy")
        regen = QPushButton("New token")
        row.addWidget(self.token_edit, 1)
        row.addWidget(copy)
        row.addWidget(regen)
        pv.addLayout(row)
        self.pair_btn = QPushButton("Allow automatic pairing for 60 seconds")
        self.pair_status = QLabel("Paste the token into the extension options, or use automatic pairing.")
        self.pair_status.setObjectName("muted")
        self.pair_status.setWordWrap(True)
        pv.addWidget(self.pair_btn)
        pv.addWidget(self.pair_status)
        pair.setEnabled(ipc is not None)
        v.addWidget(pair)
        v.addStretch(1)
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.token_edit.text()))
        regen.clicked.connect(self._regen)
        self.pair_btn.clicked.connect(self._open_pairing)
        self.tabs.addTab(browser, "Browser")

        # -- Video
        video = QWidget()
        f = QFormLayout(video)
        self.ffmpeg_edit = QLineEdit(g("ffmpeg_location") or "")
        self.ffmpeg_edit.setPlaceholderText("Automatic (next to FetchX, then PATH)")
        f.addRow("FFmpeg", _folder_row(self.ffmpeg_edit, self))
        self.ffmpeg_status = QLabel("")
        f.addRow("", self.ffmpeg_status)
        self.ffmpeg_edit.textChanged.connect(self._ffmpeg_status)
        self._ffmpeg_status()
        self.tabs.addTab(video, "Video")

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        ok = QPushButton("OK")
        ok.setObjectName("primary")
        ok.setDefault(True)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        root.addLayout(buttons)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self._save)

    def _ffmpeg_status(self) -> None:
        found = find_ffmpeg(self.ffmpeg_edit.text().strip())
        self.ffmpeg_status.setText(f"Found: {found}" if found else "Not found - video+audio merging and MP3 extraction need it")
        self.ffmpeg_status.setObjectName("muted" if found else "error")
        self.ffmpeg_status.style().unpolish(self.ffmpeg_status)
        self.ffmpeg_status.style().polish(self.ffmpeg_status)

    def _regen(self) -> None:
        if self.ipc:
            self.token_edit.setText(self.ipc.regenerate_token())
            self.pair_status.setText("New token created. Paired browsers must be paired again.")

    def _open_pairing(self) -> None:
        if self.ipc:
            self.ipc.open_pairing(60)
            self.pair_status.setText("Pairing is open for 60 seconds: click “Pair” in the extension options now.")

    def _save(self) -> None:
        s = self.db.set_setting
        s("download_dir", self.dir_edit.text().strip())
        s("theme", self.theme_box.currentData())
        s("minimize_to_tray", self.tray_chk.isChecked())
        s("start_minimized", self.min_chk.isChecked())
        s("clipboard_monitor", self.clip_chk.isChecked())
        s("floating_widget", self.float_chk.isChecked())
        s("category_folders", self.cat_chk.isChecked())
        s("max_connections", self.conn_box.currentData())
        s("max_active_downloads", self.active_spin.value())
        s("category_dirs", {c: e.text().strip() for c, e in self.cat_edits.items() if e.text().strip()})
        s("intercept_downloads", self.intercept_chk.isChecked())
        s("video_overlay", self.overlay_chk.isChecked())
        s("confirm_browser_downloads", self.confirm_chk.isChecked())
        s("intercept_min_size", self.min_size.value() * 1024 * 1024)
        s("intercept_extensions", [e.strip().lstrip(".").lower() for e in self.ext_edit.text().split(",") if e.strip()])
        s("intercept_exclude_domains", [d.strip().lower() for d in self.exclude_edit.toPlainText().splitlines() if d.strip()])
        s("ffmpeg_location", self.ffmpeg_edit.text().strip())
        self.bridge.call(self.bridge.manager.set_global_limit, self.rate.bytes())
        self.settings_changed.emit()
        self.accept()


class SpeedLimiterDialog(QDialog):
    def __init__(self, bridge: CoreBridge, selected: Sequence[int] = (), parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.bridge, self.selected = bridge, list(selected)
        self.setWindowTitle("Speed Limiter")
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.global_edit = RateEdit()
        self.global_edit.set_bytes(int(bridge.db.get_setting("global_speed_limit") or 0))
        form.addRow("All downloads", self.global_edit)
        self.sel_edit: Optional[RateEdit] = None
        if self.selected:
            self.sel_edit = RateEdit()
            first = bridge.db.get_download(self.selected[0])
            self.sel_edit.set_bytes(first.speed_limit if first else 0)
            form.addRow(f"Selected ({len(self.selected)})", self.sel_edit)
        lay.addLayout(form)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel, ok = QPushButton("Cancel"), QPushButton("OK")
        ok.setObjectName("primary")
        ok.setDefault(True)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self._save)

    def _save(self) -> None:
        mgr = self.bridge.manager
        self.bridge.db.set_setting("global_speed_limit", self.global_edit.bytes())
        self.bridge.call(mgr.set_global_limit, self.global_edit.bytes())
        if self.sel_edit is not None:
            for did in self.selected:
                self.bridge.call(mgr.set_download_limit, did, self.sel_edit.bytes())
        self.accept()


class SchedulerDialog(QDialog):
    """Queues: concurrency, start/stop schedule, days and the action after the queue finishes."""

    def __init__(self, bridge: CoreBridge, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.bridge, self.db = bridge, bridge.db
        self._current: Optional[int] = None
        self.setWindowTitle("Scheduler")
        self.setMinimumSize(640, 400)
        root = QHBoxLayout(self)

        left = QVBoxLayout()
        self.listing = QListWidget()
        self.listing.setMaximumWidth(190)
        left.addWidget(self.listing, 1)
        new, delete = QPushButton("New queue"), QPushButton("Delete queue")
        left.addWidget(new)
        left.addWidget(delete)
        root.addLayout(left)

        right = QVBoxLayout()
        form = QFormLayout()
        self.name_edit = QLineEdit()
        form.addRow("Name", self.name_edit)
        self.conc_spin = QSpinBox()
        self.conc_spin.setRange(1, 16)
        form.addRow("Simultaneous downloads", self.conc_spin)
        self.sched_chk = QCheckBox("Start and stop automatically")
        form.addRow("", self.sched_chk)
        self.start_edit = QTimeEdit(QTime(1, 0))
        self.stop_edit = QTimeEdit(QTime(6, 0))
        self.use_stop = QCheckBox("Stop at")
        t = QHBoxLayout()
        t.addWidget(self.start_edit)
        t.addSpacing(12)
        t.addWidget(self.use_stop)
        t.addWidget(self.stop_edit)
        t.addStretch(1)
        form.addRow("Start at", t)
        days = QHBoxLayout()
        self.day_chks = [QCheckBox(n) for n in DAY_NAMES]
        for c in self.day_chks:
            days.addWidget(c)
        form.addRow("Days", days)
        self.post_box = QComboBox()
        for label, value in POST_ACTIONS:
            self.post_box.addItem(label, value)
        form.addRow("When the queue finishes", self.post_box)
        right.addLayout(form)
        self.state_label = QLabel("")
        self.state_label.setObjectName("muted")
        right.addWidget(self.state_label)
        right.addStretch(1)
        row = QHBoxLayout()
        self.start_btn = QPushButton("Start queue now")
        self.stop_btn = QPushButton("Stop queue")
        row.addWidget(self.start_btn)
        row.addWidget(self.stop_btn)
        row.addStretch(1)
        close, apply = QPushButton("Close"), QPushButton("Apply")
        apply.setObjectName("primary")
        row.addWidget(close)
        row.addWidget(apply)
        right.addLayout(row)
        root.addLayout(right, 1)

        self.sched_chk.toggled.connect(self._sched_toggled)
        self.use_stop.toggled.connect(self.stop_edit.setEnabled)
        self.listing.currentItemChanged.connect(self._select)
        new.clicked.connect(self._new)
        delete.clicked.connect(self._delete)
        apply.clicked.connect(self._apply)
        close.clicked.connect(self._close)
        self.start_btn.clicked.connect(lambda: self._control("start"))
        self.stop_btn.clicked.connect(lambda: self._control("stop"))
        self._reload(select=DEFAULT_QUEUE_ID)

    # -- list handling

    def _reload(self, select: Optional[int] = None) -> None:
        self.listing.blockSignals(True)
        self.listing.clear()
        for q in self.db.list_queues():
            item = QListWidgetItem(q.name)
            item.setData(Qt.ItemDataRole.UserRole, q.id)
            self.listing.addItem(item)
            if q.id == select:
                self.listing.setCurrentItem(item)
        self.listing.blockSignals(False)
        self._current = None
        if self.listing.currentItem() is None and self.listing.count():
            self.listing.setCurrentRow(0)
        self._select(self.listing.currentItem(), None)

    def _select(self, item: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]) -> None:
        if self._current is not None and _prev is not None:
            self._save_current()
        if item is None:
            self._current = None
            return
        qid = item.data(Qt.ItemDataRole.UserRole)
        q = self.db.get_queue(qid)
        if q is None:
            return
        self._current = qid
        self._load(q)

    def _load(self, q: QueueRecord) -> None:
        self.name_edit.setText(q.name)
        self.conc_spin.setValue(q.max_concurrent)
        self.sched_chk.setChecked(bool(q.start_time))
        if q.start_time:
            self.start_edit.setTime(QTime.fromString(q.start_time, "HH:mm"))
        self.use_stop.setChecked(bool(q.stop_time))
        if q.stop_time:
            self.stop_edit.setTime(QTime.fromString(q.stop_time, "HH:mm"))
        for i, chk in enumerate(self.day_chks):
            chk.setChecked(bool(q.days & (1 << i)))
        self.post_box.setCurrentIndex(max(0, self.post_box.findData(q.post_action)))
        self._sched_toggled(self.sched_chk.isChecked())
        self.stop_edit.setEnabled(self.use_stop.isChecked() and self.sched_chk.isChecked())
        running = self.bridge.manager.is_running(q.id)
        self.state_label.setText("This queue is running." if running else "")
        self.name_edit.setEnabled(q.id != DEFAULT_QUEUE_ID)

    def _sched_toggled(self, on: bool) -> None:
        for w in (self.start_edit, self.use_stop, *self.day_chks):
            w.setEnabled(on)
        self.stop_edit.setEnabled(on and self.use_stop.isChecked())

    def _fields(self) -> dict:
        days = sum(1 << i for i, c in enumerate(self.day_chks) if c.isChecked())
        scheduled = self.sched_chk.isChecked()
        return {
            "max_concurrent": self.conc_spin.value(),
            "start_time": self.start_edit.time().toString("HH:mm") if scheduled else "",
            "stop_time": self.stop_edit.time().toString("HH:mm") if scheduled and self.use_stop.isChecked() else "",
            "days": days or 127,
            "post_action": self.post_box.currentData(),
            "enabled": True,
        }

    def _save_current(self) -> None:
        if self._current is None:
            return
        fields = self._fields()
        name = self.name_edit.text().strip()
        if name and self._current != DEFAULT_QUEUE_ID:
            fields["name"] = name
        self.bridge.call(self.bridge.manager.update_queue, self._current, **fields).result(5)

    # -- actions

    def _new(self) -> None:
        self._save_current()
        base, n = "Queue", 1
        names = {q.name for q in self.db.list_queues()}
        while f"{base} {n}" in names:
            n += 1
        qid = self.bridge.call(self.bridge.manager.create_queue, f"{base} {n}").result(5)
        self._reload(select=qid)

    def _delete(self) -> None:
        if self._current is None or self._current == DEFAULT_QUEUE_ID:
            self.state_label.setText("The main queue cannot be deleted.")
            return
        self.bridge.call(self.bridge.manager.delete_queue, self._current).result(10)
        self._current = None
        self._reload(select=DEFAULT_QUEUE_ID)

    def _apply(self) -> None:
        self._save_current()
        current = self._current
        self._reload(select=current)

    def _control(self, what: str) -> None:
        if self._current is None:
            return
        self._save_current()
        mgr = self.bridge.manager
        self.bridge.call(mgr.start_queue if what == "start" else mgr.stop_queue, self._current).result(10)
        q = self.db.get_queue(self._current)
        if q:
            self._load(q)

    def _close(self) -> None:
        self._save_current()
        self.accept()
