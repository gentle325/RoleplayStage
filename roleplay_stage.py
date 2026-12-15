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
  of the scene, before the narration. When a character is featured too, the
  model may output a SECOND marker line right below the first (place first,
  character second) and the stage shows both images together.
* Every catalog image has a kind - "place" (a location) or "character" (a
  person/creature) - which decides how the stage composites a pair: a
  transparent cutout overlays the place scene; rectangular art falls back
  to inset slots.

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
Selftest: python roleplay_stage.py --selftest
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
    "    LABEL: <file or id> | id: <id> | kind: <place|character> | "
    "description: <one line describing what you actually see> | "
    "tags: <comma, separated, tags>\n"
    "\n"
    "kind is 'place' for a location/scene/background and 'character' for a "
    "person or creature that can be shown on top of a place. Keep an existing "
    "id when it still fits; give each UNLABELED image a new short lowercase "
    "id based on what the picture shows. Descriptions must come from the "
    "picture itself, never copied from the supplied text. THEN reply with one "
    "short line acknowledging the scene card (if one was given), then stop "
    "and wait - do not narrate the story yet."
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


def has_transparency(path):
    """True when the image file carries meaningful transparent pixels.

    Drives the dual-image stage display mode: a character cutout with real
    alpha is overlaid onto the place scene; anything else (JPEGs, opaque
    PNGs) is shown as an inset instead. Unreadable files count as opaque.
    """
    try:
        from PIL import Image
        with Image.open(path) as img:
            rgba = img.convert("RGBA")
            lo, _hi = rgba.getchannel("A").getextrema()
        return lo < 250
    except Exception:
        return False


def compose_stage(place_path, char_path, overlay, max_side=430):
    """Composite a character image onto a place image; returns a PIL image.

    overlay=True  -> the character (a transparent cutout) is bottom-centred
                     and large, ON TOP of the place scene.
    overlay=False -> the character is inset as a small framed thumbnail in
                     the bottom-right corner of the place scene.
    """
    from PIL import Image
    base = Image.open(place_path).convert("RGBA")
    base.thumbnail((max_side, max_side))
    char = Image.open(char_path).convert("RGBA")
    if overlay:
        char.thumbnail((max(1, int(base.width * 0.55)),
                        max(1, int(base.height * 0.85))))
        x = (base.width - char.width) // 2
        y = base.height - char.height
        base.alpha_composite(char, (x, y))
        return base
    side = min(base.width, base.height)
    thumb = max(64, int(side * 0.34))
    char.thumbnail((thumb, thumb))
    pad = 3
    fw, fh = char.width + 2 * pad, char.height + 2 * pad
    if fw > base.width - 10 or fh > base.height - 10:
        fit = max(24, min(base.width, base.height) - 20)
        char.thumbnail((fit, fit))
        fw, fh = char.width + 2 * pad, char.height + 2 * pad
    frame = Image.new("RGBA", (fw, fh), (235, 235, 235, 255))
    frame.paste(char, (pad, pad), mask=char)
    base.alpha_composite(frame, (base.width - fw - 8, base.height - fh - 8))
    return base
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
        "max_tokens": 32000,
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
    relative to that catalog's folder (used by the selftest).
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
        # kind is new; packs written before it exist must keep working, so
        # anything that is not exactly "character" is treated as "place".
        entry["kind"] = ("character"
                         if entry.get("kind") == "character" else "place")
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


