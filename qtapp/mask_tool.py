# -*- coding: utf-8 -*-
"""Mask tool: Qt port of the tkinter ComfyUI-style mask editor.

Shows one image from a scene pack, lets the user paint a red brush mask over
the area that should disappear (brush / eraser / magic wand; right-drag always
erases), then applies the selection as real alpha: a new <stem>_masked.png
next to the original with the painted pixels transparent, and the catalog entry
repointed at it when it has one. Feathering softens the edges; the selection
can be saved/loaded as a plain PNG (white = hidden) - the same convention
ComfyUI mask images use, so masks made here also work in a ComfyUI workflow.
"""

import os

from PIL import Image, ImageChops, ImageDraw, ImageOps

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFileDialog,
                               QHBoxLayout, QLabel, QMessageBox, QPushButton,
                               QRadioButton, QSlider, QVBoxLayout, QWidget)

from stage.cards import catalog_id_for_file, repoint_catalog_file
from stage.scene import scene_dir
from stage.segmentation import apply_alpha_mask, wand_select

from . import theme as theme_mod
from .imaging import pil_to_pixmap


def checker(w, h, sq=12):
    """Light-grey checkerboard, shown under the result after an apply so
    transparent areas read as transparent (port of the tkinter helper)."""
    tile = Image.new("RGB", (sq * 2, sq * 2), (255, 255, 255))
    d = ImageDraw.Draw(tile)
    d.rectangle([(0, 0), (sq - 1, sq - 1)], fill=(203, 203, 203))
    d.rectangle([(sq, sq), (sq * 2 - 1, sq * 2 - 1)], fill=(203, 203, 203))
    bg = Image.new("RGB", (w, h))
    for y in range(0, h, sq * 2):
        for x in range(0, w, sq * 2):
            bg.paste(tile, (x, y))
    return bg.convert("RGBA")


class _MaskCanvas(QWidget):
    """Fixed-size canvas: the recomposited picture plus the brush ring.

    All painting logic lives in the dialog; this widget only renders and
    forwards mouse events (same split as the tkinter canvas bindings).
    """

    def __init__(self, dialog):
        super().__init__()
        self._dlg = dialog
        self._pixmap = None
        self._ring = None              # (x, y, r) | None
        self.setMouseTracking(True)

    def set_pixmap(self, pm):
        self._pixmap = pm
        self.update()

    def set_ring(self, ring):
        self._ring = ring
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        if self._pixmap is not None:
            p.drawPixmap(0, 0, self._pixmap)
        if self._ring is not None:
            x, y, r = self._ring
            pen = QPen(QColor(255, 255, 255))
            pen.setWidth(1)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPoint(x, y), r, r)
        p.end()

    def mousePressEvent(self, e):
        self._dlg._press(int(e.position().x()), int(e.position().y()),
                         erase=(e.button() == Qt.RightButton))

    def mouseMoveEvent(self, e):
        self._dlg._move(int(e.position().x()), int(e.position().y()))

    def mouseReleaseEvent(self, _e):
        self._dlg._release()

    def leaveEvent(self, _e):
        self.set_ring(None)


