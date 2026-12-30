# -*- coding: utf-8 -*-
"""Themed icon assets.

The Gemini-generated glyph set lives in `qtapp/assets/icons/<name>.png`, each
a solid black shape on a transparent background. Because the app ships two
skins, every asset is tinted to the active skin's icon colour at load time and
cached, so one black PNG serves both dark and bright.

If a file is missing, `glyph(name)` returns the original Unicode character and
callers can fall back to plain text - the app stays fully functional with zero
asset files installed.
"""

from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

ASSET_DIR = Path(__file__).resolve().parent / "assets" / "icons"

# logical name -> the Unicode glyph used when the PNG is absent
FALLBACK = {
    "play":          "\u25b6",    # Watch / Resume
    "pause":         "\u23f8",    # Pause / paused
    "stop":          "\u23f9",    # Watching (watch mode on)
    "brain":         "\U0001F9E0",  # Thinking
    "chevron-right": "\u25b8",    # thinking panel collapsed
    "chevron-down":  "\u25be",    # thinking panel expanded
    "hourglass":     "\u23f3",    # waiting for the model
    "refresh":       "\u21bb",    # rescan scenes/
    "fullscreen":    "\u26f6",    # Stage fullscreen
    "coffee":        "\u2615",    # Support
    "moon":          "\u263e",    # dark skin
    "sun":           "\u2600",    # bright skin
    "expand":        "\u2922",    # Expand editor
    "warning":       "\u26a0",    # context >= 85%
    "opacity":       "\u25d1",    # text-box opacity hint
    "prompt":        "\u276f",    # prompt-label marker
    "books":         "\U0001F4DA",  # synth-mode message prefix
    "masks":         "\U0001F3AD",  # live-mode message prefix
    "dot":           "\u25cf",    # status-bar bullet
    "approx":        "\u2248",    # "~estimate" in breakdown
}

# icon colour per skin (matches the palette's body-text colour)
_ICON_COLOR = {"dark": "#e6edf3", "bright": "#1f2328"}

_CACHE = {}


def has(name):
    """True when an asset file exists for `name`."""
    return (ASSET_DIR / (name + ".png")).exists()


def glyph(name):
    """The Unicode fallback character for `name` ('' if there is none)."""
    return FALLBACK.get(name, "")


def icon_color(theme):
    return _ICON_COLOR.get(theme, _ICON_COLOR["dark"])


def tinted(name, color):
    """`name` recoloured to `color`, or None when the asset is missing."""
    key = (name, color)
    if key in _CACHE:
        return _CACHE[key]
    path = ASSET_DIR / (name + ".png")
    pm = QPixmap()
    if not path.exists() or not pm.load(str(path)):
        _CACHE[key] = None
        return None
    pm = pm.copy()
    p = QPainter(pm)
    p.setCompositionMode(QPainter.CompositionMode_SourceIn)
    p.fillRect(pm.rect(), QColor(color))
    p.end()
    _CACHE[key] = pm
    return pm


def icon(name, theme, size=16):
    """A themed QIcon at `size`, or an empty QIcon when the asset is absent."""
    pm = tinted(name, icon_color(theme))
    if pm is None:
        return QIcon()
    return QIcon(pm.scaled(QSize(size, size),
                           Qt.KeepAspectRatio,
                           Qt.SmoothTransformation))


def button(btn, name, theme, text, size=16):
    """Give `btn` the themed icon for `name` plus its label.

    Returns the Unicode fallback glyph when the asset is missing so the caller
    can prepend it to the text instead.
    """
    ic = icon(name, theme, size)
    if ic.isNull():
        return glyph(name)
    btn.setIcon(ic)
    btn.setIconSize(QSize(size, size))
    btn.setText(text)
    return None
