# -*- coding: utf-8 -*-
"""Image Curator: Qt port of the tkinter curator window.

Screen a folder of images with the model (real vision, in batches), run a
text-only final coherence pick, then apply: keepers copied into a new pack,
drops quarantined to <source>/_rejected/ (never hard-deleted). The model's
scene story is written to scenes/<pack>/scene.txt on Apply.

`on_applied` is an optional callback receiving the new pack name after a
successful Apply (the Card Maker uses it to load the curated pack).

Threading model (same as the tkinter original): the curation run happens on
a worker thread that only talks through a queue; a 250 ms QTimer pump moves
items to the main thread. Closing the dialog sets the cancel event, which
stops the run at the next chunk.
"""

import html
import os
import queue
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QCheckBox, QDialog, QFileDialog,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QMessageBox, QPushButton, QSpinBox, QTextEdit,
                               QVBoxLayout)

from stage.backends import OpenAICompatibleBackend
from stage.curate import (CACHE_NAME, REPLY_SUFFIX, apply_curation,
                          best_of_group, content_key, curate_prompt,
                          final_prompt, find_near_duplicates,
                          list_source_images, load_cache, override_decision,
                          parse_curation_lines, plan_batches, save_cache,
                          story_prompt, write_scene_story)
from stage.images import _fit_box, image_data_url

from . import theme as theme_mod
from .imaging import pil_to_pixmap


class _PreviewLabel(QLabel):
    """Image preview that refits its pixmap whenever the pane resizes."""

    def __init__(self, dialog):
        super().__init__()
        self._dlg = dialog
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumWidth(280)
        self.setStyleSheet(
            f"background: {theme_mod.color('well')}; "
            f"border: 1px solid {theme_mod.color('border')};")

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._dlg._schedule_preview_refit()


