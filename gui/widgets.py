"""Reusable widgets: chunk visualizer, details panel, sidebar, notification bar."""

from __future__ import annotations

from typing import Optional, Sequence

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget, QGridLayout,
)

from core.database import Database, QueueRecord, Status
from core.engine import Snapshot
from core.utils import format_eta, format_size, format_speed

from . import theme
from .models import ACTIVE, DownloadModel, Row, format_last_try

CATEGORIES = ("Compressed", "Documents", "Music", "Programs", "Video")


class ChunkBar(QWidget):
    """One segment per connection, laid out across the file; each fills from its start to
    its current position - the real-time equivalent of IDM's per-connection progress strip.
    Segments appear and split live as the engine steals ranges from slow connections."""

    GAP = 2

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._chunks: tuple[tuple[int, int, int], ...] = ()
        self._total = 0
        self.setMinimumHeight(16)
        self.setMaximumHeight(16)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_chunks(self, chunks: Sequence[tuple[int, int, int]], total: int, active: bool) -> None:
        self._chunks = tuple(chunks)
        self._total = total
        self._active = active
        self.update()

    def segments(self, width: float) -> list[tuple[float, float, float]]:
        """``(x, w, fill_fraction)`` for each chunk, for a bar ``width`` px wide (testable)."""
        chunks = [c for c in self._chunks if c[1] >= c[0] or c[1] < 0]
        if not chunks:
            return []
        total = self._total if self._total > 0 else max(c[2] for c in chunks) or 1
        usable = width - self.GAP * (len(chunks) - 1)
        out = []
        x = 0.0
        for start, end, pos in sorted(chunks):
            end = end if end >= 0 else total - 1
            span = max(1, end - start + 1)
            w = max(1.0, usable * span / total)
            out.append((x, w, max(0.0, min(1.0, (pos - start) / span))))
            x += w + self.GAP
        return out

    def paintEvent(self, _event: object) -> None:
        t = theme.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        h = self.height()
        segs = self.segments(self.width())
        if not segs:
            p.setPen(QPen(QColor(t.border), 1))
            p.setBrush(QColor(t.track))
            p.drawRect(QRectF(0.5, 0.5, self.width() - 1, h - 1))
            return
        for x, w, frac in segs:
            rect = QRectF(x, 0, w, h)
            p.setPen(QPen(QColor(t.border), 1))
            p.setBrush(QColor(t.track))
            p.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
            if frac > 0:
                color = t.accent if getattr(self, "_active", False) else t.text_muted
                p.fillRect(QRectF(x + 1, 1, (w - 2) * frac, h - 2), QColor(color))

    def sizeHint(self) -> QSize:
        return QSize(300, 16)


