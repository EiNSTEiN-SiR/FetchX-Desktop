"""Monoline toolbar icons drawn with QPainter, so they follow the theme colour and need no assets."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

_SIZE = 20  # logical px
_SCALE = 2  # rendered at 2x for crisp edges on high-DPI


def _plus(p: QPainter) -> None:
    p.drawLine(QPointF(10, 4), QPointF(10, 16))
    p.drawLine(QPointF(4, 10), QPointF(16, 10))


def _play(p: QPainter) -> None:
    p.setBrush(p.pen().color())
    p.drawPolygon(QPolygonF([QPointF(6, 4), QPointF(16, 10), QPointF(6, 16)]))


def _stop(p: QPainter) -> None:
    p.setBrush(p.pen().color())
    p.drawRect(QRectF(5, 5, 10, 10))


def _stop_all(p: QPainter) -> None:
    p.setBrush(p.pen().color())
    p.drawRect(QRectF(3, 6, 6, 8))
    p.drawRect(QRectF(11, 6, 6, 8))


def _delete(p: QPainter) -> None:
    p.drawLine(QPointF(4, 6), QPointF(16, 6))
    p.drawLine(QPointF(8, 6), QPointF(8, 4))
    p.drawLine(QPointF(8, 4), QPointF(12, 4))
    p.drawLine(QPointF(12, 4), QPointF(12, 6))
    path = QPainterPath()
    path.moveTo(5.5, 6)
    path.lineTo(6.5, 16)
    path.lineTo(13.5, 16)
    path.lineTo(14.5, 6)
    p.drawPath(path)
    p.drawLine(QPointF(8.5, 9), QPointF(8.5, 13))
    p.drawLine(QPointF(11.5, 9), QPointF(11.5, 13))


def _options(p: QPainter) -> None:
    for y, x in ((5, 12), (10, 7), (15, 13)):
        p.drawLine(QPointF(3, y), QPointF(17, y))
        p.save()
        p.setBrush(p.pen().color())
        p.drawEllipse(QPointF(x, y), 2.1, 2.1)
        p.restore()


def _scheduler(p: QPainter) -> None:
    p.drawEllipse(QPointF(10, 10), 7, 7)
    p.drawLine(QPointF(10, 10), QPointF(10, 5.5))
    p.drawLine(QPointF(10, 10), QPointF(13.5, 12))


def _limiter(p: QPainter) -> None:
    p.drawArc(QRectF(3, 4, 14, 14), 0 * 16, 180 * 16)
    p.drawLine(QPointF(3, 11), QPointF(17, 11))
    p.drawLine(QPointF(10, 11), QPointF(13.5, 6.5))


def _refresh(p: QPainter) -> None:
    p.drawArc(QRectF(4, 4, 12, 12), 40 * 16, 270 * 16)
    p.setBrush(p.pen().color())
    p.drawPolygon(QPolygonF([QPointF(14.5, 2.5), QPointF(16.5, 7.5), QPointF(11.5, 6.5)]))


def _folder(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(3, 6)
    path.lineTo(8, 6)
    path.lineTo(10, 8)
    path.lineTo(17, 8)
    path.lineTo(17, 15)
    path.lineTo(3, 15)
    path.closeSubpath()
    p.drawPath(path)


def _copy(p: QPainter) -> None:
    p.drawRect(QRectF(7, 3.5, 9, 10))
    p.drawLine(QPointF(4, 6.5), QPointF(4, 16.5))
    p.drawLine(QPointF(4, 16.5), QPointF(13, 16.5))


def _file(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(5, 3)
    path.lineTo(11.5, 3)
    path.lineTo(15, 6.5)
    path.lineTo(15, 17)
    path.lineTo(5, 17)
    path.closeSubpath()
    p.drawPath(path)


def _queue(p: QPainter) -> None:
    for y in (5, 10, 15):
        p.drawLine(QPointF(7, y), QPointF(17, y))
        p.drawPoint(QPointF(4, y))


def _download(p: QPainter) -> None:
    p.drawLine(QPointF(10, 3.5), QPointF(10, 12.5))
    p.drawLine(QPointF(6, 9), QPointF(10, 13))
    p.drawLine(QPointF(14, 9), QPointF(10, 13))
    p.drawLine(QPointF(4, 16.5), QPointF(16, 16.5))


_DRAWERS: dict[str, Callable[[QPainter], None]] = {
    "add": _plus, "resume": _play, "stop": _stop, "stop_all": _stop_all, "delete": _delete,
    "options": _options, "scheduler": _scheduler, "limiter": _limiter, "refresh": _refresh,
    "folder": _folder, "copy": _copy, "file": _file, "queue": _queue, "download": _download,
}


def icon(name: str, color: str, disabled_color: str | None = None) -> QIcon:
    result = QIcon()
    for mode, c in ((QIcon.Mode.Normal, color), (QIcon.Mode.Disabled, disabled_color or color)):
        pm = QPixmap(_SIZE * _SCALE, _SIZE * _SCALE)
        pm.setDevicePixelRatio(_SCALE)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(c), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        _DRAWERS[name](p)
        p.end()
        result.addPixmap(pm, mode)
    return result


def app_icon(color: str = "#3B82C4") -> QIcon:
    """Plain geometric mark: a down arrow onto a baseline."""
    result = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.18, size * 0.18)
        pen = QPen(QColor("#FFFFFF"), max(1.6, size * 0.09))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        s = size / 20.0
        p.drawLine(QPointF(10 * s, 3.5 * s), QPointF(10 * s, 12.5 * s))
        p.drawLine(QPointF(6 * s, 9 * s), QPointF(10 * s, 13 * s))
        p.drawLine(QPointF(14 * s, 9 * s), QPointF(10 * s, 13 * s))
        p.drawLine(QPointF(5 * s, 16.5 * s), QPointF(15 * s, 16.5 * s))
        p.end()
        result.addPixmap(pm)
    return result