class CuratorDialog(QDialog):
    def __init__(self, parent, controller, on_applied=None):
        super().__init__(parent)
        self.setWindowTitle("Image Curator")
        self.resize(1120, 780)
        self.setMinimumSize(760, 540)
        self._ctrl = controller
        self._on_applied = on_applied
        self._big_windows = []       # keep the large-image popups alive
        self._running = False
        self._preview_job = None   # debounced preview refit (see below)
        # run state (mirrors the tkinter closure variables)
        self.files = []              # curated image paths; index 1 == files[0]
        self.numbered = []           # [(1-based index, path)]
        self.decisions = {}          # 1-based index -> {decision, description, ...}
        self.overrides = {}          # manual Keep/Drop picks, survive re-screens
        self.story = ""              # the model's scene.txt story
        self.cancel = threading.Event()
        self.q = queue.Queue()
        # screening pictures do not need full detail: a dedicated (smaller)
        # side limit keeps the vision prefill cheap
        self.max_side = int(controller.config.get("curate_image_max_side", 384))
        # the per-image screening pass runs on a cheap "caption" backend
        self._build_caption_backend()
        self._build_ui()
        self._drain_timer = QTimer(self)
        self._drain_timer.timeout.connect(self._drain)
        self._drain_timer.start(250)

    def _build_caption_backend(self):
        """Small dedicated vision model for the screening pass (config.json
        "caption": base_url / model) with THINKING DISABLED and a hard output
        cap - the big model keeps its reasoning for the text-only final pick
        + story. Without a caption config the main model still runs the
        screening pass, just without thinking."""
        ctrl = self._ctrl
        cap_cfg = ctrl.config.get("caption") or {}
        self.cap_backend = ctrl.backend
        self.cap_model = str(cap_cfg.get("model", "") or "").strip()
        cap_url = str(cap_cfg.get("base_url", "") or "").strip()
        if (isinstance(ctrl.backend, OpenAICompatibleBackend)
                and (self.cap_model or cap_url)):
            merged = dict(ctrl.config)
            merged["openai_compatible"] = {
                **ctrl.config.get("openai_compatible", {}),
                **{k: v for k, v in cap_cfg.items()
                   if v not in ("", None)
                   and k not in ("max_tokens", "disable_thinking")}}
            self.cap_backend = OpenAICompatibleBackend(merged)
        self.cap_no_think = bool(cap_cfg.get("disable_thinking", True))
        self.cap_max_tokens = int(cap_cfg.get("max_tokens", 0) or 0)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(5)

        # ---- source folder ----
        row = QHBoxLayout()
        row.addWidget(QLabel("Source folder:"))
        self.src_edit = QLineEdit()
        row.addWidget(self.src_edit, 1)
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._browse)
        row.addWidget(browse_btn)
        outer.addLayout(row)

        # ---- pack name / caps / dedupe ----
        row = QHBoxLayout()
        row.addWidget(QLabel("New pack name:"))
        self.pack_edit = QLineEdit()
        self.pack_edit.setFixedWidth(170)
        row.addWidget(self.pack_edit)
        row.addSpacing(14)
        row.addWidget(QLabel("max keep (0 = all):"))
        self.cap_spin = QSpinBox()
        self.cap_spin.setRange(0, 99)
        # a floor, not a ceiling: the native Windows spinbox needs more than
        # the old 56px for two digits plus its arrows, which clipped "12"
        # down to a lone "1". The style's own size hint now decides.
        self.cap_spin.setMinimumWidth(76)
        row.addWidget(self.cap_spin)
        row.addSpacing(8)
        row.addWidget(QLabel("batch:"))
        self.batch_spin = QSpinBox()
        self.batch_spin.setRange(4, 40)
        self.batch_spin.setValue(12)
        self.batch_spin.setMinimumWidth(76)
        self.batch_spin.setToolTip(
            "How many pictures go to the model in one screening call.")
        row.addWidget(self.batch_spin)
        row.addSpacing(12)
        self.dup_check = QCheckBox("auto-drop near-duplicates")
        self.dup_check.setChecked(True)
        row.addWidget(self.dup_check)
        row.addStretch(1)
        outer.addLayout(row)

        # ---- theme ----
        row = QHBoxLayout()
        row.addWidget(QLabel("Theme / pitch (optional):"))
        self.theme_edit = QLineEdit()
        row.addWidget(self.theme_edit, 1)
        outer.addLayout(row)

        # ---- status line ----
        self.status_lbl = QLabel("Pick a folder of images, then Run.")
        self.status_lbl.setStyleSheet(
            f"color: {theme_mod.color('hint')};")
        self.status_lbl.setWordWrap(True)
        outer.addWidget(self.status_lbl)

        # ---- middle: image list + preview ----
        mid = QHBoxLayout()
        mid.setSpacing(6)
        self.list = QListWidget()
        self.list.setSelectionMode(QListWidget.ExtendedSelection)
        self.list.currentItemChanged.connect(lambda _c, _p: self._show_preview())
        self.list.itemDoubleClicked.connect(self._open_large)
        mid.addWidget(self.list, 1)
        self.preview = _PreviewLabel(self)
        self.preview.setText("preview")
        self.preview.setFixedWidth(460)      # the original canvas column
        mid.addWidget(self.preview)
        outer.addLayout(mid, 1)

        # ---- fate toggles ----
        tog = QHBoxLayout()
        tog.addWidget(QLabel("Select rows, then toggle their fate "
                             "(your call wins over the model):"))
        self.keep_btn = QPushButton("Keep")
        self.keep_btn.clicked.connect(lambda: self._toggle("KEEP"))
        tog.addWidget(self.keep_btn)
        self.drop_btn = QPushButton("Drop")
        self.drop_btn.clicked.connect(lambda: self._toggle("DROP"))
        tog.addWidget(self.drop_btn)
        tog.addStretch(1)
        outer.addLayout(tog)

        # ---- model log ----
        log_lbl = QLabel("Model log (thinking + output):")
        outer.addWidget(log_lbl)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(150)
        self.log.setStyleSheet(
            f"background: {theme_mod.color('well')}; font-family: Consolas;")
        outer.addWidget(self.log)

        # ---- button bar (always keeps its space at the bottom) ----
        bar = QHBoxLayout()
        self.run_btn = QPushButton("Run curation")
        self.run_btn.setObjectName("primaryBtn")
        self.run_btn.clicked.connect(self._start_run)
        bar.addWidget(self.run_btn)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.cancel.set)
        bar.addWidget(self.stop_btn)
        bar.addStretch(1)
        self.apply_btn = QPushButton("Apply to pack")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply)
        bar.addWidget(self.apply_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        bar.addWidget(close_btn)
        outer.addLayout(bar)

    # ------------------------------------------------------------- log ----
    def _log_put(self, text, tag="out"):
        colors = {"head": "#8ab4ff", "think": "#8b96a8", "story": "#7ec98a",
                  "out": "#e6edf3"}
        styles = {"head": "font-weight:bold;", "think": "font-style:italic;"}
        cur = self.log.textCursor()
        cur.movePosition(QTextCursor.End)
        cur.insertHtml(
            f'<div style="white-space:pre-wrap; '
            f'color:{colors.get(tag, "#e6edf3")}; '
            f'{styles.get(tag, "")}">{html.escape(text)}</div>')
        self.log.ensureCursorVisible()

    def _flush_toks(self, toks):
        """Insert buffered stream tokens as ONE insert per colour run - a
        250 ms drain cycle used to mean one QTextEdit insertHtml + re-layout
        per token, which made the log the slowest part of a screening run."""
        if not toks:
            return
        tag, text = toks[0]
        for tag2, text2 in toks[1:]:
            if tag2 == tag:
                text += text2
            else:
                self._log_put(text, tag)
                tag, text = tag2, text2
        self._log_put(text, tag)

    # ---------------------------------------------------------- preview ----
    def _schedule_preview_refit(self):
        """Debounce resize refits: every refit re-decodes the full picture
        and LANCZOS-resizes it, and dragging a window edge fires resizeEvent
        continuously - the old synchronous refit made the preview (and the
        whole dialog) stutter. 120 ms of quiet is the same settle window the
        main window uses for its stage refit."""
        if self._preview_job is None:
            self._preview_job = QTimer(self)
            self._preview_job.setSingleShot(True)
            self._preview_job.timeout.connect(self._refit_preview)
        self._preview_job.start(120)

    def _refit_preview(self):
        path = self.preview.property("path")
        if not path:
            return
        w = max(80, self.preview.width() - 16)
        h = max(80, self.preview.height() - 16)
        try:
            from PIL import Image
            with Image.open(path) as im:
                im.load()
                img = _fit_box(im, w, h)
            pm = pil_to_pixmap(img)
            if pm is not None:
                self.preview.setPixmap(pm)
        except Exception:
            self.preview.setText(os.path.basename(str(path)))

    def _show_preview(self):
        rows = self.list.selectedItems()
        if not rows:
            self.preview.clear()
            self.preview.setText("preview")
            self.preview.setProperty("path", None)
            return
        i = self.list.row(rows[0])
        if 0 <= i < len(self.files):
            self.preview.setProperty("path", self.files[i])
            self.preview.clear()
            self._refit_preview()

    def _open_large(self, item):
        """Double-click a row: the picture in a big window (to judge hands,
        faces and artifacts before keeping or dropping)."""
        i = self.list.row(item)
        if not (0 <= i < len(self.files)):
            return
        path = self.files[i]
        top = QDialog(self)
        top.setWindowTitle(os.path.basename(path))
        top.resize(900, 900)
        lay = QVBoxLayout(top)
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignCenter)
        try:
            from PIL import Image
            with Image.open(path) as im:
                im.load()
                img = _fit_box(im, 860, 860)
            pm = pil_to_pixmap(img)
            if pm is not None:
                lbl.setPixmap(pm)
            else:
                lbl.setText(f"Cannot open: {path}")
        except Exception as e:
            lbl.setText(f"Cannot open: {e}")
        lay.addWidget(lbl)
        self._big_windows.append(top)
        top.destroyed.connect(lambda _=None: self._big_windows.remove(top)
                              if top in self._big_windows else None)
        top.show()

    # ------------------------------------------------------------ list ----
    def _refresh_list(self):
        sel = [self.list.row(it) for it in self.list.selectedItems()]
        self.list.clear()
        for i, path in enumerate(self.files, 1):
            d = self.decisions.get(i)
            mark = d["decision"] if d else "...."
            line = f"{i:>3}  {mark}  {os.path.basename(path)}"
            if d and d.get("description"):
                line += f"  -  {d['description']}"
            self.list.addItem(line)
        for s in sel:
            if s < self.list.count():
                self.list.item(s).setSelected(True)
        self._show_preview()

    def _refresh_counts(self):
        keeps = sum(1 for d in self.decisions.values()
                    if d.get("decision") == "KEEP")
        drops = sum(1 for d in self.decisions.values()
                    if d.get("decision") == "DROP")
        undecided = max(0, len(self.files) - len(self.decisions))
        self.status_lbl.setText(
            f"{keeps} keep, {drops} drop, {undecided} undecided of "
            f"{len(self.files)}. Review the list and your toggles, then "
            "Apply to pack.")
        if keeps:
            self.apply_btn.setEnabled(True)

    def _reapply_overrides(self):
        for i, d in self.overrides.items():
            override_decision(self.decisions, i, d)

    def _toggle(self, decision):
        rows = self.list.selectedItems()
        if not rows:
            self.status_lbl.setText("Select rows in the list first, "
                                    "then Keep/Drop.")
            return
        for it in rows:              # every selected row gets the toggle
            i = self.list.row(it) + 1
            self.overrides[i] = decision
            override_decision(self.decisions, i, decision)
        self._refresh_list()
        self._refresh_counts()

    # ------------------------------------------------------ folder input ----
    def _browse(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Folder of images to curate")
        if folder:
            self.src_edit.setText(folder)
            self._set_source(folder)

    def _set_source(self, folder):
        """Fill the list from a folder: pick a folder, see the pictures
        (and preview them) before deciding to Run."""
        self.files = list_source_images(folder)
        self.numbered = list(enumerate(self.files, 1))
        self.decisions.clear()
        self.overrides.clear()
        self.story = ""
        self._refresh_list()
        self.status_lbl.setText(
            f"{len(self.files)} image(s) found - click a row to preview it, "
            "toggle its fate, or Run curation.")

    # ------------------------------------------------------- worker run ----
    def _start_run(self):
        if self._running:
            return
        folder = self.src_edit.text().strip()
        self.files = list_source_images(folder) if folder else []
        if not self.files:
            QMessageBox.warning(self, "Image Curator",
                                "Pick a source folder that holds images "
                                "first.")
            return
        self.numbered = list(enumerate(self.files, 1))
        self.decisions.clear()
        self.overrides.clear()
        self.story = ""
        self.log.clear()
        self._refresh_list()
        self._running = True
        self.run_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.apply_btn.setEnabled(False)
        self.cancel.clear()
        self.status_lbl.setText(f"Curating {len(self.files)} image(s)...")
        threading.Thread(
            target=self._run,
            args=(self.theme_edit.text().strip(), self.cap_spin.value(),
                  self.batch_spin.value(), folder,
                  self.dup_check.isChecked()),
            daemon=True).start()

    def _run(self, theme, cap, batch, folder="", dup_on=True):
        """Worker thread: reuse cached decisions, auto-drop perceptual
        duplicates, screen the rest in batches, run the final pick, then
        have the model write the scene story for scene.txt. Input values are
        read on the main thread and passed in - the worker reaches the UI
        only through the queue."""
        q = self.q
        cancel = self.cancel
        # -- speed pass 1: cached decisions for identical files ---------
        cache_path = os.path.join(folder, CACHE_NAME) if folder else ""
        cache = load_cache(cache_path) if cache_path else {}
        hits = 0
        for n, path in list(self.numbered):
            entry = cache.get(content_key(path)) if cache else None
            if entry and entry.get("decision") in ("KEEP", "DROP"):
                self.decisions[n] = dict(entry)
                hits += 1
        if hits:
            self._reapply_overrides()
            q.put(("loghead", f"Cache: {hits} of {len(self.numbered)} "
                              "image(s) already screened - decisions "
                              "reused."))
            q.put(("cached", None))

        # -- speed pass 2: perceptual dedupe, no model calls -----------
        screen = [(n, p) for n, p in self.numbered if n not in self.decisions]
        auto_dropped = 0
        if dup_on and len(screen) > 1:
            idx_of = {p: n for n, p in screen}
            for group in find_near_duplicates([p for _n, p in screen]):
                rep = best_of_group(group)
                rep_n = idx_of.get(rep)
                for p in group:
                    if p == rep:
                        continue
                    if rep_n:
                        reason = (f"near-duplicate of Image {rep_n} "
                                  "(auto-dedupe)")
                    else:
                        reason = "near-duplicate (auto-dedupe)"
                    self.decisions[idx_of[p]] = {
                        "decision": "DROP", "description": "",
                        "kind": None, "reason": reason}
                    auto_dropped += 1
            if auto_dropped:
                screen = [(n2, p) for n2, p in screen
                          if n2 not in self.decisions]
                self._reapply_overrides()
                q.put(("loghead", f"Auto-dedupe: {auto_dropped} "
                                  "near-duplicate(s) dropped without the "
                                  f"model - {len(screen)} image(s) left to "
                                  "screen."))
                q.put(("cached", None))

        def save_cache_now():
            """Persist this run's decisions for next time. The auto-dedupe
            drops are NOT cached: they depend on the threshold and the
            checkbox, not on the picture alone."""
            if not cache_path:
                return
            for n, path in self.numbered:
                d = self.decisions.get(n)
                if (d and d.get("decision") in ("KEEP", "DROP")
                        and "auto-dedupe" not in d.get("reason", "")):
                    cache[content_key(path)] = {
                        "decision": d["decision"],
                        "description": d.get("description", ""),
                        "kind": d.get("kind"),
                        "reason": d.get("reason", "")}
            if save_cache(cache_path, cache):
                q.put(("loghead", f"Cache saved: {cache_path} - rerunning "
                                  "this folder reuses these decisions."))

        def kept_lines():
            out = []
            for i in sorted(self.decisions):
                if self.decisions[i].get("decision") != "KEEP":
                    continue
                d = self.decisions[i]
                out.append(
                    f"{i} | {d.get('description', '')} | "
                    f"kind: {d.get('kind') or 'place'} | "
                    f"{d.get('reason', '')}")
            return out

        chunks = plan_batches(screen, batch)
        for bi, chunk in enumerate(chunks, 1):
            if cancel.is_set():
                break
            q.put(("loghead", f"--- Batch {bi}/{len(chunks)}: "
                              f"{len(chunk)} image(s) ---"))
            q.put(("status", f"Screening a batch of {len(chunk)} image(s) "
                             "on the caption pass..."))
            parts = [{"type": "text", "text": curate_prompt(theme)}]
            for n, path in chunk:
                base = os.path.basename(path)
                parts.append({"type": "text", "text": f"Image {n}: {base}"})
                parts.append({"type": "image_url",
                              "image_url": {"url": image_data_url(
                                  path, self.max_side)}})
            parts.append({"type": "text", "text": REPLY_SUFFIX})
            # cheap pass: small model, thinking off, output capped per
            # batch (~90 tokens per image line, floor 600)
            cap_mt = self.cap_max_tokens or max(600, len(chunk) * 90)
            try:
                text = self.cap_backend.respond(
                    [{"role": "user", "content": parts}],
                    on_token=lambda k, t: q.put(("tok", k, t)),
                    cancel=cancel,
                    model=self.cap_model or None,
                    max_tokens=cap_mt,
                    no_think=self.cap_no_think)
            except Exception as e:
                q.put(("err", f"{type(e).__name__}: {e}"))
                return
            got = parse_curation_lines(text)
            self.decisions.update(got)
            self._reapply_overrides()
            q.put(("batch", got))
        save_cache_now()
        if cancel.is_set():
            q.put(("stopped", None))
            return
        q.put(("loghead", "--- Final coherence pick (text only) ---"))
        q.put(("status", f"Screened {len(self.decisions)} image(s); running "
                         "the final coherence pick..."))
        try:
            text = self._ctrl.backend.respond(
                [{"role": "user",
                  "content": [{"type": "text",
                               "text": final_prompt(kept_lines(), theme,
                                                    cap)}]}],
                on_token=lambda k, t: q.put(("tok", k, t)),
                cancel=cancel)
        except Exception as e:
            q.put(("err", f"final pick failed: {type(e).__name__}: {e}"))
            q.put(("stopped", None))
            return
        final = parse_curation_lines(text)
        self.decisions.update(final)
        self._reapply_overrides()
        q.put(("final", final))
        save_cache_now()
        if cancel.is_set():
            q.put(("stopped", None))
            return
        if not any(d.get("decision") == "KEEP"
                   for d in self.decisions.values()):
            q.put(("story", ""))
            return
        q.put(("loghead", "--- Writing the scene story (scene.txt) ---"))
        q.put(("status", "Final set chosen; the model is writing the scene "
                         "story for scene.txt..."))
        try:
            text = self._ctrl.backend.respond(
                [{"role": "user",
                  "content": [{"type": "text",
                               "text": story_prompt(kept_lines(), theme)}]}],
                on_token=lambda k, t: q.put(("tok", k, t)),
                cancel=cancel)
        except Exception as e:
            q.put(("err", f"story pass failed: {type(e).__name__}: {e}"))
            return
        q.put(("story", text or ""))

    # ------------------------------------------------------------- drain ----
    def _drain(self):
        toks = []          # buffered stream tokens: ONE insert per colour run
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "tok":
                    toks.append((item[1], item[2]))
                    continue
                if toks:
                    self._flush_toks(toks)
                    toks = []
                if kind == "status":
                    self.status_lbl.setText(item[1])
                elif kind == "loghead":
                    self._log_put(item[1], "head")
                elif kind == "cached":
                    self._refresh_list()
                    self._refresh_counts()
                elif kind == "batch":
                    self.decisions.update(item[1])
                    self._reapply_overrides()
                    self._refresh_list()
                    self.status_lbl.setText(
                        f"Screened {len(self.decisions)} of "
                        f"{len(self.files)} image(s)...")
                elif kind == "final":
                    self.decisions.update(item[1])
                    self._reapply_overrides()
                    self._refresh_list()
                    self._refresh_counts()
                elif kind == "story":
                    self.story = item[1] or ""
                    if self.story.strip():
                        self._log_put("Scene story captured - it will be "
                                      "saved to scenes/<pack>/scene.txt on "
                                      "Apply.", "head")
                        self._log_put(self.story.strip(), "story")
                        self.status_lbl.setText(
                            "Curation done (story drafted). Review the list "
                            "and toggles, then Apply to pack.")
                    else:
                        self.status_lbl.setText(
                            "Curation done (no story returned). Review the "
                            "list, then Apply to pack.")
                    self._running = False
                    self.stop_btn.setEnabled(False)
                    self.run_btn.setEnabled(True)
                elif kind == "err":
                    self.status_lbl.setText(f"Curator error: {item[1]}")
                    self._running = False
                    self.stop_btn.setEnabled(False)
                    self.run_btn.setEnabled(True)
                elif kind == "stopped":
                    self.status_lbl.setText("Curation stopped.")
                    self._running = False
                    self.stop_btn.setEnabled(False)
                    self.run_btn.setEnabled(True)
        except queue.Empty:
            pass
        self._flush_toks(toks)

    # ------------------------------------------------------------- apply ----
    def _apply(self):
        name = self.pack_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Image Curator",
                                "Give the new pack a name first.")
            return
        keeps = [i for i, p in enumerate(self.files, 1)
                 if self.decisions.get(i, {}).get("decision") == "KEEP"]
        if not keeps:
            QMessageBox.warning(self, "Image Curator",
                                "No image is marked KEEP.")
            return
        try:
            res = apply_curation(self.src_edit.text().strip(),
                                 self.decisions, self.files, name)
        except (OSError, ValueError) as e:
            QMessageBox.critical(self, "Image Curator",
                                 f"Could not apply: {e}")
            return
        story_note = ""
        if self.story.strip():
            try:
                write_scene_story(self.story, name)
                story_note = (f" The model's scene story was saved to "
                              f"scenes/{name}/scene.txt.")
            except (OSError, ValueError) as e:
                story_note = f" (scene.txt not written: {e})"
        if not self._ctrl._busy:
            self._ctrl.refresh_scenes()
        self.status_lbl.setText(
            f"Applied: {res['kept']} kept into scenes/{name}/; "
            f"{res['dropped']} drop(s) moved to _rejected/ (quarantine, not "
            f"deleted)." + story_note)
        self._ctrl.append("system", f"Curator applied to '{name}': "
                           f"{res['kept']} image(s) kept in the pack, "
                           f"{res['dropped']} quarantined under "
                           f"_rejected/." + story_note +
                           " Adjust kinds, descriptions or the card "
                           "manifest in Card Maker, or Synthesize to "
                           "describe the pictures.")
        self.apply_btn.setEnabled(False)
        if self._on_applied:
            self._on_applied(name)

    # ------------------------------------------------------------- close ----
    def closeEvent(self, e):
        self.cancel.set()           # closing stops the run
        self._drain_timer.stop()
        super().closeEvent(e)
