# -*- coding: utf-8 -*-
"""MainWindow - the native PySide6 shell around the StageController engine
bridge: chat log, thinking pane, input, controls, the side image stage and
the status bar. This is the Qt replacement for the tkinter RoleplayApp UI;
every engine behaviour (streaming, markers, playback pacing, watch mode,
synthesis guard, scene packs, narrators) lives in qtapp/controller.py.
"""

import json
import os

from PySide6.QtCore import QUrl, QByteArray, Qt, QTimer, Signal
from PySide6.QtGui import QDesktopServices, QPixmap, QTextCursor
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFrame,
                               QHBoxLayout, QMenu, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QScrollArea,
                               QSlider, QSplitter, QVBoxLayout, QWidget)

from stage import paths
from stage.images import _fit_box
from stage.narrators import pack_narrator_dir, pack_narrators
from stage.scene import load_scene_instruction, scene_dir

from . import assets_loader as ico
from . import theme as theme_mod
from .controller import StageController
from .imaging import screen_dpr, sharp_pixmap
from .stage_view import DEFAULT_ALPHA, StageView


# Where the in-app "Support" button sends people: the project's Ko-fi. The
# destination is a property of the project, not of an install, so it is
# deliberately not overridable via config.json.
DEFAULT_SUPPORT_URL = "https://ko-fi.com/gentle325"


class MessageRow(QFrame):
    """One chat message: a styled frame with selectable word-wrapped text."""

    def __init__(self, who):
        super().__init__()
        self.who = who
        self.setProperty("who", who)
        self.setObjectName("msgRow")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(0)
        self.label = QLabel("")
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.PlainText)
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.label)
        self._pend = []         # chunks received but not yet flushed
        self._flush_job = None  # batch-window timer (created lazily)

    def set_text(self, t):
        self._pend = []
        self.label.setText(t)

    def append_text(self, t):
        """Batch chunks into 120 ms windows. One setText per chunk copied
        the whole message and re-laid-out the wrapped label every time -
        quadratic over a long streamed reply. The window is scheduled on
        the FIRST pending chunk and never re-armed: re-arming per chunk
        would starve the flush while the stream runs continuously."""
        if not t:
            return
        self._pend.append(t)
        if self._flush_job is None:
            self._flush_job = QTimer(self)
            self._flush_job.setSingleShot(True)
            self._flush_job.timeout.connect(self._flush)
        if not self._flush_job.isActive():
            self._flush_job.start(120)

    def _flush(self):
        if not self._pend:
            return
        text = "".join(self._pend)
        self._pend = []
        self.label.setText(self.label.text() + text)

    def full_text(self):
        """The row's text including any not-yet-flushed chunks."""
        self._flush()
        return self.label.text()

    def contextMenuEvent(self, e):
        """Right-click a message: copy it (the selection is easy to lose in
        a long log; this is the one copy affordance the log needs)."""
        self._flush()          # never copy a stale tail
        menu = QMenu(self)
        act = menu.addAction("Copy message")
        chosen = menu.exec(e.globalPos())
        if chosen is act:
            QApplication.clipboard().setText(self.label.text())


class ChatScroll(QScrollArea):
    """The chat log viewport. Clicking anywhere in the output pauses (or
    resumes) the paced playback - the Ren'Py click-to-advance instinct."""

    pausedClicked = Signal()

    def mousePressEvent(self, e):
        self.pausedClicked.emit()
        super().mousePressEvent(e)


class _StageLabel(QLabel):
    """The stage picture: double-click pops it out into the Expand window."""

    pictureDoubleClicked = Signal()

    def mouseDoubleClickEvent(self, e):
        self.pictureDoubleClicked.emit()
        e.accept()


class InputBox(QPlainTextEdit):
    """The player's message box: Enter sends, Shift+Enter makes a new line."""

    sendRequested = Signal()

    def keyPressEvent(self, e):
        if (e.key() in (Qt.Key_Return, Qt.Key_Enter)
                and not (e.modifiers() & Qt.ShiftModifier)):
            self.sendRequested.emit()
            return
        super().keyPressEvent(e)


