# -*- coding: utf-8 -*-
"""StageView - the Ren'Py-style stage: the scene art fills the view, the
narration floats over it, drag pans, the wheel zooms, double-click re-fits,
and (fullscreen) typing anywhere starts the hidden prompt - Enter sends.

Used both as the F11 fullscreen stage and, windowed, as the Expand popup.
The aspect-aware cover/fit decision comes from stage.images.stage_fit_scale,
so off-shape art is letterboxed with black bars, never stretched. A small
"Fill screen / Original 1:1" chip in the top-right corner toggles between
filling the screen and showing the ORIGINAL pixels 1:1; the choice
persists in config.json as "stage_view_stretch". Either way the on-screen
bitmap is built FROM THE ORIGINAL at exactly the size it occupies (PIL
LANCZOS to the target device pixels - the old tkinter stage's recipe), so
filling the screen never degrades into a jaggy runtime stretch, and the
wheel zoom re-renders from the original too.

The narration box's transparency is a live control: Ctrl+wheel over the art
(or Ctrl+Plus / Ctrl+Minus / Ctrl+0) dials the scrim from fully transparent
(0) to solid (1), an on-stage indicator announces the level, and the main
window persists the choice in config.json as "stage_view_alpha" and keeps
every open stage view in sync.

While the model works there is nothing on screen but a stalled stage, so the
view also carries a "thinking" pill (_ThinkingChip): a small panel that
floats ABOVE the narration box with a spinning pulse and the live tail of the
model's own reasoning. It is deliberately a SEPARATE box - its own accent,
smaller dimmer italic type, its own panel above the output - so a reasoning
pass never masquerades as the story text, and it disappears the moment the
reply's text starts landing in the narration box. The plain waiting state
(no reasoning at all) uses the same pill.
"""

import math

from PySide6.QtCore import Qt, QRectF, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QBrush
from PySide6.QtWidgets import (QGraphicsPixmapItem, QGraphicsScene,
                               QGraphicsView, QFrame, QHBoxLayout, QLabel,
                               QToolButton, QVBoxLayout, QWidget)

from stage.images import stage_fit_scale

from .imaging import pil_to_pixmap, screen_dpr, sharp_pixmap
from .theme import normalize as _norm_theme, stage_colors


# the default narration-box opacity (0 = fully transparent, 1 = solid);
# config.json's "stage_view_alpha" overrides it
DEFAULT_ALPHA = 0.45

# how much of the reasoning tail the pill keeps on screen (characters), and
# how long one reasoning tail line may be before it is truncated
THINK_TAIL_CHARS = 4000
THINK_LINE_CHARS = 160


class _Spinner(QWidget):
    """A tiny rotating arc: the "something is happening" pulse the stage shows
    while the model works. Painted rather than icon-swapped, so it animates
    smoothly and needs no assets; the sweep length breathes as it turns so it
    never looks frozen on a slow connection."""

    def __init__(self, parent=None, size=14):
        super().__init__(parent)
        self._color = QColor("#c9bcff")
        self._phase = 0
        self.setFixedSize(int(size), int(size))
        self.setFocusPolicy(Qt.NoFocus)
        self._timer = QTimer(self)
        self._timer.setInterval(70)
        self._timer.timeout.connect(self._advance)

    def _advance(self):
        self._phase = (self._phase + 1) % 12
        self.update()

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def start(self):
        self.setVisible(True)
        if not self._timer.isActive():
            self._phase = 0
            self._timer.start()

    def stop(self):
        self._timer.stop()
        self.setVisible(False)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        h = self.height()
        rect = QRectF(2.5, 2.5, w - 5.0, h - 5.0)
        # the faint full ring the sweep runs on
        ring = QPen(QColor(255, 255, 255, 46))
        ring.setWidthF(2.0)
        ring.setCapStyle(Qt.RoundCap)
        p.setPen(ring)
        p.drawArc(rect, 0, 360 * 16)
        # the rotating sweep
        pen = QPen(self._color)
        pen.setWidthF(2.2)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        breathe = 0.5 + 0.5 * math.sin(self._phase * math.pi / 6.0)
        span = 80 + int(70 * breathe)
        p.drawArc(rect, -self._phase * 30 * 16, span * 16)
        p.end()