class DetailsPanel(QWidget):
    """Bottom panel for the selected download: connection strip plus a compact fact grid."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("details")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 12, 8)
        outer.setSpacing(6)
        self.title = QLabel("No download selected")
        self.title.setObjectName("heading")
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(self.title)
        self.bar = ChunkBar()
        outer.addWidget(self.bar)
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(2)
        self._values: dict[str, QLabel] = {}
        fields = [
            ("URL", 0, 0, 3), ("Save to", 1, 0, 3),
            ("Status", 2, 0, 1), ("Size", 2, 1, 1), ("Downloaded", 2, 2, 1),
            ("Transfer rate", 3, 0, 1), ("Time left", 3, 1, 1), ("Connections", 3, 2, 1),
            ("Resume", 4, 0, 1), ("Last try", 4, 1, 1), ("Category", 4, 2, 1),
        ]
        font = theme.tabular(self.font())
        for name, r, c, span in fields:
            cell = QWidget()
            lay = QHBoxLayout(cell)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(8)
            key = QLabel(name)
            key.setObjectName("muted")
            key.setMinimumWidth(78)
            val = QLabel("")
            val.setFont(font)
            val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            val.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            val.setMinimumWidth(10)
            lay.addWidget(key)
            lay.addWidget(val, 1)
            grid.addWidget(cell, r, c, 1, span)
            self._values[name] = val
        for col in range(3):
            grid.setColumnStretch(col, 1)
        outer.addLayout(grid)
        outer.addStretch(1)

    def clear(self, message: str = "No download selected") -> None:
        self.title.setText(message)
        self.bar.set_chunks((), 0, False)
        for v in self._values.values():
            v.setText("")

    def show_row(self, row: Row) -> None:
        rec, snap = row.rec, row.snap
        self.title.setText(rec.filename)
        active = row.status in ACTIVE
        chunks = snap.chunks if snap else ()
        if not chunks and row.total > 0 and row.status == Status.COMPLETED:
            chunks = ((0, row.total - 1, row.total),)
        self.bar.set_chunks(chunks, row.total, active)
        v = self._values
        v["URL"].setText(rec.url)
        v["Save to"].setText(rec.save_dir)
        v["Status"].setText(row.status_text)
        v["Size"].setText(format_size(row.total) if row.total >= 0 else "Unknown")
        v["Downloaded"].setText(format_size(row.downloaded))
        v["Transfer rate"].setText(format_speed(row.speed) or "-")
        v["Time left"].setText(format_eta(row.eta) or "-")
        v["Connections"].setText(str(snap.connections) if snap and active else "-")
        resumable = rec.accepts_ranges
        v["Resume"].setText("Unknown" if resumable is None else ("Yes" if resumable else "No") if rec.kind == "http" else "Yes (yt-dlp)")
        v["Last try"].setText(format_last_try(rec.last_try) or "-")
        v["Category"].setText(rec.category or "-")


class Sidebar(QTreeWidget):
    """All Downloads (+ categories) / Unfinished / Finished / Queues (+ each queue)."""

    filter_changed = Signal(str, object)  # kind, value
    queue_menu_requested = Signal(int, object)  # queue id, global position

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setUniformRowHeights(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context)
        self._items: dict[tuple[str, object], QTreeWidgetItem] = {}
        self._labels: dict[tuple[str, object], str] = {}
        self._build([])
        self.currentItemChanged.connect(self._selected)

    def _add(self, parent: Optional[QTreeWidgetItem], label: str, kind: str, value: object = None) -> QTreeWidgetItem:
        item = QTreeWidgetItem([label])
        item.setData(0, Qt.ItemDataRole.UserRole, (kind, value))
        (parent.addChild(item) if parent else self.addTopLevelItem(item))
        self._items[(kind, value)] = item
        self._labels[(kind, value)] = label
        return item

    def _build(self, queues: Sequence[QueueRecord]) -> None:
        current = self.currentItem().data(0, Qt.ItemDataRole.UserRole) if self.currentItem() else ("all", None)
        self.blockSignals(True)
        self.clear()
        self._items.clear()
        self._labels.clear()
        all_item = self._add(None, "All Downloads", "all")
        for cat in CATEGORIES:
            self._add(all_item, cat, "category", cat)
        self._add(None, "Unfinished", "unfinished")
        self._add(None, "Finished", "finished")
        q_item = self._add(None, "Queues", "queues")
        for q in queues:
            self._add(q_item, q.name, "queue", q.id)
        self.expandAll()
        target = self._items.get(tuple(current)) or all_item  # type: ignore[arg-type]
        self.setCurrentItem(target)
        self.blockSignals(False)

    def set_queues(self, queues: Sequence[QueueRecord]) -> None:
        self._build(queues)

    def update_counts(self, model: DownloadModel, running_queues: set[int]) -> None:
        counts: dict[tuple[str, object], int] = {k: 0 for k in self._items}
        for row in model.rows():
            counts[("all", None)] += 1
            if (("category", row.rec.category)) in counts:
                counts[("category", row.rec.category)] += 1
            counts["unfinished", None] += row.status != Status.COMPLETED
            counts["finished", None] += row.status == Status.COMPLETED
            if row.rec.queue_id is not None and ("queue", row.rec.queue_id) in counts:
                counts[("queue", row.rec.queue_id)] += 1
        for key, item in self._items.items():
            if key[0] == "queues":
                continue
            label = self._labels[key]
            if key[0] == "queue" and key[1] in running_queues:
                label += " (running)"
            item.setText(0, f"{label}  {counts[key]}" if counts[key] else label)

    def _selected(self, item: Optional[QTreeWidgetItem], _prev: object = None) -> None:
        if item is None:
            return
        kind, value = item.data(0, Qt.ItemDataRole.UserRole)
        if kind == "queues":
            kind = "queue_any"
        self.filter_changed.emit(kind, value)

    def _context(self, pos: object) -> None:
        item = self.itemAt(pos)  # type: ignore[arg-type]
        if item is None:
            return
        kind, value = item.data(0, Qt.ItemDataRole.UserRole)
        if kind == "queue":
            self.queue_menu_requested.emit(int(value), self.viewport().mapToGlobal(pos))  # type: ignore[arg-type]


class NotificationBar(QFrame):
    """Thin inline bar under the toolbar (clipboard links, errors) - no popups."""

    accepted = Signal()
    dismissed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("banner")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 5, 8, 5)
        self.label = QLabel("")
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.action = QPushButton("Download")
        self.action.setObjectName("primary")
        self.close_btn = QPushButton("Dismiss")
        lay.addWidget(self.label, 1)
        lay.addWidget(self.action)
        lay.addWidget(self.close_btn)
        self.action.clicked.connect(self.accepted)
        self.close_btn.clicked.connect(self._dismiss)
        self.hide()

    def show_message(self, text: str, action: Optional[str] = "Download") -> None:
        self.label.setText(text)
        self.action.setVisible(action is not None)
        if action:
            self.action.setText(action)
        self.show()

    def _dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()
