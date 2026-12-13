#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Roleplay Stage
==============
An LLM roleplay client that displays scene images when appropriate.

How it works
------------
* Scenes live in packs: `scenes/<scene_name>/` holds that scene's images,
  its own `catalog.json` (id + description + tags) and `scene.txt` (the
  scene instruction - distinct from the character instructions in
  `characters/`). The Scene dropdown in the app switches packs.
* During synthesis the model LABELS every picture it sees - including files
  without a catalog entry yet - and the app writes those labels back into
  the pack's `catalog.json`, so new pictures join the gallery
  automatically.
* The catalog is injected into the LLM's system prompt.
* When the LLM decides the current scene matches an image, it outputs a
  marker line like:

      [SHOW: castle]

  on the FIRST line of its reply, so the picture appears at the beginning
  of the scene, before the narration.

* This app strips the marker from the chat text and raises the image in the
  side panel the moment the marker completes (mid-stream). You can also
  click gallery buttons to browse manually.
* Optional: set "auto_keyword_images": true in config.json to also trigger
  an image automatically when the *player's* message contains a catalog tag.

Backends
--------
* "demo"               -> offline scripted backend (no API key needed).
* "openai_compatible"  -> OpenAI, OpenRouter, Ollama, LM Studio,
                          llama.cpp server, etc. Configure in config.json.

Run:      python roleplay_stage.py
"""

import json
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import tkinter as tk
from tkinter import ttk, messagebox

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCENES_DIR = os.path.join(BASE_DIR, "scenes")
CHAR_DIR = os.path.join(BASE_DIR, "characters")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def scene_dirs():
    """Sorted names of the scene packs: the subfolders of scenes/."""
    try:
        return sorted(n for n in os.listdir(SCENES_DIR)
                      if os.path.isdir(os.path.join(SCENES_DIR, n)))
    except OSError:
        return []


def resolve_scene(scene=None):
    """The given scene pack name, or the first pack (alphabetical) if None."""
    if scene:
        return str(scene)
    dirs = scene_dirs()
    return dirs[0] if dirs else ""


def scene_dir(scene=None):
    """Absolute path of a scene pack folder: scenes/<scene>/."""
    return os.path.join(SCENES_DIR, resolve_scene(scene))


def load_scene_instruction(scene=None):
    """Read scenes/<scene>/scene.txt ('' when missing or unreadable).

    The scene instruction describes the scene pack (setting, mood, NPCs,
    rules); it is distinct from the character/LLM instructions in
    characters/ and is injected into every request alongside them.
    """
    try:
        with open(os.path.join(scene_dir(scene), "scene.txt"),
                  "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""

IMAGE_MARKER_RE = re.compile(r"\[SHOW:\s*([A-Za-z0-9_\-]+)\s*\]", re.IGNORECASE)

BRIEFING_INTRO = (
    "You are about to receive the SCENE GALLERY: every image the app can show, "
    "attached below as actual pictures (not just labels). Study each one "
    "carefully - note its look, mood, setting and lighting. Keep these images "
    "in your context for the whole session. When your narration matches one of "
    "them, output the marker line [SHOW: id] exactly as specified in the stage "
    "rules."
)
BRIEFING_END = (
    "That completes the gallery. Now begin the roleplay with an opening scene; "
    "add a [SHOW: id] marker only if the opening visually matches a gallery "
    "image."
)
SYNTH_END = (
    "Study everything above and hold it in your context for the whole "
    "session. FIRST, build the catalog: for EVERY image above - labeled and "
    "UNLABELED alike - reply with exactly one label line in this format:\n"
    "\n"
    "    LABEL: <file or id> | id: <id> | description: <one line describing "
    "what you actually see> | tags: <comma, separated, tags>\n"
    "\n"
    "Keep an existing id when it still fits; give each UNLABELED image a new "
    "short lowercase id based on what the picture shows. Descriptions must "
    "come from the picture itself, never copied from the supplied text. "
    "THEN reply with one short line acknowledging the scene card (if one was "
    "given), then stop and wait - do not narrate the story yet."
)


def content_text(msg):
    """Extract plain text from a message whose content may be a part list."""
    c = msg.get("content", "")
    if isinstance(c, str):
        return c
    return " ".join(p.get("text", "") for p in c if isinstance(p, dict))


def image_data_url(path, max_side=512):
    """Return an image file as a data URL for vision input.

    With Pillow available the image is downscaled and re-encoded as JPEG
    (smaller, faster for the vision encoder). Without Pillow the original
    bytes are sent as-is (PNG/JPEG/GIF), so the app still works.
    """
    import base64
    with open(path, "rb") as f:
        raw = f.read()
    try:
        import io
        from PIL import Image
        img = Image.open(path).convert("RGB")
        img.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except ImportError:
        if raw[:4] == b"\x89PNG":
            mime = "image/png"
        elif raw[:2] == b"\xff\xd8":
            mime = "image/jpeg"
        elif raw[:3] == b"GIF":
            mime = "image/gif"
        else:
            mime = "application/octet-stream"
        return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _looks_like_image_error(e):
    s = str(e).lower()
    return any(k in s for k in ("image", "vision", "multimodal", "base64", "400"))
# matches a partial/incomplete "[SHOW: ..." fragment held back while streaming
MARKER_PART_RE = re.compile(r"^\[S(\s*HO(\s*W(\s*:(\s*[A-Za-z0-9_\-]*)?)?)?)?$",
                            re.IGNORECASE)

DEFAULT_CONFIG = {
    "backend": "demo",
    "character": "narrator_dm.txt",
    "auto_keyword_images": False,
    "send_images_in_context": True,   # attach real images to the briefing
    "keep_images_in_context": True,   # keep them in history for every turn
    "image_max_side": 512,            # downscale limit for sent images
    "openai_compatible": {
        "base_url": "http://127.0.0.1:8888/v1",    # Unsloth Studio default
        "api_key": "sk-unsloth-YOUR_KEY",
        "model": "qwen4_abliterated:UD-IQ4_XS",
        "temperature": 1.0,
        "top_p": 0.95,
        "presence_penalty": 0,
        "top_k": 20,
        "min_p": 0,
        "repetition_penalty": 1,
        "max_tokens": 700,
    },
}


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    file_cfg = load_json(CONFIG_PATH, {})
    for k, v in file_cfg.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def load_catalog(scene=None, path=None):
    """Return {id: entry} for all images that actually exist on disk.

    scene selects the scene pack scenes/<scene>/ (default: the first pack).
    path points at a catalog file directly; image files are then resolved
    relative to that catalog's folder.
    """
    if path:
        cat = load_json(path, {"images": []})
        cdir = os.path.dirname(os.path.abspath(path))
    else:
        cdir = scene_dir(scene)
        cat = load_json(os.path.join(cdir, "catalog.json"), {"images": []})
    images = {}
    for entry in cat.get("images", []):
        if "id" not in entry:
            continue
        entry = dict(entry)
        fpath = entry.get("file", "")
        if not os.path.isabs(fpath):
            fpath = os.path.normpath(os.path.join(cdir, fpath))
        entry["file"] = fpath
        if os.path.exists(fpath):
            images[str(entry["id"]).lower()] = entry
    return images


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def normalize_id(s):
    """Turn arbitrary text into a safe catalog id (lowercase, _ - only)."""
    s = re.sub(r"[^a-z0-9_\-]+", "_", str(s or "").strip().lower()).strip("_-")
    return s or ""


def scan_unlabeled_images(catalog, scene=None):
    """Image files inside scenes/<scene>/ that have no catalog entry yet."""
    sdir = scene_dir(scene)
    known = {os.path.normcase(os.path.basename(e.get("file", "")))
             for e in catalog.values()}
    out = []
    try:
        names = sorted(os.listdir(sdir))
    except OSError:
        return out
    for name in names:
        if not name.lower().endswith(IMAGE_EXTS):
            continue
        full = os.path.join(sdir, name)
        if os.path.isfile(full) and os.path.normcase(name) not in known:
            out.append(full)
    return out


LABEL_LINE_RE = re.compile(
    r"^\s*(?:[-*\u2022]\s*)?(?:\[[^\]\n]*\]\s*)?label\s*[:\-]\s*(.+)$",
    re.IGNORECASE | re.MULTILINE)


def _split_label_body(body):
    return [p.strip() for p in re.split(r"\s*\|\s*|\s*->\s*", body.strip()) if p.strip()]


def parse_label_lines(text):
    """Parse the model's synthesis reply into label records.

    Understands the instructed line protocol

        LABEL: <file or id> | id: <id> | description: <...> | tags: <a, b>

    and, as a fallback, a fenced ```json block holding a list of such
    records. Returns a list of {file, id, description, tags} dicts.
    """
    text = text or ""
    recs = []

    def add(ref, rec_id, desc, tags):
        rec_id = normalize_id(rec_id)
        desc = (desc or "").strip()
        if not ref and not rec_id:
            return
        recs.append({"file": (ref or "").strip(), "id": rec_id,
                     "description": desc, "tags": tags})

    for m in LABEL_LINE_RE.finditer(text):
        parts = _split_label_body(m.group(1))
        if not parts:
            continue
        ref = parts[0].strip("\"'` ")
        rec_id, desc, tags = "", "", []
        for p in parts[1:]:
            kv = re.match(r"^\s*([A-Za-z][A-Za-z_ ]*)\s*[:=]\s*(.*)$", p)
            if not kv:
                continue
            key = kv.group(1).strip().lower().replace(" ", "_")
            val = kv.group(2).strip().strip("\"'`")
            if key == "id":
                rec_id = val
            elif key in ("description", "desc"):
                desc = val
            elif key == "tags":
                tags = [t.strip().strip("\"'`")
                        for t in re.split(r"[,;/]", val) if t.strip()]
        add(ref, rec_id, desc, tags)

    if not recs:  # JSON fallback
        for block in re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            if isinstance(data, dict):
                data = data.get("images") or data.get("labels") or []
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, dict):
                    continue
                ref = str(item.get("file") or item.get("filename")
                          or item.get("image") or "").strip()
                rid = str(item.get("id") or "").strip()
                desc = str(item.get("description") or item.get("desc") or "")
                tags = item.get("tags") or []
                if isinstance(tags, str):
                    tags = re.split(r"[,;/]", tags)
                add(ref, rid, desc,
                    [str(t).strip() for t in tags if str(t).strip()])
    return recs