class _ThinkingChip(QFrame):
    """The stage's "the model is thinking" indicator: a small pill that floats
    just ABOVE the narration box, with a spinning pulse, a one-line title and
    (for a reasoning model) the live tail of its own thinking.

    It is intentionally a DIFFERENT box from the output text: its own panel and
    accent color, smaller dimmer italic type, pinned above the narration
    instead of merged into it. Click-through (mouse-transparent) so a click
    there still pans the art / counts as click-to-continue like a click on the
    art itself, and it never steals the hidden prompt's keyboard focus."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setVisible(False)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 12, 7)
        lay.setSpacing(8)
        self.spinner = _Spinner(self)
        lay.addWidget(self.spinner, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self.head = QLabel("Thinking")
        self.head.setObjectName("thinkHead")
        self.head.setFocusPolicy(Qt.NoFocus)
        self.setMinimumWidth(240)        # never a jittering sliver of a pill
        self.body = QLabel("")
        self.body.setObjectName("thinkBody")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.PlainText)
        self.body.setFocusPolicy(Qt.NoFocus)
        col.addWidget(self.head)
        col.addWidget(self.body)
        lay.addLayout(col, 1)

    def apply_theme(self, sc):
        """Skin the pill: translucent panel, accent border, dim italic type."""
        r, g, b = sc["scrim"]
        ar, ag, ab = sc.get("think_accent", (167, 139, 250))
        op = float(sc.get("think_a", 0.8))
        self.setStyleSheet(
            f"_ThinkingChip {{ background: rgba({r},{g},{b},{op:.2f});"
            f" border: 1px solid rgba({ar},{ag},{ab},170);"
            f" border-left: 3px solid rgba({ar},{ag},{ab},235);"
            " border-radius: 8px; }"
            " QLabel { background: transparent; border: none; }"
            f" QLabel#thinkHead {{ color: {sc['think']}; font-size: 11px;"
            " font-weight: bold; }"
            f" QLabel#thinkBody {{ color: {sc['think']}; font-size: 12px;"
            " font-style: italic; }")
        self.spinner.set_color(sc["think"])


class _AdvLabel(QLabel):
    """A floating-text label: clicking it counts as the stage's
    click-to-continue (the narration block is where the eye lands when
    playback pauses on "TEXT FULL")."""

    def __init__(self, stage, *a, **kw):
        super().__init__(*a, **kw)
        self._stage = stage

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._stage.advanceClicked.emit()
        # accept outright: QLabel's own handler would ignore() the event and
        # let it propagate to StageView, toggling playback twice (no-op)
        e.accept()


class _ArtView(QGraphicsView):
    """The art viewport: drag = pan, wheel = zoom, double-click = re-fit.
    A left-click also advances playback, exactly like clicking the chat
    output in the main window (press-then-drag still pans).

    Panning moves the art item itself: the view transform stays identity
    and the scene rect is pinned to the viewport, so screen coordinates
    ARE scene coordinates. ScrollHandDrag + centerOn() instead fought over
    scroll offsets derived from a stale scene rect and left the art stuck
    at its old position whenever the picture changed size (the Fill/1:1
    toggle bug)."""

    def __init__(self, stage):
        super().__init__()
        self._stage = stage
        self._drag = False
        self._drag_start = None
        self.setRenderHint(QPainter.Antialiasing)
        self.setRenderHint(QPainter.SmoothPixmapTransform)
        self.setBackgroundBrush(QBrush(QColor("#000000")))
        self.setDragMode(QGraphicsView.NoDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setFrameStyle(0)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            # Ctrl+wheel never zooms: it dials the narration box opacity
            self._stage.adjust_alpha(0.05 if e.angleDelta().y() > 0
                                     else -0.05)
            e.accept()
            return
        factor = 1.2 if e.angleDelta().y() > 0 else (1.0 / 1.2)
        self._stage.zoom_by(factor)
        e.accept()

    def mouseDoubleClickEvent(self, e):
        self._stage.refit()
        e.accept()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._stage.advanceClicked.emit()
            self._drag = True
            self._drag_start = e.position()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag and self._drag_start is not None:
            now = e.position()
            dx = now.x() - self._drag_start.x()
            dy = now.y() - self._drag_start.y()
            self._drag_start = now
            if dx or dy:
                self._stage.pan_by(dx, dy)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag = False
        self._drag_start = None
        super().mouseReleaseEvent(e)


class StageView(QWidget):
    """Art + floating narration. Emits submitted(text) from the hidden
    prompt and limitReached() when the floating text hits its max height."""

    submitted = Signal(str)
    limitReached = Signal()
    closed = Signal()
    advanceClicked = Signal()   # any click on the stage: pause/continue
    stretchToggled = Signal(bool)   # the top-right Fill/1:1 chip flipped
    alphaChanged = Signal(float)    # the narration box transparency changed

    def __init__(self, fit_mode="auto", alpha=DEFAULT_ALPHA, max_text_frac=0.3,
                 name="", theme="dark", stretch=True):
        super().__init__()
        self._fit_mode = str(fit_mode or "auto").lower()
        self._stretch = bool(stretch)
        self._max_frac = float(max_text_frac or 0.3)
        self._theme = _norm_theme(theme)
        self._alpha = max(0.0, min(1.0, float(alpha)))
        self._pil = None           # the ORIGINAL picture, full resolution
        self._zoom = 1.0           # wheel-zoom factor on top of the fit
        self._pan_x = 0.0          # drag-pan offset (screen pixels)
        self._pan_y = 0.0
        self._render_zoom = 1.0   # zoom baked into the current bitmap
        self._zoom_timer = None   # settle debounce for wheel bursts
        self._art_cache = {}      # (w, h, dpr) -> rendered pixmap
        self._pixmap = None
        self._text = ""
        self._limit_hit = False
        self._buf = ""
        self._refit_job = None
        self._bottom = None      # the floating narration block (set below)
        self._paused = False     # last pause state (the alpha flash restores it)
        self._limit = False
        self._alpha_timer = None # transient "text opacity" indicator timer

        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setFocusPolicy(Qt.StrongFocus)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.view = _ArtView(self)
        self._scene = QGraphicsScene(self)
        self.view.setScene(self._scene)
        lay.addWidget(self.view, 1)

        # --- the stretch toggle: a small chip in the top-right corner of the
        # art. ON fills the screen (the art may be upscaled past its pixels);
        # OFF shows the art at its ORIGINAL pixels, 1:1, letterboxed. The
        # choice is persisted by the main window (stage_view_stretch).
        self.stretch_btn = QToolButton(self.view)
        self.stretch_btn.setCheckable(True)
        self.stretch_btn.setChecked(self._stretch)
        self.stretch_btn.setCursor(Qt.PointingHandCursor)
        self.stretch_btn.setFocusPolicy(Qt.NoFocus)   # keep the hidden prompt
        self.stretch_btn.setToolTip(
            "How the art is fitted to the screen.\n"
            "ON: fill the screen - scaled from the ORIGINAL with\n"
            "Lanczos (the old tkinter stage's recipe, no jaggy stretch).\n"
            "OFF: original pixels, 1:1 (letterboxed, never soft).\n"
            "Click to switch.")
        self.stretch_btn.setStyleSheet(
            "QToolButton { background: rgba(8, 10, 14, 150); color: #dfe3ea;"
            " border: 1px solid rgba(255, 255, 255, 70); border-radius: 4px;"
            " padding: 3px 9px; font-size: 11px; font-weight: bold; }"
            "QToolButton:hover { background: rgba(8, 10, 14, 215);"
            " border: 1px solid rgba(255, 255, 255, 150); }")
        self.stretch_btn.toggled.connect(self._on_stretch_toggled)
        self._place_stretch_btn()
        self._sync_stretch_btn()

        # --- the "the model is thinking" pill: a small panel that floats just
        # ABOVE the narration box (a different stream, a different box). It is
        # mouse-transparent, so clicking it still pans / advances like a click
        # on the art, and it never takes focus from the hidden prompt.
        self.think_chip = _ThinkingChip(self)
        self._think_kind = None       # None | "waiting" | "reasoning"
        self._think_buf = ""          # the rolling reasoning tail


        # --- the floating narration block (name + text + hidden prompt) ---
        # It is a child of the StageView itself, glued over the BOTTOM of the
        # art viewport (not a strip below it): the scene shows through the
        # semi-transparent scrim, and stage_view_alpha dials that scrim.
        bottom = QWidget(self)
        bottom.setStyleSheet("background: transparent;")
        self._bottom = bottom
        blay = QVBoxLayout(bottom)
        blay.setContentsMargins(0, 0, 0, 8)
        blay.setSpacing(0)

        self.name_label = _AdvLabel(self, name or "")
        self.name_label.setVisible(bool(name))
        blay.addWidget(self.name_label)

        self.overlay = _AdvLabel(self, "")
        self.overlay.setWordWrap(True)
        self.overlay.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        self.overlay.setTextFormat(Qt.PlainText)
        blay.addWidget(self.overlay)

        # the pause hint: whenever playback stops and waits (text-full, a
        # click pause, the Pause button) this says how to continue - the
        # main window's status bar carries the same message but hides behind
        # the fullscreen stage. It is a SMALL chip pinned to the bottom-right
        # corner of the stage (raised above the narration block), not a
        # full-width band stacked under the text.
        self.hint_label = QLabel(self)
        self.hint_label.setVisible(False)
        self.hint_label.raise_()

        self.prompt_label = _AdvLabel(self, "")
        self.prompt_label.setVisible(False)
        blay.addWidget(self.prompt_label)

        self._place_narration()
        self._apply_theme()

    # --- theme ---------------------------------------------------------------
    def set_theme(self, theme):
        """Re-skin the stage (art background, narration scrim, labels)."""
        self._theme = _norm_theme(theme)
        self._apply_theme()

    def _apply_theme(self):
        sc = stage_colors(self._theme)
        r, g, b = sc["scrim"]
        self.setStyleSheet(f"StageView {{ background: {sc['bg']}; }}")
        self.view.setBackgroundBrush(QBrush(QColor(sc["bg"])))
        self.name_label.setStyleSheet(
            f"QLabel {{ color: {sc['name']}; background: transparent; "
            "padding: 4px 18px 0 18px; font-size: 12px; font-weight: bold; "
            "border: none; }")
        # the narration box scrim: stage_view_alpha IS the box opacity -
        # 0 = fully transparent (the art shows straight through), 1 = solid.
        # The gradient fades to 45% of it at the top edge so the text stays
        # readable without a hard band across the art.
        op = self._alpha
        if op <= 0.005:
            overlay_bg = "transparent"
        else:
            overlay_bg = ("qlineargradient(x1:0, y1:0, x2:0, y2:1,"
                          f" stop:0 rgba({r},{g},{b},{op * 0.45:.2f}),"
                          f" stop:1 rgba({r},{g},{b},{op:.2f}))")
        self.overlay.setStyleSheet(
            f"QLabel {{ color: {sc['text']};"
            f" background: {overlay_bg};"
            " padding: 12px 18px; font-size: 15px; border: none; }")
        self.hint_label.setStyleSheet(
            f"QLabel {{ color: {sc['hint']}; background: rgba({r},{g},{b},{sc['hint_a']}); "
            "padding: 4px 10px; font-size: 12px; font-weight: bold; "
            "border: 1px solid rgba(255, 255, 255, 40); border-radius: 4px; }")
        self.prompt_label.setStyleSheet(
            f"QLabel {{ color: {sc['prompt']}; background: rgba({r},{g},{b},{sc['prompt_a']}); "
            "padding: 5px 18px; font-size: 13px; border: none; }")
        self.think_chip.apply_theme(sc)
        self._place_narration()
        self._place_hint()

    # --- the "the model is thinking" pill --------------------------------------
    def thinking_started(self, kind="reasoning"):
        """Show the pill while the model works.

        kind="waiting" is the plain "it is working, nothing is on screen yet"
        state (a non-reasoning model, or the seconds before the first token);
        kind="reasoning" additionally shows the live tail of the model's own
        thinking. Either way it is a SEPARATE box above the narration, never
        part of the story text."""
        kind = "reasoning" if str(kind) == "reasoning" else "waiting"
        if self._think_kind == kind:
            return
        self._think_kind = kind
        chip = self.think_chip
        chip.head.setText("\U0001F9e0  THINKING" if kind == "reasoning"
                          else "\u23f3  WAITING FOR THE MODEL")
        self._update_think_body()
        chip.setVisible(True)
        chip.raise_()
        chip.spinner.start()
        self._place_thinking()

    def thinking_append(self, text):
        """Feed one reasoning chunk into the pill (it keeps only the tail)."""
        if not text or self._think_kind != "reasoning":
            return
        self._think_buf = (self._think_buf + str(text))[-THINK_TAIL_CHARS:]
        self._update_think_body()
        self._place_thinking()

    def thinking_stopped(self):
        """Hide the pill: the reasoning pass ended, the reply's text is on
        screen, or the turn is over."""
        self._think_kind = None
        self._think_buf = ""
        chip = self.think_chip
        if chip is not None:
            chip.spinner.stop()
            chip.setVisible(False)

    @property
    def thinking(self):
        """True while the pill is showing a thinking/waiting state."""
        return self._think_kind is not None

    def _update_think_body(self):
        """Show the LAST line of the reasoning tail, truncated - a peek at
        what the model is doing, not the whole chain of thought."""
        chip = self.think_chip
        if self._think_kind != "reasoning":
            chip.body.setText("")
            chip.body.setVisible(False)
            return
        lines = [l.strip() for l in self._think_buf.splitlines() if l.strip()]
        tail = lines[-1] if lines else ""
        if len(tail) > THINK_LINE_CHARS:
            tail = "\u2026" + tail[-THINK_LINE_CHARS:]
        chip.body.setText(tail or "\u2026")
        chip.body.setVisible(True)

    def _place_thinking(self):
        """Glide the pill to just above the narration box, left-aligned, so it
        reads as its own layer over the art and moves with the output box as
        the narration grows."""
        chip = self.think_chip
        if chip is None or not chip.isVisible():
            return
        w = max(200, min(640, self.width() - 36))
        chip.setMaximumWidth(w)
        chip.adjustSize()
        bottom_top = (self._bottom.y() if self._bottom is not None
                      else max(80, self.height() - 110))
        y = bottom_top - chip.height() - 10
        chip.move(18, max(6, y))


    # --- the stretch toggle ---------------------------------------------------
    def _stretch_label(self):
        return "Fill screen" if self._stretch else "Original 1:1"

    def _place_stretch_btn(self):
        """Keep the chip in the top-right corner of the art viewport; hidden
        until the view is big enough to hold it (before the first show)."""
        b = self.stretch_btn
        b.setVisible(self.view.width() > b.width() + 24)
        b.move(max(0, self.view.width() - b.width() - 8), 8)

    def _place_narration(self):
        """Glue the narration block to the bottom of the stage, ON TOP of the
        art. The width is set first so the word-wrapped labels compute their
        real height, then the block is pinned to the bottom edge - the art
        runs behind it and shows through the scrim."""
        b = self._bottom
        if b is None:
            return
        w = max(50, self.width())
        b.setMaximumWidth(w)
        b.resize(w, 8)
        b.adjustSize()
        h = min(b.height(), max(50, self.height()))
        b.resize(w, h)
        b.move(0, max(0, self.height() - h))
        # the thinking pill rides just above the narration block
        self._place_thinking()

    def _place_hint(self):
        """Pin the click-to-continue chip to the bottom-right corner of the
        stage: small text hugging its content, raised above everything else.
        Never a full-width band across the narration."""
        h = self.hint_label
        h.adjustSize()
        h.move(max(0, self.width() - h.width() - 10),
               max(0, self.height() - h.height() - 8))

    def _sync_stretch_btn(self):
        self.stretch_btn.setText(self._stretch_label())

    def _on_stretch_toggled(self, checked):
        self._stretch = bool(checked)
        self._sync_stretch_btn()
        self.refit()
        self.stretchToggled.emit(self._stretch)

    def set_stretch(self, stretch):
        """Apply a stretch state from outside (the main window keeps an open
        Expand popup in sync) without re-emitting the toggle."""
        self._stretch = bool(stretch)
        self.stretch_btn.blockSignals(True)
        self.stretch_btn.setChecked(self._stretch)
        self.stretch_btn.blockSignals(False)
        self._sync_stretch_btn()
        self.refit()

    # --- picture handling ---------------------------------------------------
    def display_pil(self, pil):
        """Show a full-res PIL image (uncropped) with the aspect-aware fit.
        The on-screen bitmap is built FROM THE ORIGINAL at exactly the size
        it will occupy (the old tkinter stage's recipe: PIL LANCZOS resize
        to the target device pixels), so filling the screen with art smaller
        than the viewport never goes through a cheap runtime stretch."""
        self._pil = pil
        self._zoom = 1.0
        self._render_zoom = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._art_cache.clear()   # a new picture invalidates the cache
        self._pixmap = None
        self._scene.clear()
        self._render_art()

    def refit(self):
        """(Re)apply the aspect-aware fit and center the art, resetting any
        wheel zoom and pan (double-click, new picture, programmatic re-fit)."""
        self._zoom = 1.0
        self._render_zoom = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._render_art()

    def zoom_by(self, factor):
        """Wheel zoom in two stages so it stays smooth: the bitmap already
        on screen is scaled IMMEDIATELY (cheap - that is what the eye sees
        while the wheel spins), and the crisp LANCZOS re-render from the
        ORIGINAL follows once the wheel settles (140 ms of quiet). The
        picture keeps its position on screen."""
        if self._pil is None:
            return
        z = min(max(self._zoom * float(factor), 0.05), 40.0)
        if abs(z - self._zoom) < 1e-9:
            return
        self._zoom = z
        if self._zoom_timer is None:
            self._zoom_timer = QTimer(self)
            self._zoom_timer.setSingleShot(True)
            self._zoom_timer.timeout.connect(self._settle_zoom)
        self._zoom_timer.start(140)
        self._quick_scale()

    def _quick_scale(self):
        """Instant zoom feedback: scale the current bitmap on screen
        (SmoothPixmapTransform keeps it smooth mid-burst)."""
        items = self._scene.items()
        if not items or self._pixmap is None:
            self._render_art()
            return
        items[0].setScale(self._zoom / max(self._render_zoom, 1e-9))
        self._position_art()

    def _settle_zoom(self):
        """The wheel stopped: rebuild the art crisply at the new scale."""
        self._render_art()

    def pan_by(self, dx, dy):
        """Drag-pan: move the art on screen; the bitmap itself is untouched."""
        self._pan_x += float(dx)
        self._pan_y += float(dy)
        self._position_art()

    def _position_art(self):
        """Place the art centred in the viewport plus the drag-pan offset.
        Screen coordinates ARE scene coordinates (identity transform, scene
        rect pinned to the viewport), so this is exact - no scroll clamping,
        no stale-offset surprises when the picture changes size."""
        items = self._scene.items()
        if not items:
            return
        it = items[0]
        pm = it.pixmap()
        if pm is None:
            return
        dpr = pm.devicePixelRatio() or 1.0
        s = it.scale()
        lw = pm.width() / dpr * s
        lh = pm.height() / dpr * s
        cw = self.view.width()
        ch = self.view.height()
        it.setPos((cw - lw) / 2.0 + self._pan_x,
                  (ch - lh) / 2.0 + self._pan_y)

    def _render_art(self):
        """Build the on-screen bitmap from the ORIGINAL picture: LANCZOS to
        the exact device pixels the fit needs, tagged with the screen's dpr,
        so the view shows it 1:1 with no runtime interpolation. With the
        stretch toggle OFF the fit scale is capped at 1:1 (the art's own
        pixels, letterboxed); ON it fills the screen as the aspect fit
        decides (upscaled art included - but upscaled with LANCZOS from the
        original, the quality the tkinter original showed)."""
        pil = self._pil
        if pil is None:
            return
        if self.view.width() <= 1 or self.view.height() <= 1:
            return                      # not mapped yet; resize re-renders
        cw = self.view.width()
        ch = self.view.height()
        dpr = screen_dpr(self) or 1.0
        iw, ih = pil.size
        base = stage_fit_scale(iw, ih, cw, ch, self._fit_mode)
        if not self._stretch:
            base = min(base, 1.0)
        s = base * self._zoom
        tw = max(1, round(iw * s * dpr))
        th = max(1, round(ih * s * dpr))
        # small render cache: flipping the Fill/1:1 toggle back and forth (or
        # zooming out again) reuses the exact bitmap instead of re-rendering
        key = (tw, th, round(dpr, 3))
        pm = self._art_cache.get(key)
        if pm is None:
            if ((tw, th) == (max(1, round(iw * dpr)),
                             max(1, round(ih * dpr)))):
                pm = sharp_pixmap(pil, dpr)      # already 1:1 - real pixels
            else:
                try:
                    from PIL import Image
                    pm = pil_to_pixmap(pil.resize((tw, th), Image.LANCZOS))
                    if pm is not None:
                        pm.setDevicePixelRatio(dpr)
                except Exception:
                    pm = None
            if pm is None:
                pm = sharp_pixmap(pil, dpr)      # last resort: plain pixmap
                if pm is None:
                    return
            self._art_cache[key] = pm
            if len(self._art_cache) > 4:
                self._art_cache.clear()
        self._pixmap = pm
        self._render_zoom = self._zoom
        self._scene.clear()
        item = QGraphicsPixmapItem(pm)
        self.view.resetTransform()
        # pin the scene rect to the viewport: identity transform + untouched
        # scroll means scene coordinates == screen coordinates, and the art
        # item is positioned explicitly (centred + the drag-pan offset)
        self._scene.setSceneRect(QRectF(0, 0, cw, ch))
        self._scene.addItem(item)
        self._position_art()

    def clear_picture(self):
        self._pil = None
        self._pixmap = None
        self._zoom = 1.0
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._art_cache.clear()
        self._scene.clear()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_stretch_btn()
        self._place_narration()
        self._place_hint()
        self._place_thinking()
        if self._refit_job is None:
            self._refit_job = QTimer(self)
            self._refit_job.setSingleShot(True)
            # keep any wheel zoom across a resize (the tkinter original did
            # the same); only double-click / a new picture reset it
            self._refit_job.timeout.connect(self._render_art)
        # reuse ONE timer: restarting re-arms the debounce, and a fresh
        # QTimer per resize event was churn while dragging an edge
        self._refit_job.start(100)

    # --- floating narration ---------------------------------------------------
    def append_text(self, piece):
        if not piece:
            return
        self._text += piece
        self.overlay.setText(self._text)
        self._place_narration()
        if not self._limit_hit and self._text_overflows():
            self._limit_hit = True
            self.limitReached.emit()

    def _text_overflows(self):
        """True when the floating narration exceeds its share of the screen.
        Uses a font-metrics line estimate (deterministic, no layout needed)
        plus the label's live sizeHint when it has been laid out."""
        maxh = max(60, int(self.view.height() * self._max_frac))
        try:
            if self.overlay.sizeHint().height() > maxh:
                return True
        except RuntimeError:
            pass
        fm = self.overlay.fontMetrics()
        width = self.overlay.width() or self.width() or 600
        try:
            cw = fm.horizontalAdvance("n") or fm.averageCharWidth()
        except Exception:
            cw = fm.averageCharWidth()
        cw = max(4, cw)
        per_line = max(10, int((width - 40) / cw))
        line_h = max(8, fm.height()) + 4
        lines = 0
        for para in self._text.split("\n"):
            lines += max(1, -(-len(para) // per_line))
        return lines * line_h > maxh

    def clear_text(self):
        self._text = ""
        self.overlay.setText("")
        self._limit_hit = False
        self._place_narration()

    def set_paused(self, paused, limit=False):
        """Show/hide the click-to-continue hint. `limit` is the text-full
        pause, which gets its own wording; every pause waits for a click."""
        self._paused = bool(paused)
        self._limit = bool(limit)
        if paused:
            self.hint_label.setText(
                "\u23f8  TEXT FULL \u2014 click to continue"
                if limit else
                "\u23f8  PAUSED \u2014 click to continue")
            self.hint_label.setVisible(True)
        else:
            self.hint_label.setText("")
            self.hint_label.setVisible(False)
        self._place_narration()
        self._place_hint()

    def set_name(self, name):
        self.name_label.setText(name or "")
        self.name_label.setVisible(bool(name))
        self._place_narration()

    # --- the narration box transparency (Ctrl+wheel / Ctrl+±) ----------------
    def set_alpha(self, alpha):
        """Apply a transparency state from outside (the main window keeps an
        open Expand popup in sync) without re-emitting the change."""
        self._alpha = max(0.0, min(1.0, float(alpha)))
        self._apply_theme()

    def adjust_alpha(self, delta):
        """Dial the narration box transparency live: 0 = fully transparent,
        1 = solid. Announces the level on stage and persists it through the
        alphaChanged signal (the main window writes config.json)."""
        new = max(0.0, min(1.0, self._alpha + float(delta)))
        if abs(new - self._alpha) < 1e-9:
            return
        self._alpha = new
        self._apply_theme()
        self._flash_alpha()
        self.alphaChanged.emit(new)

    def _flash_alpha(self):
        """Briefly announce the new transparency level on the stage - the
        only feedback the hidden fullscreen view can give - then hand the
        hint line back to whatever it was showing (a pause hint, or nothing)."""
        pct = int(round(self._alpha * 100))
        msg = ("\u25d1  Text box fully transparent" if pct == 0 else
               f"\u25d1  Text box opacity: {pct}%  (0 = invisible)")
        self.hint_label.setText(msg)
        self.hint_label.setVisible(True)
        if self._alpha_timer is None:
            self._alpha_timer = QTimer(self)
            self._alpha_timer.setSingleShot(True)
            self._alpha_timer.timeout.connect(self._alpha_flash_end)
        self._alpha_timer.start(1400)

    def _alpha_flash_end(self):
        self.set_paused(self._paused, self._limit)

    # --- the hidden prompt: type anywhere, Enter sends ------------------------
    def _set_buf(self, buf):
        self._buf = buf
        if buf:
            self.prompt_label.setText("\u276f " + buf)
            self.prompt_label.setVisible(True)
        else:
            self.prompt_label.setText("")
            self.prompt_label.setVisible(False)
        self._place_narration()

    def mousePressEvent(self, e):
        # clicks on the stage background itself also count as click-to-continue
        if e.button() == Qt.LeftButton:
            self.advanceClicked.emit()
        super().mousePressEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            if self._buf:
                self._set_buf("")            # first Esc clears the prompt
            else:
                self.close()                 # second Esc exits the stage
            return
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self._buf.strip():
                self.submitted.emit(self._buf.strip())
            self._set_buf("")
            return
        if e.key() == Qt.Key_Backspace:
            self._set_buf(self._buf[:-1])
            return
        # Ctrl+Plus/Equal, Ctrl+Minus and Ctrl+0 dial the narration box
        # transparency - Ctrl keeps these out of the hidden prompt buffer
        ctrl = bool(e.modifiers() & Qt.ControlModifier)
        if ctrl and e.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self.adjust_alpha(0.05)
            return
        if ctrl and e.key() in (Qt.Key_Minus, Qt.Key_Underscore):
            self.adjust_alpha(-0.05)
            return
        if ctrl and e.key() == Qt.Key_0:      # back to the default scrim
            self.adjust_alpha(DEFAULT_ALPHA - self._alpha)
            return
        t = e.text()
        if t and t.isprintable():
            self._set_buf(self._buf + t)
            return
        super().keyPressEvent(e)

    # --- fullscreen / teardown ---------------------------------------------------
    def show_fullscreen(self):
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.showFullScreen()
        self.activateWindow()
        self.setFocus()

    def closeEvent(self, e):
        self.closed.emit()
        super().closeEvent(e)
