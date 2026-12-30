# -*- coding: utf-8 -*-
"""StageController - the headless engine bridge for the Qt (PySide6) frontend.

Port of the non-GUI half of the old tkinter RoleplayApp: conversation state,
message building (briefing/synthesis/system prompts), streaming with
mid-stream [SHOW:] marker filtering, paced playback, watch mode, scene-pack
management and the catalog write-back guard. Every UI update happens through
Qt signals; the attribute/method contract that stage/selftest.py exercises
against dummy objects is kept IDENTICAL to the tkinter original, so the
selftest guards this port unchanged.

Threading model (same as the original): backend.respond() runs on a worker
thread and pushes ("tok"/"ok"/"err"/"note", ...) items onto a queue; a 60 ms
QTimer pump (_poll) moves them to the main thread; the generation output is
revealed by a second 30 ms playback timer at "stream_speed" chars/sec.
"""

import json
import os
import queue
import re
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from stage import paths
from stage.backends import DemoBackend, OpenAICompatibleBackend
from stage.cards import load_manifest
from stage.catalog import (apply_labels, guard_rewrites, parse_label_lines,
                           save_catalog, scan_unlabeled_images)
from stage.images import (_looks_like_image_error, compose_stage,
                          has_transparency, image_data_url)
from stage.narrators import (list_narrator_files, pack_narrators,
                             resolve_narrator_path)
from stage.prompts import (BRIEFING_INTRO, IMAGE_MARKER_RE, SYNTH_END,
                           WATCH_ASK_PLAYER, build_system_prompt,
                           load_character, parse_markers)
from stage.scene import load_scene_instruction, scene_dir, scene_dirs


class _TimerRoot:
    """root.after / root.after_cancel equivalent on QTimer.

    Keeps the tkinter scheduling contract that stage/selftest.py exercises
    (_WatchDummy injects its own _RootShim; the real controller uses this).
    """

    def __init__(self):
        self._timers = {}
        self._next = 1

    def after(self, ms, fn):
        jid = self._next
        self._next += 1
        t = QTimer()
        t.setSingleShot(True)

        def fire():
            # drop the bookkeeping entry when the timer fires on its own:
            # otherwise every scheduled beat (watch mode!) keeps its QTimer
            # in _timers forever - a slow leak over a long session
            self._timers.pop(jid, None)
            fn()

        t.timeout.connect(fire)
        t.start(max(0, int(ms)))
        self._timers[jid] = t
        return jid

    def after_cancel(self, jid):
        t = self._timers.pop(jid, None)
        if t is not None:
            t.stop()


class _ValueVar:
    """tk.StringVar stand-in: get/set with a change callback."""

    def __init__(self, value=""):
        self._value = str(value)
        self.on_change = None

    def get(self):
        return self._value

    def set(self, v):
        v = str(v)
        if v != self._value:
            self._value = v
            if self.on_change:
                self.on_change(v)


class _ComboTarget:
    """tk Combobox stand-in: configure(values=...) forwards to the UI."""

    def __init__(self):
        self.values = []
        self.on_values = None

    def configure(self, values=None):
        if values is not None:
            self.values = list(values)
            if self.on_values:
                self.on_values(self.values)


class _BtnTarget:
    """Button stand-in: configure(text=..., style=...) forwards to the UI."""

    def __init__(self):
        self.text = ""
        self.style = ""
        self.on_text = None

    def configure(self, text=None, style=None):
        if text is not None:
            self.text = text
            if self.on_text:
                self.on_text(text)
        if style is not None:
            self.style = style


def _kfmt(n):
    """6211 -> "6.2k": the status bar has to stay on one line."""
    n = int(n)
    return str(n) if n < 1000 else f"{n / 1000:.1f}k"