def apply_labels(catalog, labels, scene=None):
    """Merge parsed label records into a {id: entry} catalog.

    - a label whose file (or id) matches an existing entry updates it;
      a different id renames that entry.
    - a label for an unknown file/id adds a new entry.
    Returns (new_catalog, [(id, is_new), ...]).
    """
    sdir = scene_dir(scene)
    by_file, by_id = {}, {}
    for img_id, e in catalog.items():
        by_file[os.path.normcase(os.path.basename(e.get("file", "")))] = img_id
        by_id[img_id] = e
    new = {k: dict(v) for k, v in catalog.items()}
    applied = []
    for rec in labels:
        ref = (rec.get("file") or "").strip()
        ref_base = os.path.normcase(os.path.basename(ref)) if ref else ""
        rec_id = rec.get("id") or ""
        old_id = by_file.get(ref_base) if ref_base else None
        if old_id is None and ref:
            for cand in (ref, normalize_id(ref)):
                if cand and cand in by_id:
                    old_id = cand          # id key, not the entry dict
                    break
        if old_id is None and rec_id and rec_id in by_id:
            old_id = rec_id
        entry = new.get(old_id) if old_id else None
        if entry is not None:
            file_path = entry["file"]
        elif ref:
            cand = os.path.join(sdir, ref)
            file_path = cand if os.path.exists(cand) else os.path.join(
                sdir, os.path.basename(ref))
        else:
            file_path = ""
        if not file_path:
            continue
        new_id = rec_id or old_id or normalize_id(
            os.path.splitext(os.path.basename(ref))[0])
        if not new_id:
            continue
        if new_id in new and os.path.normcase(new[new_id].get("file", "")) != \
                os.path.normcase(file_path):
            # id already belongs to another picture: derive from filename
            new_id = normalize_id(os.path.splitext(os.path.basename(ref))[0]) \
                or (new_id + "_alt")
        desc = rec.get("description", "").strip() or (
            entry.get("description", "") if entry else "")
        tags = rec.get("tags") or (list(entry.get("tags", [])) if entry else [])
        if old_id and old_id in new and old_id != new_id:
            del new[old_id]                      # rename
        new[new_id] = {"id": new_id, "file": file_path,
                       "description": desc, "tags": tags}
        applied.append((new_id, old_id is None))
        by_file[os.path.normcase(os.path.basename(file_path))] = new_id
        by_id[new_id] = new[new_id]
        if old_id and old_id != new_id:
            by_id.pop(old_id, None)
    return new, applied