class MaskToolDialog(QDialog):
    """The mask editor window. `controller.append` carries the system notes;
    `on_applied` is an optional zero-argument callback (the Card Maker uses
    it to refresh its image list after an apply) and `on_before_apply` is an
    optional zero-argument callback fired before the cutout is written (the
    Card Maker uses it to checkpoint the pack for undo)."""

    def __init__(self, parent, controller, scene, base, on_applied=None,
                 on_before_apply=None):
        super().__init__(parent)
        self.setWindowTitle(f"Mask Tool - {base}")
        self._ctrl = controller
        self._scene = scene
        self._on_applied = on_applied
        self._on_before_apply = on_before_apply
        self._ok = False
        self._redraw_job = None
        src_path = os.path.join(scene_dir(scene), base)
        try:
            with Image.open(src_path) as im:
                im.load()
                base_img = im.convert("RGBA")
        except Exception as e:
            QMessageBox.critical(self, "Mask Tool",
                                 f"Could not read {base}: {e}")
            return
        shown = base_img.copy()
        shown.thumbnail((620, 620))
        self._sw, self._sh = shown.size
        # file being edited; advances to the masked result after an apply so
        # further masks chain onto it. "out" is the fixed result filename
        # (re-applies overwrite it, never pile up).
        self._state = {
            "mask": Image.new("L", (self._sw, self._sh), 0),  # white=hidden
            "loaded": None,          # full-res mask loaded from a file
            "edited": False,         # mask changed since it was loaded
            "drag": None,            # None or (erase, last_x, last_y)
            "src": src_path, "base": base, "full": base_img,
            "shown": shown, "disp": shown.convert("RGB"),
            "out": os.path.splitext(src_path)[0] + "_masked.png",
            "mask_out": os.path.splitext(src_path)[0] + "_mask.png",
        }
        self._build_ui()
        self._ok = True
        self._redraw()

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 8)
        outer.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        self._tool_group = QButtonGroup(self)
        self._brush_btn = QRadioButton("Brush")
        self._erase_btn = QRadioButton("Eraser")
        self._wand_btn = QRadioButton("Wand")
        self._brush_btn.setChecked(True)
        for i, b in enumerate((self._brush_btn, self._erase_btn,
                               self._wand_btn)):
            self._tool_group.addButton(b, i)
            bar.addWidget(b)
        self._wand_btn.toggled.connect(self._tool_changed)
        bar.addSpacing(12)
        bar.addWidget(QLabel("Size"))
        self._size = QSlider(Qt.Horizontal)
        self._size.setRange(2, 60)
        self._size.setValue(14)
        self._size.setFixedWidth(80)
        bar.addWidget(self._size)
        bar.addSpacing(8)
        bar.addWidget(QLabel("Tol."))
        self._tol = QSlider(Qt.Horizontal)
        self._tol.setRange(1, 160)
        self._tol.setValue(32)
        self._tol.setFixedWidth(70)
        bar.addWidget(self._tol)
        bar.addSpacing(8)
        bar.addWidget(QLabel("Feather"))
        self._feather = QSlider(Qt.Horizontal)
        self._feather.setRange(0, 40)
        self._feather.setValue(0)
        self._feather.setFixedWidth(70)
        bar.addWidget(self._feather)
        bar.addStretch(1)
        outer.addLayout(bar)

        self._canvas = _MaskCanvas(self)
        self._canvas.setFixedSize(self._sw, self._sh)
        outer.addWidget(self._canvas, 0, Qt.AlignHCenter)

        bottom = QHBoxLayout()
        hint = QLabel("Red = the area that becomes transparent.")
        hint.setStyleSheet(
            f"color: {theme_mod.color('hint')}; font-size: 12px;")
        bottom.addWidget(hint)
        bottom.addStretch(1)
        clear_btn = QPushButton("Clear mask")
        clear_btn.clicked.connect(self._clear_mask)
        bottom.addWidget(clear_btn)
        inv_btn = QPushButton("Invert")
        inv_btn.clicked.connect(self._invert_mask)
        bottom.addWidget(inv_btn)
        load_btn = QPushButton("Load mask...")
        load_btn.clicked.connect(self._load_mask)
        bottom.addWidget(load_btn)
        save_btn = QPushButton("Save mask...")
        save_btn.clicked.connect(self._save_mask)
        bottom.addWidget(save_btn)
        bottom.addSpacing(10)
        apply_btn = QPushButton("Apply as transparent")
        apply_btn.setObjectName("primaryBtn")
        apply_btn.clicked.connect(self._apply_mask)
        bottom.addWidget(apply_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        bottom.addWidget(close_btn)
        outer.addLayout(bottom)

    def _tool(self):
        if self._wand_btn.isChecked():
            return "wand"
        return "erase" if self._erase_btn.isChecked() else "brush"

    def _tool_changed(self, _checked):
        self._canvas.setCursor(
            Qt.CrossCursor if self._wand_btn.isChecked() else Qt.ArrowCursor)

    # ------------------------------------------------------------- painting --
    def _paint(self, x, y, erase):
        """Add (or remove) a brush dab at display coords; keeps strokes
        continuous by drawing a line from the previous dab."""
        st = self._state
        r = max(1, int(self._size.value()))
        fill = 0 if erase else 255
        x = max(0, min(self._sw - 1, x))
        y = max(0, min(self._sh - 1, y))
        d = ImageDraw.Draw(st["mask"])
        drag = st["drag"]
        if drag is not None and drag[0] == erase:
            d.line([(drag[1], drag[2]), (x, y)], fill=fill,
                   width=2 * r, joint="curve")
        d.ellipse([x - r, y - r, x + r, y + r], fill=fill)
        st["drag"] = (erase, x, y)
        st["edited"] = True

    def _press(self, x, y, erase=False):
        st = self._state
        x = max(0, min(self._sw - 1, x))
        y = max(0, min(self._sh - 1, y))
        st["drag"] = None
        if self._tool() == "wand":
            sel = wand_select(st["disp"], x, y, int(self._tol.value()))
            st["mask"] = ImageChops.lighter(
                st["mask"], Image.frombytes("L", (self._sw, self._sh),
                                            bytes(sel)))
            st["edited"] = True
            self._redraw()
        else:
            self._paint(x, y, erase=erase)
            self._schedule_redraw()

    def _move(self, x, y):
        st = self._state
        r = 4 if self._tool() == "wand" else max(1, int(self._size.value()))
        self._canvas.set_ring((x, y, r))
        if st["drag"] is not None:
            self._paint(x, y, erase=st["drag"][0])
            self._schedule_redraw()

    def _release(self):
        if self._state["drag"] is not None:
            self._state["drag"] = None
            self._redraw()          # final frame immediately, no debounce

    # ------------------------------------------------------------- redraw --
    def _redraw(self):
        """Recomposite the picture with the current mask in red."""
        st = self._state
        red = Image.new("RGBA", (self._sw, self._sh), (232, 40, 40, 255))
        red.putalpha(st["mask"].point(lambda v: v * 150 // 255))
        self._canvas.set_pixmap(
            pil_to_pixmap(Image.alpha_composite(st["shown"], red)))

    def _schedule_redraw(self):
        """Coalesce repaints: painting is cheap, pixmap updates less so."""
        if self._redraw_job is None:
            self._redraw_job = QTimer(self)
            self._redraw_job.setSingleShot(True)
            self._redraw_job.timeout.connect(self._flush_redraw)
            self._redraw_job.start(30)

    def _flush_redraw(self):
        self._redraw_job = None
        self._redraw()

    # -------------------------------------------------------- mask actions --
    def _full_mask(self):
        """The selection at the source image's resolution. An untouched
        loaded mask keeps its original full-res pixels; anything painted here
        is the display-resolution mask upscaled."""
        st = self._state
        if st["loaded"] is not None and not st["edited"]:
            return st["loaded"]
        return st["mask"].resize(st["full"].size, Image.LANCZOS)

    def _clear_mask(self):
        self._state["mask"] = Image.new("L", (self._sw, self._sh), 0)
        self._state["loaded"] = None
        self._state["edited"] = False
        self._redraw()

    def _invert_mask(self):
        self._state["mask"] = ImageOps.invert(self._state["mask"])
        self._state["edited"] = True
        self._redraw()

    def _save_mask(self):
        out = self._state["mask_out"]
        try:
            self._full_mask().save(out, format="PNG")
        except OSError as e:
            QMessageBox.critical(self, "Mask Tool", f"Could not save mask: {e}")
            return
        self._ctrl.append("system", f"Saved the selection as "
                           f"'{os.path.basename(out)}' (white = the hidden "
                           "area). Masks are plain PNGs - the same convention "
                           "ComfyUI uses, so they work in either tool.")

    def _load_mask(self):
        paths_sel, _f = QFileDialog.getOpenFileNames(
            self, "Load a saved mask PNG", "",
            "PNG images (*.png);;All files (*)")
        if not paths_sel:
            return
        try:
            with Image.open(paths_sel[0]) as im:
                m = im.convert("L")
        except Exception as e:
            QMessageBox.critical(self, "Mask Tool",
                                 f"Could not load mask: {e}")
            return
        self._state["loaded"] = m
        self._state["edited"] = False
        self._state["mask"] = (m if m.size == (self._sw, self._sh)
                               else m.resize((self._sw, self._sh),
                                             Image.LANCZOS))
        self._redraw()

    def _apply_mask(self):
        st = self._state
        src_base = st["base"]
        m = self._full_mask()
        if m.getextrema()[1] == 0:
            QMessageBox.warning(
                self, "Mask Tool",
                "The mask is empty - paint an area (or load a mask) first.")
            return
        if self._on_before_apply:
            try:
                self._on_before_apply()
            except Exception:
                pass
        try:
            out = apply_alpha_mask(st["src"], m,
                                   feather=int(self._feather.value()),
                                   out_path=st["out"])
        except (RuntimeError, OSError) as e:
            QMessageBox.critical(self, "Mask Tool", str(e))
            return
        if catalog_id_for_file(self._scene, src_base):
            repoint_catalog_file(self._scene, src_base, out)
            note = ("the catalog entry was repointed, so the stage now "
                    "shows the masked version")
        else:
            note = ("no catalog entry to repoint - re-add the image with "
                    "a kind, or press Synthesize, to put it on the "
                    "stage")
        if self._on_applied:
            try:
                self._on_applied()
            except Exception:
                pass
        # Show that it saved: reload the window from the masked file over a
        # checkerboard, and chain any further masks onto the result.
        try:
            with Image.open(out) as im:
                im.load()
                fresh = im.convert("RGBA")
            disp = fresh.copy()
            disp.thumbnail((620, 620))
            st["full"] = fresh
            st["shown"] = Image.alpha_composite(
                checker(disp.width, disp.height), disp)
            st["disp"] = st["shown"].convert("RGB")
            st["src"] = out
            st["base"] = os.path.basename(out)
            st["mask"] = Image.new("L", (self._sw, self._sh), 0)
            st["loaded"] = None
            st["edited"] = False
            self._redraw()
        except Exception:
            pass
        self._ctrl.append("system",
                          f"'{src_base}' -> '{os.path.basename(out)}': "
                          "saved - the painted area is now real transparency "
                          "(shown over a checkerboard in the mask window); "
                          f"{note}.")