def normalize_kind(value):
    """Map arbitrary kind text to "place" or "character" (default "place").

    Catalog entries and synthesis label lines carry a kind: "place" for a
    location/scene/background, "character" for a person or creature. Anything
    unrecognized - including the missing value of an older catalog - becomes
    "place", which keeps pre-kind packs working unchanged.
    """
    s = str(value or "").strip().lower()
    return "character" if s in ("character", "char", "person", "npc",
                                "people") else "place"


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

        LABEL: <file or id> | id: <id> | kind: <place|character> |
               description: <...> | tags: <a, b>

    and, as a fallback, a fenced ```json block holding a list of such
    records. Returns a list of {file, id, description, tags, kind} dicts.
    kind is None when the label did not state one, so callers can keep an
    existing catalog entry's kind instead of clobbering it; "place" is the
    default everywhere a missing kind has to resolve to a value.
    """
    text = text or ""
    recs = []

    def add(ref, rec_id, desc, tags, kind=None):
        rec_id = normalize_id(rec_id)
        desc = (desc or "").strip()
        if not ref and not rec_id:
            return
        recs.append({"file": (ref or "").strip(), "id": rec_id,
                     "description": desc, "tags": tags,
                     "kind": normalize_kind(kind) if kind else None})

    for m in LABEL_LINE_RE.finditer(text):
        parts = _split_label_body(m.group(1))
        if not parts:
            continue
        ref = parts[0].strip("\"'` ")
        rec_id, desc, tags, kind = "", "", [], None
        for p in parts[1:]:
            kv = re.match(r"^\s*([A-Za-z][A-Za-z_ ]*)\s*[:=]\s*(.*)$", p)
            if not kv:
                continue
            key = kv.group(1).strip().lower().replace(" ", "_")
            val = kv.group(2).strip().strip("\"'`")
            if key == "id":
                rec_id = val
            elif key == "kind":
                kind = val
            elif key in ("description", "desc"):
                desc = val
            elif key == "tags":
                tags = [t.strip().strip("\"'`")
                        for t in re.split(r"[,;/]", val) if t.strip()]
        add(ref, rec_id, desc, tags, kind)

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
                    [str(t).strip() for t in tags if str(t).strip()],
                    item.get("kind"))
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
        # kind: a stated kind wins; otherwise keep what the catalog already
        # had; brand-new entries default to "place" (backward compatibility).
        kind = rec.get("kind") or (entry.get("kind") if entry else None) or "place"
        if old_id and old_id in new and old_id != new_id:
            del new[old_id]                      # rename
        new[new_id] = {"id": new_id, "file": file_path,
                       "description": desc, "tags": tags, "kind": kind}
        applied.append((new_id, old_id is None))
        by_file[os.path.normcase(os.path.basename(file_path))] = new_id
        by_id[new_id] = new[new_id]
        if old_id and old_id != new_id:
            by_id.pop(old_id, None)
    return new, applied