def save_catalog(entries, scene=None, path=None):
    """Write [{id, file, description, tags}, ...] to the pack's catalog.json."""
    path = path or os.path.join(scene_dir(scene), "catalog.json")
    cat = {"images": []}
    for e in entries:
        cat["images"].append({
            "id": e["id"],
            "file": os.path.basename(e["file"]),
            "description": e.get("description", ""),
            "tags": list(e.get("tags", [])),
        })
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cat, f, indent=2, ensure_ascii=False)
        f.write("\n")


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------

class DemoBackend:
    """Offline scripted backend so everything can be tried without an API."""

    scene = None        # scene pack for demo synthesis (None = first pack)

    GREETING = (
        "[SHOW: tavern]\n"
        "Rain hammers the rooftops of Harrowgate as you push open the door of "
        "the Ember Tavern. Candlelight, laughter and the smell of stew wash "
        "over you.\n\n"
        "The barkeep looks up. \"Well met, stranger. Pull up a chair - it looks "
        "like a long night outside.\""
    )

    SCENES = [
        (("tavern", "inn", "bar", "drink", "sit", "ember"),
         "[SHOW: tavern]\n"
         "You settle onto a worn stool at the bar. The barkeep slides you a mug "
         "of something amber and warm. Around you, sailors argue about storms "
         "and something 'big' seen over the northern mountains.\n\n"
         "\"Heads up, friend,\" the barkeep mutters. \"Trouble rides north this way.\""),
        (("forest", "woods", "trees", "trail"),
         "[SHOW: forest]\n"
         "You leave the lantern-light behind and the old forest swallows you. "
         "Branches claw at your cloak; every owl-shot sounds like a warning. "
         "Somewhere ahead, a path forks toward the northern mountains."),
        (("castle", "throne", "king", "keep", "fortress"),
         "[SHOW: castle]\n"
         "The castle of Harrowgate rises above you, banners snapping in the "
         "wind. The gate guards lower their spears but do not smile. Inside, "
         "torchlight glints off a throne that has waited a very long time."),
        (("storm", "rain", "thunder", "lightning", "sea"),
         "[SHOW: storm]\n"
         "The sky splits open. Thunder rolls across the hills like a drum, and "
         "rain comes down in gray sheets. Whatever is coming, it is riding this "
         "storm."),
        (("dragon", "wyrm", "fire", "fight", "battle", "monster", "attack"),
         "[SHOW: dragon]\n"
         "The ground trembles. Wings the size of sails blot out what little "
         "light remains, and a shadow falls across you - scales like banked "
         "coals, eyes like furnace doors. The dragon has found you."),
    ]

    SYNTH_DEMO_LABELS = {
        "images.jpg": ("castle_day",
                       "Stone castle on a rocky hill under an overcast daylight sky."),
        "images (1).jpg": ("castle_night",
                           "Castle at night in blue moonlight, lit windows above a viaduct bridge."),
        "images (2).jpg": ("students_arrive",
                           "Robed students climbing stone steps toward the castle on a cloudy day."),
        "images (3).jpg": ("great_hall",
                           "Great hall with long dining tables under floating candles and gothic arches."),
        "images (4).jpg": ("stair_hall",
                           "Stair hall with a carved wooden vaulted ceiling and a lit chandelier."),
        "images (5).jpg": ("portrait_office",
                           "Hall of moving portraits and display cases around a raised dais."),
    }

    def _synth_reply(self):
        """Scripted synthesis answer: one LABEL line per gallery image."""
        cat = load_catalog(self.scene)
        lines = []
        for img_id in sorted(cat):
            e = cat[img_id]
            lines.append(f"LABEL: {os.path.basename(e['file'])} | id: {img_id} | "
                         f"description: {e.get('description', '')} | "
                         f"tags: {', '.join(e.get('tags', []))}")
        for path in scan_unlabeled_images(cat, self.scene):
            name = os.path.basename(path)
            rid, desc = self.SYNTH_DEMO_LABELS.get(
                name,
                (normalize_id(os.path.splitext(name)[0]) or "scene_pic",
                 f"Scene picture '{name}' from the gallery."))
            lines.append(f"LABEL: {name} | id: {rid} | description: {desc} | "
                         f"tags: {rid.replace('_', ', ')}")
        lines.append("Scene card acknowledged; the gallery is learned.")
        return "\n".join(lines)

    def respond(self, messages, on_token=None):
        last = content_text(messages[-1]).lower() if messages else ""
        if "(begin the scene.)" in last:
            text = self.GREETING
        elif "build the catalog" in last or "scene gallery" in last:
            text = self._synth_reply()
        else:
            text = None
            for keywords, reply in self.SCENES:
                if any(k in last for k in keywords):
                    text = reply
                    break
            if text is None:
                text = (
                "The barkeep raises an eyebrow and waits.\n\n"
                "(This is DEMO mode - no LLM connected. Try typing things like: "
                "\"visit the tavern\", \"walk into the forest\", \"go to the castle\", "
                "\"wait for the storm\", or \"attack the dragon\". To use a real LLM, "
                "edit config.json.)"
                )
        if on_token:  # simulate streaming (incl. a fake thinking pass)
            think = "(Scanning the scene... the barkeep knows more than he lets on.)"
            for i in range(0, len(think), 24):
                on_token("reasoning", think[i:i + 24])
                time.sleep(0.02)
            for i in range(0, len(text), 24):
                on_token("content", text[i:i + 24])
                time.sleep(0.02)
        return text