class MainWindow(QWidget):
    def __init__(self, config):
        super().__init__()
        self.config = dict(config or {})
        self._theme = theme_mod.set_theme(self.config.get("theme", "dark"))
        self.controller = StageController(self.config)
        c = self.controller
        self.setWindowTitle("Roleplay Stage  \u2014  Qt (PySide6)")
        self.resize(1060, 640)
        self.setMinimumSize(860, 520)
        self.setStyleSheet(theme_mod.stylesheet(self._theme))
        # display state
        self._cur_pil = None
        self._stream_widget = None
        self.rows = []                 # aligned 1:1 with controller._entries
        self._fs = None                # fullscreen StageView (or None)
        self._expand_win = None        # popped-out window (or None)
        self._syncing = False          # combo write-back guard
        self._stage_refit_job = None
        self._tool_dialogs = []        # Card Maker / Curator windows
        self._layout_path = os.path.join(paths.BASE_DIR, "layout.json")
        from .icon import make_window_icon
        self.setWindowIcon(make_window_icon())
        self._build_ui()
        self._connect_controller()
        # seed the dropdowns from controller state
        self.scene_combo.addItems(c.scene_files)
        if c.scene:
            self._syncing = True
            self.scene_combo.setCurrentText(c.scene)
            self._syncing = False
        self.narrator_combo.addItems(c.char_files)
        if c.char_var.get():
            self._syncing = True
            self.narrator_combo.setCurrentText(c.char_var.get())
            self._syncing = False
        speed = max(10, min(2000, int(c._play_speed)))
        self.speed_slider.setValue(speed)
        self.speed_lbl.setText(f"{speed}/s")
        self._update_buttons(False)
        self._restore_layout()
        # now that the UI listens: the startup system notes
        c.announce_session()

    # ------------------------------------------------------- layout memory --
    def _restore_layout(self):
        """Bring back the window size/position and chat|stage split from the
        last run (layout.json next to config.json)."""
        data = paths.load_json(self._layout_path, {})
        geo = data.get("geometry")
        if geo:
            try:
                self.restoreGeometry(QByteArray.fromHex(geo.encode("ascii")))
            except Exception:
                pass
        sizes = data.get("splitter")
        if (isinstance(sizes, list) and len(sizes) == 2
                and all(isinstance(s, int) and s > 120 for s in sizes)):
            self.splitter.setSizes(sizes)

    def closeEvent(self, e):
        try:
            with open(self._layout_path, "w", encoding="utf-8") as f:
                json.dump({
                    "geometry":
                        self.saveGeometry().toHex().data().decode("ascii"),
                    "splitter": self.splitter.sizes(),
                }, f)
        except (OSError, TypeError):
            pass
        super().closeEvent(e)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 12, 8)
        outer.setSpacing(5)

        # ---- top row 1: scene / narrator / editors ----
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("Scene:"))
        self.scene_combo = QComboBox()
        self.scene_combo.setFixedWidth(170)
        row1.addWidget(self.scene_combo)
        self.refresh_btn = QPushButton()
        self.refresh_btn.setFixedWidth(30)
        self.refresh_btn.setToolTip("Rescan scenes/ for packs")
        self.refresh_btn.clicked.connect(self.controller.refresh_scenes)
        row1.addWidget(self.refresh_btn)
        row1.addSpacing(10)
        row1.addWidget(QLabel("Narrator:"))
        self.narrator_combo = QComboBox()
        self.narrator_combo.setFixedWidth(240)
        row1.addWidget(self.narrator_combo)
        row1.addStretch(1)
        instr_btn = QPushButton("Instructions")
        instr_btn.clicked.connect(self._edit_instructions)
        row1.addWidget(instr_btn)
        card_btn = QPushButton("Scene card")
        card_btn.clicked.connect(self._edit_scene_card)
        row1.addWidget(card_btn)
        outer.addLayout(row1)

        # ---- top row 2: session commands ----
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.start_btn = QPushButton("Start")
        self.start_btn.setObjectName("primaryBtn")
        self.start_btn.clicked.connect(self._on_start)
        row2.addWidget(self.start_btn)
        self.watch_btn = QPushButton(" Watch")
        self.watch_btn.clicked.connect(self.controller.toggle_watch)
        row2.addWidget(self.watch_btn)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.clicked.connect(self.controller.clear_session)
        row2.addWidget(self.clear_btn)
        row2.addStretch(1)
        row2.addSpacing(14)
        self.card_maker_btn = QPushButton("Card Maker")
        self.card_maker_btn.setToolTip(
            "Build and maintain scene-pack cards: manifest, images, "
            "cutouts, zip export/install")
        self.card_maker_btn.clicked.connect(self._open_card_maker)
        row2.addWidget(self.card_maker_btn)
        self.theme_btn = QPushButton()
        self.theme_btn.clicked.connect(self._toggle_theme)
        row2.addWidget(self.theme_btn)
        outer.addLayout(row2)

        self._sep = QFrame()
        self._sep.setFrameShape(QFrame.HLine)
        outer.addWidget(self._sep)

        # ---- chat header: thinking / pause / speed ----
        head = QHBoxLayout()
        head.setSpacing(6)
        lbl = QLabel("MODEL REPLIES  (read-only)")
        lbl.setObjectName("sectionLabel")
        head.addWidget(lbl)
        head.addStretch(1)
        self.thinking_btn = QPushButton(" Thinking \u25b8")
        self.thinking_btn.setFixedWidth(140)
        self.thinking_btn.clicked.connect(self.controller._toggle_thinking)
        head.addWidget(self.thinking_btn)
        self.pause_btn = QPushButton(" Pause")
        self.pause_btn.setFixedWidth(90)
        self.pause_btn.clicked.connect(self.controller._toggle_play)
        head.addWidget(self.pause_btn)
        head.addWidget(QLabel("Speed:"))
        self.speed_lbl = QLabel("120/s")
        self.speed_lbl.setFixedWidth(52)
        head.addWidget(self.speed_lbl)
        self.speed_slider = QSlider(Qt.Horizontal)
        self.speed_slider.setRange(10, 2000)
        self.speed_slider.setFixedWidth(120)
        self.speed_slider.valueChanged.connect(self._on_speed_drag)
        self.speed_slider.sliderReleased.connect(self.controller.save_speed)
        head.addWidget(self.speed_slider)
        outer.addLayout(head)

        # ---- thinking pane (hidden until reasoning arrives) ----
        self.think_pane = QPlainTextEdit()
        self.think_pane.setObjectName("thinkPane")
        self.think_pane.setReadOnly(True)
        self.think_pane.setMaximumHeight(110)
        self.think_pane.setVisible(False)
        outer.addWidget(self.think_pane)

        # ---- body splitter: chat | stage ----
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        # -- left: chat --
        chat_col = QWidget()
        cv = QVBoxLayout(chat_col)
        cv.setContentsMargins(0, 0, 6, 0)
        cv.setSpacing(5)
        self.chat_scroll = ChatScroll()
        self.chat_scroll.setWidgetResizable(True)
        chat_host = QWidget()
        self.chat_lay = QVBoxLayout(chat_host)
        self.chat_lay.setContentsMargins(4, 4, 4, 4)
        self.chat_lay.setSpacing(4)
        self._chat_tail = self.chat_lay.addStretch(1)
        self.chat_scroll.setWidget(chat_host)
        self.chat_scroll.pausedClicked.connect(self.controller._toggle_play)
        cv.addWidget(self.chat_scroll, 1)

        in_lbl = QLabel("YOUR MESSAGE   (Enter = send, Shift+Enter = new line)")
        in_lbl.setObjectName("sectionLabel")
        cv.addWidget(in_lbl)
        self.input_box = InputBox()
        self.input_box.setObjectName("chatInput")
        self.input_box.setFixedHeight(74)
        self.input_box.sendRequested.connect(self._send)
        cv.addWidget(self.input_box)

        btns = QHBoxLayout()
        btns.setSpacing(6)
        btns.addStretch(1)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setFixedWidth(80)
        self.delete_btn.clicked.connect(self.controller.delete_last)
        btns.addWidget(self.delete_btn)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setFixedWidth(80)
        self.stop_btn.clicked.connect(self.controller.stop_generation)
        btns.addWidget(self.stop_btn)
        self.send_btn = QPushButton("Send")
        self.send_btn.setObjectName("primaryBtn")
        self.send_btn.setFixedWidth(90)
        self.send_btn.clicked.connect(self._send)
        btns.addWidget(self.send_btn)
        cv.addLayout(btns)

        # -- right: image stage --
        stage_col = QWidget()
        sv = QVBoxLayout(stage_col)
        sv.setContentsMargins(6, 0, 0, 0)
        sv.setSpacing(5)
        shead = QHBoxLayout()
        shead_lbl = QLabel("Scene image")
        shead_lbl.setStyleSheet("font-weight: bold; font-size: 14px;")
        shead.addWidget(shead_lbl)
        shead.addStretch(1)
        self.expand_btn = QPushButton(" Expand")
        self.expand_btn.setFixedWidth(84)
        self.expand_btn.clicked.connect(self._open_expand)
        shead.addWidget(self.expand_btn)
        self.fs_btn = QPushButton(" Stage")
        self.fs_btn.setFixedWidth(84)
        self.fs_btn.clicked.connect(self._toggle_fullscreen)
        shead.addWidget(self.fs_btn)
        sv.addLayout(shead)

        self.stage_well = QFrame()
        self.stage_well.setObjectName("stageWell")
        wwl = QVBoxLayout(self.stage_well)
        wwl.setContentsMargins(6, 6, 6, 6)
        self.image_label = _StageLabel("(images appear here\nwhen the scene matches)")
        self.image_label.setAlignment(Qt.AlignCenter)
        self.image_label.setMinimumHeight(240)
        self.image_label.pictureDoubleClicked.connect(self._open_expand)
        wwl.addWidget(self.image_label)
        sv.addWidget(self.stage_well, 1)

        self.caption = QLabel("No image shown.")
        self.caption.setObjectName("stageCaption")
        self.caption.setWordWrap(True)
        sv.addWidget(self.caption)

        self.splitter.addWidget(chat_col)
        self.splitter.addWidget(stage_col)
        self.splitter.setSizes([620, 400])
        outer.addWidget(self.splitter, 1)

        # ---- status bar: status text left, support hook on the bottom edge ----
        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        self.status_label = QLabel("")
        self.status_label.setObjectName("statusLabel")
        status_row.addWidget(self.status_label)
        status_row.addStretch(1)
        # the donation hook: visible at the moment of use, not buried in the
        # README. Always opens the project's Ko-fi (DEFAULT_SUPPORT_URL); the
        # destination is a property of the project, not of an install, so it
        # is deliberately NOT overridable via config.json.
        self.support_btn = QPushButton(" Support")
        self.support_btn.setObjectName("supportBtn")
        self.support_btn.setToolTip(
            "Support the project - keeps this open medium free")
        self.support_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(DEFAULT_SUPPORT_URL)))
        status_row.addWidget(self.support_btn)
        outer.addLayout(status_row)

        self._apply_chrome()

    # ------------------------------------------------------------ theming --
    def _apply_chrome(self):
        """The inline-styled bits (separator, empty-stage placeholder, theme
        button) follow the active skin; the QSS covers everything else."""
        self._sep.setStyleSheet(
            f"color: {theme_mod.color('border_soft', self._theme)};")
        self.image_label.setStyleSheet(
            f"color: {theme_mod.color('placeholder', self._theme)}; "
            "font-style: italic; font-size: 13px; background: transparent;")
        if self._theme == "bright":
            self.theme_btn.setToolTip("Switch to the dark skin")
        else:
            self.theme_btn.setToolTip("Switch to the bright (white) skin")
        self._refresh_icons()

    # ------------------------------------------------------------ icons ---
    def _set_btn(self, btn, name, text="", size=16):
        """Give `btn` the themed icon for `name` plus its label. When no asset
        is installed the loader's Unicode glyph is used as the label instead,
        so the UI stays complete with zero icon files."""
        glyph = ico.button(btn, name, self._theme, text, size)
        if glyph is not None:
            btn.setText(glyph + text)

    def _refresh_icons(self):
        """Re-apply every themed icon; the tint follows the active skin."""
        self._set_btn(self.refresh_btn, "refresh", "")
        self._set_btn(self.expand_btn, "expand", " Expand")
        self._set_btn(self.fs_btn, "fullscreen", " Stage")
        self._set_btn(self.support_btn, "coffee", " Support")
        chevron = "\u25be" if self.think_pane.isVisible() else "\u25b8"
        self._set_btn(self.thinking_btn, "brain", " Thinking " + chevron)
        paused = self.controller._play_paused
        self._set_btn(self.pause_btn, "play" if paused else "pause",
                      " Resume" if paused else " Pause")
        if self.controller._watch_mode:
            self._set_btn(self.watch_btn, "stop", " Watching")
        else:
            self._set_btn(self.watch_btn, "play", " Watch")
        if self._theme == "bright":
            self._set_btn(self.theme_btn, "moon", " Dark")
        else:
            self._set_btn(self.theme_btn, "sun", " Bright")

    def _on_watch_btn_text(self, text):
        """The controller emits watch-mode label text; map it to icon+label."""
        if text.startswith("\u23f9"):
            self._set_btn(self.watch_btn, "stop", " Watching")
        else:
            self._set_btn(self.watch_btn, "play", " Watch")

    def _toggle_theme(self):
        """Flip between the dark and bright (white) skins: re-sheet the whole
        window, re-skin any open stage views, remember the choice."""
        self._theme = "bright" if self._theme == "dark" else "dark"
        theme_mod.set_theme(self._theme)
        self.config["theme"] = self._theme
        self.setStyleSheet(theme_mod.stylesheet(self._theme))
        self._apply_chrome()
        for view in (self._fs, self._expand_win):
            if view is not None:
                view.set_theme(self._theme)
        try:
            cfg = paths.load_json(paths.CONFIG_PATH, {})
            cfg["theme"] = self._theme
            with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    def _connect_controller(self):
        c = self.controller
        c.chatAppend.connect(self._on_chat_append)
        c.chatDeleteFrom.connect(self._on_chat_delete_from)
        c.chatCleared.connect(self._on_chat_cleared)
        c.streamRow.connect(self._on_stream_row)
        c.playbackChunk.connect(self._on_playback_chunk)
        c.streamEnd.connect(self._on_stream_end)
        c.thinkingChunk.connect(self._on_thinking_chunk)
        c.thinkingOpen.connect(self._on_thinking_open)
        c.thinkingClosed.connect(self._on_thinking_closed)
        c.thinkingReset.connect(self._on_thinking_reset)
        c.thinkingEnd.connect(self._on_thinking_end)
        c.busyChanged.connect(self._update_buttons)
        c.playPaused.connect(self._on_play_paused)
        c.statusChanged.connect(self.status_label.setText)
        c.statusTip.connect(self.status_label.setToolTip)
        c.stageImage.connect(self._on_stage_image)
        c.stageCleared.connect(self._on_stage_cleared)
        c.fsClear.connect(self._on_fs_clear)
        c.fsNewPage.connect(self._on_fs_new_page)
        c.watchBtnText.connect(self._on_watch_btn_text)
        c.narratorList.connect(self._on_narrator_list)
        c.narratorPick.connect(self._on_narrator_pick)
        c.sceneList.connect(self._on_scene_list)
        c.scenePick.connect(self._on_scene_pick)
        # dropdown interactions
        self.scene_combo.currentTextChanged.connect(self._on_scene_combo)
        self.narrator_combo.currentTextChanged.connect(
            lambda t: self.controller.set_narrator(t))

    # ------------------------------------------------------- chat display --
    def _add_row(self, who, text=""):
        row = MessageRow(who)
        row.set_text(text)
        self.chat_lay.insertWidget(self.chat_lay.count() - 1, row)
        self.rows.append(row)
        self._scroll_chat()
        return row

    def _scroll_chat(self):
        sb = self.chat_scroll.verticalScrollBar()
        QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))

    def _on_chat_append(self, who, text, rid):
        self._add_row(who, text)
        if who == "dm" and self._fs is not None:
            self._fs.thinking_stopped()   # the story is on screen: no pill
            self._fs.append_text(text + "\n\n")

    def _on_stream_row(self, rid):
        self._stream_widget = self._add_row("dm", "")

    def _on_playback_chunk(self, piece):
        if self._stream_widget is not None:
            self._stream_widget.append_text(piece)
            self._scroll_chat()
        if self._fs is not None:
            # the model is writing now: the waiting pill gives way to the text
            self._fs.thinking_stopped()
            self._fs.append_text(piece)

    def _on_stream_end(self):
        self._stream_widget = None

    def _on_chat_delete_from(self, idx):
        for row in self.rows[idx:]:
            row.setParent(None)
            row.deleteLater()
        del self.rows[idx:]
        self._stream_widget = None

    def _on_chat_cleared(self):
        for row in self.rows:
            row.setParent(None)
            row.deleteLater()
        self.rows = []
        self._stream_widget = None

    # ------------------------------------------------------ thinking pane --
    def _stage_views(self):
        """Every open stage view (the fullscreen stage and/or the Expand
        popup): the places the on-stage indicator has to appear."""
        return [v for v in (self._fs, self._expand_win) if v is not None]

    def _stage_thinking(self, method, *args):
        """Drive the stage's "model is thinking" pill on every open stage view
        (config.json's "stage_show_thinking" can switch it off)."""
        if not self.config.get("stage_show_thinking", True):
            return
        for view in self._stage_views():
            getattr(view, method)(*args)

    def _seed_stage_thinking(self, view):
        """A stage opened WHILE a reply is in flight must not start blank:
        show the pill straight away - the live reasoning tail when a reasoning
        pass is running, the plain waiting state otherwise."""
        if not self.config.get("stage_show_thinking", True):
            return
        if not self.controller._busy:
            return
        if self.controller.thinking_active:
            view.thinking_started("reasoning")
            view.thinking_append(self.think_pane.toPlainText()[-200:])
        else:
            view.thinking_started("waiting")

    def _on_thinking_chunk(self, text):
        cur = self.think_pane.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        self.think_pane.setTextCursor(cur)
        self.think_pane.insertPlainText(text)
        self.think_pane.ensureCursorVisible()
        # the stage gets its own, separate pill: the tail of the reasoning in
        # a small panel above the narration box, never mixed into the story
        # text of the output box itself
        if self._stage_views():
            self._stage_thinking("thinking_started", "reasoning")
            self._stage_thinking("thinking_append", text)

    def _on_thinking_open(self):
        self.think_pane.setVisible(True)
        self._set_btn(self.thinking_btn, "brain", " Thinking \u25be")

    def _on_thinking_closed(self):
        self.think_pane.setVisible(False)
        self._set_btn(self.thinking_btn, "brain", " Thinking \u25b8")

    def _on_thinking_reset(self):
        self.think_pane.clear()
        self._stage_thinking("thinking_stopped")

    def _on_thinking_end(self):
        """The reasoning pass is over: drop the stage's pill (the reply's text
        is what is on screen now)."""
        self._stage_thinking("thinking_stopped")

    # ------------------------------------------------------------- state --
    def _update_buttons(self, busy):
        self.send_btn.setEnabled(not busy)
        self.start_btn.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        # the stage must never sit stalled with nothing on screen: while a
        # generation runs, show the waiting/thinking pill over the art. (A
        # reasoning pass upgrades this to the live tail; the first story text
        # or the end of the turn takes it back down.)
        if busy:
            self._stage_thinking("thinking_started", "waiting")
        else:
            self._stage_thinking("thinking_stopped")

    def _on_play_paused(self, paused):
        self._set_btn(self.pause_btn, "play" if paused else "pause",
                      " Resume" if paused else " Pause")
        # every pause that waits also announces itself on the stage views -
        # the status bar copy hides behind the fullscreen stage
        limit = self.controller._fs_limit_pause
        for view in (self._fs, self._expand_win):
            if view is not None:
                view.set_paused(paused, limit)

    def _on_narrator_list(self, values):
        self._syncing = True
        cur = self.narrator_combo.currentText()
        self.narrator_combo.clear()
        self.narrator_combo.addItems(values)
        if cur in values:
            self.narrator_combo.setCurrentText(cur)
        elif values:
            self.narrator_combo.setCurrentText(values[0])
        self._syncing = False

    def _on_narrator_pick(self, name):
        if self._syncing:
            return
        self._syncing = True
        self.narrator_combo.setCurrentText(name)
        self._syncing = False

    def _on_scene_list(self, values):
        self._syncing = True
        self.scene_combo.clear()
        self.scene_combo.addItems(values)
        if self.controller.scene in values:
            self.scene_combo.setCurrentText(self.controller.scene)
        self._syncing = False

    def _on_scene_pick(self, name):
        if self._syncing:
            return
        self._syncing = True
        self.scene_combo.setCurrentText(name)
        self._syncing = False

    def _on_scene_combo(self, name):
        if self._syncing or not name:
            return
        self.controller.set_scene(name)
        # reflect the controller's truth (it reverts when busy)
        self._syncing = True
        self.scene_combo.setCurrentText(self.controller.scene)
        self._syncing = False

    def _on_speed_drag(self, value):
        self.controller.set_speed(value)
        self.speed_lbl.setText(f"{int(value)}/s")

    # -------------------------------------------------------- image stage --
    def _on_stage_image(self, pil, caption):
        self._cur_pil = pil
        self.caption.setText(caption or "(no image shown)")
        self._render_stage()
        if self._fs is not None:
            if pil is not None:
                self._fs.display_pil(pil)
        if self._expand_win is not None:
            if pil is not None:
                self._expand_win.display_pil(pil)

    def _on_stage_cleared(self):
        self._cur_pil = None
        self.caption.setText("(no image shown)")
        self._render_stage()
        for view in (self._fs, self._expand_win):
            if view is not None:
                view.clear_picture()

    def _render_stage(self):
        """The side panel shows the WHOLE picture, aspect-fit into the well
        (never a square crop, never upscaled past the original pixels) - the
        compressed 512 downscale only ever goes to the model feed."""
        pil = self._cur_pil
        if pil is None:
            self.image_label.setPixmap(QPixmap())
            self.image_label.setText("(images appear here\nwhen the scene matches)")
            return
        bw = max(160, self.stage_well.width() - 14)
        bh = max(160, self.stage_well.height() - 14)
        img = _fit_box(pil, bw, bh)
        pm = sharp_pixmap(img, screen_dpr(self))
        if pm is not None:
            self.image_label.setText("")
            self.image_label.setPixmap(pm)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._stage_refit_job is None:
            self._stage_refit_job = QTimer(self)
            self._stage_refit_job.setSingleShot(True)
            self._stage_refit_job.timeout.connect(self._render_stage)
        # reuse ONE timer: restarting re-arms the debounce, and a fresh
        # QTimer per resize event was pure churn while dragging an edge
        self._stage_refit_job.start(120)


    # ------------------------------------------------ fullscreen / expand --
    def _toggle_fullscreen(self):
        if self._fs is not None:
            self._fs.close()
            return
        c = self.controller
        sv = StageView(
            fit_mode=c._fs_fit_mode,
            alpha=float(self.config.get("stage_view_alpha", DEFAULT_ALPHA)),
            max_text_frac=float(self.config.get("stage_text_max", 0.3)),
            name=c.char_var.get(),
            theme=self._theme,
            stretch=bool(self.config.get("stage_view_stretch", True)))
        sv.stretchToggled.connect(
            lambda v, w=sv: self._on_stretch_toggle(v, w))
        sv.alphaChanged.connect(
            lambda v, w=sv: self._on_alpha_change(v, w))
        sv.submitted.connect(lambda t: c._submit_text(t))
        sv.limitReached.connect(lambda: c._request_pause("limit"))
        # click-to-continue: clicking the stage pauses/resumes playback just
        # like clicking the chat output - the "TEXT FULL" pause is a dead end
        # otherwise, since the main window's status bar hides behind it
        sv.advanceClicked.connect(c._toggle_play)
        sv.closed.connect(self._on_fs_closed)
        self._seed_stage_thinking(sv)
        if self._cur_pil is not None:
            sv.display_pil(self._cur_pil)
        if self._stream_widget is not None:
            streamed = self._stream_widget.full_text()   # flushes pending
            if streamed:
                sv.append_text(streamed)
        sv.show_fullscreen()
        # sync the pause hint: opening the stage while playback waits must
        # still say "click to continue"
        sv.set_paused(c._play_paused, c._fs_limit_pause)
        self._fs = sv

    def _on_fs_closed(self):
        self._fs = None

    def _on_fs_clear(self):
        for view in (self._fs, self._expand_win):
            if view is not None:
                view.clear_text()

    def _on_fs_new_page(self):
        if self._fs is not None:
            self._fs.clear_text()

    def _open_tool(self, dlg):
        """Show a tool dialog (Card Maker / Curator) and keep a reference so
        it is not garbage-collected while open."""
        self._tool_dialogs.append(dlg)
        dlg.destroyed.connect(
            lambda _=None: self._tool_dialogs.remove(dlg)
            if dlg in self._tool_dialogs else None)
        dlg.show()

    def _open_card_maker(self):
        # curation lives inside the Card Maker ("Curate..." button), not on
        # the main window: curating produces a pack the Card Maker then
        # polishes, so the two belong in one place
        from .card_maker import CardMakerDialog
        self._open_tool(CardMakerDialog(self, self.controller))

    def _open_expand(self):
        if self._expand_win is not None:
            self._expand_win.show()
            self._expand_win.raise_()
            self._expand_win.activateWindow()
            return
        sv = StageView(fit_mode="fit",
                       alpha=float(self.config.get("stage_view_alpha",
                                                   DEFAULT_ALPHA)),
                       max_text_frac=1.0,
                       theme=self._theme,
                       stretch=bool(self.config.get("stage_view_stretch", True)))
        sv.stretchToggled.connect(
            lambda v, w=sv: self._on_stretch_toggle(v, w))
        sv.alphaChanged.connect(
            lambda v, w=sv: self._on_alpha_change(v, w))
        sv.setWindowTitle("Scene image   (drag = pan | wheel = zoom | "
                          "ctrl+wheel = text opacity | dbl-click = fit)")
        sv.resize(760, 580)
        sv.advanceClicked.connect(self.controller._toggle_play)
        sv.set_paused(self.controller._play_paused,
                      self.controller._fs_limit_pause)
        sv.closed.connect(self._on_expand_closed)
        self._seed_stage_thinking(sv)
        if self._cur_pil is not None:
            sv.display_pil(self._cur_pil)
        sv.show()
        self._expand_win = sv

    def _on_expand_closed(self):
        self._expand_win = None

    def _on_stretch_toggle(self, value, source):
        """Remember the Fill/1:1 choice (config.json) and keep any OTHER open
        stage view in sync - both stages always fit the art the same way."""
        value = bool(value)
        self.config["stage_view_stretch"] = value
        for view in (self._fs, self._expand_win):
            if view is not None and view is not source:
                view.set_stretch(value)
        try:
            cfg = paths.load_json(paths.CONFIG_PATH, {})
            cfg["stage_view_stretch"] = value
            with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    def _on_alpha_change(self, value, source):
        """Remember the narration-box transparency (config.json) and keep any
        OTHER open stage view in sync - the text box looks the same in the
        fullscreen stage and in the Expand popup."""
        value = max(0.0, min(1.0, float(value)))
        self.config["stage_view_alpha"] = value
        for view in (self._fs, self._expand_win):
            if view is not None and view is not source:
                view.set_alpha(value)
        try:
            cfg = paths.load_json(paths.CONFIG_PATH, {})
            cfg["stage_view_alpha"] = round(value, 3)
            with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    # ----------------------------------------------------------- commands --
    def _send(self):
        text = self.input_box.toPlainText().strip()
        if text and not self.controller._busy:
            self.input_box.clear()
            self.controller.send(text)

    def _on_start(self):
        c = self.controller
        if c.history:
            from PySide6.QtWidgets import QMessageBox
            ans = QMessageBox.question(
                self, "Start",
                "Start a new session?\nThe current conversation will be "
                "cleared.\n\nThe scene card and gallery stay as they are.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans != QMessageBox.Yes:
                return
        c.start_session()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_F11:
            self._toggle_fullscreen()
            return
        super().keyPressEvent(e)

    # ------------------------------------------------------ editor dialogs --
    def _edit_instructions(self):
        c = self.controller
        dlg = QDialog(self)
        dlg.setWindowTitle("Narrator instructions")
        dlg.resize(560, 460)
        frm = QVBoxLayout(dlg)
        row = QHBoxLayout()
        row.addWidget(QLabel("Narrator name:"))
        name_edit = QLineEdit(c.char_var.get().rsplit(".", 1)[0])
        row.addWidget(name_edit, 1)
        frm.addLayout(row)
        # where this save lands: a pack-bundled voice is edited inside the
        # pack; everything else is global (computed once, at open time)
        sel = c._char_name or name_edit.text().strip()
        if sel and not sel.lower().endswith(".txt"):
            sel += ".txt"
        bundled = bool(sel) and (sel in pack_narrators(c.scene)
                                 or os.path.isfile(os.path.join(
                                     pack_narrator_dir(c.scene), sel)))
        dest = pack_narrator_dir(c.scene) if bundled else paths.NARRATOR_DIR
        where = (f"scenes/{c.scene}/narrator/ (bundled with the card)"
                 if bundled else "narrator/ (global)")
        lbl = QLabel(f"Save target: {where}")
        lbl.setStyleSheet(
            f"color: {theme_mod.color('hint', self._theme)}; font-size: 11px;")
        frm.addWidget(lbl)
        txt = QPlainTextEdit()
        txt.setPlainText(c._character_prompt())
        frm.addWidget(txt, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(dlg.reject)
        btns.addWidget(cancel_btn)
        save_btn = QPushButton("Save & apply")
        save_btn.setObjectName("primaryBtn")

        def do_save():
            name = name_edit.text().strip().replace(" ", "_") or "character"
            if not name.endswith(".txt"):
                name += ".txt"
            os.makedirs(dest, exist_ok=True)
            with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                f.write(txt.toPlainText())
            c._refresh_narrators(announce=False)
            c.set_narrator(name)
            c._append_entry(
                "system",
                f"Instructions saved to "
                f"{'scenes/' + c.scene + '/narrator/' if bundled else 'narrator/'}"
                f"{name} (applies from the next message).")
            dlg.accept()

        save_btn.clicked.connect(do_save)
        btns.addWidget(save_btn)
        frm.addLayout(btns)
        dlg.exec()

    def _edit_scene_card(self, scene=None):
        c = self.controller
        target = str(scene or c.scene or "").strip()
        if not target:
            c._append_entry("error", "No scene pack selected - create a "
                                     "folder under scenes/ first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Scene card - {target}")
        dlg.resize(520, 420)
        frm = QVBoxLayout(dlg)
        lbl = QLabel(f"Instruction for the '{target}' scene pack - saved to "
                     "scenes/<scene>/scene.txt. Setting, mood, NPCs, rules. "
                     "Injected into every request next to the character "
                     "instructions.")
        lbl.setWordWrap(True)
        frm.addWidget(lbl)
        txt = QPlainTextEdit()
        txt.setPlainText(load_scene_instruction(target))
        frm.addWidget(txt, 1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        clear_btn = QPushButton("Clear")

        def do_clear():
            txt.clear()

        clear_btn.clicked.connect(do_clear)
        btns.addWidget(clear_btn)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("primaryBtn")

        def do_save():
            text = txt.toPlainText()
            try:
                os.makedirs(scene_dir(target), exist_ok=True)
                with open(os.path.join(scene_dir(target), "scene.txt"),
                          "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError as e:
                c._append_entry("error", f"Could not save scene instruction: {e}")
                return
            if target == c.scene:
                c.scene_note = text
            c._append_entry(
                "system",
                f"Scene instruction saved to scenes/{target}/scene.txt "
                "(applies from the next message)." if text.strip() else
                f"Scene instruction cleared (scenes/{target}/scene.txt).")
            dlg.accept()

        save_btn.clicked.connect(do_save)
        btns.addWidget(save_btn)
        frm.addLayout(btns)
        dlg.exec()
