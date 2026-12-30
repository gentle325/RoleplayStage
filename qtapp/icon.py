# -*- coding: utf-8 -*-
"""Window icon.

Prefers the shipped logo asset (`qtapp/assets/logo.png`, a two-tone render of
the stage-tile mark); falls back to drawing the same mark procedurally when
the asset is absent, so the icon never disappears.
"""

from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF

LOGO_PATH = Path(__file__).resolve().parent / "assets" / "logo.png"


def draw_mark(pm):
    """Draw the stage-tile mark into the square pixmap `pm`."""
    size = pm.width()
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    # the tile
    rad = size * 0.22
    p.setPen(QPen(QColor("#2c3548"), max(1.0, size * 0.03)))
    p.setBrush(QColor("#0b0e14"))
    p.drawRoundedRect(QRectF(size * 0.04, size * 0.04,
                             size * 0.92, size * 0.92), rad, rad)
    # horizon line = the "stage"
    p.setPen(QPen(QColor("#323c52"), max(1.0, size * 0.04)))
    y = size * 0.66
    p.drawLine(int(size * 0.22), int(y), int(size * 0.78), int(y))
    # the blue play mark above it
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#2f81f7"))
    p.drawPolygon(QPolygonF([
        QPointF(size * 0.36, size * 0.28),
        QPointF(size * 0.36, size * 0.58),
        QPointF(size * 0.66, size * 0.43),
    ]))
    p.end()


def make_window_icon(size=64):
    """Window/taskbar icon: the shipped logo when present, else the mark."""
    if LOGO_PATH.exists():
        pm = QPixmap()
        if pm.load(str(LOGO_PATH)):
            return QIcon(pm)
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    draw_mark(pm)
    return QIcon(pm)
