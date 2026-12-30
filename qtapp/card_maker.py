# -*- coding: utf-8 -*-
"""Card maker dialog: Qt port of the tkinter Card Maker.

Build and maintain scene-pack "cards" without hand-editing JSON - new packs
with a manifest, add/label images, remove backgrounds, mask cutouts, and the
pack's scene instruction, all from one window. The footer (image controls,
status line, card actions) sits at the bottom and keeps its space; the
scrollable body absorbs the squeeze.
"""

import json
import os
import queue
import shutil
import tempfile
import threading

from PIL import Image

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from stage import paths, segmentation
from stage.cards import (MANIFEST_NAME, add_images_to_pack, catalog_id_for_file,
                         create_pack, load_manifest, repoint_catalog_file,
                         remove_from_catalog, save_manifest, set_image_info)
from stage.catalog import IMAGE_EXTS, load_catalog
from stage.scene import scene_dir, scene_dirs
from stage.sharing import export_card_zip, install_card_zip

from . import theme as theme_mod
from .controller import load_catalog_safe
from .imaging import pil_to_pixmap
from .mask_tool import MaskToolDialog

THUMB_W, THUMB_H = 284, 130


class CardMakerDialog(QDialog):
    """`parent_win` is the MainWindow (its Scene-card editor is reused);
    `controller` is the StageController that carries the system notes."""

    def __init__(self, parent_win, controller):
        super().__init__(parent_win)
        self.setWindowTitle("Card Maker")
        self.resize(900, 700)
        self.setMinimumSize(720, 520)
        self._parent_win = parent_win
        self._ctrl = controller
        self._items = []            # list row -> image file name in the pack
        self._icon_cache = {}       # (path, mtime) -> QIcon | None
        self._bg_q = queue.Queue()  # background-removal worker results
        self._child_dialogs = []   # mask/curator windows stay alive
        self._undo_stack = []      # [(label, pack name, snapshot dir), ...]
        self._redo_stack = []
        self._build_ui()
        self._refresh_pack_combo()
        # open on the active pack (or the first one that exists)
        init = controller.scene or (scene_dirs()[0] if scene_dirs() else "")
        if init:
            idx = self.pack_combo.findText(init)
            if idx >= 0:
                self.pack_combo.setCurrentIndex(idx)
            self.name_edit.setText(init)
        self._load_pack()
        # background-removal results pump (the chat panel that also carries
        # them often sits behind the Card Maker, so they are shown HERE)
        self._bg_timer = QTimer(self)
        self._bg_timer.timeout.connect(self._drain_bg)
        self._bg_timer.start(250)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(5)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        bv = QVBoxLayout(body)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(8)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # --- pack selection / creation ----------------------------------
        pack_row = QHBoxLayout()
        pack_row.addWidget(QLabel("Pack:"))
        self.pack_combo = QComboBox()
        self.pack_combo.setFixedWidth(180)
        self.pack_combo.currentIndexChanged.connect(
            lambda _i: self._load_pack())
        pack_row.addWidget(self.pack_combo)
        pack_row.addSpacing(8)
        pack_row.addWidget(QLabel("name:"))
        self.name_edit = QLineEdit()
        self.name_edit.setFixedWidth(150)
        pack_row.addWidget(self.name_edit)
        new_btn = QPushButton("New pack")
        new_btn.clicked.connect(self._new_pack)
        pack_row.addWidget(new_btn)
        curate_btn = QPushButton("Curate...")
        curate_btn.clicked.connect(self._curate)
        pack_row.addWidget(curate_btn)
        pack_row.addStretch(1)
        bv.addLayout(pack_row)

        # --- manifest (the card itself) ---------------------------------
        mf = QGroupBox(f"Card (saved to scenes/<pack>/{MANIFEST_NAME})")
        form = QFormLayout(mf)
        form.setSpacing(4)
        r1 = QHBoxLayout()
        r1.addWidget(QLabel("Title:"))
        self.title_edit = QLineEdit()
        r1.addWidget(self.title_edit, 1)
        r1.addWidget(QLabel("Author:"))
        self.author_edit = QLineEdit()
        self.author_edit.setFixedWidth(140)
        r1.addWidget(self.author_edit)
        form.addRow(r1)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("Tags:"))
        self.tags_edit = QLineEdit()
        r2.addWidget(self.tags_edit, 1)
        form.addRow(r2)
        r3 = QHBoxLayout()
        r3.addWidget(QLabel("Pitch:"))
        self.pitch_edit = QLineEdit()
        r3.addWidget(self.pitch_edit, 1)
        form.addRow(r3)
        hint = QLabel("One-line pitch = what the card is.")
        hint.setStyleSheet(f"color: {theme_mod.color('hint')}; font-size: 11px;")
        form.addRow(hint)
        r4 = QHBoxLayout()
        r4.addWidget(QLabel("Opening:"))
        self.opening_edit = QLineEdit()
        r4.addWidget(self.opening_edit, 1)
        form.addRow(r4)
        hint = QLabel("Optional one-line opening-scene hint - seeds the "
                      "first narration; saved in pack.json and shipped with "
                      "the card zip.")
        hint.setStyleSheet(f"color: {theme_mod.color('hint')}; font-size: 11px;")
        hint.setWordWrap(True)
        form.addRow(hint)
        bv.addWidget(mf)

        # --- images ------------------------------------------------------
        ig = QGroupBox("Images in this pack")
        iv = QHBoxLayout(ig)
        self.img_list = QListWidget()
        self.img_list.setIconSize(QSize(36, 36))
        self.img_list.currentRowChanged.connect(
            lambda _r: self._load_image_info())
        iv.addWidget(self.img_list, 1)

        # --- selected image detail panel --------------------------------
        det = QGroupBox("Selected image")
        dv = QVBoxLayout(det)
        self.thumb = QLabel("(select an image)")
        self.thumb.setFixedSize(THUMB_W, THUMB_H)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setStyleSheet(
            f"background: {theme_mod.color('panel')}; "
            f"color: {theme_mod.color('dim')};")
        dv.addWidget(self.thumb, 0, Qt.AlignHCenter)
        r = QHBoxLayout()
        r.addWidget(QLabel("File:"))
        self.det_file = QLabel("(select an image)")
        self.det_file.setWordWrap(True)
        r.addWidget(self.det_file, 1)
        dv.addLayout(r)
        r = QHBoxLayout()
        r.addWidget(QLabel("Catalog id:"))
        self.det_id = QLabel("")
        r.addWidget(self.det_id, 1)
        dv.addLayout(r)
        r = QHBoxLayout()
        r.addWidget(QLabel("Kind:"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItems(["place", "character"])
        self.kind_combo.setFixedWidth(100)
        r.addWidget(self.kind_combo)
        r.addStretch(1)
        dv.addLayout(r)
        hint = QLabel("Description - what the image shows; goes to the model "
                      "and shows as the caption:")
        hint.setStyleSheet(f"color: {theme_mod.color('hint')}; font-size: 11px;")
        hint.setWordWrap(True)
        dv.addWidget(hint)
        self.desc_edit = QPlainTextEdit()
        self.desc_edit.setFixedHeight(84)
        dv.addWidget(self.desc_edit)
        r = QHBoxLayout()
        r.addWidget(QLabel("Tags:"))
        self.det_tags = QLineEdit()
        r.addWidget(self.det_tags, 1)
        dv.addLayout(r)
        save_info_btn = QPushButton("Save image info")
        save_info_btn.clicked.connect(self._save_image_info)
        dv.addWidget(save_info_btn)
        iv.addWidget(det)
        bv.addWidget(ig, 1)

        # --- footer: image controls --------------------------------------
        ctrl = QHBoxLayout()
        add_btn = QPushButton("Add images...")
        add_btn.clicked.connect(self._add_images)
        ctrl.addWidget(add_btn)
        bg_btn = QPushButton("Remove bg")
        bg_btn.clicked.connect(self._remove_bg)
        ctrl.addWidget(bg_btn)
        ctrl.addWidget(QLabel("Device:"))
        self.device_combo = QComboBox()
        self.device_combo.addItems(["cpu", "gpu"])
        self.device_combo.setFixedWidth(62)
        self.device_combo.setToolTip(
            "Inference device for background removal. GPU needs the "
            "rembg[gpu] build (install.bat rembg-gpu) plus matching "
            "CUDA/cuDNN; without them the cutout still runs, on CPU, and "
            "the log says so.")
        _dev = str(self._ctrl.config.get("segmentation_device", "cpu")).lower()
        self.device_combo.setCurrentIndex(1 if _dev.startswith("gpu") else 0)
        self.device_combo.currentIndexChanged.connect(self._on_device_change)
        ctrl.addWidget(self.device_combo)
        mask_btn = QPushButton("Mask...")
        mask_btn.clicked.connect(self._open_mask)
        ctrl.addWidget(mask_btn)
        self.remove_btn = QPushButton("Clear")
        self.remove_btn.setToolTip("Drop the catalog entry; the image file "
                                   "stays in the pack folder.")
        self.remove_btn.clicked.connect(self._remove_image)
        ctrl.addWidget(self.remove_btn)
        self.delete_btn = QPushButton("Delete file")
        self.delete_btn.setToolTip("Delete the image file from the pack and "
                                   "drop its catalog entry (undoable).")
        self.delete_btn.clicked.connect(lambda: self._delete_image())
        ctrl.addWidget(self.delete_btn)
        self.synth_btn = QPushButton("Synthesize")
        self.synth_btn.setToolTip(
            "Teach the model the selected pack's scene card + all its "
            "gallery images and have it hold them in context (runs a "
            "briefing turn; watch the chat log for the reply)")
        self.synth_btn.clicked.connect(self._on_synthesize)
        self._ctrl.busyChanged.connect(self._on_ctrl_busy)
        self.synth_btn.setEnabled(not self._ctrl._busy)
        ctrl.addWidget(self.synth_btn)
        ctrl.addStretch(1)
        self.undo_btn = QPushButton("Undo")
        self.undo_btn.setToolTip("Restore the pack to the state before the "
                                 "last change")
        self.undo_btn.clicked.connect(self._undo)
        ctrl.addWidget(self.undo_btn)
        self.redo_btn = QPushButton("Redo")
        self.redo_btn.setToolTip("Re-apply the change that Undo just took "
                                 "back")
        self.redo_btn.clicked.connect(self._redo)
        ctrl.addWidget(self.redo_btn)
        outer.addLayout(ctrl)
        self._update_history_btns()

        self.status_lbl = QLabel("")
        self.status_lbl.setStyleSheet(
            f"color: {theme_mod.color('hint')};")
        self.status_lbl.setWordWrap(True)
        outer.addWidget(self.status_lbl)

        # --- bottom buttons ----------------------------------------------
        bottom = QHBoxLayout()
        card_btn = QPushButton("Scene card...")
        card_btn.clicked.connect(self._scene_card)
        bottom.addWidget(card_btn)
        install_btn = QPushButton("Install zip...")
        install_btn.clicked.connect(self._install_zip)
        bottom.addWidget(install_btn)
        export_btn = QPushButton("Export zip...")
        export_btn.clicked.connect(self._export_zip)
        bottom.addWidget(export_btn)
        bottom.addStretch(1)
        save_btn = QPushButton("Save card")
        save_btn.setObjectName("primaryBtn")
        save_btn.clicked.connect(self._save_card)
        bottom.addWidget(save_btn)
        outer.addLayout(bottom)

    # ------------------------------------------------------------- packs --
    def _refresh_pack_combo(self):
        cur = self.pack_combo.currentText() if hasattr(self, "pack_combo") \
            else ""
        self.pack_combo.blockSignals(True)
        self.pack_combo.clear()
        self.pack_combo.addItems(scene_dirs())
        if cur:
            idx = self.pack_combo.findText(cur)
            if idx >= 0:
                self.pack_combo.setCurrentIndex(idx)
        self.pack_combo.blockSignals(False)

    def _pack_name(self):
        return self.pack_combo.currentText().strip()

    def _load_pack(self):
        name = (self._pack_name() or self.name_edit.text()).strip()
        if not name:
            return
        m = load_manifest(name)
        self.title_edit.setText(m["title"])
        self.author_edit.setText(m["author"])
        self.tags_edit.setText(", ".join(m["tags"]))
        self.pitch_edit.setText(m["pitch"])
        self.opening_edit.setText(m.get("opening", ""))
        self._refresh_images()

    def _new_pack(self):
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Card Maker",
                                "Give the new pack a name first.")
            return
        try:
            create_pack(name)
        except (ValueError, OSError) as e:
            QMessageBox.critical(self, "Card Maker",
                                 f"Could not create pack: {e}")
            return
        self._refresh_pack_combo()
        idx = self.pack_combo.findText(name)
        if idx >= 0:
            self.pack_combo.setCurrentIndex(idx)
        self._load_pack()
        if not self._ctrl._busy:
            self._ctrl.refresh_scenes()
        self._ctrl.append("system", f"Card pack '{name}' created under "
                           f"scenes/{name}/ with a pack.json manifest. "
                           "Add images, then Save card.")

    def _curate(self):
        """Curate a folder of generations into a new pack, then select and
        load it here so the card can be polished right away."""
        from .curator import CuratorDialog
        dlg = CuratorDialog(self, self._ctrl, on_applied=self._select_pack)
        self._keep_child(dlg)
        dlg.show()

    def _select_pack(self, name):
        self._refresh_pack_combo()
        idx = self.pack_combo.findText(name)
        if idx >= 0:
            self.pack_combo.setCurrentIndex(idx)
        self.name_edit.setText(name)
        self._load_pack()

    def _keep_child(self, dlg):
        self._child_dialogs.append(dlg)
        dlg.destroyed.connect(
            lambda _=None: self._child_dialogs.remove(dlg)
            if dlg in self._child_dialogs else None)

    # ------------------------------------------------------------ images --
    def _selected_base(self):
        row = self.img_list.currentRow()
        return self._items[row] if 0 <= row < len(self._items) else None

    def _refresh_images(self):
        prev = self._selected_base()          # keep the detail panel in sync
        self.img_list.clear()
        self._items.clear()
        name = self._pack_name()
        if not name:
            self._load_image_info()
            return
        labeled = {
            os.path.normcase(os.path.basename(e.get("file", ""))):
                f"{e['id']}  [{e.get('kind', 'place')}]  \u00b7  "
                f"{os.path.basename(e.get('file', ''))}"
            for e in load_catalog(name).values()}
        try:
            names = sorted(os.listdir(scene_dir(name)))
        except OSError:
            names = []
        for fn in names:
            if not fn.lower().endswith(IMAGE_EXTS):
                continue
            self._items.append(fn)
            item = QListWidgetItem(labeled.get(
                os.path.normcase(fn), f"(unlabeled)  {fn}"))
            icon = self._icon_for(os.path.join(scene_dir(name), fn))
            if icon is not None:
                item.setIcon(icon)
            self.img_list.addItem(item)
        if prev is not None and prev in self._items:
            self.img_list.setCurrentRow(self._items.index(prev))
        self._load_image_info()

    def _icon_for(self, path):
        """A small list-row thumbnail for `path`, cached by (path, mtime) so
        rebuilding the list never re-decodes unchanged pictures."""
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return None
        key = (path, mtime)
        if key in self._icon_cache:
            return self._icon_cache[key]
        icon = None
        try:
            with Image.open(path) as im:
                im = im.convert("RGBA")
                im.thumbnail((36, 36))
                pm = pil_to_pixmap(im)
            if pm is not None and not pm.isNull():
                icon = QIcon(pm)
        except Exception:
            icon = None
        if len(self._icon_cache) > 400:
            self._icon_cache.clear()
        self._icon_cache[key] = icon
        return icon

    def _show_thumb(self, base):
        """Show the selected image's thumbnail (or a placeholder). Transparent
        cutouts are composited over the field colour so they read as part of
        the card instead of floating on transparency."""
        if not base:
            self.thumb.setText("(select an image)")
            self.thumb.setPixmap(QPixmap())
            return
        try:
            path = os.path.join(scene_dir(self._pack_name()), base)
            with Image.open(path) as im:
                im = im.convert("RGBA")
                im.thumbnail((THUMB_W, THUMB_H))
                bg = Image.new("RGBA", im.size, (35, 36, 43, 255))
                pm = pil_to_pixmap(Image.alpha_composite(bg, im).convert("RGB"))
            if pm is None:
                raise ValueError("no pixmap")
            self.thumb.setText("")
            self.thumb.setPixmap(pm)
        except Exception:
            self.thumb.setPixmap(QPixmap())
            self.thumb.setText("(no preview)")

    def _load_image_info(self):
        """Map the selected image to its catalog metadata."""
        name = self._pack_name()
        base = self._selected_base()
        self.desc_edit.clear()
        self.det_tags.setText("")
        self.det_id.setText("")
        if not name or not base:
            self.det_file.setText("(select an image)")
            self._show_thumb(None)
            return
        self.det_file.setText(base)
        self._show_thumb(base)
        entry = None
        for e in load_catalog(name).values():
            if os.path.normcase(os.path.basename(e.get("file", ""))) == \
                    os.path.normcase(base):
                entry = e
                break
        if entry is None:
            self.det_id.setText("(unlabeled - Save creates it)")
            self.kind_combo.setCurrentIndex(0)
            return
        self.det_id.setText(entry["id"])
        self.desc_edit.setPlainText(entry.get("description", ""))
        self.det_tags.setText(", ".join(entry.get("tags", [])))
        self.kind_combo.setCurrentIndex(
            1 if entry.get("kind", "place") == "character" else 0)

    def _reload_active_pack(self):
        """Keep the app's gallery in sync when the active pack changed."""
        if self._ctrl.scene == self._pack_name():
            self._ctrl.images = load_catalog_safe(self._ctrl.scene)
            self._ctrl._pack_ver += 1   # new gallery: prompt cache is stale
            self._ctrl._refresh_gallery()
            self._ctrl._update_status()

    def _on_ctrl_busy(self, busy):
        """Mirror the controller's busy state on the Synthesize button."""
        if hasattr(self, "synth_btn"):
            self.synth_btn.setEnabled(not busy)

    def _on_synthesize(self):
        """Synthesize the pack selected here: point the controller at it
        first (the main window's scene combo follows via scenePick), then
        run the briefing turn. The reply lands in the chat log."""
        name = self._pack_name()
        if not name:
            QMessageBox.warning(self, "Card Maker", "Pick a pack first.")
            return
        if self._ctrl.scene != name:
            self._ctrl.set_scene(name)
        if self._ctrl.scene != name:
            # set_scene bailed out (the controller is busy on another pack)
            self.status_lbl.setText(
                f"Busy on '{self._ctrl.scene}' - wait for the current "
                "reply before synthesizing another pack.")
            return
        self._ctrl.synthesize()
        self.status_lbl.setText(
            f"Synthesizing '{name}': scene card + gallery images are being "
            "sent to the model - watch the chat log.")

    def _save_image_info(self):
        name = self._pack_name()
        base = self._selected_base()
        if not name or not base:
            QMessageBox.warning(self, "Card Maker", "Select an image first.")
            return
        self._push_checkpoint(f"Edit info for '{base}'")
        try:
            img_id, created = set_image_info(
                name, base, description=self.desc_edit.toPlainText(),
                tags=self.det_tags.text(), kind=self.kind_combo.currentText())
        except (OSError, ValueError) as e:
            QMessageBox.critical(self, "Card Maker",
                                 f"Could not save image info: {e}")
            return
        self._refresh_images()          # reselects `base`, reloads the panel
        self._reload_active_pack()
        self.status_lbl.setText(f"Saved image info for '{base}' (catalog id "
                                f"'{img_id}', {'created' if created else 'updated'}).")
        self._ctrl.append("system",
                          f"Image info saved for '{base}' as catalog entry "
                          f"'{img_id}'"
                          + (" (created)" if created else "")
                          + " - the description, tags and kind now ship with "
                            "the card and steer what the model sees.")

    def _add_images(self):
        name = self._pack_name()
        if not name:
            QMessageBox.warning(self, "Card Maker",
                                "Create or pick a pack first.")
            return
        paths, _f = QFileDialog.getOpenFileNames(
            self, f"Add images to '{name}'", "",
            "Images (*.png *.jpg *.jpeg *.gif *.webp *.bmp);;All files (*)")
        if not paths:
            return
        self._push_checkpoint(f"Add {len(paths)} image(s) to '{name}'")
        added = add_images_to_pack(list(paths), name,
                                   kind=self.kind_combo.currentText())
        self._refresh_images()
        self._reload_active_pack()
        self._ctrl.append("system", f"Added {len(added)} image(s) to "
                           f"'{name}' as kind "
                           f"'{self.kind_combo.currentText()}'. Catalog "
                           "entries created; select one and write its own "
                           "description/tags with 'Save image info', or let "
                           "Synthesize fill them.")

    def _remove_image(self):
        name = self._pack_name()
        base = self._selected_base()
        if not name or not base:
            QMessageBox.warning(self, "Card Maker", "Select an image first.")
            return
        img_id = catalog_id_for_file(name, base)
        if img_id is None:
            QMessageBox.warning(
                self, "Card Maker",
                f"'{base}' has no catalog entry - re-add it with a kind or "
                "press Synthesize first.")
            return
        self._push_checkpoint(f"Clear '{base}' from the card")
        if remove_from_catalog(name, img_id):
            self._refresh_images()
            self._reload_active_pack()
            self._ctrl.append("system", f"Cleared '{img_id}' from '{name}' "
                               "(the image file stays on disk).")

    def _delete_image(self, confirm=True):
        """Delete the selected image FILE from the pack, catalog entry and
        all. Unlike Clear - which only drops the label - the file leaves
        the pack folder; the checkpoint taken beforehand makes it undoable.
        """
        name = self._pack_name()
        base = self._selected_base()
        if not name or not base:
            QMessageBox.warning(self, "Card Maker", "Select an image first.")
            return
        if confirm:
            r = QMessageBox.question(
                self, "Card Maker",
                f"Delete '{base}' from '{name}'?\n\n"
                "The image file leaves the pack and its catalog entry goes "
                "with it. Undo can bring it back.")
            if r != QMessageBox.Yes:
                return
        self._push_checkpoint(f"Delete image '{base}'")
        img_id = catalog_id_for_file(name, base)
        if img_id is not None:
            remove_from_catalog(name, img_id)
        try:
            os.remove(os.path.join(scene_dir(name), base))
        except OSError as e:
            QMessageBox.critical(self, "Card Maker",
                                 f"Could not delete '{base}': {e}")
            return
        self._refresh_images()
        self._reload_active_pack()
        self.status_lbl.setText(f"Deleted '{base}' from '{name}' "
                                "(Undo restores it).")
        self._ctrl.append("system", f"Deleted '{base}' from '{name}' - the "
                           "file and its catalog entry are gone; press Undo "
                           "to put them back.")

    # --------------------------------------------------------- undo / redo --
    MAX_HISTORY = 12      # checkpoint snapshots kept per stack

    def _snapshot(self, name):
        """Copy scenes/<name>/ into a fresh temp folder; None when the pack
        folder does not exist (yet)."""
        if not name:
            return None
        src = scene_dir(name)
        if not os.path.isdir(src):
            return None
        tmp = tempfile.mkdtemp(prefix="cardmaker_ckpt_")
        try:
            shutil.copytree(src, tmp, dirs_exist_ok=True)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            return None
        return tmp

    def _push_checkpoint(self, label, name=None):
        """Remember the current pack state so Undo can restore it. Any new
        change clears the redo history, like in an editor."""
        if name is None:
            name = self._pack_name()
        snap = self._snapshot(name)
        if snap is None:
            return
        self._undo_stack.append((label, name, snap))
        while len(self._undo_stack) > self.MAX_HISTORY:
            _l, _n, old = self._undo_stack.pop(0)
            shutil.rmtree(old, ignore_errors=True)
        for _l, _n, old in self._redo_stack:
            shutil.rmtree(old, ignore_errors=True)
        self._redo_stack.clear()
        self._update_history_btns()

    def _restore_snap(self, snap, name):
        """Make scenes/<name>/ hold exactly the snapshot's contents again -
        files added after the checkpoint are dropped, deleted ones return."""
        dst = scene_dir(name)
        os.makedirs(dst, exist_ok=True)
        for fn in os.listdir(dst):
            p = os.path.join(dst, fn)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass
        shutil.copytree(snap, dst, dirs_exist_ok=True)

    def _undo(self):
        """Restore the pack to the state before the last change; the state
        that is replaced goes onto the redo stack."""
        if not self._undo_stack:
            self.status_lbl.setText("Nothing to undo.")
            return
        label, name, snap = self._undo_stack.pop()
        cur = self._snapshot(name)
        if cur is not None:
            self._redo_stack.append((label, name, cur))
            while len(self._redo_stack) > self.MAX_HISTORY:
                _l, _n, old = self._redo_stack.pop(0)
                shutil.rmtree(old, ignore_errors=True)
        self._restore_snap(snap, name)
        shutil.rmtree(snap, ignore_errors=True)
        self._after_history_restore(name, f"Undo ({label})")

    def _redo(self):
        """Re-apply the change that Undo just took back."""
        if not self._redo_stack:
            self.status_lbl.setText("Nothing to redo.")
            return
        label, name, snap = self._redo_stack.pop()
        cur = self._snapshot(name)
        if cur is not None:
            self._undo_stack.append((label, name, cur))
            while len(self._undo_stack) > self.MAX_HISTORY:
                _l, _n, old = self._undo_stack.pop(0)
                shutil.rmtree(old, ignore_errors=True)
        self._restore_snap(snap, name)
        shutil.rmtree(snap, ignore_errors=True)
        self._after_history_restore(name, f"Redo ({label})")

    def _after_history_restore(self, name, note):
        if name == self._pack_name():
            self._load_pack()          # manifest fields + image list again
            self._reload_active_pack()
        self._update_history_btns()
        self.status_lbl.setText(f"{note}: '{name}' restored.")
        self._ctrl.append("system", f"{note} - '{name}' was restored "
                           "(images, catalog.json and pack.json).")

    def _update_history_btns(self):
        self.undo_btn.setEnabled(bool(self._undo_stack))
        self.redo_btn.setEnabled(bool(self._redo_stack))

    # ------------------------------------------------- background removal --
    def _on_device_change(self, index):
        """Remember the cutout device (config.json), like the other knobs."""
        value = "gpu" if index == 1 else "cpu"
        self._ctrl.config["segmentation_device"] = value
        try:
            cfg = paths.load_json(paths.CONFIG_PATH, {})
            cfg["segmentation_device"] = value
            with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    def _remove_bg(self):
        """Segment the selected image out of its background. Runs on a worker
        thread (rembg's first use on a machine downloads the ~1 GB model;
        CPU inference takes seconds) and reports back through the queue."""
        name = self._pack_name()
        base = self._selected_base()
        if not name or not base:
            QMessageBox.warning(self, "Card Maker", "Select an image first.")
            return
        src = os.path.join(scene_dir(name), base)
        device = (self.device_combo.currentText().lower()
                  if hasattr(self, "device_combo") else "cpu")
        self.status_lbl.setText(f"Segmenting '{base}' out of its background "
                                f"on {device.upper()} - the first run on this "
                                "machine downloads the ~1 GB model...")
        self._ctrl.append("system", f"Segmenting '{base}' out of its "
                           f"background on {device.upper()} (the first run on "
                           "this machine downloads the ~1 GB model)...")
        self._push_checkpoint(f"Remove bg from '{base}'")

        def worker():
            try:
                out, engine = segmentation.remove_background(src,
                                                             device=device)
            except BaseException as e:
                # SystemExit and friends are BaseExceptions, so a bare
                # "except Exception" would let them kill this thread
                # silently and leave the dialog pumping an empty queue -
                # "Segmenting..." forever. Report them like any failure.
                if isinstance(e, KeyboardInterrupt):
                    raise
                self._bg_q.put(("err", base, f"{type(e).__name__}: {e}",
                                None))
                return
            if engine == "already":
                self._bg_q.put(("already", base, None))
                return
            # why rembg was unavailable (flood fill), or - when it did run -
            # why it did not run on the device that was asked for
            reason = (segmentation._REMBG_ERROR if engine == "floodfill"
                      else segmentation._REMBG_NOTE)
            repoint_catalog_file(name, base, out)
            self._bg_q.put(("ok", base, os.path.basename(out), engine,
                            reason))

        threading.Thread(target=worker, daemon=True).start()

    def _drain_bg(self):
        """Main-thread pump for background-removal results."""
        try:
            while True:
                item = self._bg_q.get_nowait()
                self._refresh_images()
                self._reload_active_pack()
                if item[0] == "ok":
                    _, base, outname, engine, reason = item
                    if engine == "rembg":
                        how = "rembg cutout"
                    else:
                        how = "built-in flood-fill cutout"
                    if reason:
                        how += f"; {reason}"
                    self.status_lbl.setText(f"Done: '{base}' -> '{outname}' "
                                             f"({how})")
                    self._ctrl.append("system", f"'{base}' -> '{outname}' "
                                       f"(transparent {how}); the stage now "
                                       "overlays it on place scenes.")
                elif item[0] == "already":
                    self.status_lbl.setText(f"'{item[1]}' is already a "
                                             "transparent cutout - nothing "
                                             "to do.")
                    self._ctrl.append("system", f"'{item[1]}' is already a "
                                       "transparent cutout - nothing to do.")
                else:
                    self.status_lbl.setText(f"Background removal failed for "
                                             f"'{item[1]}': {item[2]}")
                    self._ctrl.append("error",
                                      f"Background removal failed for "
                                      f"'{item[1]}': {item[2]}")
        except queue.Empty:
            pass

    # ------------------------------------------------------------- mask ----
    def _open_mask(self):
        name = self._pack_name()
        sel = self._selected_base()
        if not name or not sel:
            QMessageBox.warning(self, "Card Maker",
                                "Select an image to mask first.")
            return
        dlg = MaskToolDialog(self, self._ctrl, name, sel,
                             on_before_apply=lambda: self._push_checkpoint(
                                 f"Mask '{sel}'"),
                             on_applied=lambda: (self._refresh_images(),
                                                 self._reload_active_pack()))
        self._keep_child(dlg)
        dlg.show()

    # -------------------------------------------------------- card actions --
    def _scene_card(self):
        name = self._pack_name()
        if not name:
            QMessageBox.warning(self, "Card Maker", "Pick a pack first.")
            return
        self._parent_win._edit_scene_card(name)

    def _save_card(self):
        name = (self._pack_name() or self.name_edit.text()).strip()
        if not name:
            QMessageBox.warning(self, "Card Maker", "Name the pack first.")
            return
        # Manifest edits are undoable too: checkpoint first, but only when
        # something actually differs - otherwise every Save would add a
        # no-op step to the undo history. Without this, Undoing any later
        # pack change would silently roll the manifest back as well, since
        # snapshots cover the whole pack folder including pack.json.
        try:
            old_m = load_manifest(name)
            new_m = {
                "title": self.title_edit.text(),
                "author": self.author_edit.text(),
                "tags": self.tags_edit.text(),
                "pitch": self.pitch_edit.text(),
                "opening": self.opening_edit.text(),
            }
            if any(str(old_m.get(k, "")).strip() != str(v).strip()
                   for k, v in new_m.items() if k != "tags") or \
                    [t.strip().lower() for t in old_m.get("tags", [])] != \
                    [t.strip().lower() for t in new_m["tags"].split(",") if t.strip()]:
                self._push_checkpoint(f"Edit card info for '{name}'",
                                      name=name)
        except (OSError, ValueError):
            pass
        try:
            os.makedirs(scene_dir(name), exist_ok=True)
            save_manifest({
                "title": self.title_edit.text(),
                "author": self.author_edit.text(),
                "tags": self.tags_edit.text(),
                "pitch": self.pitch_edit.text(),
                "opening": self.opening_edit.text(),
            }, scene=name)
        except OSError as e:
            QMessageBox.critical(self, "Card Maker",
                                 f"Could not save card: {e}")
            return
        self._refresh_pack_combo()
        if not self._ctrl._busy:
            self._ctrl.refresh_scenes()
        self._ctrl.append("system", f"Card '{name}' saved to "
                           f"scenes/{name}/{MANIFEST_NAME}. The pack is in "
                           "the Scene dropdown (press \u21bb if it does not "
                           "show up yet).")

    def _export_zip(self):
        name = self._pack_name()
        if not name:
            QMessageBox.warning(self, "Card Maker", "Pick a pack first.")
            return
        path, _f = QFileDialog.getSaveFileName(
            self, f"Save card '{name}' as a .zip", f"{name}.zip",
            "Card zip (*.zip);;All files (*)")
        if not path:
            return
        try:
            out = export_card_zip(name, path)
        except (OSError, FileNotFoundError) as e:
            QMessageBox.critical(self, "Card Maker", f"Could not export: {e}")
            return
        self._ctrl.append("system", f"Card '{name}' exported to "
                           f"'{os.path.basename(out)}' - images, catalog, "
                           "manifest, scene card and any bundled narrator, "
                           "in one shareable file.")

    def _install_zip(self):
        path, _f = QFileDialog.getOpenFileName(
            self, "Install a card .zip", "",
            "Card zip (*.zip);;All files (*)")
        if not path:
            return
        try:
            name, folder = install_card_zip(path)
        except FileExistsError:
            r = QMessageBox.question(
                self, "Card Maker",
                "A pack with that name already exists.\n"
                "Replace it with the card from the zip?")
            if r != QMessageBox.Yes:
                return
            try:
                name, folder = install_card_zip(path, replace=True)
            except Exception as e:
                QMessageBox.critical(self, "Card Maker",
                                     f"Could not install card: {e}")
                return
        except Exception as e:
            QMessageBox.critical(self, "Card Maker",
                                 f"Could not install card: {e}")
            return
        self._refresh_pack_combo()
        if not self._ctrl._busy:
            self._ctrl.refresh_scenes()
        idx = self.pack_combo.findText(name)
        if idx >= 0:
            self.pack_combo.setCurrentIndex(idx)
        self.name_edit.setText(name)
        self._load_pack()
        self._ctrl.append("system", f"Card '{name}' installed from "
                           f"'{os.path.basename(path)}' into "
                           f"scenes/{name}/ - it is in the Scene dropdown.")

    # ------------------------------------------------------------- close ----
    def closeEvent(self, e):
        self._bg_timer.stop()
        for stack in (self._undo_stack, self._redo_stack):
            for _label, _name, snap in stack:
                shutil.rmtree(snap, ignore_errors=True)
            stack.clear()
        super().closeEvent(e)
