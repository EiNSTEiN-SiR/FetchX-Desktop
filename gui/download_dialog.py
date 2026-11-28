"""Add URL dialog (single, batch pattern or list; plain files or videos) and Refresh Address dialog."""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPlainTextEdit, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget, QAbstractItemView,
)

from core.database import QueueRecord
from core.utils import expand_batch, extract_urls, format_size
from core.video_grabber import FormatChoice, VideoInfo, classify_url

from .bridge import CoreBridge

SPEED_UNITS = (("KB/s", 1024), ("MB/s", 1024 * 1024))


@dataclass(slots=True)
class AddResult:
    """What the user asked for; the main window turns it into ``manager.add`` calls."""

    urls: list[str]
    mode: str  # now | queue | later
    save_dir: Optional[str]  # None = automatic (by file type)
    filename: Optional[str]
    queue_id: Optional[int]
    connections: int
    speed_limit: int
    headers: dict[str, str] = field(default_factory=dict)
    info: Optional[VideoInfo] = None
    choice: Optional[FormatChoice] = None
    description: str = ""


def parse_urls(text: str) -> list[str]:
    """Every URL in the box, expanding ``[01-50]`` batch patterns. Raises ValueError if too many."""
    urls: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for candidate in (expand_batch(line) if "[" in line else [line]):
            urls.extend(extract_urls(candidate))
    return list(dict.fromkeys(urls))


