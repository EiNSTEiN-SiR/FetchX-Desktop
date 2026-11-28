"""Table model, filter proxy and progress delegate for the download list."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QRectF, QSortFilterProxyModel, Qt,
)
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from core.database import Database, DownloadRecord, Status
from core.engine import EngineEvent, Snapshot
from core.utils import format_eta, format_size, format_speed

from . import theme

COLUMNS = ["File Name", "Size", "Status", "Time Left", "Transfer Rate", "Last Try", "Description"]
COL_NAME, COL_SIZE, COL_STATUS, COL_ETA, COL_RATE, COL_LAST, COL_DESC = range(7)
RIGHT_ALIGNED = {COL_SIZE, COL_ETA, COL_RATE}

SORT_ROLE = Qt.ItemDataRole.UserRole
FRACTION_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2
ID_ROLE = Qt.ItemDataRole.UserRole + 3

ACTIVE = {Status.CONNECTING, Status.DOWNLOADING}
UNFINISHED = {Status.QUEUED, Status.CONNECTING, Status.DOWNLOADING, Status.PAUSED, Status.ERROR, Status.EXPIRED}

STATUS_LABELS = {
    Status.QUEUED: "Queued", Status.CONNECTING: "Connecting", Status.PAUSED: "Paused",
    Status.COMPLETED: "Complete", Status.ERROR: "Error", Status.EXPIRED: "Link expired",
}


@dataclass(slots=True)
class Row:
    rec: DownloadRecord
    snap: Optional[Snapshot] = None

    # -- derived values (prefer the live snapshot over the stored record)

    @property
    def status(self) -> Status:
        return self.snap.status if self.snap else self.rec.status

    @property
    def total(self) -> int:
        return self.snap.total if self.snap and self.snap.total > 0 else self.rec.total_size

    @property
    def downloaded(self) -> int:
        return self.snap.downloaded if self.snap else self.rec.downloaded

    @property
    def speed(self) -> float:
        return self.snap.speed if self.snap and self.status in ACTIVE else 0.0

    @property
    def eta(self) -> Optional[float]:
        return self.snap.eta if self.snap and self.status in ACTIVE else None

    @property
    def fraction(self) -> float:
        """0..1, or -1 when unknown/not applicable."""
        if self.status == Status.COMPLETED:
            return 1.0
        total = self.total
        return min(1.0, self.downloaded / total) if total > 0 else -1.0

    @property
    def status_text(self) -> str:
        st = self.status
        if st == Status.DOWNLOADING:
            note = self.snap.note if self.snap and self.snap.note else ""
            if note:
                return note
            f = self.fraction
            return f"{f * 100:.1f}%" if f >= 0 else "Downloading"
        if st in (Status.PAUSED, Status.QUEUED) and self.fraction > 0:
            return f"{STATUS_LABELS[st]}  {self.fraction * 100:.1f}%"
        if st == Status.ERROR and self.rec.error:
            return f"Error: {self.rec.error}"
        return STATUS_LABELS.get(st, st.value.title())


def format_last_try(ts: Optional[float]) -> str:
    if not ts:
        return ""
    dt = datetime.fromtimestamp(ts)
    now = datetime.now()
    return dt.strftime("%H:%M") if dt.date() == now.date() else dt.strftime("%b %d %H:%M")


class DownloadModel(QAbstractTableModel):
    def __init__(self, db: Database, parent: Any = None) -> None:
        super().__init__(parent)
        self.db = db
        self._rows: list[Row] = []
        self._index: dict[int, int] = {}
        self._font_numbers: Any = None
        self.reload()

    # -- data loading / events

    def reload(self) -> None:
        self.beginResetModel()
        self._rows = [Row(r) for r in self.db.list_downloads()]
        self._index = {row.rec.id: i for i, row in enumerate(self._rows)}
        self.endResetModel()

    def apply_event(self, ev: EngineEvent) -> None:
        did = ev.download_id
        if ev.kind == "removed":
            self._remove(did)
            return
        if ev.kind not in ("added", "status", "updated", "progress"):
            return
        pos = self._index.get(did)
        if ev.kind == "progress":
            if pos is not None and ev.snapshot is not None:
                self._rows[pos].snap = ev.snapshot
                self._touch(pos)
            return
        rec = self.db.get_download(did)
        if rec is None:
            self._remove(did)
            return
        if pos is None:
            self.beginInsertRows(QModelIndex(), len(self._rows), len(self._rows))
            self._rows.append(Row(rec, ev.snapshot))
            self._index[did] = len(self._rows) - 1
            self.endInsertRows()
            return
        row = self._rows[pos]
        row.rec = rec
        if rec.status in ACTIVE:
            row.snap = ev.snapshot or row.snap
        else:
            row.snap = None  # idle rows show the stored record, never a stale live snapshot
        self._touch(pos)

    def _remove(self, did: int) -> None:
        pos = self._index.pop(did, None)
        if pos is None:
            return
        self.beginRemoveRows(QModelIndex(), pos, pos)
        del self._rows[pos]
        self.endRemoveRows()
        self._index = {row.rec.id: i for i, row in enumerate(self._rows)}

    def _touch(self, pos: int) -> None:
        self.dataChanged.emit(self.index(pos, 0), self.index(pos, len(COLUMNS) - 1))

    # -- accessors

    def row_for(self, did: int) -> Optional[Row]:
        pos = self._index.get(did)
        return self._rows[pos] if pos is not None else None

    def rows(self) -> list[Row]:
        return self._rows

    def total_speed(self) -> float:
        return sum(r.speed for r in self._rows)

    def active_count(self) -> int:
        return sum(1 for r in self._rows if r.status in ACTIVE)

    # -- QAbstractTableModel

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                return COLUMNS[section]
            if role == Qt.ItemDataRole.TextAlignmentRole:
                align = Qt.AlignmentFlag.AlignRight if section in RIGHT_ALIGNED else Qt.AlignmentFlag.AlignLeft
                return int(align | Qt.AlignmentFlag.AlignVCenter)
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row, col = self._rows[index.row()], index.column()
        rec = row.rec
        if role == ID_ROLE:
            return rec.id
        if role == STATUS_ROLE:
            return str(row.status)
        if role == FRACTION_ROLE:
            return row.fraction
        if role == Qt.ItemDataRole.TextAlignmentRole:
            align = Qt.AlignmentFlag.AlignRight if col in RIGHT_ALIGNED else Qt.AlignmentFlag.AlignLeft
            return int(align | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.FontRole and col in RIGHT_ALIGNED | {COL_STATUS, COL_LAST}:
            if self._font_numbers is None:
                from PySide6.QtWidgets import QApplication
                self._font_numbers = theme.tabular(QApplication.font())
            return self._font_numbers
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == COL_STATUS and row.status in (Status.ERROR, Status.EXPIRED):
                return QColor(theme.current().danger)
            if col in (COL_LAST, COL_DESC):
                return QColor(theme.current().text_muted)
            return None
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == COL_NAME:
                return f"{rec.url}\n{rec.path}"
            if col == COL_STATUS and rec.error:
                return rec.error
            return None
        if role == SORT_ROLE:
            return {
                COL_NAME: rec.filename.lower(), COL_SIZE: row.total, COL_STATUS: (row.fraction, str(row.status)),
                COL_ETA: row.eta if row.eta is not None else 1e18, COL_RATE: row.speed,
                COL_LAST: rec.last_try or 0.0, COL_DESC: (rec.description or str(rec.extra.get("title", ""))).lower(),
            }[col]
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_NAME:
                return rec.filename
            if col == COL_SIZE:
                return format_size(row.total) if row.total >= 0 else ""
            if col == COL_STATUS:
                return row.status_text
            if col == COL_ETA:
                return format_eta(row.eta)
            if col == COL_RATE:
                return format_speed(row.speed)
            if col == COL_LAST:
                return format_last_try(rec.last_try)
            if col == COL_DESC:
                return rec.description or str(rec.extra.get("title", ""))
        return None


def _refilter_compat(model: QSortFilterProxyModel) -> None:
    # beginFilterChange/endFilterChange replace invalidateFilter from PySide6 6.9; 6.6+ is supported.
    if hasattr(model, "beginFilterChange"):
        model.beginFilterChange()
        model.endFilterChange()
    else:
        model.invalidateFilter()


class DownloadFilter(QSortFilterProxyModel):
    """Sidebar selection + search box."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setSortRole(SORT_ROLE)
        self.setDynamicSortFilter(True)
        self._kind = "all"
        self._value: Any = None
        self._text = ""

    def set_filter(self, kind: str, value: Any = None) -> None:
        self._kind, self._value = kind, value
        _refilter_compat(self)

    def set_text(self, text: str) -> None:
        self._text = text.strip().lower()
        _refilter_compat(self)

    def accepts(self, row: Row) -> bool:
        rec, kind = row.rec, self._kind
        if kind == "category" and rec.category != self._value:
            return False
        if kind == "unfinished" and row.status not in UNFINISHED:
            return False
        if kind == "finished" and row.status != Status.COMPLETED:
            return False
        if kind == "queue" and rec.queue_id != self._value:
            return False
        if self._text and self._text not in rec.filename.lower() and self._text not in rec.url.lower():
            return False
        return True

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model: DownloadModel = self.sourceModel()  # type: ignore[assignment]
        return self.accepts(model.rows()[source_row])


