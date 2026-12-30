# -*- coding: utf-8 -*-
"""Theming: the app's two skins.

"dark" is the default QSS - a port of the tkinter original's look
(#12151c chat, #0e1117 panels, blue user bubbles, italic system notes).
"bright" is the white-skin mode: same layout, light GitHub-style colors.

`stylesheet(name)` builds the full application stylesheet from a palette,
`color(name)` exposes the palette to widgets that style themselves inline
(card maker, curator, mask tool, main-window chrome), and `stage_colors()`
carries the fullscreen/expand stage view's art background, narration scrim
and label colors. `set_theme(name)` records the active skin so dialogs
built later pick up matching inline colors.
"""

from string import Template

# --- palettes ----------------------------------------------------------------
# every key is a color name used by the stylesheet template and by the
# inline-styled widgets; keep both palettes key-identical.
DARK = {
    "bg": "#12151c",             # window / chat background
    "panel": "#171b24",          # inputs, combo popups, tooltips
    "well": "#0b0e14",           # stage well, curator preview/log
    "menu": "#1b202b",
    "menu_sel": "#2f394e",
    "border": "#323c52",         # input borders, slider groove
    "border_soft": "#2c3548",    # separators, stage well, buttons
    "text": "#e6edf3",
    "muted": "#9aa6b8",          # section/caption/status labels
    "hint": "#8b96a8",           # small hint + status lines in the tools
    "dim": "#6b7686",            # disabled text, thumbnail placeholder
    "placeholder": "#5d6675",    # empty stage picture hint
    "disabled_bg": "#1a1e28",
    "btn": "#2c3548",
    "btn_hover": "#2f394e",
    "btn_pressed": "#202734",
    "list_sel": "#234067",
    "list_sel_text": "#e6edf3",
    "user_row": "#17273d",       # the player's chat bubbles
    "user_text": "#8ad8ff",
    "system": "#9aa6b8",         # italic system notes
    "error_row": "#2a1f1f",
    "error_text": "#ff8a80",
    "primary": "#2f81f7",        # Send / Start / Synthesize
    "primary_border": "#4692ff",
    "primary_hover": "#4692ff",
    "primary_disabled": "#23304a",
    "focus": "#4692ff",
    "selection": "#2f81f7",      # text-selection highlight
    "scroll_bg": "#161a22",
    "scroll_handle": "#323c52",
    "scroll_handle_hover": "#3c465c",
    "slider_groove": "#323c52",
    "slider_handle": "#4692ff",
    "slider_sub": "#2f81f7",
    "think": "#8b96a8",          # thinking pane text
}

BRIGHT = {
    "bg": "#ffffff",             # plain white skin
    "panel": "#f6f8fa",
    "well": "#f6f8fa",
    "menu": "#ffffff",
    "menu_sel": "#eaeef2",
    "border": "#d0d7de",
    "border_soft": "#d0d7de",
    "text": "#1f2328",
    "muted": "#59636e",
    "hint": "#59636e",
    "dim": "#818b98",
    "placeholder": "#6e7781",
    "disabled_bg": "#eaeef2",
    "btn": "#f3f4f6",
    "btn_hover": "#e7ebef",
    "btn_pressed": "#dbe0e6",
    "list_sel": "#ddf4ff",
    "list_sel_text": "#1f2328",
    "user_row": "#ddf4ff",
    "user_text": "#0969da",
    "system": "#59636e",
    "error_row": "#ffebe9",
    "error_text": "#cf222e",
    "primary": "#0969da",
    "primary_border": "#0550ae",
    "primary_hover": "#0550ae",
    "primary_disabled": "#cfe0f7",
    "focus": "#0969da",
    "selection": "#0969da",
    "scroll_bg": "#f0f2f4",
    "scroll_handle": "#c8cdd3",
    "scroll_handle_hover": "#adb3ba",
    "slider_groove": "#d0d7de",
    "slider_handle": "#0969da",
    "slider_sub": "#0969da",
    "think": "#59636e",
}

PALETTES = {"dark": DARK, "bright": BRIGHT}

# --- the fullscreen / expand stage view --------------------------------------
# the art viewport background, the narration scrim and the floating label
# colors; the scrim is (r, g, b) + two alpha stops. "think*" is the stage's
# "the model is thinking" pill: its own accent (rgb), text color and a FIXED
# background opacity - deliberately NOT tied to stage_view_alpha, so the pill
# stays readable even when the narration box is dialed to fully transparent.
STAGE_COLORS = {
    "dark": {
        "bg": "#000000",
        "text": "#f2f0ec",
        "scrim": (8, 8, 12),
        "hint_a": 0.72,
        "prompt_a": 0.55,
        "name": "#cfd3dc",
        "hint": "#ffd479",
        "prompt": "#9fd0ff",
        "think": "#c9bcff",
        "think_a": 0.80,
        "think_accent": (167, 139, 250),
    },
    "bright": {
        "bg": "#ffffff",
        "text": "#1f2328",
        "scrim": (255, 255, 255),
        "hint_a": 0.78,
        "prompt_a": 0.62,
        "name": "#57606a",
        "hint": "#9a6700",
        "prompt": "#0969da",
        "think": "#5a32a3",
        "think_a": 0.92,
        "think_accent": (137, 87, 229),
    },
}


def normalize(name):
    """"dark" (anything unrecognized) or "bright" (light/white aliases)."""
    n = str(name or "").strip().lower()
    return "bright" if n in ("bright", "light", "white") else "dark"


_current = "dark"