def save_catalog(entries, scene=None, path=None):
    """Write [{id, file, kind, description, tags}, ...] to the pack's
    catalog.json."""
    path = path or os.path.join(scene_dir(scene), "catalog.json")
    cat = {"images": []}
    for e in entries:
        cat["images"].append({
            "id": e["id"],
            "file": os.path.basename(e["file"]),
            "kind": normalize_kind(e.get("kind")),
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
                       "Stone castle on a rocky hill under an overcast daylight sky.",
                       "place"),
        "images (1).jpg": ("castle_night",
                           "Castle at night in blue moonlight, lit windows above a viaduct bridge.",
                           "place"),
        "images (2).jpg": ("students_arrive",
                           "Robed students climbing stone steps toward the castle on a cloudy day.",
                           "place"),
        "images (3).jpg": ("great_hall",
                           "Great hall with long dining tables under floating candles and gothic arches.",
                           "place"),
        "images (4).jpg": ("stair_hall",
                           "Stair hall with a carved wooden vaulted ceiling and a lit chandelier.",
                           "place"),
        "images (5).jpg": ("portrait_office",
                           "Hall of moving portraits and display cases around a raised dais.",
                           "place"),
    }

    def _synth_reply(self):
        """Scripted synthesis answer: one LABEL line per gallery image."""
        cat = load_catalog(self.scene)
        lines = []
        for img_id in sorted(cat):
            e = cat[img_id]
            lines.append(f"LABEL: {os.path.basename(e['file'])} | id: {img_id} | "
                         f"kind: {e.get('kind', 'place')} | "
                         f"description: {e.get('description', '')} | "
                         f"tags: {', '.join(e.get('tags', []))}")
        for path in scan_unlabeled_images(cat, self.scene):
            name = os.path.basename(path)
            rid, desc, rkind = self.SYNTH_DEMO_LABELS.get(
                name,
                (normalize_id(os.path.splitext(name)[0]) or "scene_pic",
                 f"Scene picture '{name}' from the gallery.", "place"))
            lines.append(f"LABEL: {name} | id: {rid} | kind: {rkind} | "
                         f"description: {desc} | "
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
        "A picture gallery is displayed next to the chat. Every image has an "
        "id and a kind: 'place' (a location, scene or background) or "
        "'character' (a person or creature).",
        "Whenever the current scene genuinely matches an image, output a marker "
        "line exactly like this, on its own line:",
        "",
        "    [SHOW: id]",
        "",
        "Rules:",
        "- Put marker lines on their own, as the FIRST lines of the reply, so "
        "the picture appears before the narration.",
        "- TWO-MARKER PROTOCOL: when the scene shows a place together with a "
        "featured character, output the place marker FIRST and the character "
        "marker SECOND, each on its own line. The stage then shows the place "
        "with the character composited on top of it, or inset beside it.",
        "- At most TWO markers per reply, and never the same marker twice. A "
        "single marker (place only, or character only) is perfectly fine when "
        "only one image genuinely matches.",
        "- Only use an image when the scene matches its description; do not "
        "spam images every turn.",
        "- Never talk about the marker itself; just place it on its own line.",
        "- Begin the roleplay with an opening scene on your first reply.",
        "",
        "Available images:",
    ]
    places = sorted(i for i in images
                    if images[i].get("kind", "place") != "character")
    characters = sorted(i for i in images
                        if images[i].get("kind", "place") == "character")
    parts.append("  Locations (kind: place):")
    if places:
        for img_id in places:
            parts.append(f"- {img_id}: {images[img_id].get('description', '')}")
    else:
        parts.append("- (none)")
    parts.append("  Characters (kind: character):")
    if characters:
        for img_id in characters:
            parts.append(f"- {img_id}: {images[img_id].get('description', '')}")
    else:
        parts.append("- (none)")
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
        self._stage_place = None   # place entry currently on the dual-image stage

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

    def show_stage_pair(self, place_entry, char_entry):
        """Dual-image stage, display mode (c): show the place scene with the
        character composited on top of it - an OVERLAY when the character is a
        transparent cutout, otherwise an inset thumbnail. Without Pillow the
        character is shown alone (the system note explains why)."""
        place_path = place_entry["file"]
        char_path = char_entry["file"]
        overlay = has_transparency(char_path)
        pdesc = place_entry.get("description") or os.path.basename(place_path)
        cdesc = char_entry.get("description") or os.path.basename(char_path)
        try:
            comp = compose_stage(place_path, char_path, overlay)
        except ImportError:
            self.append("system",
                        "(The dual-image stage needs Pillow - showing the "
                        "character alone. Fix with: pip install pillow)")
            self.show_image(char_entry)
            return
        except Exception as e:
            self.append("error", f"Could not composite the stage image: {e}")
            self.show_image(char_entry)
            return
        try:
            from PIL import ImageTk
            photo = ImageTk.PhotoImage(comp)
        except Exception:
            # ImageTk is broken here: route through a temp PNG that Tk reads
            # natively (the same fallback chain show_image uses).
            fd, tmp = tempfile.mkstemp(prefix="rs_", suffix=".png")
            os.close(fd)
            try:
                comp.save(tmp, format="PNG")
                photo = tk.PhotoImage(file=tmp)
            finally:
                os.unlink(tmp)      # Tk already loaded the pixels
        self._photo = photo
        self.image_label.configure(image=photo, text="", height=0)
        self.caption.config(text=f"{pdesc}  +  {cdesc}")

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
        self._stage_place = None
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

    def edit_scene_card(self, scene=None):
        """Edit a pack's scene.txt (scene=None targets the active pack)."""
        target = str(scene or self.scene or "").strip()
        if not target:
            self.append("error", "No scene pack selected - create a folder "
                                 "under scenes/ first.")
            return
        win = tk.Toplevel(self.root)
        win.title(f"Scene card - {target}")
        win.geometry("520x400")
        win.transient(self.root)
        frm = ttk.Frame(win, padding=8)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"Instruction for the '{target}' scene pack - "
                            "saved to scenes/<scene>/scene.txt. Setting, mood, "
                            "NPCs, rules. Injected into every request next to "
                            "the character instructions.").pack(anchor="w")
        txt = tk.Text(frm, wrap="word", font=("Segoe UI", 10), height=12)
        txt.pack(fill="both", expand=True, pady=8)
        txt.insert("1.0", load_scene_instruction(target))

        def save():
            text = txt.get("1.0", "end-1c")
            try:
                os.makedirs(scene_dir(target), exist_ok=True)
                with open(os.path.join(scene_dir(target), "scene.txt"),
                          "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError as e:
                self.append("error", f"Could not save scene instruction: {e}")
                return
            if target == self.scene:
                self.scene_note = text
            self.append("system",
                        f"Scene instruction saved to scenes/{target}/scene.txt "
                        "(applies from the next message)."
                        if text.strip() else
                        f"Scene instruction cleared (scenes/{target}/scene.txt).")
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
        self._stage_place = None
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
            parts.append(f'Gallery image id="{img_id}" '
                         f'[{e.get("kind", "place")}] '
                         f'{e.get("description", "")}')
        for path in scan_unlabeled_images(self.images, self.scene):
            parts.append(f'Gallery image file="{os.path.basename(path)}" '
                         "(UNLABELED - assign an id, a kind and a description).")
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
        """Raise the picture for a [SHOW: id] marker the moment it completes,
        routing by kind for the dual-image stage:

        - a "place" marker becomes the stage backdrop (replacing whatever was
          there, character included);
        - a "character" marker is composited onto the current place when one
          is on stage (overlay for a transparent cutout, inset otherwise), or
          shown alone when no place is active.

        Deduplicated per reply so the mid-stream raise and the end-of-reply
        fallback never show the same image twice."""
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


def selftest():
    cfg = load_config()
    scenes = scene_dirs()
    assert scenes, f"No scene packs found under {SCENES_DIR}"
    # This is a scene test, so pin the canonical demo pack instead of trusting
    # scenes[0]: an unrelated pack that happens to sort earlier (any name!)
    # must not shift the active scene out from under the assertions below.
    scene = "harrowgate"
    assert scene in scenes, (
        f"selftest needs the '{scene}' demo scene pack under {SCENES_DIR}; "
        f"found: {scenes}")
    images = load_catalog(scene)
    instr = load_scene_instruction(scene)
    print("scene packs:", scenes, "-> active:", scene)
    print("scene instruction loaded:", len(instr), "chars")
    print("catalog images:", sorted(images) or "(none)")
    assert images, f"No images in the '{scene}' scene pack."

    text = "Hello there\n[SHOW: tavern]\nBye [show: dragon]"
    cleaned, ids = parse_markers(text)
    assert ids == ["tavern", "dragon"], ids
    assert "[SHOW" not in cleaned
    print("marker parsing OK ->", ids)

    url = image_data_url(next(iter(images.values()))["file"], 256)
    assert url.startswith("data:image/jpeg;base64,") and len(url) > 1000
    assert content_text({"content": [{"type": "text", "text": "hi"}]}) == "hi"
    assert content_text({"content": "plain"}) == "plain"
    print("vision helpers OK")

    demo = DemoBackend()
    demo.scene = scene   # synthesize against the pinned pack, not scenes[0]
    greet = demo.respond([{"role": "user", "content": "(Begin the scene.)"}])
    assert "[SHOW: tavern]" in greet
    assert greet.startswith("[SHOW: tavern]"), "marker must lead the reply"

    # marker at the START of a reply: id reported mid-stream, stripped from chat
    class _StreamDummy:
        _sbuf = ""
        _filter_stream = RoleplayApp._filter_stream
    sd = _StreamDummy()
    ev1 = sd._filter_stream("[SHOW: tavern]\nRain ham")
    assert ev1 == [("i", "tavern"), ("t", "\nRain ham")], ev1
    ev2 = sd._filter_stream("mers")
    assert ev2 == [("t", "mers")], ev2
    ev3 = sd._filter_stream("[SHOW: dr")      # partial marker held back
    assert ev3 == [], ev3
    ev4 = sd._filter_stream("agon]\nBoom")
    assert ev4 == [("i", "dragon"), ("t", "\nBoom")], ev4
    print("stream marker ordering OK (image raised mid-stream, in order)")
    kinds = []
    demo.respond([{"role": "user", "content": "visit the tavern"}],
                 on_token=lambda k, t: kinds.append(k))
    assert "reasoning" in kinds and kinds[-1] == "content", kinds
    fight = demo.respond([{"role": "user", "content": "I attack the dragon"}])
    assert "[SHOW: dragon]" in fight
    print("demo backend OK")

    sp = build_system_prompt(images, "You are a test DM.")
    for img_id in images:
        assert f"- {img_id}:" in sp, img_id
    print("system prompt OK (all image ids listed)")

    for img_id, entry in images.items():
        assert os.path.exists(entry["file"]), entry["file"]
    print("all catalog files exist")

    # --- synthesis labeling: model labels images & generates the catalog ----
    unlabeled = scan_unlabeled_images(images, scene)
    print("unlabeled images on disk:",
          [os.path.basename(u) for u in unlabeled] or "(none)")
    known_files = {os.path.normcase(os.path.basename(e["file"]))
                   for e in images.values()}
    for u in unlabeled:
        assert os.path.normcase(os.path.basename(u)) not in known_files

    sample = ("Sure, here are the labels:\n"
              "LABEL: tavern.png | id: tavern | description: A cozy candlelit "
              "inn, upgraded wording | tags: tavern, inn, hearth\n"
              "- LABEL: images (2).jpg | id: keep_tower | description: A stone "
              "tower at dusk | tags: tower, dusk\n"
              "LABEL: forest.png | id: dark_woods | description: renamed | "
              "tags: woods\n")
    labels = parse_label_lines(sample)
    assert len(labels) == 3, labels
    assert labels[0]["id"] == "tavern"
    assert labels[0]["tags"] == ["tavern", "inn", "hearth"]
    assert labels[1]["id"] == "keep_tower"
    assert labels[2]["tags"] == ["woods"]

    merged, applied = apply_labels(images, labels, scene)
    assert merged["tavern"]["description"].endswith("upgraded wording")
    assert "keep_tower" in merged and merged["keep_tower"]["description"]
    assert "dark_woods" in merged and "forest" not in merged
    assert sorted(a[0] for a in applied) == ["dark_woods", "keep_tower", "tavern"]
    print("label parsing + catalog merge OK ->",
          sorted(i for i, _ in applied))

    # model referencing an image by its ID instead of its filename
    id_ref = parse_label_lines("LABEL: dragon | id: dragon | "
                               "description: Wyrm sighted | tags: wyrm")
    merged_id, applied_id = apply_labels(images, id_ref, scene)
    assert applied_id == [("dragon", False)], applied_id
    assert merged_id["dragon"]["description"] == "Wyrm sighted"
    assert merged_id["dragon"]["file"] == images["dragon"]["file"]
    print("id-referenced labels OK")

    jl = parse_label_lines('```json\n[{"file": "images.jpg", "id": "castle_day", '
                           '"description": "x", "tags": ["a", "b"]}]\n```')
    assert len(jl) == 1 and jl[0]["id"] == "castle_day" and jl[0]["tags"] == ["a", "b"]
    print("json label fallback OK")

    demo_reply = demo.respond([{"role": "user",
                                "content": "briefing: " + SYNTH_END}])
    demo_labels = parse_label_lines(demo_reply)
    assert demo_labels, "demo synthesis produced no LABEL lines"
    demo_merged, _ = apply_labels(images, demo_labels)
    assert set(demo_merged) >= set(images), "demo labels lost existing ids"
    print("demo synthesis labeling OK ->", sorted(demo_merged))

    with tempfile.TemporaryDirectory() as td:
        tmp_cat = os.path.join(td, "catalog.json")
        first_id = sorted(demo_merged)[0]
        first = demo_merged[first_id]
        # copy the picture next to the temp catalog so it resolves on disk
        shutil.copy(first["file"], td)
        save_catalog([first], path=tmp_cat)
        reloaded = load_catalog(path=tmp_cat)
        assert set(reloaded) == {first_id}, (sorted(reloaded), first_id)
        # entries are stored as bare filenames, not absolute paths
        with open(tmp_cat, "r", encoding="utf-8") as f:
            saved = json.load(f)
        assert all(os.sep not in e["file"] and "/" not in e["file"]
                   for e in saved["images"])
    print("catalog save/load round trip OK")

    # scene-pack helpers operate on scenes/<scene>/ and scene.txt
    old_scenes_dir = SCENES_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "testpack"))
            globals()["SCENES_DIR"] = td
            assert scene_dirs() == ["testpack"], scene_dirs()
            assert resolve_scene() == "testpack"
            assert resolve_scene("testpack") == "testpack"
            assert scene_dir("testpack") == os.path.join(td, "testpack")
            assert load_scene_instruction("testpack") == ""
            with open(os.path.join(td, "testpack", "scene.txt"), "w",
                      encoding="utf-8") as f:
                f.write("A misty harbour at dawn.")
            assert load_scene_instruction("testpack") == "A misty harbour at dawn."
            first = next(iter(images.values()))
            shutil.copy(first["file"],
                        os.path.join(td, "testpack", os.path.basename(first["file"])))
            save_catalog([first], scene="testpack")
            assert os.path.exists(os.path.join(td, "testpack", "catalog.json"))
            reloaded = load_catalog(scene="testpack")
            assert set(reloaded) == {first["id"]}, sorted(reloaded)
            assert scan_unlabeled_images(reloaded, "testpack") == []
    finally:
        globals()["SCENES_DIR"] = old_scenes_dir
    print("scene pack helpers OK")

    # --- kind: label parsing ------------------------------------------------
    kl = parse_label_lines(
        "LABEL: barkeep.png | id: barkeep | kind: character | "
        "description: A grumpy innkeeper | tags: npc\n"
        "LABEL: room.png | id: room | kind: nonsense | description: bad | "
        "tags: t\n"
        "LABEL: hall.png | id: hall | description: No kind at all | tags: t")
    assert len(kl) == 3, kl
    assert kl[0]["kind"] == "character", kl[0]
    assert kl[1]["kind"] == "place", kl[1]        # unknown kind -> place
    assert kl[2]["kind"] is None, kl[2]           # omitted -> None (preserved)
    jk = parse_label_lines('```json\n[{"file": "a.png", "id": "a", '
                           '"kind": "character", "description": "x", '
                           '"tags": ["y"]}]\n```')
    assert jk and jk[0]["kind"] == "character", jk
    print("kind parsing OK (explicit / unknown / omitted / json)")

    # --- kind: catalog merge, preservation, backward-compat default ---------
    km, ka = apply_labels(images, [kl[0]], scene)
    assert km["barkeep"]["kind"] == "character", km["barkeep"]
    legacy = {"hero": {"id": "hero",
                       "file": os.path.join(scene_dir(scene), "hero.png"),
                       "description": "x", "tags": [], "kind": "character"}}
    rel, _ = apply_labels(
        legacy, parse_label_lines("LABEL: hero.png | id: hero | "
                                  "description: updated | tags: t"), scene)
    assert rel["hero"]["kind"] == "character", "omitted kind must not demote"
    assert rel["hero"]["description"] == "updated"
    nm, _ = apply_labels({}, parse_label_lines("LABEL: a.png | id: newone | "
                                               "description: y | tags: t"),
                         scene)
    assert nm["newone"]["kind"] == "place", "new entry defaults to place"
    print("kind merge OK (character kept, omission preserves, default place)")

    # --- kind: load_catalog backward compat + save round trip ---------------
    with tempfile.TemporaryDirectory() as td:
        legacy_cat = os.path.join(td, "catalog.json")
        with open(os.path.join(td, "old.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        with open(legacy_cat, "w", encoding="utf-8") as f:
            json.dump({"images": [{"id": "old", "file": "old.png",
                                   "description": "d", "tags": []}]}, f)
        assert load_catalog(path=legacy_cat)["old"]["kind"] == "place"
        ent = {"id": "keeper", "file": os.path.join(td, "old.png"),
               "description": "d", "tags": ["t"], "kind": "character"}
        save_catalog([ent], path=legacy_cat)
        with open(legacy_cat, "r", encoding="utf-8") as f:
            raw = json.load(f)
        assert raw["images"][0]["kind"] == "character", raw
        back = load_catalog(path=legacy_cat)
        assert back["keeper"]["kind"] == "character"
    print("kind backward compat OK (missing -> place; character round-trips)")

    # --- two-marker protocol: place raised first, character second ----------
    sd2 = _StreamDummy()
    ev = sd2._filter_stream("[SHOW: tavern]\n[SHOW: barkeep]\nThe doors open.")
    assert [e for e in ev if e[0] == "i"] == [("i", "tavern"),
                                              ("i", "barkeep")], ev
    joined = "".join(e[1] for e in ev if e[0] == "t")
    assert "SHOW" not in joined and "tavern" not in joined
    assert "barkeep" not in joined and "The doors open." in joined
    assert sd2._sbuf == ""
    sd3 = _StreamDummy()      # the second marker is held back while partial
    ev1 = sd3._filter_stream("[SHOW: tavern]\n[SHOW: bar")
    assert ev1 == [("i", "tavern"), ("t", "\n")], ev1
    assert sd3._sbuf == "[SHOW: bar"
    ev2 = sd3._filter_stream("keep]\nHi")
    assert ev2 == [("i", "barkeep"), ("t", "\nHi")], ev2
    cleaned2, ids2 = parse_markers("[SHOW: tavern]\n[SHOW: barkeep]\nHi")
    assert ids2 == ["tavern", "barkeep"], ids2
    assert "SHOW" not in cleaned2
    print("two-marker ordering OK (place first, character second, both stripped)")

    # --- marker routing by kind (dual-image stage) ---------------------------
    class _RouterDummy:
        _show_marker_image = RoleplayApp._show_marker_image

        def __init__(self):
            self.images = {
                "tavern": {"id": "tavern", "file": "t.png", "kind": "place",
                           "description": "Inn", "tags": []},
                "castle": {"id": "castle", "file": "c.png", "kind": "place",
                           "description": "Keep", "tags": []},
                "barkeep": {"id": "barkeep", "file": "b.png",
                            "kind": "character", "description": "Innkeeper",
                            "tags": []},
            }
            self._turn_shown = set()
            self._stage_place = None
            self.shown = []
            self.notes = []

        def show_image(self, entry):
            self.shown.append(("single", entry["id"]))

        def show_stage_pair(self, place, char):
            self.shown.append(("pair", place["id"], char["id"]))

        def append(self, who, text):
            self.notes.append(text)

    rd = _RouterDummy()
    rd._show_marker_image("tavern")
    rd._show_marker_image("barkeep")
    assert rd.shown == [("single", "tavern"),
                        ("pair", "tavern", "barkeep")], rd.shown
    rd._show_marker_image("barkeep")            # dedup within the turn
    assert len(rd.shown) == 2, rd.shown
    rd._turn_shown = set()                      # next turn: new place resets
    rd._show_marker_image("castle")
    assert rd.shown[-1] == ("single", "castle")
    assert rd._stage_place["id"] == "castle"
    rd2 = _RouterDummy()
    rd2._show_marker_image("barkeep")           # character alone: shown alone
    assert rd2.shown == [("single", "barkeep")], rd2.shown
    rd3 = _RouterDummy()
    rd3._show_marker_image("ghost")
    assert rd3.shown == [] and any("ghost" in n for n in rd3.notes), rd3
    print("marker routing OK (place backdrop, character pair/alone, dedup)")

    # --- dual-stage compositing (needs Pillow) ---------------------------------
    from PIL import Image, ImageDraw
    with tempfile.TemporaryDirectory() as td:
        place_p = os.path.join(td, "place.png")
        Image.new("RGB", (300, 200), (40, 60, 90)).save(place_p)
        char_p = os.path.join(td, "char.png")
        char = Image.new("RGBA", (120, 180), (0, 0, 0, 0))
        ImageDraw.Draw(char).rectangle([(20, 20), (100, 160)],
                                       fill=(200, 60, 60, 255))
        char.save(char_p)
        jpg_p = os.path.join(td, "place.jpg")
        Image.new("RGB", (80, 80), (10, 20, 30)).save(jpg_p)
        assert has_transparency(char_p) is True
        assert has_transparency(place_p) is False
        assert has_transparency(jpg_p) is False
        for overlay in (True, False):
            comp = compose_stage(place_p, char_p, overlay)
            assert comp.size == (300, 200) and comp.mode == "RGBA", overlay
    print("dual-stage compositing OK")


    print("\nSELFTEST PASSED")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    config = load_config()
    root = tk.Tk()
    RoleplayApp(root, config)
    root.mainloop()


if __name__ == "__main__":
    main()