class ProgressDelegate(QStyledItemDelegate):
    """Flat 1px-bordered progress bar with the percentage inside (Status column)."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        fraction = index.data(FRACTION_ROLE)
        status = index.data(STATUS_ROLE)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        t = theme.current()
        painter.save()
        if selected:
            painter.fillRect(option.rect, QColor(t.selection))
        partial = status in (str(Status.ERROR), str(Status.EXPIRED)) and (fraction or 0) > 0
        show_bar = (status in (str(Status.DOWNLOADING), str(Status.PAUSED)) and fraction is not None and fraction >= 0) or partial
        if not show_bar:
            painter.restore()
            super().paint(painter, option, index)
            return
        pad_x, pad_y = 6, 5
        bar = QRectF(option.rect.adjusted(pad_x, pad_y, -pad_x, -pad_y - 1))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(QPen(QColor(t.border), 1))
        painter.setBrush(QColor(t.track))
        painter.drawRect(bar.adjusted(0.5, 0.5, -0.5, -0.5))
        if fraction and fraction > 0:
            fill = QRectF(bar.left() + 1, bar.top() + 1, (bar.width() - 2) * fraction, bar.height() - 2)
            color = t.accent if status == str(Status.DOWNLOADING) else t.text_muted
            if status in (str(Status.ERROR), str(Status.EXPIRED)):
                color = t.danger
            painter.fillRect(fill, QColor(color))
        text = index.data(Qt.ItemDataRole.DisplayRole) or ""
        painter.setFont(index.data(Qt.ItemDataRole.FontRole) or option.font)
        # draw the label twice, clipped to the filled / empty halves, so it stays legible on both
        filled_w = (bar.width() - 2) * max(0.0, fraction or 0.0)
        flags = int(Qt.AlignmentFlag.AlignCenter)
        painter.setPen(QColor(t.accent_text))
        painter.setClipRect(QRectF(bar.left() + 1, bar.top(), filled_w, bar.height()))
        painter.drawText(bar, flags, text)
        painter.setPen(QColor(t.text))
        painter.setClipRect(QRectF(bar.left() + 1 + filled_w, bar.top(), bar.width(), bar.height()))
        painter.drawText(bar, flags, text)
        painter.restore()