def set_theme(name):
    """Record the active skin (used by late-built tool dialogs) and return
    its normalized name."""
    global _current
    _current = normalize(name)
    return _current


def get_theme():
    return _current


def palette(name=None):
    return PALETTES[normalize(_current if name is None else name)]


def color(name, theme=None):
    """One palette color for inline-styled widgets."""
    return palette(theme).get(name, palette(theme)["text"])


def stage_colors(theme=None):
    return STAGE_COLORS[normalize(_current if theme is None else theme)]


# --- the stylesheet ------------------------------------------------------------
_QSS = Template("""
QWidget {
    background-color: $bg;
    color: $text;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}
QToolTip {
    background-color: $panel;
    color: $text;
    border: 1px solid $border;
}

/* --- chat rows: styled by the who= dynamic property ---------------------- */
QFrame#msgRow {
    background: transparent;
    border: none;
    border-radius: 6px;
}
QFrame#msgRow > QLabel {
    background: transparent;
    border: none;
    padding: 0px;
}
QFrame#msgRow[who="user"] {
    background-color: $user_row;
}
QFrame#msgRow[who="user"] > QLabel {
    color: $user_text;
    font-weight: bold;
}
QFrame#msgRow[who="dm"] > QLabel {
    color: $text;
}
QFrame#msgRow[who="system"] > QLabel {
    color: $system;
    font-style: italic;
    font-size: 12px;
}
QFrame#msgRow[who="error"] {
    background-color: $error_row;
}
QFrame#msgRow[who="error"] > QLabel {
    color: $error_text;
}

/* --- buttons ---------------------------------------------------------------- */
QPushButton {
    background-color: $btn;
    border: 1px solid $border;
    border-radius: 4px;
    padding: 5px 10px;
    color: $text;
}
QPushButton:hover:!disabled {
    background-color: $btn_hover;
}
QPushButton:pressed:!disabled {
    background-color: $btn_pressed;
}
QPushButton:disabled {
    color: $dim;
    background-color: $disabled_bg;
}
QPushButton#primaryBtn {
    background-color: $primary;
    border: 1px solid $primary_border;
    font-weight: bold;
}
QPushButton#primaryBtn:hover:!disabled {
    background-color: $primary_hover;
}
QPushButton#primaryBtn:disabled {
    background-color: $primary_disabled;
    color: $dim;
}
QPushButton#supportBtn {
    /* compact hook that lives on the status strip, not the toolbar */
    padding: 3px 8px;
    font-size: 11px;
}

/* --- inputs ------------------------------------------------------------------ */
QComboBox, QPlainTextEdit, QLineEdit {
    background-color: $panel;
    border: 1px solid $border;
    border-radius: 4px;
    padding: 3px 6px;
    selection-background-color: $selection;
}
QComboBox:focus, QPlainTextEdit:focus, QLineEdit:focus {
    border: 1px solid $focus;
}
QComboBox::drop-down {
    border: none;
    width: 18px;
}
QComboBox QAbstractItemView {
    background-color: $panel;
    border: 1px solid $border;
    selection-background-color: $selection;
}
QPlainTextEdit#chatInput {
    font-size: 14px;
}
QPlainTextEdit#thinkPane {
    background-color: $panel;
    color: $think;
    font-size: 12px;
}

/* --- stage panel ---------------------------------------------------------------- */
QFrame#stageWell {
    background-color: $well;
    border: 1px solid $border_soft;
    border-radius: 4px;
}
QLabel#stageCaption {
    color: $muted;
    font-size: 12px;
}
QLabel#sectionLabel {
    color: $muted;
    font-weight: bold;
    font-size: 12px;
}
QLabel#statusLabel {
    color: $muted;
    font-size: 12px;
}

/* --- context menus ---------------------------------------------------------------- */
QMenu {
    background-color: $menu;
    border: 1px solid $border_soft;
    border-radius: 6px;
    padding: 4px;
}
QMenu::item {
    padding: 5px 18px 5px 12px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: $menu_sel;
}

/* --- lists ---------------------------------------------------------------------- */
QListWidget::item {
    padding: 3px 4px;
    border-radius: 4px;
}
QListWidget::item:selected {
    background-color: $list_sel;
    color: $list_sel_text;
}

/* --- focus visibility ------------------------------------------------------------ */
QPushButton:focus-visible {
    border: 1px solid $focus;
}

/* --- sliders --------------------------------------------------------------------- */
QSlider::groove:horizontal {
    height: 4px;
    background: $slider_groove;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    width: 12px;
    margin: -5px 0;
    border-radius: 6px;
    background: $slider_handle;
}
QSlider::sub-page:horizontal {
    background: $slider_sub;
    border-radius: 2px;
}

/* --- scroll areas ------------------------------------------------------------------ */
QScrollArea {
    background: $bg;
    border: 1px solid $border_soft;
    border-radius: 4px;
}
QScrollBar:vertical {
    background: $scroll_bg;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: $scroll_handle;
    min-height: 24px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: $scroll_handle_hover;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    height: 10px;
    background: $scroll_bg;
}
QScrollBar::handle:horizontal {
    background: $scroll_handle;
    min-width: 24px;
    border-radius: 5px;
}

/* --- dialogs ------------------------------------------------------------------------- */
QDialog {
    background-color: $bg;
}
QMessageBox {
    background-color: $bg;
}
QMessageBox QLabel {
    color: $text;
}
""")


def stylesheet(theme=None):
    """Build the full application stylesheet for a skin ("dark"/"bright")."""
    return _QSS.substitute(palette(theme))


# the dark sheet, kept as a module constant for backward compatibility
STYLESHEET = stylesheet("dark")