class OpenAICompatibleBackend:
    """Works with any /chat/completions API: Ollama, OpenAI, OpenRouter,
    LM Studio, llama.cpp server, vLLM, ..."""

    def __init__(self, cfg):
        self.cfg = cfg.get("openai_compatible", {})

    def respond(self, messages, on_token=None):
        """Streaming chat completion. Calls on_token(chunk) per delta."""
        url = self.cfg.get("base_url", "http://localhost:11434/v1").rstrip("/") + "/chat/completions"
        payload = {
            "model": self.cfg.get("model", "llama3.1"),
            "messages": messages,
            "temperature": self.cfg.get("temperature", 0.9),
            "stream": True,
        }
        # Optional OpenAI/llama.cpp-style sampling params (passed through if set).
        for key in ("top_p", "presence_penalty", "frequency_penalty",
                    "top_k", "min_p", "repetition_penalty", "stop"):
            if self.cfg.get(key) is not None:
                payload[key] = self.cfg[key]
        if self.cfg.get("max_tokens"):
            payload["max_tokens"] = self.cfg["max_tokens"]
        headers = {"Content-Type": "application/json"}
        if self.cfg.get("api_key"):
            headers["Authorization"] = "Bearer " + str(self.cfg["api_key"])
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            full = ""
            with urllib.request.urlopen(req, timeout=300) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue          # skips SSE comments like ": admission-wait"
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    choices = obj.get("choices") or []
                    delta = (choices[0].get("delta") or {}) if choices else {}
                    chunk = delta.get("content") or ""
                    if chunk:
                        full += chunk
                        if on_token:
                            on_token("content", chunk)
                    think = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if think and on_token:
                        on_token("reasoning", think)
            if not full:  # server returned nothing via stream -> plain call fallback
                payload.pop("stream", None)
                req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                             headers=headers)
                with urllib.request.urlopen(req, timeout=300) as resp:
                    full = json.load(resp)["choices"][0]["message"]["content"]
            return full
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"API error {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")


# --------------------------------------------------------------------------
# Prompt building & marker parsing
# --------------------------------------------------------------------------

def build_system_prompt(images, character_text):
    parts = [
        character_text.strip(),
        "",
        "=== SCENE IMAGE STAGE ===",
        "A picture gallery is displayed next to the chat. Each available image "
        "has an id.",
        "Whenever the current scene genuinely matches an image, output a marker "
        "line exactly like this, on its own line:",
        "",
        "    [SHOW: id]",
        "",
        "Rules:",
        "- Output at most ONE marker per reply, on its own line as the FIRST "
        "line of the reply, so the picture appears before the narration.",
        "- Only use an image when the scene matches its description; do not "
        "spam images every turn.",
        "- Never talk about the marker itself; just place it on its own line.",
        "- Begin the roleplay with an opening scene on your first reply.",
        "",
        "Available images:",
    ]
    for img_id in sorted(images):
        entry = images[img_id]
        parts.append(f"- {img_id}: {entry.get('description', '')}")
    return "\n".join(parts)


def parse_markers(text):
    """Return (cleaned_text, [ids]) from an LLM reply."""
    ids = [m.group(1).lower() for m in IMAGE_MARKER_RE.finditer(text)]
    cleaned = IMAGE_MARKER_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, ids