class AddDialog(QDialog):
    def __init__(
        self,
        bridge: CoreBridge,
        parent: Optional[QWidget] = None,
        *,
        urls: Optional[list[str]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.db = bridge.db
        self.result_data: Optional[AddResult] = None
        self._info: Optional[VideoInfo] = None
        self._probe_token = 0
        self._probe_url = ""
        self.setWindowTitle("Add Download")
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        head = QHBoxLayout()
        label = QLabel("Address (one per line; batch patterns like file[01-50].zip are expanded)")
        label.setObjectName("muted")
        head.addWidget(label, 1)
        self.import_btn = QPushButton("Import list…")
        self.import_btn.setObjectName("link")
        self.import_btn.clicked.connect(self._import_list)
        head.addWidget(self.import_btn)
        root.addLayout(head)

        self.url_edit = QPlainTextEdit()
        self.url_edit.setFixedHeight(64)
        self.url_edit.setPlaceholderText("https://example.com/file.zip")
        root.addWidget(self.url_edit)

        probe_row = QHBoxLayout()
        self.check_btn = QPushButton("Check")
        self.check_btn.clicked.connect(self.probe)
        self.info_label = QLabel("")
        self.info_label.setObjectName("muted")
        self.info_label.setWordWrap(True)
        probe_row.addWidget(self.check_btn)
        probe_row.addWidget(self.info_label, 1)
        root.addLayout(probe_row)

        self.formats = QTableWidget(0, 5)
        self.formats.setHorizontalHeaderLabels(["Quality", "FPS", "Codec", "Container", "Size"])
        self.formats.verticalHeader().hide()
        self.formats.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.formats.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.formats.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.formats.setShowGrid(False)
        self.formats.setFixedHeight(170)
        hh = self.formats.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c in range(1, 5):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.formats.hide()
        root.addWidget(self.formats)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(12)
        self.auto_dir = QCheckBox("Choose the folder by file type")
        self.auto_dir.setChecked(True)
        self.auto_dir.toggled.connect(self._auto_toggled)
        form.addRow("", self.auto_dir)
        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit(self.db.get_setting("last_save_dir") or self.db.get_setting("download_dir") or "")
        self.dir_edit.setPlaceholderText(os.path.join(os.path.expanduser("~"), "Downloads"))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse)
        form.addRow("Save to", dir_row)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Automatic")
        form.addRow("File name", self.name_edit)

        opts = QHBoxLayout()
        self.queue_box = QComboBox()
        self.queue_box.addItem("None", None)
        for q in self.db.list_queues():
            self.queue_box.addItem(q.name, q.id)
        self.conn_box = QComboBox()
        self.conn_box.addItem("Default", 0)
        for n in (8, 16, 32):
            self.conn_box.addItem(f"{n} connections", n)
        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(0, 1_000_000)
        self.limit_spin.setSpecialValueText("Unlimited")
        self.limit_unit = QComboBox()
        for name, _ in SPEED_UNITS:
            self.limit_unit.addItem(name)
        opts.addWidget(QLabel("Queue"))
        opts.addWidget(self.queue_box)
        opts.addSpacing(12)
        opts.addWidget(QLabel("Connections"))
        opts.addWidget(self.conn_box)
        opts.addSpacing(12)
        opts.addWidget(QLabel("Limit"))
        opts.addWidget(self.limit_spin)
        opts.addWidget(self.limit_unit)
        opts.addStretch(1)
        form.addRow("", opts)
        root.addLayout(form)

        self.adv_toggle = QPushButton("Advanced ▸")
        self.adv_toggle.setObjectName("link")
        self.adv_toggle.clicked.connect(self._toggle_advanced)
        root.addWidget(self.adv_toggle)
        self.adv = QWidget()
        af = QFormLayout(self.adv)
        af.setContentsMargins(0, 0, 0, 0)
        self.referer = QLineEdit()
        self.cookie = QLineEdit()
        self.agent = QLineEdit()
        self.user = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.description = QLineEdit()
        af.addRow("Referer", self.referer)
        af.addRow("Cookie", self.cookie)
        af.addRow("User agent", self.agent)
        af.addRow("User name", self.user)
        af.addRow("Password", self.password)
        af.addRow("Description", self.description)
        self.adv.hide()
        root.addWidget(self.adv)

        self.error = QLabel("")
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        root.addWidget(self.error)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.later_btn = QPushButton("Download Later")
        self.queue_btn = QPushButton("Add to Queue")
        self.now_btn = QPushButton("Download Now")
        self.now_btn.setObjectName("primary")
        self.now_btn.setDefault(True)
        cancel = QPushButton("Cancel")
        for b in (cancel, self.later_btn, self.queue_btn, self.now_btn):
            buttons.addWidget(b)
        root.addLayout(buttons)
        cancel.clicked.connect(self.reject)
        self.now_btn.clicked.connect(lambda: self._accept("now"))
        self.queue_btn.clicked.connect(lambda: self._accept("queue"))
        self.later_btn.clicked.connect(lambda: self._accept("later"))

        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(600)
        self._probe_timer.timeout.connect(self.probe)
        self.url_edit.textChanged.connect(self._text_changed)

        if headers:
            self.referer.setText(headers.get("Referer", ""))
            self.cookie.setText(headers.get("Cookie", ""))
            self.agent.setText(headers.get("User-Agent", ""))
        if urls:
            self.url_edit.setPlainText("\n".join(urls))
        self._auto_toggled(True)

    # -- small UI handlers

    def _auto_toggled(self, on: bool) -> None:
        self.dir_edit.setEnabled(not on)

    def _toggle_advanced(self) -> None:
        show = not self.adv.isVisible()
        self.adv.setVisible(show)
        self.adv_toggle.setText("Advanced ▾" if show else "Advanced ▸")
        self.adjustSize()

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Save to", self.dir_edit.text())
        if path:
            self.dir_edit.setText(path)
            self.auto_dir.setChecked(False)

    def _import_list(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import URL list", "", "Text files (*.txt *.list);;All files (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as exc:
            self.error.setText(f"Cannot read file: {exc}")
            return
        urls = extract_urls(text)
        self.url_edit.setPlainText("\n".join(urls))
        self.url_edit.setFixedHeight(120 if len(urls) > 3 else 64)
        self.info_label.setText(f"{len(urls)} address(es) loaded")

    def _text_changed(self) -> None:
        self.error.setText("")
        self._probe_timer.start()

    # -- building the request

    def _headers(self) -> dict[str, str]:
        h: dict[str, str] = {}
        for name, box in (("Referer", self.referer), ("Cookie", self.cookie), ("User-Agent", self.agent)):
            if box.text().strip():
                h[name] = box.text().strip()
        if self.user.text():
            token = base64.b64encode(f"{self.user.text()}:{self.password.text()}".encode()).decode()
            h["Authorization"] = f"Basic {token}"
        return h

    def _speed_limit(self) -> int:
        return self.limit_spin.value() * SPEED_UNITS[self.limit_unit.currentIndex()][1]

    def _urls(self) -> list[str]:
        return parse_urls(self.url_edit.toPlainText())

    # -- probing

    def probe(self) -> None:
        """Look at the first address: file name/size for downloads, format list for videos."""
        try:
            urls = self._urls()
        except ValueError as exc:
            self.info_label.setText(str(exc))
            return
        if not urls:
            self.info_label.setText("")
            self.formats.hide()
            self._info = None
            return
        if len(urls) > 1:
            self.formats.hide()
            self._info = None
            self.info_label.setText(f"{len(urls)} addresses")
            return
        url = urls[0]
        if url == self._probe_url and (self._info or self.info_label.text()):
            return
        self._probe_url = url
        self._probe_token += 1
        token = self._probe_token
        self.info_label.setText("Checking…")
        self.formats.hide()
        self._info = None
        headers = self._headers()
        kind = classify_url(url)
        if kind:
            fut_coro = self.bridge.manager.grabber.probe(url, headers or None) if self.bridge.manager.grabber else None
        else:
            fut_coro = self.bridge.manager.engine.probe(url, headers)
        if fut_coro is None:
            self.info_label.setText("")
            return
        self.bridge.run(
            fut_coro,
            on_done=lambda res, t=token: self._probe_done(t, res),
            on_error=lambda exc, t=token: self._probe_failed(t, exc),
        )

    def _probe_done(self, token: int, result: object) -> None:
        if token != self._probe_token:
            return
        if isinstance(result, VideoInfo):
            self._show_video(result)
            return
        size = format_size(result.size) if result.size >= 0 else "unknown size"  # type: ignore[attr-defined]
        resume = "resumable" if result.accept_ranges else "no resume support"  # type: ignore[attr-defined]
        self.info_label.setText(f"{result.filename}  ·  {size}  ·  {resume}")  # type: ignore[attr-defined]
        if not self.name_edit.text():
            self.name_edit.setPlaceholderText(result.filename)  # type: ignore[attr-defined]

    def _probe_failed(self, token: int, exc: BaseException) -> None:
        if token == self._probe_token:
            self.info_label.setText("")
            self.error.setText(f"Could not check this address: {exc}")

    def _show_video(self, info: VideoInfo) -> None:
        self._info = info
        mins = int(info.duration // 60)
        meta = f"{info.title}" + (f"  ·  {mins}:{int(info.duration % 60):02d}" if info.duration else "")
        warn = "" if info.ffmpeg else "  ·  FFmpeg not found: only single-file formats are listed"
        self.info_label.setText(meta + warn)
        self.formats.setRowCount(len(info.choices))
        for r, c in enumerate(info.choices):
            quality = (
                "Best available" if c.key == "best" else "Audio only" if c.kind == "audio"
                else (f"{c.height}p" if c.height else "Original")
            )
            cells = [
                quality,
                str(c.fps) if c.fps else "",
                c.codec if c.kind == "video" else (c.audio_codec.upper() or c.codec),
                c.container.upper() if c.container else "",
                format_size(c.size) if c.size else "",
            ]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col in (1, 4):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.formats.setItem(r, col, item)
        self.formats.selectRow(0)
        self.formats.show()
        self.adjustSize()

    # -- accept

    def _accept(self, mode: str) -> None:
        try:
            urls = self._urls()
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        if not urls:
            self.error.setText("Enter at least one valid http(s) address.")
            return
        choice = None
        info = self._info if len(urls) == 1 else None
        if info is not None:
            row = self.formats.currentRow()
            choice = info.choices[row] if 0 <= row < len(info.choices) else None
        save_dir = None
        if not self.auto_dir.isChecked():
            save_dir = self.dir_edit.text().strip() or None
            if save_dir:
                self.db.set_setting("last_save_dir", save_dir)
        self.result_data = AddResult(
            urls=urls, mode=mode, save_dir=save_dir,
            filename=self.name_edit.text().strip() or None if len(urls) == 1 else None,
            queue_id=self.queue_box.currentData(), connections=self.conn_box.currentData(),
            speed_limit=self._speed_limit(), headers=self._headers(), info=info, choice=choice,
            description=self.description.text().strip(),
        )
        self.accept()


class RefreshAddressDialog(QDialog):
    """"Refresh Download Address": point an expired download at a fresh link."""

    def __init__(self, filename: str, old_url: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Refresh Download Address")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        intro = QLabel(
            f"The link for {filename} was rejected or has expired. Open the download page again, "
            "copy the new link and paste it here. Progress is kept if the file is the same size."
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.url_edit = QLineEdit(old_url)
        self.url_edit.selectAll()
        lay.addWidget(self.url_edit)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        ok = QPushButton("Refresh and Resume")
        ok.setObjectName("primary")
        ok.setDefault(True)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)

    @property
    def url(self) -> str:
        return self.url_edit.text().strip()
