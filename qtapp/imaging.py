# -*- coding: utf-8 -*-
"""PIL <-> QPixmap conversion helpers (via PNG bytes: no extra deps, and
QPixmap.loadFromData is happy with it) plus device-pixel-ratio handling so
pictures stay sharp on scaled/HiDPI displays."""

import io

from PySide6.QtGui import QPixmap


def screen_dpr(widget=None):
    """The device pixel ratio of the screen a widget lives on (1.0 fallback)."""
    try:
        from PySide6.QtGui import QGuiApplication
        scr = None
        try:
            scr = widget.screen() if widget is not None else None
        except Exception:
            scr = None
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        if scr is not None:
            return float(scr.devicePixelRatio())
    except Exception:
        pass
    return 1.0


def pil_to_pixmap(img):
    """Convert a PIL image to a QPixmap (None in, None out on failure).

    Fast path: PIL's raw pixel buffer goes straight into a QImage - no PNG
    encode/decode round-trip, which measured ~28x slower (~430 ms vs ~15 ms
    on HD pictures) and made every stage render, zoom tick and toggle take
    half a second. PNG stays the fallback for modes QImage cannot take
    directly (palettes, 1-bit, ...)."""
    if img is None:
        return None
    try:
        from PySide6.QtGui import QImage
        fmt = {"RGBA": QImage.Format_RGBA8888,
               "RGB": QImage.Format_RGB888,
               "L": QImage.Format_Grayscale8}.get(img.mode)
        if fmt is not None:
            # the QImage does NOT own the buffer: keep `data` referenced
            # until .copy() has detached it (inline tobytes() let CPython
            # free it between construction and copy - a nondeterministic
            # crash reading freed memory)
            data = img.tobytes()
            w, h = img.width, img.height
            bpp = {QImage.Format_RGB888: 3,
                   QImage.Format_Grayscale8: 1}.get(fmt, 4)
            row = bpp * w
            # packed RGB888/Grayscale8 scanlines must be 4-byte aligned or
            # QImage reads off the end of a line and segfaults on odd
            # widths (2765px wide art crashed; RGBA is always aligned)
            stride = (row + 3) // 4 * 4
            if stride != row:
                pad = b"\0" * (stride - row)
                ba = bytearray()
                for i in range(0, len(data), row):
                    ba += data[i:i + row]
                    ba += pad
                data = bytes(ba)
            q = QImage(data, w, h, stride, fmt).copy()
            if not q.isNull():
                pm = QPixmap.fromImage(q)
                if not pm.isNull():
                    return pm
    except Exception:
        pass
    try:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pm = QPixmap()
        if pm.loadFromData(buf.getvalue(), "PNG") and not pm.isNull():
            return pm
    except Exception:
        pass
    return None


def sharp_pixmap(img, dpr):
    """A pixmap tagged for the screen's device pixel ratio.

    A plain pixmap (dpr=1) on a scaled/HiDPI display gets stretched by the
    compositor to device resolution - a soft, blurry picture. Pre-scaling the
    original pixels by the ratio (Lanczos) and tagging the pixmap keeps the
    SAME logical size while giving the screen 1:1 device pixels: the picture
    renders as sharp as its source. dpr <= 1 returns the plain pixmap."""
    pm = pil_to_pixmap(img)
    if pm is None or img is None or not dpr or dpr <= 1.0:
        return pm
    try:
        from PIL import Image
        w = max(1, int(round(img.width * dpr)))
        h = max(1, int(round(img.height * dpr)))
        if (w, h) != img.size:
            pm = pil_to_pixmap(img.resize((w, h), Image.LANCZOS))
        if pm is not None:
            pm.setDevicePixelRatio(dpr)
            return pm
    except Exception:
        pass
    return pil_to_pixmap(img)
