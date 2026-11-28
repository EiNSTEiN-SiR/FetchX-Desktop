"""System tray icon, floating speed pill and clipboard monitor."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QObject, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFontMetrics, QGuiApplication, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from core.utils import extract_urls, format_speed, looks_downloadable

from . import icons, theme


class TrayIcon(QSystemTrayIcon):
    """Tray menu: Show / Add URL / Stop All / Exit. Click toggles the main window."""

    show_requested = Signal()
    add_requested = Signal()
    stop_all_requested = Signal()
    quit_requested = Signal()

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(icons.app_icon(), parent)
        self.setToolTip("FetchX")
        menu = QMenu()
        for text, signal in (
            ("Open FetchX", self.show_requested), ("Add URL…", self.add_requested),
            ("Stop All", self.stop_all_requested),
        ):
            act = QAction(text, menu)
            act.triggered.connect(signal)
            menu.addAction(act)
        menu.addSeparator()
        quit_act = QAction("Exit", menu)
        quit_act.triggered.connect(self.quit_requested)
        menu.addAction(quit_act)
        self._menu = menu  # keep alive
        self.setContextMenu(menu)
        self.activated.connect(self._activated)

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_requested.emit()

    def set_speed(self, text: str) -> None:
        self.setToolTip(f"FetchX  {text}" if text else "FetchX")

    def notify(self, title: str, message: str) -> None:
        if self.supportsMessages():
            self.showMessage(title, message, QSystemTrayIcon.MessageIcon.NoIcon, 4000)


class FloatingSpeedWidget(QWidget):
    """Compact always-on-top pill with the current transfer rate. Drag to move; double-click
    opens the main window; right-click hides it."""

    activated = Signal()
    hide_requested = Signal()
    moved = Signal(QPoint)

    def __init__(self) -> None:
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._text = "0 KB/s"
        self._count = 0
        self._drag: Optional[QPoint] = None
        self.setToolTip("FetchX transfer rate - drag to move, double-click to open")
        self._resize()

    def update_rate(self, speed: float, active: int) -> None:
        self._text = format_speed(speed) or "Idle"
        self._count = active
        self._resize()
        self.update()

    def _resize(self) -> None:
        fm = QFontMetrics(theme.tabular(self.font()))
        label = self._label()
        self.setFixedSize(QSize(fm.horizontalAdvance(label) + 28, fm.height() + 12))

    def _label(self) -> str:
        return f"{self._text}  ·  {self._count}" if self._count else self._text

    def paintEvent(self, _e: object) -> None:
        t = theme.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(t.border), 1))
        p.setBrush(QColor(t.surface))
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        p.setFont(theme.tabular(self.font()))
        p.setPen(QColor(t.text))
        p.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), self._label())

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        elif e.button() == Qt.MouseButton.RightButton:
            self.hide_requested.emit()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._drag is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        if self._drag is not None:
            self._drag = None
            self.moved.emit(self.pos())

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:
        self.activated.emit()


class ClipboardMonitor(QObject):
    """Emits when the clipboard receives a link that looks like a downloadable file."""

    link_found = Signal(list)  # list[str]

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.enabled = False
        self._seen: set[str] = set()
        self._ignore: Optional[str] = None
        self._clipboard = QGuiApplication.clipboard()
        self._clipboard.dataChanged.connect(self._changed)

    def set_enabled(self, on: bool) -> None:
        self.enabled = on

    def ignore_next(self, text: str) -> None:
        """Call before FetchX itself copies something (e.g. "Copy address")."""
        self._ignore = text

    def forget(self) -> None:
        self._seen.clear()

    def _changed(self) -> None:
        if not self.enabled:
            return
        text = self._clipboard.text()
        if not text or len(text) > 20000:
            return
        if self._ignore is not None and text == self._ignore:
            self._ignore = None
            return
        urls = [u for u in extract_urls(text) if looks_downloadable(u) and u not in self._seen]
        if urls:
            self._seen.update(urls)
            self.link_found.emit(urls)