class StageController(QObject):
    """The engine bridge: owns all conversation state, emits UI signals."""

    # chat display
    chatAppend = Signal(str, str, int)      # who, text, row id
    chatDeleteFrom = Signal(int)            # drop display rows from this id
    chatCleared = Signal()
    streamRow = Signal(int)                 # a streamed dm row started (id)
    playbackChunk = Signal(str)             # paced-revealed generation text
    streamEnd = Signal()                    # the current reply finished
    # thinking pane
    thinkingChunk = Signal(str)
    thinkingOpen = Signal()
    thinkingClosed = Signal()
    thinkingReset = Signal()
    thinkingEnd = Signal()                  # the reasoning pass is over
    # state
    busyChanged = Signal(bool)
    playPaused = Signal(bool)
    statusChanged = Signal(str)
    statusTip = Signal(str)                   # hover detail for the status bar
    # image stage (PIL image or None, caption)
    stageImage = Signal(object, str)
    stageCleared = Signal()
    # fullscreen stage view
    fsClear = Signal()
    fsNewPage = Signal()
    # dropdowns
    watchBtnText = Signal(str)
    _qWoke = Signal()                    # a worker put something on _q
    narratorList = Signal(list)
    narratorPick = Signal(str)
    sceneList = Signal(list)
    scenePick = Signal(str)
    imagesChanged = Signal()

    def __init__(self, config=None):
        super().__init__()
        self.config = dict(config or {})
        self.root = _TimerRoot()
        # scene packs: prefer config["scene"], else the first pack
        self.scene_files = scene_dirs()
        preferred = str(self.config.get("scene", "") or "")
        self.scene = preferred if preferred in self.scene_files else \
            (self.scene_files[0] if self.scene_files else "")
        self.scene_var = _ValueVar(self.scene)
        self.scene_var.on_change = lambda v: self.scenePick.emit(v)
        self.scene_note = load_scene_instruction(self.scene)
        self.images = load_catalog_safe(self.scene)
        if self.config.get("backend") == "demo":
            self.backend = DemoBackend()
            self.backend.scene = self.scene
            self._backend_label = "demo (offline)"
        else:
            self.backend = OpenAICompatibleBackend(self.config)
            oc = self.config.get("openai_compatible", {})
            self._backend_label = (f"{oc.get('model')} @ {oc.get('base_url')}")
        self.history = []
        self._busy = False
        self._turn_shown = set()   # image ids already raised this reply
        self._stage_place = None   # place entry currently on the dual stage
        self._cur_pil = None       # full-res PIL copy of the stage picture
        # narrator selection (pack voices override the global folder)
        self.char_files = []
        self.char_var = _ValueVar("")
        self.char_var.on_change = self._narrator_var_changed
        self.char_combo = _ComboTarget()
        self.char_combo.on_values = lambda vs: self.narratorList.emit(vs)
        self.watch_btn = _BtnTarget()
        self.watch_btn.on_text = lambda t: self.watchBtnText.emit(t)
        self._char_name = ""
        self._sp_cache = None       # cached system prompt (see _system_prompt)
        self._pack_ver = 0          # bumped whenever the gallery changes
        # streaming / playback state
        self._q = queue.Queue()
        self._sbuf = ""            # held-back partial marker while streaming
        self._streamed = False    # did the current reply stream into the chat?
        self._row_started = False
        self._think_shown = False
        self._think_open = False
        self._think_user_closed = False
        self._think_active = False   # a reasoning pass is running right now
        self._cancel = threading.Event()   # set by Stop to cut generation
        self._entries = []        # chat log rows: [who, rid, None]
        self._stream_start = None # reserved row id where a reply began
        self._play_events = []    # ordered [("t", text) | ("i", id)] queue
        self._play_reveal = 0.0   # leftover character budget
        self._play_paused = False
        self._fs_limit_pause = False   # stage text hit its max height
        self._pending_final = None    # reply finalization held for playback
        self._play_speed = float(self.config.get("stream_speed", 120))
        self._play_last = time.monotonic()
        # watch mode (autoplay)
        self._watch_mode = False
        self._watch_job = None
        self._watch_delay = max(0.2,
                                float(self.config.get("watch_delay_seconds", 2.0)))
        self._watch_max = int(self.config.get("watch_max_turns", 0) or 0)
        self._watch_turns_done = 0
        self._watch_phase = "ask"
        self._watch_asking = False
        self._watch_last_action = ""
        # context budget: the server's own token accounting for the last call
        # (when it reports any) and a cached size of the gallery pictures, so
        # the status bar can quote a real number instead of a guess
        self._last_usage = None
        self._img_sizes = {}        # path -> (w, h), read once per file
        # fullscreen stage fit: auto | cover | fit
        self._fs_fit_mode = str(self.config.get("stage_view_fit", "auto")
                                or "auto").lower()
        # timers: the queue pump and the paced-playback ticker. The playback
        # ticker only RUNS while there is something to reveal (_play_wake
        # starts it, _play_tick stops it once the queue drains) - an idle
        # window should not wake up 33 times a second for nothing.
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start(60)
        # the pump is SLEEPABLE like the playback ticker: it stops itself once
        # the queue is drained and a worker wakes it through _qWoke (a signal
        # is the race-free way to touch a QTimer from a worker thread). An
        # idle window should not wake up 16 times a second for nothing.
        self._qWoke.connect(self._pump_wake)
        self._play_timer = QTimer(self)
        self._play_timer.timeout.connect(self._play_tick)
        # image pipeline: the full-res decode/composite runs on a worker
        # thread so a multi-megapixel original never stalls the stream pump;
        # results come back through _q and _poll applies them on the main
        # thread. _img_gen drops pictures whose scene/stage was cleared
        # while they were decoding.
        self._img_q = queue.Queue()
        self._img_gen = 0
        self._img_pending = 0
        self._img_thread = threading.Thread(target=self._img_worker,
                                            daemon=True, name="stage-img")
        self._img_thread.start()
        # narrator dropdown from the active pack (announce later, once the
        # UI has connected: announce_session())
        self._refresh_narrators(announce=False)

    # -- session announce (called by the UI once it has connected) ----------
    def announce_session(self):
        """The startup system notes the tkinter original printed on launch."""
        if self.scene:
            self.append("system", f"Scene '{self.scene}': loaded "
                                  f"{len(self.images)} images from "
                                  f"scenes/{self.scene}/.")
            if not self.images:
                self.append("system", "No catalog images in this scene "
                                      "pack - drop pictures into "
                                      "scenes/<scene>/ and press Synthesize.")
        else:
            self.append("system", "No scene packs found - create a "
                                  "folder under scenes/ with images, a "
                                  "catalog.json and a scene.txt.")
        pack_voices = pack_narrators(self.scene)
        if pack_voices:
            self.append("system", f"Scene pack '{self.scene}' bundles "
                                  f"narrator voice(s): {', '.join(pack_voices)}"
                                  " - while this pack is active they override "
                                  "the global narrator/ folder.")
        pillow_ok = True
        try:
            import importlib.util
            if importlib.util.find_spec("PIL") is None:
                pillow_ok = False
        except Exception:
            pillow_ok = False
        if not pillow_ok:
            self.append("system", "Pillow is not available: JPEG/WebP "
                                  "images cannot be displayed or downscaled "
                                  "(PNG/GIF still work). Fix with: "
                                  "pip install pillow")
        self._update_status()

    # -- internal helpers ----------------------------------------------------
    def _narrator_var_changed(self, v):
        self._char_name = v          # cached on the main thread (parity with
        self.narratorPick.emit(v)   # the tkinter StringVar trace)

    def append(self, who, text):
        rid = len(self._entries)
        self._entries.append([who, rid, None])
        self.chatAppend.emit(who, text, rid)
        try:
            self._update_status()
        except Exception:
            pass

    _append_entry = append          # private alias (internal call sites)

    def _update_status(self):
        n_msgs = sum(1 for e in self._entries if e[0] in ("user", "dm"))
        if self._play_paused:
            paused = ("   |   \u23f8 TEXT FULL - click to continue"
                      if self._fs_limit_pause
                      else "   |   \u23f8 PAUSED - click the output to resume")
        else:
            paused = ""
        watch = "   |   \u25b6 WATCH" if self._watch_mode else ""
        # one breakdown shared by the status line and its hover card: the
        # estimate walks the whole history, so computing it twice per
        # repaint was the most expensive part of every status update
        b = self._context_breakdown()
        self.statusChanged.emit(
            f"\u25cf Backend: {self._backend_label}   |   Scene: "
            f"{self.scene or '-'}   |   Images: {len(self.images)}   |   "
            f"Messages: {n_msgs}{watch}{self._ctx_segment(b)}{paused}")
        self.statusTip.emit(self._ctx_tip(n_msgs, b))

    # -- the context budget ---------------------------------------------------
    # A 32k-context model spends its window on the system prompt, the gallery
    # images and every past turn, so the status bar quotes how much of it the
    # NEXT request will eat. The server's own `usage` block (when it reports
    # one) wins; otherwise this is a labelled estimate.

    @staticmethod
    def _est_tokens(text):
        """Rough token count for prose/JSON-ish markup (~3.6 chars/token)."""
        if not text:
            return 0
        return max(1, int(round(len(text) / 3.6)))

    @staticmethod
    def _vision_tokens_for(w, h):
        """Vision tokens a picture of w x h costs the encoder at the size the
        app sends it (image_max_side is applied by the caller). Qwen-VL-style
        encoders spend one token per 28x28 px after the 2x2 merge; fixed-tile
        encoders (llama.cpp mmproj / LLaVA) spend a flat ~576 whatever the
        pixels are, so this is the optimistic family - hence the "~"."""
        if not w or not h:
            return 0
        return -(-w // 28) * -(-h // 28)

    def _downscaled(self, w, h):
        """The size a picture is actually sent at (image_max_side, aspect kept,
        never upscaled)."""
        max_side = int(self.config.get("image_max_side", 512)) or 512
        s = min(1.0, float(max_side) / float(max(w, h)))
        return max(1, int(round(w * s))), max(1, int(round(h * s)))

    def _payload_image_tokens(self, url):
        """Vision tokens for one image_url part that is already sitting in the
        history: decode the data URL's header (cached) and price it."""
        if not isinstance(url, str) or not url.startswith("data:"):
            return 0                      # a remote URL: size unknown
        key = hash(url)
        hit = self._img_sizes.get(key)
        if hit is not None:
            return hit
        tokens = 0
        try:
            import base64
            import io
            from PIL import Image
            b64 = url.split(",", 1)[1]
            with Image.open(io.BytesIO(base64.b64decode(b64))) as im:
                w, h = im.size
            tokens = self._vision_tokens_for(*self._downscaled(w, h))
        except Exception:
            tokens = 0
        self._img_sizes[key] = tokens
        return tokens

    def _context_breakdown(self):
        """Everything the NEXT request will carry, in tokens.

        Measured from what is actually in the payload - the system prompt plus
        every history message, text parts and image parts alike - so a session
        with keep_images_in_context off is not charged for a gallery it no
        longer sends. When the server reports its own `usage` block that
        number wins (exact, no estimate)."""
        window = int(self.config.get("context_window", 0) or 0)
        system = self._est_tokens(self._system_prompt())
        text_tokens = 0
        images = 0
        vision = 0
        for msg in self.history:
            content = msg.get("content")
            if isinstance(content, str):
                text_tokens += self._est_tokens(content)
                continue
            for part in content or []:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        text_tokens += self._est_tokens(
                            str(part.get("text", "")))
                    elif part.get("type") == "image_url":
                        images += 1
                        iu = part.get("image_url") or {}
                        vision += self._payload_image_tokens(
                            iu.get("url") if isinstance(iu, dict) else iu)
                else:
                    text_tokens += self._est_tokens(str(part))
        history = text_tokens + vision
        total = system + history
        measured = False
        server_prompt = None
        usage = self._last_usage or {}
        try:
            server_prompt = int(usage.get("prompt_tokens") or 0)
        except (TypeError, ValueError):
            server_prompt = 0
        if server_prompt:
            total = server_prompt
            measured = True
        pct = (100.0 * total / window) if window and total else None
        return {
            "window": window, "system": system, "history": history,
            "text": text_tokens, "vision": vision, "images": images,
            "total": total, "measured": measured,
            "server_prompt": server_prompt, "pct": pct,
        }

    def _ctx_segment(self, b=None):
        """The status-bar fragment: | Ctx: 6.2k/32.8k (19%), tilde-prefixed
        when it is an estimate and flagged when the window is nearly full."""
        if b is None:
            b = self._context_breakdown()
        window = b["window"]
        if not window or not b["total"]:
            return ""
        tilde = "" if b["measured"] else "~"
        warn = "\u26a0 " if b["pct"] is not None and b["pct"] >= 85.0 else ""
        return (f"   |   {warn}Ctx: {tilde}{_kfmt(b['total'])}/"
                f"{_kfmt(window)} ({b['pct']:.0f}%)")

    # the hover card is hard-wrapped by hand: Qt does NOT wrap tooltip text,
    # so one long sentence would stretch the box across the whole screen.
    # Short aligned lines only - a tooltip is a glance, not a document.
    TIP_WIDTH = 52

    @classmethod
    def _wrap(cls, text, width=None):
        """Break a sentence into short lines so the tooltip stays a narrow
        card instead of a banner."""
        width = width or cls.TIP_WIDTH
        out, cur = [], ""
        for word in str(text).split():
            if cur and len(cur) + 1 + len(word) > width:
                out.append(cur)
                cur = word
            else:
                cur = f"{cur} {word}".strip()
        if cur:
            out.append(cur)
        return out

    def _ctx_tip(self, n_msgs, b=None):
        """Hover detail for the status bar: the window, what the next request
        costs, and how much room is left - six short lines, nothing more."""
        if b is None:
            b = self._context_breakdown()
        u = self._last_usage or {}
        lines = ["Context budget"]
        if b["window"]:
            lines.append(f"Window        {b['window']:,}  "
                         "(config \"context_window\")")
        else:
            lines += self._wrap("Window: not set - add \"context_window\" to "
                                "config.json to see the budget")
        pct = f" ({b['pct']:.0f}%)" if b["pct"] is not None else ""
        # the server's own accounting is the truth; the local breakdown is an
        # estimate and is labelled as such so the two never look contradictory
        if b["measured"] and b["total"]:
            lines.append(f"Next request  {b['total']:,}{pct}  server-reported")
        elif b["total"]:
            lines.append(f"Next request  ~{b['total']:,}{pct}  estimated")
        lines.append(f"  system        ~{b['system']:,}")
        img = (f", {b['images']} img \u2248 {b['vision']:,} vision"
               if b["images"] else "")
        lines.append(f"  history       ~{b['history']:,}, {n_msgs} msg{img}")
        if b["window"] and b["total"]:
            left = b["window"] - b["total"]
            lines.append(f"Headroom      {left:,}  "
                         f"\u2248 {max(0, left // 1200)} turns")
        if u:
            got = ", ".join(f"{k.split('_')[0]} {int(v):,}"
                            for k, v in u.items()
                            if isinstance(v, int) and k.endswith("_tokens"))
            if got:
                lines += self._wrap(f"Server, last call: {got}")
        if not b["measured"]:
            lines += self._wrap(
                "~3.6 ch/token; images priced at image_max_side, "
                "Qwen-VL-style. Fixed-tile mmproj/LLaVA cost more.")
        return "\n".join(lines)

    # -- prompts -------------------------------------------------------------
    def _system_prompt(self):
        """System prompt = character + image catalog + optional scene card
        (+ the watch-mode contract while autoplay is on).

        Cached: the status bar re-prices the context budget on every repaint,
        and rebuilding this string - plus re-reading the narrator file from
        disk - was the most expensive part of each status update. The cache
        is keyed on everything the prompt depends on (scene, narrator, watch
        mode, scene note, gallery version), so it can never go stale - no
        manual invalidation to forget."""
        # getattr: the engine selftest drives this method through a light
        # stub (_WatchDummy) that borrows methods without a full __init__
        key = (self.scene, self._char_name, bool(self._watch_mode),
               getattr(self, "_pack_ver", 0),
               str(getattr(self, "scene_note", "")))
        hit = getattr(self, "_sp_cache", None)
        if hit is not None and hit[0] == key:
            return hit[1]
        sp = build_system_prompt(self.images, self._character_prompt(),
                                 watch=self._watch_mode)
        note = getattr(self, "scene_note", "").strip()
        if note:
            sp += (f"\n\n=== SCENE PACK '{self.scene}' INSTRUCTION (treat as "
                   "ground truth for the ongoing scene) ===\n" + note)
        self._sp_cache = (key, sp)
        return sp

    def _character_prompt(self):
        name = self._char_name
        path = resolve_narrator_path(name, self.scene) if name else ""
        if path:
            return load_character(path)
        return ("You are a roleplay narrator. Narrate in second person and "
                "end turns with a hook.")

    def _auto_keyword_check(self, text):
        """Optional: show an image when the player's own message hits a tag."""
        if not self.config.get("auto_keyword_images"):
            return
        low = text.lower()
        hits = [e for e in self.images.values()
                if any(t.lower() in low for t in e.get("tags", []))]
        if len(hits) == 1:
            self.show_image(hits[0])

    def _briefing_text(self):
        """Text-only briefing: used when image parts are off or rejected."""
        parts = []
        note = getattr(self, "scene_note", "").strip()
        if note:
            parts.append(f"SCENE PACK '{self.scene}' INSTRUCTION:\n" + note)
        parts.append(
            "You are about to receive the SCENE GALLERY as text descriptions "
            "(image input unavailable in this session). Study every entry and "
            "keep them in your context for the whole session. When your "
            "narration matches one of them, output the marker line "
            "[SHOW: id] exactly as specified in the stage rules.")
        for img_id in sorted(self.images):
            e = self.images[img_id]
            parts.append(f'Gallery image id="{img_id}" '
                         f'[{e.get("kind", "place")}] '
                         f'{e.get("description", "")}')
        for path in scan_unlabeled_images(self.images, self.scene):
            parts.append(f'Gallery image file="{os.path.basename(path)}" '
                         "(UNLABELED - assign an id, a kind and a description).")
        parts.append(SYNTH_END)
        return "\n\n".join(parts)

    def _gallery_image_parts(self):
        """Multimodal gallery payload: one text line per image followed by
        the image itself - labeled entries and unlabeled files alike."""
        parts = []
        max_side = int(self.config.get("image_max_side", 512))
        for img_id in sorted(self.images):
            e = self.images[img_id]
            parts.append({"type": "text",
                          "text": f'Gallery image id="{img_id}" '
                                  f'[{e.get("kind", "place")}] '
                                  f'{e.get("description", "")}'})
            parts.append({"type": "image_url",
                          "image_url": {"url": image_data_url(e["file"], max_side)}})
        for path in scan_unlabeled_images(self.images, self.scene):
            name = os.path.basename(path)
            parts.append({"type": "text",
                          "text": f'Gallery image file="{name}" '
                                  "(UNLABELED - assign an id, a kind and "
                                  "describe it):"})
            parts.append({"type": "image_url",
                          "image_url": {"url": image_data_url(path, max_side)}})
        return parts

    def _synth_parts(self):
        """Multimodal synthesis payload: scene card + every gallery image
        (labeled AND unlabeled files, so the model can build the catalog)."""
        parts = []
        note = getattr(self, "scene_note", "").strip()
        if note:
            parts.append({"type": "text",
                          "text": f"SCENE PACK '{self.scene}' INSTRUCTION:\n" + note})
        parts.append({"type": "text", "text": BRIEFING_INTRO})
        parts += self._gallery_image_parts()
        parts.append({"type": "text", "text": SYNTH_END})
        return parts

    # -- worker threads ------------------------------------------------------
    def _remember_usage(self):
        """Keep the token accounting the server reported for the call that just
        finished (llama.cpp / Ollama / vLLM send `usage`; many stay silent).
        The status bar prefers these real numbers over its own estimate."""
        u = getattr(self.backend, "last_usage", None)
        if isinstance(u, dict) and u:
            self._last_usage = u

    def _brief_thread(self, hist_msg, use_images, mode):
        """Worker thread: send a briefing/synthesis message, queue the result."""
        self._sbuf = ""
        msgs = [{"role": "system", "content": self._system_prompt()}, hist_msg]
        try:
            full = self.backend.respond(
                msgs, on_token=lambda k, t: self._qput(("tok", k, t)),
                cancel=self._cancel)
            self._remember_usage()
            self._qput(("ok", full, mode, hist_msg))
        except Exception as e:
            if use_images and _looks_like_image_error(e):
                self._qput(("note", "Model rejected image input - falling "
                                     "back to text descriptions."))
                self._brief_thread({"role": "user",
                                    "content": self._briefing_text()},
                                   False, mode)
                return
            self._qput(("err", e, mode, hist_msg))

    def _fetch(self, messages, mode="reply"):
        """Runs on a worker thread; never touches the UI directly."""
        self._sbuf = ""
        try:
            full = self.backend.respond(
                messages, on_token=lambda k, t: self._qput(("tok", k, t)),
                cancel=self._cancel)
            self._remember_usage()
            self._qput(("ok", full, mode, None))
        except Exception as e:
            self._qput(("err", e, mode, None))

    # -- commands ------------------------------------------------------------
    def send(self, text):
        """Submit the player's message (Enter in the input box / Send)."""
        text = str(text or "").strip()
        if text and not self._busy:
            self._submit_text(text)

    def _submit_text(self, text):
        """Shared submit path (main input box and the stage-view prompt)."""
        if text and not self._busy:
            if self._play_paused and self._fs_limit_pause:
                # typing into the stage prompt is a "continue" too: without
                # this the TEXT FULL pause would freeze every later reply as
                # well, because _play_tick skips reveal while paused
                self._play_paused = False
                self._fs_limit_pause = False
                self.playPaused.emit(False)
                self._update_status()
            self.append("user", "> " + text)
            self.history.append({"role": "user", "content": text})
            self._watch_phase = "ask"   # a fresh move is due after this turn
            self._auto_keyword_check(text)
            self._reset_thinking()
            self._turn_shown = set()
            self._busy = True
            self.busyChanged.emit(True)
            self._cancel.clear()
            self._stream_start = len(self._entries)
            self._row_started = False
            self._streamed = False
            self.fsClear.emit()
            msgs = [{"role": "system", "content": self._system_prompt()},
                    *self.history]
            threading.Thread(target=self._fetch, args=(msgs, "reply"),
                             daemon=True).start()

    def synthesize(self):
        """Command-driven synthesis: teach the model the scene card + all
        images and hold them in its context window."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply "
                                          "first.)")
            return
        self._reset_thinking()
        self._turn_shown = set()
        self._busy = True
        self.busyChanged.emit(True)
        use_images = self.config.get("send_images_in_context", True)
        hist = {"role": "user",
                "content": self._synth_parts() if use_images
                else self._briefing_text()}
        self.append("system", "Synthesizing scene: sending scene card "
                                     "+ gallery images to the model to hold "
                                     "in context...")
        self._cancel.clear()
        self._stream_start = len(self._entries)
        self._row_started = False
        self._streamed = False
        self.fsClear.emit()
        threading.Thread(target=self._brief_thread,
                         args=(hist, use_images, "synth"), daemon=True).start()

    def start_session(self):
        """Begin (or restart) the session with a fresh opening scene."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply "
                                          "first.)")
            return
        self._wipe_state()
        self._reset_thinking()
        self._busy = True
        self.busyChanged.emit(True)
        self._turn_shown = set()
        self._watch_turns_done = 0
        self._cancel.clear()
        self._stream_start = len(self._entries)
        self._row_started = False
        self._streamed = False
        self.fsClear.emit()
        # an optional opening-scene hint from the card's pack.json seeds the
        # first narration without overriding anything else
        hint = str(load_manifest(self.scene).get("opening", "")).strip()
        content = "(Begin the scene.)"
        if hint:
            content += (f"\n(The card '{self.scene}' suggests this opening: "
                        f"{hint})")
        # the opening carries the gallery itself: the model starts the scene
        # looking at the art, not only at its text descriptions. Same config
        # gate and image-error fallback (in _brief_thread) as Synthesize.
        use_images = self.config.get("send_images_in_context", True)
        if use_images:
            content = [{"type": "text", "text": content}]
            content += self._gallery_image_parts()
        hist = {"role": "user", "content": content}
        threading.Thread(target=self._brief_thread,
                         args=(hist, use_images, "opening"), daemon=True).start()

    def stop_generation(self):
        """Cut the current generation: whatever the model already wrote stays
        as its last message. In watch mode Stop also ends autoplay."""
        if not self._busy:
            return
        self._cancel.set()
        if self._watch_mode:
            self.set_watch(False)

    def delete_last(self):
        """Delete the LAST message - user or model, whichever came last -
        from the chat display AND the conversation history, plus anything
        appended after it, so the turn can be re-rolled."""
        if self._busy:
            self.append("system", "(Busy - press Stop first, then "
                                          "Delete.)")
            return
        idx = None
        for i in range(len(self._entries) - 1, -1, -1):
            if self._entries[i][0] in ("user", "dm"):
                idx = i
                break
        if idx is None:
            self.append("system", "(No message to delete.)")
            return
        who = self._entries[idx][0]
        self.chatDeleteFrom.emit(idx)
        del self._entries[idx:]
        role = "user" if who == "user" else "assistant"
        for i in range(len(self.history) - 1, -1, -1):
            if self.history[i].get("role") == role:
                del self.history[i]
                break
        self.append("system", "(Deleted the last %s message.)"
                           % ("user" if who == "user" else "model"))

    def clear_session(self):
        """Wipe everything and stay idle until Start is pressed."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply "
                                          "first.)")
            return
        self._wipe_state()
        self.append("system", "Session cleared. Press Start to begin "
                                     "a new scene.")

    def _wipe_state(self):
        """Clear conversation state (scene card and gallery kept)."""
        self._watch_cancel()          # a pending autoplay beat dies with it
        self._watch_turns_done = 0
        self.history = []
        self._entries = []
        self._stream_start = None
        self._row_started = False
        self._sbuf = ""
        self._streamed = False
        self._play_events = []
        self._play_reveal = 0.0
        self._pending_final = None
        self._play_paused = False
        self._fs_limit_pause = False
        self.chatCleared.emit()
        self.thinkingReset.emit()
        self._stage_place = None
        self._cur_pil = None
        self._img_gen += 1          # in-flight pictures are stale now
        self.stageCleared.emit()
        self.fsClear.emit()

    # -- scene packs ----------------------------------------------------------
    def on_scene_selected(self, name=None):
        name = name if name is not None else self.scene_var.get()
        if name and name != self.scene:
            self.set_scene(name)

    def set_scene(self, scene):
        """Switch scene packs: reload catalog + scene instruction + gallery."""
        if not scene or scene == self.scene:
            return
        if self._busy:
            self.append("system", "(Busy - wait for the current reply "
                                  "to finish before switching scenes.)")
            self.scene_var.set(self.scene)
            return
        self.scene = scene
        self.scene_var.set(scene)
        self._reload_pack()
        self._turn_shown = set()
        # reset the image stage; the conversation history stays
        self._stage_place = None
        self._cur_pil = None
        self._img_gen += 1          # in-flight pictures are stale now
        self.stageCleared.emit()
        note = (" Scene instruction loaded." if self.scene_note.strip()
                else " No scene.txt in this pack.")
        self.append("system", f"Scene switched to '{scene}': "
                              f"{len(self.images)} images loaded from "
                              f"scenes/{scene}." + note)

    def _reload_pack(self):
        """(Re)load the active pack's instruction, catalog and gallery."""
        self.scene_note = load_scene_instruction(self.scene)
        self.images = load_catalog_safe(self.scene)
        self._pack_ver += 1         # new gallery: the prompt cache is stale
        self._refresh_narrators()
        if isinstance(self.backend, DemoBackend):
            self.backend.scene = self.scene
        self._refresh_gallery()
        self._update_status()

    def refresh_scenes(self):
        """Rescan scenes/ for added or removed scene packs."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply "
                                  "to finish before refreshing the scene "
                                  "list.)")
            return
        found = scene_dirs()
        self.scene_files = found
        self.sceneList.emit(found)
        listing = ", ".join(found) if found else "(none found)"
        if self.scene in found:
            self._reload_pack()
            self.append("system", f"Scene packs refreshed: {listing}. "
                                  f"Reloaded '{self.scene}' "
                                  f"({len(self.images)} images).")
        elif found:
            gone = (f"'{self.scene}' is no longer available - "
                    if self.scene else "")
            self.append("system", f"Scene packs refreshed: {listing}. "
                                  f"{gone}switching to '{found[0]}'.")
            self.set_scene(found[0])
        else:
            self.scene = ""
            self.scene_var.set("")
            self.scene_note = ""
            self.images = {}
            self._pack_ver += 1
            self._refresh_gallery()
            self._update_status()
            self.append("system", "Scene packs refreshed: no scene "
                                  "folders found under scenes/.")

    def _refresh_gallery(self):
        """Hook kept from the tkinter original (the gallery button grid was
        removed there too); the UI refreshes on imagesChanged."""
        self.imagesChanged.emit()

    # -- narrators ------------------------------------------------------------
    def set_narrator(self, name):
        name = str(name or "")
        if not name or name not in self.char_files:
            return
        if self.char_var.get() != name:
            self.char_var.set(name)

    def _refresh_narrators(self, announce=True):
        """Rebuild the narrator dropdown for the active pack.

        A pack that bundles a narrator/ folder ships its own voices: while
        that pack is active they are listed first and OVERRIDE the global
        narrator/ folder. Selection: a choice that is already a pack voice is
        kept; otherwise the card's own voice takes the slot; otherwise the
        config preference, else the first voice. (Identical contract to the
        tkinter original - stage/selftest.py exercises it.)
        """
        pack_voices = pack_narrators(self.scene)
        global_voices = list_narrator_files(paths.NARRATOR_DIR)
        self.char_files = ((pack_voices
                            + [v for v in global_voices if v not in pack_voices])
                           if pack_voices else global_voices)
        pref = str(self.config.get("narrator")
                   or self.config.get("character") or "")
        cur = self.char_var.get()
        if pack_voices and cur not in pack_voices:
            self.char_var.set(pack_voices[0])
        elif cur not in self.char_files:
            self.char_var.set(pref if pref in self.char_files
                              else (self.char_files[0] if self.char_files
                                    else ""))
        combo = getattr(self, "char_combo", None)
        if combo is not None:
            combo.configure(values=self.char_files)
        if announce and pack_voices:
            self.append("system", f"Scene pack '{self.scene}' bundles "
                                  f"narrator voice(s): "
                                  f"{', '.join(pack_voices)} - while this "
                                  f"pack is active they override the global "
                                  f"narrator/ folder.")

    # -- thinking pane ---------------------------------------------------------
    def _reset_thinking(self):
        self._think_shown = False
        if self._think_active:
            self._think_active = False
            self.thinkingEnd.emit()
        self.thinkingReset.emit()

    @property
    def thinking_active(self):
        """True while a reasoning pass is streaming (the stage's pill shows the
        live tail instead of the plain "waiting" state)."""
        return bool(self._think_active)

    def _toggle_thinking(self):
        self._think_open = not self._think_open
        if self._think_open:
            self.thinkingOpen.emit()
        else:
            self._think_user_closed = True   # respect the user's choice
            self.thinkingClosed.emit()

    # -- stream filtering (identical contract to the tkinter original) ---------
    def _filter_stream(self, token):
        """Strip [SHOW: id] markers from streamed text, holding back
        incomplete marker fragments so they never flash in the chat.

        Returns an ORDERED event list - [("t", text) | ("i", id), ...] - so
        the app can replay stream and picture in true sequence.
        """
        self._sbuf += token
        events = []
        while True:
            m = IMAGE_MARKER_RE.search(self._sbuf)
            if not m:
                break
            head = self._sbuf[:m.start()]
            if head:
                events.append(("t", head))
            events.append(("i", m.group(1).lower()))
            self._sbuf = self._sbuf[m.end():]
        lb = self._sbuf.rfind("[")
        if lb != -1:
            tail = self._sbuf[lb:]
            prefix = "[SHOW:"
            if prefix.startswith(tail) or (
                    tail.startswith(prefix)
                    and re.fullmatch(r"[\sA-Za-z0-9_\-]*", tail[len(prefix):])):
                if self._sbuf[:lb]:
                    events.append(("t", self._sbuf[:lb]))
                self._sbuf = tail     # incomplete marker fragment: hold back
            else:
                if self._sbuf:
                    events.append(("t", self._sbuf))
                self._sbuf = ""
        else:
            if self._sbuf:
                events.append(("t", self._sbuf))
            self._sbuf = ""
        return events

    def _show_marker_image(self, img_id):
        """Raise the picture for a [SHOW: id] marker the moment it completes,
        routing by kind for the dual-image stage:

        - a "place" marker becomes the stage backdrop (replacing whatever was
          there, character included);
        - a "character" marker is composited onto the current place when one
          is on stage, or shown alone when no place is active.

        Deduplicated per reply. (Identical contract to the tkinter original -
        stage/selftest.py exercises it.)
        """
        if img_id in self._turn_shown:
            return
        self._turn_shown.add(img_id)
        entry = self.images.get(img_id)
        if not entry:
            self.append("system",
                               f"(LLM referenced unknown image '{img_id}')")
            return
        if entry.get("kind", "place") == "character" and self._stage_place:
            self.show_stage_pair(self._stage_place, entry)
            return
        if entry.get("kind", "place") == "place":
            self._stage_place = entry
        self.show_image(entry)

    def show_image(self, entry):
        """Put a single catalog picture on the stage (full-res ORIGINAL).

        The decode happens on the image worker thread: a multi-megapixel
        original would otherwise stall the stream pump for a visible beat.
        The result is delivered through _poll like every other event."""
        self._img_pending += 1
        self._img_q.put(("single", entry, self._img_gen))

    def show_stage_pair(self, place_entry, char_entry):
        """Dual-image stage: the place scene with the character composited on
        top (overlay for a transparent cutout, inset otherwise). The
        transparency check and the composite also run off the UI thread."""
        self._img_pending += 1
        self._img_q.put(("pair", (place_entry, char_entry), self._img_gen))

    def _img_worker(self):
        """Worker thread: full-res decode + dual-image composite. Never
        touches UI state - results go back through the main queue, and _poll
        applies them on the main thread."""
        while True:
            kind, payload, gen = self._img_q.get()
            try:
                if kind == "single":
                    path = payload["file"]
                    from PIL import Image
                    pil = Image.open(path)
                    pil.load()
                    caption = (payload.get("description")
                               or os.path.basename(path))
                    self._qput(("img", pil, caption, gen))
                else:
                    place_entry, char_entry = payload
                    overlay = has_transparency(char_entry["file"])
                    pdesc = (place_entry.get("description")
                             or os.path.basename(place_entry["file"]))
                    cdesc = (char_entry.get("description")
                             or os.path.basename(char_entry["file"]))
                    comp = None
                    try:
                        comp = compose_stage(place_entry["file"],
                                             char_entry["file"], overlay)
                    except ImportError:
                        self._qput(("note",
                                     "The dual-image stage needs Pillow - "
                                     "showing the character alone. Fix with: "
                                     "pip install pillow"))
                    except Exception as e:
                        self._qput(("note",
                                     "Could not composite the stage image: "
                                     f"{e}"))
                    if comp is not None:
                        self._qput(("img", comp,
                                     f"{pdesc}  +  {cdesc}", gen))
                    else:
                        # fallback: show the character alone
                        from PIL import Image
                        pil = Image.open(char_entry["file"])
                        pil.load()
                        self._qput(("img", pil, cdesc, gen))
            except Exception as e:
                where = ""
                if kind == "single":
                    try:
                        where = payload["file"]
                    except Exception:
                        where = ""
                msg = (f"Could not display image {where}: {e}" if where
                       else f"Could not display image: {e}")
                self._qput(("imgerr", msg, gen))

    # -- the queue pump (main thread) -------------------------------------------
    def _qput(self, item):
        """Queue an event from ANY thread and make sure the pump runs.

        The pump may be asleep (it stops itself when the queue drains), so
        every put wakes it through a signal - QTimer methods are not safe to
        call from a worker thread, signal emissions are."""
        self._q.put(item)          # the plain queue put; the wake is next
        self._qWoke.emit()

    def _pump_wake(self):
        if not self._poll_timer.isActive():
            self._poll_timer.start(60)

    def _poll(self):
        items = []
        try:
            while True:
                items.append(self._q.get_nowait())
        except queue.Empty:
            pass
        for item in items:
            kind = item[0]
            if kind == "tok":
                if getattr(self, "_watch_asking", False):
                    continue            # the player-move ask never shows
                ktype, text = item[1], item[2]
                if ktype == "reasoning":
                    if not self._think_shown:
                        self._think_shown = True
                        if not self._think_open and not self._think_user_closed:
                            self._toggle_thinking()   # auto-open once
                    self._think_active = True
                    self.thinkingChunk.emit(text)
                    continue
                if self._think_active:
                    # the reply text has started: the reasoning pass is over
                    self._think_active = False
                    self.thinkingEnd.emit()
                for ev, val in self._filter_stream(text):
                    # ordered playback queue: text reveals at the configured
                    # speed and [SHOW:] markers fire when their turn comes
                    self._play_events.append((ev, val))
                    if ev == "t":
                        self._streamed = True
                self._play_wake()
                continue
            if kind == "img":
                _, pil, caption, gen = item
                self._img_pending -= 1
                if gen != self._img_gen:
                    continue        # the stage moved on while it decoded
                self._cur_pil = pil     # full-res ORIGINAL for view + Expand
                self.stageImage.emit(pil, caption)
                continue
            if kind == "imgerr":
                _, msg, gen = item
                self._img_pending -= 1
                if gen != self._img_gen:
                    continue
                self.append("error", msg)
                self.stageImage.emit(None, "")
                continue
            if kind == "note":
                self.append("system", item[1])
                continue
            if self._play_events or self._play_reveal > 0.5:
                # hold the end-of-reply bookkeeping until the paced playback
                # has revealed everything, so chat entries stay in order
                self._pending_final = item
                self._play_wake()
                continue
            self._finalize_reply(item)
        # nothing left to deliver: back to sleep until the next _qput wakes us
        if self._q.empty():
            self._poll_timer.stop()

    def _finalize_reply(self, item):
        """End-of-reply bookkeeping: history, markers, busy flags. Deferred
        by _poll while paced playback still has text to reveal."""
        kind = item[0]
        _, payload, mode, hist_msg = item
        stopped = self._cancel.is_set()
        if mode == "watch_act":
            self._watch_asking = False
        if kind == "err":
            self.append("error", f"[backend error] {payload}")
            if stopped:
                self.append("system", "(Generation stopped.)")
        else:
            cleaned, ids = parse_markers(payload)
            if mode == "watch_act":
                # the ask's reply IS the player's move: hold it for the next
                # beat, which submits it as the real user turn
                if cleaned:
                    self._watch_last_action = cleaned
            elif mode == "reply":
                if cleaned or self._streamed:
                    self.history.append({"role": "assistant",
                                         "content": cleaned})
                if not self._streamed:
                    self.append("dm", cleaned)
            else:
                if (not self.config.get("keep_images_in_context", True)
                        and isinstance(hist_msg["content"], list)):
                    hist_msg = {"role": "user",
                                "content": self._briefing_text()}
                self.history.append(hist_msg)   # images stay in context
                self.history.append({"role": "assistant", "content": cleaned})
                if not self._streamed:
                    prefix = "\U0001F4DA " if mode == "synth" else "\U0001F3AD "
                    self.append("dm", prefix + cleaned)
                if mode == "synth":
                    self._apply_synth_labels(cleaned)
            if self._streamed and not self._row_started:
                # markers-only reply: still one (empty) deletable entry
                self._entries.append(["dm", self._stream_start, None])
                self.streamRow.emit(self._stream_start)
            if stopped:
                self.append("system", "(Generation stopped.)")
            for img_id in ids:
                self._show_marker_image(img_id)
        if self._think_active:
            # a reply that ended without ever showing text (stopped, error):
            # the stage's thinking pill must not stay on screen
            self._think_active = False
            self.thinkingEnd.emit()
        self.streamEnd.emit()
        self._busy = False
        self._streamed = False
        self._row_started = False
        self._stream_start = None
        self.busyChanged.emit(False)
        self._update_status()      # the context budget moved: repaint the bar
        # watch mode: keep the story rolling on its own
        if (self._watch_mode and kind != "err" and not stopped
                and not (self._watch_max
                         and self._watch_turns_done >= self._watch_max)):
            self._watch_schedule()

    # -- paced playback ----------------------------------------------------------
    def _play_wake(self):
        """Make sure the playback ticker is running. It is stopped whenever
        the queue drains, so an idle window costs no wakeups; starting it
        also re-bases the clock so a stopped/paused gap is not revealed as
        one giant burst."""
        if not self._play_timer.isActive():
            self._play_last = time.monotonic()
            self._play_timer.start(30)

    def _play_tick(self):
        """Reveals buffered stream text at the configured speed; a paused
        playback freezes here until the user clicks the output again."""
        now = time.monotonic()
        dt = now - self._play_last
        self._play_last = now
        if not self._play_paused and self._play_events:
            self._play_reveal += self._play_speed * dt
            self._drain_play()
        elif not self._play_events and self._pending_final is not None:
            item, self._pending_final = self._pending_final, None
            self._finalize_reply(item)
        if not self._play_events and self._pending_final is None:
            self._play_timer.stop()   # nothing left to reveal: back to sleep

    def _drain_play(self):
        """Spend the character budget on the queued events, in order."""
        while self._play_events and self._play_reveal > 0.0:
            ev, val = self._play_events[0]
            if ev == "i":
                self._play_events.pop(0)
                self._show_marker_image(val)
                continue
            take = min(len(val), int(self._play_reveal))
            if take <= 0:
                break
            piece, rest = val[:take], val[take:]
            if not self._row_started and self._stream_start is not None:
                # the first revealed text starts the streamed dm row
                self._entries.append(["dm", self._stream_start, None])
                self.streamRow.emit(self._stream_start)
                self._row_started = True
            self.playbackChunk.emit(piece)
            self._play_reveal -= take
            if rest:
                self._play_events[0] = ("t", rest)
            else:
                self._play_events.pop(0)

    def _toggle_play(self):
        """Pause / resume the generation-output playback. Clicking the chat
        output or the stage does the same: pause until you click. A resume
        after a "text full" pause starts a fresh floating page."""
        self._play_last = time.monotonic()
        if self._play_paused:
            self._play_paused = False
            if self._fs_limit_pause:
                self._fs_limit_pause = False
                self.fsNewPage.emit()
            self.playPaused.emit(False)
            self._update_status()
        else:
            self._request_pause("user")

    def _request_pause(self, reason):
        if self._play_paused:
            return
        self._play_paused = True
        if reason == "limit":
            self._fs_limit_pause = True
        self.playPaused.emit(True)
        self._update_status()

    # -- playback speed ----------------------------------------------------------
    def set_speed(self, value):
        self._play_speed = max(1.0, float(value))

    def save_speed(self):
        """Persist the playback speed to config.json."""
        try:
            cfg = paths.load_json(paths.CONFIG_PATH, {})
            cfg["stream_speed"] = self._play_speed
            with open(paths.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    # -- watch mode (autoplay) ----------------------------------------------------
    def toggle_watch(self):
        self.set_watch(not self._watch_mode)

    def set_watch(self, on):
        """Turn watch mode on/off. ON: the model writes the player's actions
        too and the engine auto-continues after every finished reply.
        (Identical contract to the tkinter original - selftest exercises it.)
        """
        on = bool(on)
        if on == self._watch_mode:
            return
        self._watch_mode = on
        if on:
            self.watch_btn.configure(text="\u23f9 Watching",
                                     style="Primary.TButton")
            self._watch_turns_done = 0
            self._watch_phase = "ask"
            self._watch_last_action = ""
            self.append("system",
                               "Watch mode ON - the model now plays EVERY "
                               "role: it writes the player character's moves "
                               "(they appear as blue user bubbles), then the "
                               "scene and the cast's responses, "
                               "auto-continuing beat after beat. Your own "
                               "message still works any time; Stop ends "
                               "watch mode.")
            if self._busy:
                # a reply is streaming: its finalization schedules the beat
                self._watch_cancel()
            elif self.history:
                self._watch_schedule()      # resume an ongoing story
            else:
                self.start_session()        # opening beat, then autoplay
        else:
            self.watch_btn.configure(text="\u25b6 Watch", style="TButton")
            self._watch_cancel()
            self.append("system", "Watch mode off - back to your "
                                          "input.")
        self._update_status()

    def _watch_schedule(self, delay=None):
        """Queue the next autoplay beat (replaces any pending one)."""
        self._watch_cancel()
        secs = self._watch_delay if delay is None else delay
        self._watch_job = self.root.after(int(secs * 1000), self._watch_tick)

    def _watch_cancel(self):
        if self._watch_job is not None:
            try:
                self.root.after_cancel(self._watch_job)
            except Exception:
                pass
            self._watch_job = None

    def _watch_tick(self):
        """The autoplay beat. Two phases, strictly alternating:
        1. ASK  - the model writes ONLY the player character's next move;
        2. ACT  - that move is submitted as a real user turn and the model
                  plays the world's response.
        """
        self._watch_job = None
        if not self._watch_mode or self._busy:
            return
        self._watch_turns_done += 1
        if self._watch_max and self._watch_turns_done > self._watch_max:
            self.set_watch(False)
            return
        if self._watch_phase == "act" and self._watch_last_action:
            self._watch_phase = "ask"
            self._submit_text(self._watch_last_action)
        else:
            self._watch_phase = "act"
            self._watch_ask()

    def _watch_ask(self):
        """Request the player character's next move. The ask itself never
        reaches the chat (its tokens are swallowed in _poll); the reply is
        turned into a user bubble by _finalize_reply's watch_act branch."""
        self._watch_asking = True
        self._turn_shown = set()
        self._busy = True
        self.busyChanged.emit(True)
        self._cancel.clear()
        self._sbuf = ""
        self._stream_start = None       # nothing streams into the chat here
        self._row_started = False
        msgs = [{"role": "system", "content": self._system_prompt()},
                *self.history,
                {"role": "user", "content": WATCH_ASK_PLAYER}]
        threading.Thread(target=self._fetch, args=(msgs, "watch_act"),
                         daemon=True).start()

    # -- synthesis write-back (the catalog guard) ---------------------------------
    def _apply_synth_labels(self, text):
        """Turn the model's synthesis reply into catalog.json updates.
        Guard: snapshot the catalog before the merge and restore any entry
        the model rewrote (id, kind, description or tags); only brand-new
        pictures are taken as the model labeled them."""
        labels = parse_label_lines(text)
        if not labels:
            self.append("system", "(Synthesis reply contained no "
                                  "LABEL lines - catalog left unchanged.)")
            return
        before = {k: dict(v) for k, v in self.images.items()}
        new_images, _applied = apply_labels(self.images, labels, self.scene)
        new_images, restored = guard_rewrites(before, new_images)
        try:
            # persistent rollback copy: the card exactly as it stood before
            cat_path = os.path.join(scene_dir(self.scene), "catalog.json")
            if os.path.exists(cat_path):
                save_catalog(list(before.values()), self.scene,
                             path=cat_path + ".bak")
            save_catalog(list(new_images.values()), self.scene)
        except OSError as e:
            self.append("error", f"Could not save catalog: {e}")
            return
        self.images = new_images
        self._pack_ver += 1         # catalog changed: the prompt cache is stale
        self._refresh_gallery()
        before_files = {os.path.normcase(os.path.basename(v.get("file", "")))
                        for v in before.values()}
        added = [i for i, e in new_images.items()
                 if os.path.normcase(os.path.basename(e.get("file", "")))
                 not in before_files]
        if added:
            self.append("system", "Catalog updated from model labels: "
                                  f"{', '.join(added)} (new). New pictures "
                                  "are in the gallery and the system prompt "
                                  "from now on.")
        if restored:
            diffs = []
            for old_id, old, model in restored:
                ch = []
                if model.get("id", old_id) != old_id:
                    ch.append(f"renamed to '{model.get('id')}'")
                if model.get("kind") != old.get("kind", "place"):
                    ch.append(f"kind {old.get('kind', 'place')} -> "
                              f"{model.get('kind')}")
                if ((model.get("description") or "")
                        != (old.get("description") or "")):
                    ch.append("description rewritten")
                if (list(model.get("tags") or [])
                        != list(old.get("tags") or [])):
                    ch.append("tags changed")
                diffs.append(f"{old_id} ({', '.join(ch) or 'rewritten'})")
            self.append("system", "Guard: the model rewrote the "
                                  "curated card - the card's own text was "
                                  "restored for " + ", ".join(diffs)
                                  + ". Adjust in Card Maker if you agree "
                                  "with the model.")
        if not added and not restored:
            self.append("system", "Synthesis: the card was already "
                                  "complete and the model changed no entries "
                                  "- the pictures are in its context from "
                                  "now on.")


def load_catalog_safe(scene=None):
    """load_catalog that never explodes on a broken pack (engine helper:
    catalog.load_catalog already tolerates missing files; this only guards
    the import-time path)."""
    from stage.catalog import load_catalog
    return load_catalog(scene)