def load_character(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "You are a helpful roleplay narrator."


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class RoleplayApp:

    def __init__(self, root, config):
        self.root = root
        self.config = config
        # scene packs: prefer config["scene"], else the first pack
        self.scene_files = scene_dirs()
        preferred = str(config.get("scene", "") or "")
        self.scene = preferred if preferred in self.scene_files else \
            (self.scene_files[0] if self.scene_files else "")
        self.scene_note = load_scene_instruction(self.scene)
        self.images = load_catalog(self.scene)
        if config.get("backend") == "demo":
            self.backend = DemoBackend()
            self.backend.scene = self.scene
            backend_label = "demo (offline)"
        else:
            self.backend = OpenAICompatibleBackend(config)
            backend_label = (f"{config['openai_compatible'].get('model')} @ "
                             f"{config['openai_compatible'].get('base_url')}")
        self._backend_label = backend_label
        self.history = []
        self._photo = None
        self._busy = False
        self._turn_shown = set()   # image ids already raised this reply

        self.char_files = sorted(f for f in os.listdir(CHAR_DIR)
                                 if f.endswith(".txt")) if os.path.isdir(CHAR_DIR) else []
        self.char_var = tk.StringVar(
            value=config.get("character", "") if config.get("character") in self.char_files
            else (self.char_files[0] if self.char_files else ""))

        self._q = queue.Queue()
        self._sbuf = ""        # held-back partial marker while streaming
        self._streamed = False  # did the current reply stream into the chat?
        self._think_shown = False
        self._think_open = False
        self._think_user_closed = False
        self._build_ui(backend_label)
        self.root.after(100, self._poll)
        self.append("system", "Session not started. Press Start to begin a "
                              "scene, Synthesize to teach the gallery, "
                              "Clear to wipe everything.")
        try:
            from PIL import Image, ImageTk  # noqa: F401
        except Exception:
            self.append("system", "Pillow is not available: JPEG/WebP images "
                                  "cannot be displayed or downscaled "
                                  "(PNG/GIF still work). Fix with: "
                                  "pip install pillow")

    # -- UI construction ----------------------------------------------------
    def _build_ui(self, backend_label):
        self.root.title("Roleplay Stage")
        self.root.geometry("1060x640")
        self.root.minsize(860, 520)

        top = ttk.Frame(self.root, padding=(8, 6))
        top.pack(fill="x")
        ttk.Label(top, text="Scene:").pack(side="left")
        self.scene_var = tk.StringVar(value=self.scene)
        sc = ttk.Combobox(top, textvariable=self.scene_var,
                          values=self.scene_files, state="readonly", width=18)
        sc.pack(side="left", padx=(6, 4))
        sc.bind("<<ComboboxSelected>>", self.on_scene_selected)
        self.scene_combo = sc
        ttk.Button(top, text="\u21bb", width=3,
                   command=self.refresh_scenes).pack(side="left", padx=(0, 12))
        ttk.Label(top, text="Character:").pack(side="left")
        self._char_name = self.char_var.get()
        self.char_var.trace_add(
            "write", lambda *a: setattr(self, "_char_name", self.char_var.get()))
        cb = ttk.Combobox(top, textvariable=self.char_var, values=self.char_files,
                          state="readonly", width=28)
        cb.pack(side="left", padx=(6, 14))
        self.char_combo = cb   # kept so new saves can refresh the dropdown
        ttk.Button(top, text="Instructions", width=11,
                   command=self.edit_instructions).pack(side="left", padx=3)
        ttk.Button(top, text="Scene card", width=11,
                   command=self.edit_scene_card).pack(side="left", padx=3)
        ttk.Button(top, text="Synthesize", width=11,
                   command=self.synthesize).pack(side="left", padx=3)
        ttk.Button(top, text="Start", width=8,
                   command=self.start_session).pack(side="left", padx=3)
        ttk.Button(top, text="Clear", width=8,
                   command=self.clear_session).pack(side="left", padx=3)
        self.status = ttk.Label(top, text="")
        self.status.pack(side="right")
        self._update_status()

        body = ttk.Panedwindow(self.root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # ---- left: chat ----
        chat_frame = ttk.Frame(body)
        body.add(chat_frame, weight=4)

        head_row = ttk.Frame(chat_frame)
        head_row.pack(fill="x", pady=(0, 2))
        ttk.Label(head_row, text="MODEL REPLIES  (read-only)",
                  font=("Segoe UI", 9, "bold"), foreground="#777"
                  ).pack(side="left")
        self.think_btn = ttk.Button(head_row, text="\U0001F9E0 Thinking \u25b8", width=14,
                                    command=self._toggle_thinking)
        self.think_btn.pack(side="right")

        self.think_frame = ttk.Frame(chat_frame)
        ttk.Label(self.think_frame, text="THINKING  (collapsible)",
                  font=("Segoe UI", 8, "bold"), foreground="#667"
                  ).pack(anchor="w")
        self.think_text = tk.Text(self.think_frame, wrap="word", state="disabled",
                                  height=6, font=("Segoe UI", 9),
                                  bg="#23242b", fg="#8f9aa8", padx=8, pady=6)
        self.think_text.pack(fill="x")

        # input box first (side=bottom), then the chat body fills the rest,
        # so the thinking panel and the chat body share identical geometry.
        bottom = ttk.Frame(chat_frame)
        bottom.pack(fill="x", side="bottom", pady=(8, 0))
        ttk.Label(bottom, text="YOUR MESSAGE   (Enter = send, Shift+Enter = new line)",
                  font=("Segoe UI", 9, "bold"), foreground="#777"
                  ).pack(anchor="w", pady=(0, 2))
        row = ttk.Frame(bottom)
        row.pack(fill="x")
        self.entry = tk.Text(row, height=4, wrap="word", font=("Segoe UI", 11))
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self.send)
        self.send_btn = ttk.Button(row, text="Send", width=10, command=self.send)
        self.send_btn.pack(side="right", padx=(6, 0))

        self.chat_body = ttk.Frame(chat_frame)
        self.chat_body.pack(fill="both", expand=True)
        self.chat = tk.Text(self.chat_body, wrap="word", state="disabled",
                            font=("Segoe UI", 11), bg="#1e1f26", fg="#e8e6e3",
                            insertbackground="#e8e6e3", padx=10, pady=10)
        vsb = ttk.Scrollbar(self.chat_body, command=self.chat.yview)
        self.chat.configure(yscrollcommand=vsb.set)
        self.chat.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.chat.tag_configure("user", foreground="#8ad8ff", font=("Segoe UI", 11, "bold"))
        self.chat.tag_configure("dm", foreground="#e8e6e3")
        self.chat.tag_configure("system", foreground="#9a9a9a", font=("Segoe UI", 10, "italic"))
        self.chat.tag_configure("error", foreground="#ff8a80")
        self.entry.focus_set()

        # ---- right: image stage ----
        stage = ttk.Frame(body, padding=(10, 4))
        body.add(stage, weight=2)
        ttk.Label(stage, text="Scene image", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.image_label = tk.Label(stage, bg="#14151a", width=44, height=22,
                                    text="(images appear here\nwhen the scene matches)",
                                    fg="#777", font=("Segoe UI", 11, "italic"))
        self.image_label.pack(fill="x", pady=(4, 4))
        self.caption = ttk.Label(stage, text="No image shown.", wraplength=380,
                                 font=("Segoe UI", 9))
        self.caption.pack(anchor="w", fill="x")

        ttk.Separator(stage).pack(fill="x", pady=8)
        ttk.Label(stage, text="Gallery (click to view):", font=("Segoe UI", 9)).pack(anchor="w")
        gal = ttk.Frame(stage)
        gal.pack(anchor="w", fill="x")
        self.gallery_frame = gal
        for i, img_id in enumerate(sorted(self.images)):
            b = ttk.Button(gal, text=img_id, width=10,
                           command=lambda _id=img_id: self.show_image(self.images[_id]))
            b.grid(row=i // 3, column=i % 3, padx=2, pady=2)

        if self.scene:
            self.append("system", f"Scene '{self.scene}': loaded "
                                  f"{len(self.images)} images from "
                                  f"scenes/{self.scene}/.")
            if not self.images:
                self.append("system", "No catalog images in this scene pack - "
                                      "drop pictures into scenes/<scene>/ and "
                                      "press Synthesize.")
        else:
            self.append("system", "No scene packs found - create a folder "
                                  "under scenes/ with images, a catalog.json "
                                  "and a scene.txt.")

    # -- helpers ------------------------------------------------------------
    def append(self, who, text):
        self.chat.configure(state="normal")
        self.chat.insert("end", text, who)
        self.chat.insert("end", "\n\n")
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def show_image(self, entry):
        path = entry["file"]
        photo = None
        pil_err = ""
        try:
            from PIL import Image, ImageTk
            img = Image.open(path)
            img.thumbnail((430, 430))
            photo = ImageTk.PhotoImage(img)
        except Exception as e:
            pil_err = f"{type(e).__name__}: {e}"
            # Fallback A: decode with Pillow and re-encode as a temporary PNG
            # that Tk reads natively - works even when ImageTk itself is broken.
            try:
                from PIL import Image
                img = Image.open(path).convert("RGB")
                img.thumbnail((430, 430))
                fd, tmp = tempfile.mkstemp(prefix="rs_", suffix=".png")
                os.close(fd)
                try:
                    img.save(tmp, format="PNG")
                    photo = tk.PhotoImage(file=tmp)
                finally:
                    os.unlink(tmp)      # Tk already loaded the pixels
            except Exception:
                photo = None
        if photo is None:
            try:
                # Fallback B: Tk directly (PNG/GIF only, no Pillow needed)
                photo = tk.PhotoImage(file=path)
            except Exception as e:
                hint = (" - Pillow missing? run: pip install pillow"
                        if "No module named" in pil_err else "")
                self.append("error", f"Could not display image {path}: {e}"
                                     + (f" | Pillow said: {pil_err}"
                                        if pil_err else "") + hint)
                return
        self._photo = photo
        # height=0 clears the placeholder's fixed height, otherwise Tk squashes
        # the photo into a strip; the label then sizes to the image itself.
        self.image_label.configure(image=photo, text="", height=0)
        self.caption.config(text=entry.get("description", os.path.basename(path)))

    def _refresh_gallery(self):
        """Rebuild the gallery buttons after the catalog changed on disk."""
        for w in self.gallery_frame.winfo_children():
            w.destroy()
        for i, img_id in enumerate(sorted(self.images)):
            b = ttk.Button(self.gallery_frame, text=img_id, width=10,
                           command=lambda _id=img_id: self.show_image(self.images[_id]))
            b.grid(row=i // 3, column=i % 3, padx=2, pady=2)

    def _update_status(self):
        self.status.configure(
            text=f"Backend: {self._backend_label} | Scene: "
                 f"{self.scene or '-'} | Images: {len(self.images)}")

    def on_scene_selected(self, event=None):
        name = self.scene_var.get()
        if name and name != self.scene:
            self.set_scene(name)

    def set_scene(self, scene):
        """Switch scene packs: reload catalog + scene instruction + gallery."""
        if not scene or scene == self.scene:
            return
        if self._busy:
            self.append("system", "(Busy - wait for the current reply to "
                                  "finish before switching scenes.)")
            self.scene_var.set(self.scene)
            return
        self.scene = scene
        self.scene_var.set(scene)
        self._reload_pack()
        self._turn_shown = set()
        # reset the image stage; the conversation history stays
        self._photo = None
        self.image_label.configure(image="", height=22, fg="#777777",
                                   text="(images appear here when the scene "
                                        "matches)")
        self.caption.configure(text="(no image shown)")
        note = (" Scene instruction loaded." if self.scene_note.strip()
                else " No scene.txt in this pack.")
        self.append("system", f"Scene switched to '{scene}': "
                              f"{len(self.images)} images loaded from "
                              f"scenes/{scene}." + note)

    def _reload_pack(self):
        """(Re)load the active pack's instruction, catalog and gallery."""
        self.scene_note = load_scene_instruction(self.scene)
        self.images = load_catalog(self.scene)
        if isinstance(self.backend, DemoBackend):
            self.backend.scene = self.scene
        self._refresh_gallery()
        self._update_status()

    def refresh_scenes(self):
        """Rescan scenes/ for added or removed scene packs (the \u21bb button)."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply to "
                                  "finish before refreshing the scene list.)")
            return
        found = scene_dirs()
        self.scene_files = found
        self.scene_combo.configure(values=found)
        listing = ", ".join(found) if found else "(none found)"
        if self.scene in found:
            self.scene_var.set(self.scene)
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
            self._refresh_gallery()
            self._update_status()
            self.append("system", "Scene packs refreshed: no scene folders "
                                  "found under scenes/.")

    def _apply_synth_labels(self, text):
        """Turn the model's synthesis reply into catalog.json updates."""
        labels = parse_label_lines(text)
        if not labels:
            self.append("system", "(Synthesis reply contained no LABEL lines - "
                                  "catalog left unchanged.)")
            return
        new_images, applied = apply_labels(self.images, labels, self.scene)
        try:
            save_catalog(list(new_images.values()), self.scene)
        except OSError as e:
            self.append("error", f"Could not save catalog: {e}")
            return
        self.images = new_images
        self._refresh_gallery()
        names = ", ".join(f"{i}" + (" (new)" if added else "")
                          for i, added in applied)
        self.append("system", f"Catalog updated from model labels: {names}. "
                              "New pictures are in the gallery and the system "
                              "prompt from now on.")

    def _system_prompt(self):
        """System prompt = character + image catalog + optional scene card."""
        sp = build_system_prompt(self.images, self._character_prompt())
        note = getattr(self, "scene_note", "").strip()
        if note:
            sp += (f"\n\n=== SCENE PACK '{self.scene}' INSTRUCTION (treat as "
                   "ground truth for the ongoing scene) ===\n" + note)
        return sp

    def _character_prompt(self):
        name = self._char_name   # cached on main thread (Tk vars are not thread-safe)
        path = os.path.join(CHAR_DIR, name) if name else ""
        if path and os.path.exists(path):
            return load_character(path)
        return "You are a roleplay narrator. Narrate in second person and end turns with a hook."

    def _auto_keyword_check(self, text):
        """Optional: show an image when the player's own message hits a tag."""
        if not self.config.get("auto_keyword_images"):
            return
        low = text.lower()
        hits = [e for e in self.images.values()
                if any(t.lower() in low for t in e.get("tags", []))]
        if len(hits) == 1:
            self.show_image(hits[0])

    # -- instructions & scene card ------------------------------------------
    def edit_instructions(self):
        win = tk.Toplevel(self.root)
        win.title("Character instructions")
        win.geometry("560x460")
        win.transient(self.root)
        name_var = tk.StringVar(value=self.char_var.get().rsplit(".", 1)[0])
        frm = ttk.Frame(win, padding=8)
        frm.pack(fill="both", expand=True)
        row = ttk.Frame(frm)
        row.pack(fill="x")
        ttk.Label(row, text="Character name:").pack(side="left")
        ttk.Entry(row, textvariable=name_var).pack(side="left", padx=6, fill="x", expand=True)
        # Pin the buttons to the bottom FIRST: a tk.Text without an explicit
        # height demands ~24 lines, so a button packed after it would be
        # squeezed out of the visible window and look unsavable.
        btns = ttk.Frame(frm)
        btns.pack(fill="x", side="bottom", pady=(8, 0))
        txt = tk.Text(frm, wrap="word", font=("Segoe UI", 10), height=14)
        txt.pack(fill="both", expand=True, pady=8)
        txt.insert("1.0", self._character_prompt())

        def save():
            name = name_var.get().strip().replace(" ", "_") or "character"
            if not name.endswith(".txt"):
                name += ".txt"
            with open(os.path.join(CHAR_DIR, name), "w", encoding="utf-8") as f:
                f.write(txt.get("1.0", "end-1c"))
            if name not in self.char_files:
                self.char_files.append(name)
                self.char_files.sort()
            if hasattr(self, "char_combo"):
                self.char_combo.configure(values=self.char_files)
            self.char_var.set(name)
            self.append("system", f"Instructions saved to characters/{name} "
                                  "(applies from the next message).")
            win.destroy()

        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        ttk.Button(btns, text="Save & apply", command=save).pack(side="right")

    def edit_scene_card(self):
        if not self.scene:
            self.append("error", "No scene pack selected - create a folder "
                                 "under scenes/ first.")
            return
        win = tk.Toplevel(self.root)
        win.title(f"Scene card - {self.scene}")
        win.geometry("520x400")
        win.transient(self.root)
        frm = ttk.Frame(win, padding=8)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"Instruction for the '{self.scene}' scene pack - "
                            "saved to scenes/<scene>/scene.txt. Setting, mood, "
                            "NPCs, rules. Injected into every request next to "
                            "the character instructions.").pack(anchor="w")
        txt = tk.Text(frm, wrap="word", font=("Segoe UI", 10), height=12)
        txt.pack(fill="both", expand=True, pady=8)
        txt.insert("1.0", self.scene_note)

        def save():
            self.scene_note = txt.get("1.0", "end-1c")
            try:
                os.makedirs(scene_dir(self.scene), exist_ok=True)
                with open(os.path.join(scene_dir(self.scene), "scene.txt"),
                          "w", encoding="utf-8") as f:
                    f.write(self.scene_note)
            except OSError as e:
                self.append("error", f"Could not save scene instruction: {e}")
                return
            self.append("system",
                        f"Scene instruction saved to scenes/{self.scene}/scene.txt "
                        "(applies from the next message)."
                        if self.scene_note.strip() else
                        f"Scene instruction cleared (scenes/{self.scene}/scene.txt).")
            win.destroy()

        btns = ttk.Frame(frm)
        btns.pack(fill="x")
        ttk.Button(btns, text="Save", command=save).pack(side="right")
        ttk.Button(btns, text="Clear", command=lambda: txt.delete("1.0", "end")).pack(
            side="right", padx=6)

    # -- conversation -------------------------------------------------------
    def _wipe_state(self):
        """Clear conversation/gallery state (scene card kept)."""
        self.history = []
        self._sbuf = ""
        self._streamed = False
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        self.chat.configure(state="disabled")
        self.think_text.configure(state="normal")
        self.think_text.delete("1.0", "end")
        self.think_text.configure(state="disabled")
        self._reset_thinking()
        self._photo = None
        self.image_label.configure(
            image="", height=22, fg="#777777",
            text="(images appear here when the scene matches)")
        self.caption.configure(text="(no image shown)")

    def clear_session(self):
        """Wipe everything and stay idle until Start is pressed."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply first.)")
            return
        self._wipe_state()
        self.append("system", "Session cleared. Press Start to begin a new scene.")

    def start_session(self):
        """Begin (or restart) the session with a fresh opening scene."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply first.)")
            return
        if self.history and not messagebox.askyesno(
                "Start", "Start a new session?\nThe current conversation "
                         "will be cleared.\n\nThe scene card and gallery "
                         "stay as they are."):
            return
        self._wipe_state()
        self._reset_thinking()
        self.send_btn.configure(state="disabled")
        self._turn_shown = set()
        self._busy = True
        hist = {"role": "user", "content": "(Begin the scene.)"}
        threading.Thread(target=self._brief_thread,
                         args=(hist, False, "opening"), daemon=True).start()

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
            parts.append(f'Gallery image id="{img_id}": {e.get("description", "")}')
        for path in scan_unlabeled_images(self.images, self.scene):
            parts.append(f'Gallery image file="{os.path.basename(path)}" '
                         "(UNLABELED - assign an id and describe it).")
        parts.append(SYNTH_END)
        return "\n\n".join(parts)

    def _synth_parts(self):
        """Multimodal synthesis payload: scene card + every gallery image
        (labeled AND unlabeled files, so the model can build the catalog)."""
        parts = []
        note = getattr(self, "scene_note", "").strip()
        if note:
            parts.append({"type": "text",
                          "text": f"SCENE PACK '{self.scene}' INSTRUCTION:\n" + note})
        parts.append({"type": "text", "text": BRIEFING_INTRO})
        max_side = int(self.config.get("image_max_side", 512))
        for img_id in sorted(self.images):
            e = self.images[img_id]
            parts.append({"type": "text",
                          "text": f'Gallery image id="{img_id}": {e.get("description", "")}'})
            parts.append({"type": "image_url",
                          "image_url": {"url": image_data_url(e["file"], max_side)}})
        for path in scan_unlabeled_images(self.images, self.scene):
            name = os.path.basename(path)
            parts.append({"type": "text",
                          "text": f'Gallery image file="{name}" '
                                  "(UNLABELED - assign an id and describe it):"})
            parts.append({"type": "image_url",
                          "image_url": {"url": image_data_url(path, max_side)}})
        parts.append({"type": "text", "text": SYNTH_END})
        return parts

    def _brief_thread(self, hist_msg, use_images, mode):
        """Worker thread: send a briefing/synthesis message, queue the result."""
        self._sbuf = ""
        msgs = [{"role": "system", "content": self._system_prompt()}, hist_msg]
        try:
            full = self.backend.respond(
                msgs, on_token=lambda k, t: self._q.put(("tok", k, t)))
            self._q.put(("ok", full, mode, hist_msg))
        except Exception as e:
            if use_images and _looks_like_image_error(e):
                self._q.put(("note", "Model rejected image input - falling back "
                                     "to text descriptions."))
                self._brief_thread({"role": "user",
                                    "content": self._briefing_text()}, False, mode)
                return
            self._q.put(("err", e, mode, hist_msg))

    def synthesize(self):
        """Command-driven synthesis: teach the model the scene card + all images
        and hold them in its context window. Not done at startup - on command."""
        if self._busy:
            self.append("system", "(Busy - wait for the current reply first.)")
            return
        self._reset_thinking()
        self.send_btn.configure(state="disabled")
        self._turn_shown = set()
        self._busy = True
        use_images = self.config.get("send_images_in_context", True)
        hist = {"role": "user",
                "content": self._synth_parts() if use_images
                else self._briefing_text()}
        self.append("system", "Synthesizing scene: sending scene card + gallery "
                              "images to the model to hold in context...")
        threading.Thread(target=self._brief_thread,
                         args=(hist, use_images, "synth"), daemon=True).start()

    def send(self, event=None):
        text = self.entry.get("1.0", "end-1c").strip()
        if text and not self._busy:
            self.entry.delete("1.0", "end")
            self.append("user", "> " + text)
            self.history.append({"role": "user", "content": text})
            self._auto_keyword_check(text)
            self._reset_thinking()
            self.send_btn.configure(state="disabled")
            self._turn_shown = set()
            self._busy = True
            msgs = [{"role": "system", "content": self._system_prompt()},
                    *self.history]
            threading.Thread(target=self._fetch, args=(msgs,), daemon=True).start()
        return "break"  # never insert a newline into the input box

    def _fetch(self, messages):
        """Runs on a worker thread; never touches Tk directly."""
        self._sbuf = ""
        try:
            full = self.backend.respond(
                messages, on_token=lambda k, t: self._q.put(("tok", k, t)))
            self._q.put(("ok", full, "reply", None))
        except Exception as e:
            self._q.put(("err", e, "reply", None))

    def _toggle_thinking(self):
        self._think_open = not self._think_open
        if self._think_open:
            self.think_frame.pack(before=self.chat_body, fill="x", pady=(0, 4))
            self.think_btn.configure(text="\U0001F9E0 Thinking \u25be")
        else:
            self._think_user_closed = True   # respect the user's choice
            self.think_frame.pack_forget()
            self.think_btn.configure(text="\U0001F9E0 Thinking \u25b8")

    def _reset_thinking(self):
        self.think_text.configure(state="normal")
        self.think_text.delete("1.0", "end")
        self.think_text.configure(state="disabled")
        self._think_shown = False

    def _filter_stream(self, token):
        """Strip [SHOW: id] markers from streamed text, holding back
        incomplete marker fragments so they never flash in the chat.

        Returns an ORDERED event list - [("t", text) | ("i", id), ...] - so
        the app can replay stream and picture in true sequence. With the
        marker on the first line of the reply (stage rules) the picture is
        therefore raised at the BEGINNING of the scene, before the narration.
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
        """Raise the picture for a [SHOW: id] marker the moment it completes.
        Deduplicated per reply so the mid-stream raise and the end-of-reply
        fallback never show the same image twice."""
        if img_id in self._turn_shown:
            return
        self._turn_shown.add(img_id)
        entry = self.images.get(img_id)
        if entry:
            self.show_image(entry)
        else:
            self.append("system",
                        f"(LLM referenced unknown image '{img_id}')")

    def _poll(self):
        """Main-thread queue pump: all Tk updates happen here."""
        items = []
        try:
            while True:
                items.append(self._q.get_nowait())
        except queue.Empty:
            pass
        for item in items:
            kind = item[0]
            if kind == "tok":
                ktype, text = item[1], item[2]
                if ktype == "reasoning":
                    if not self._think_shown:
                        self._think_shown = True
                        if not self._think_open and not self._think_user_closed:
                            self._toggle_thinking()   # auto-open once, then respect user
                    self.think_text.configure(state="normal")
                    self.think_text.insert("end", text)
                    self.think_text.see("end")
                    continue
                for ev, val in self._filter_stream(text):
                    if ev == "t":
                        self.chat.configure(state="normal")
                        self.chat.insert("end", val, "dm")
                        self.chat.see("end")
                        self._streamed = True
                    else:
                        self._show_marker_image(val)
                continue
            if kind == "note":
                self.append("system", item[1])
                continue
            _, payload, mode, hist_msg = item
            if kind == "err":
                self.append("error", f"[backend error] {payload}")
            else:
                cleaned, ids = parse_markers(payload)
                if mode == "reply":
                    self.history.append({"role": "assistant", "content": cleaned})
                    if not self._streamed:
                        self.append("dm", cleaned)
                else:
                    if (not self.config.get("keep_images_in_context", True)
                            and isinstance(hist_msg["content"], list)):
                        hist_msg = {"role": "user", "content": self._briefing_text()}
                    self.history.append(hist_msg)   # images stay in context
                    self.history.append({"role": "assistant", "content": cleaned})
                    if not self._streamed:
                        prefix = "\U0001F4DA " if mode == "synth" else "\U0001F3AD "
                        self.append("dm", prefix + cleaned)  # opening / synthesis
                    if mode == "synth":
                        self._apply_synth_labels(cleaned)
                for img_id in ids:
                    self._show_marker_image(img_id)
            self.send_btn.configure(state="normal")
            self._busy = False
            self._streamed = False
        self.root.after(60, self._poll)


def main():
    config = load_config()
    root = tk.Tk()
    RoleplayApp(root, config)
    root.mainloop()


if __name__ == "__main__":
    main()
