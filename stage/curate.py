"""LLM-driven image curation: screen a folder of images with the model, let
it pick what stays in the card and what gets dropped, then apply the decision
(keepers copied into a pack, drops quarantined - never hard-deleted).

The model sees the real pictures in batches (the same vision philosophy as
Synthesize); a final text-only pass picks the coherent subset so a dump of
100 generations can become one small, coherent scene pack.
"""

import hashlib
import json
import os
import re
import shutil

from .cards import add_images_to_pack, create_pack
from .catalog import IMAGE_EXTS
from .scene import scene_dir

BATCH_MARKER = "=== IMAGE CURATION ==="
FINAL_MARKER = "=== CURATION FINAL PICK ==="
STORY_MARKER = "=== CURATION STORY ==="
REPLY_SUFFIX = "Reply with one line per image now."
STORY_SUFFIX = "Write the scene story now - plain text only."

CURATE_INSTRUCTIONS = (
    "You are curating a scene-pack card: a small, coherent set of pictures "
    "for a live roleplay scene. For EVERY numbered image below reply with "
    "exactly one line in this format:\n"
    "\n"
    "    KEEP <n> | <one-line description> | kind: <place|character> | <reason>\n"
    "    DROP <n> | <one-line description> | <reason>\n"
    "\n"
    "DROP an image when it duplicates or nearly duplicates another (say which "
    "number it duplicates), is a bad generation (hands, faces, artifacts), is "
    "off-theme for the card, or is too weak to carry the scene. KEEP the ones "
    "that fit, are technically sound, and add a distinct place or character "
    "to the world. One line per image, no other text."
)


def list_source_images(folder):
    """Sorted image files directly inside a source folder."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    out = []
    for name in names:
        if name.lower().endswith(IMAGE_EXTS):
            full = os.path.join(folder, name)
            if os.path.isfile(full):
                out.append(full)
    return out


def plan_batches(items, batch_size=12):
    """Chunk a list into batches of at most `batch_size`."""
    batch_size = max(1, int(batch_size))
    return [items[i:i + batch_size] for i in range(0, len(items), batch_size)]


def curate_prompt(theme=""):
    """Header text introducing a batch of numbered images."""
    parts = [BATCH_MARKER]
    if str(theme or "").strip():
        parts.append(f"Card theme / pitch: {str(theme).strip()}")
    parts.append(CURATE_INSTRUCTIONS)
    return "\n\n".join(parts)


def final_prompt(kept_lines, theme="", max_keep=0):
    """Text-only consolidation: pick the coherent final set from survivors."""
    parts = [FINAL_MARKER]
    if str(theme or "").strip():
        parts.append(f"Card theme / pitch: {str(theme).strip()}")
    parts.append(
        "These pictures survived the first screening. Pick the final coherent "
        "card set: one world, distinct places and characters, no redundancy. "
        "For EVERY numbered line below reply with exactly one line:\n"
        "\n"
        "    KEEP <n> | <reason>\n"
        "    DROP <n> | <reason>\n"
        "One line per image, no other text.")
    if max_keep and int(max_keep) > 0:
        parts.append(f"Prefer keeping at most {int(max_keep)} images; if more "
                     "survive, drop the weakest until the cap fits.")
    parts.append("\n".join(kept_lines))
    parts.append(REPLY_SUFFIX)
    return "\n\n".join(parts)


def story_prompt(kept_lines, theme=""):
    """Text-only pass: from the final card set, write the pack's scene.txt.

    The result is the scene instruction injected into every roleplay request
    (setting, mood, characters, rules), so it must be plain prose - no
    KEEP/DROP protocol, no markdown.
    """
    parts = [STORY_MARKER]
    if str(theme or "").strip():
        parts.append(f"Card theme / pitch: {str(theme).strip()}")
    parts.append(
        "The final card set is chosen. Write its scene.txt: a short plain-text "
        "instruction (100-250 words) the narrator uses to run this world in "
        "every roleplay request. Cover the setting and mood, the places and "
        "characters in the pictures below and how they connect, and what the "
        "player can do. Weave the pictures in naturally - no KEEP/DROP lines, "
        "no markdown headings, no preamble; the story text only.")
    parts.append("\n".join(kept_lines))
    parts.append(STORY_SUFFIX)
    return "\n\n".join(parts)


def override_decision(decisions, idx, decision, reason="manual override"):
    """User toggle: force an image's KEEP/DROP, keeping any description and
    kind the model assigned. Repeated toggles just replace the decision."""
    idx = int(idx)
    d = dict(decisions.get(idx) or {})
    d["decision"] = str(decision).upper()
    d["description"] = str(d.get("description", "") or "")
    d["kind"] = d.get("kind") or None
    d["reason"] = str(reason)
    decisions[idx] = d
    return d


def write_scene_story(story, pack):
    """Save the model's story as scenes/<pack>/scene.txt; returns the path.

    Same pack-name rules as create_pack. The written file is what the engine
    injects into every request as the scene instruction.
    """
    name = str(pack or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("pack name must be non-empty and contain no "
                         "path separators")
    path = os.path.join(scene_dir(name), "scene.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(story or "").strip() + "\n")
    return path


_IDX_PREFIX_RE = re.compile(
    r"^\s*(?:image\s+)?\[?\s*(\d+)\s*\]?\s*(?:[:.)\)]\s*|\s+)(.*)$",
    re.IGNORECASE)
_DECISION_RE = re.compile(r"^\s*(KEEP|DROP)\b[ \t]*(.*)$", re.IGNORECASE)
_INDEX_RE = re.compile(r"^\[?\s*(\d+)\s*\]?\s*[:.)\)]?\s*(.*)$",
                       re.IGNORECASE)
_KIND_RE = re.compile(r"^kind\s*[:=]\s*(place|character)\s*$", re.IGNORECASE)


def parse_curation_lines(text):
    """Parse KEEP/DROP decision lines into {index: entry}.

    Understands the instructed protocol ("KEEP 12 | desc | kind: character |
    reason") and tolerant variants ("12. KEEP | desc", "[12] DROP | desc",
    "Image 12: KEEP | desc"). Malformed lines are ignored; a repeated index
    keeps the last decision, so the model can correct itself.
    """
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        idx, rest, decision = None, None, None
        m = _IDX_PREFIX_RE.match(line)
        if m:
            dm = _DECISION_RE.match(m.group(2))
            if dm:
                idx, rest, decision = m.group(1), dm.group(2), dm.group(1)
        if idx is None:
            dm = _DECISION_RE.match(line)
            if not dm:
                continue
            m2 = _INDEX_RE.match(dm.group(2))
            if not m2:
                continue
            idx, rest, decision = m2.group(1), m2.group(2), dm.group(1)
        description, kind, reason = "", None, ""
        for seg in [s.strip() for s in rest.split("|")]:
            km = _KIND_RE.match(seg)
            if km:
                kind = km.group(1).lower()
            elif not description:
                description = seg
            elif seg:
                reason = (reason + " " + seg).strip()
        out[int(idx)] = {"decision": decision.upper(),
                         "description": description,
                         "kind": kind, "reason": reason}
    return out


def apply_curation(source, decisions, files, pack, quarantine=True):
    """Apply a {index: decision} map (1-based indices into `files`).

    Keepers are copied into scenes/<pack>/ grouped by their kind; drops are
    moved to <source>/_rejected/ so nothing is hard-deleted. Indices with no
    decision are left untouched. Returns {"kept", "dropped", "quarantine"}.
    """
    keep_paths = {"place": [], "character": []}
    drop_paths = []
    for idx, path in enumerate(files, 1):
        d = decisions.get(idx)
        if not d:
            continue
        if d.get("decision") == "KEEP":
            keep_paths[d.get("kind") or "place"].append(path)
        else:
            drop_paths.append(path)
    if keep_paths["place"] or keep_paths["character"]:
        create_pack(pack)
    for kind, paths in keep_paths.items():
        if paths:
            add_images_to_pack(paths, pack, kind=kind)
    qdir = None
    if quarantine and drop_paths:
        qdir = os.path.join(source, "_rejected")
        os.makedirs(qdir, exist_ok=True)
        for p in drop_paths:
            dest = os.path.join(qdir, os.path.basename(p))
            if os.path.exists(dest):
                stem, ext = os.path.splitext(os.path.basename(p))
                i = 2
                while os.path.exists(os.path.join(qdir, f"{stem}_{i}{ext}")):
                    i += 1
                dest = os.path.join(qdir, f"{stem}_{i}{ext}")
            shutil.move(p, dest)
    return {"kept": sum(len(v) for v in keep_paths.values()),
            "dropped": len(drop_paths), "quarantine": qdir}


# --- curator speed passes: decision cache + perceptual dedupe ---------------
# The model is the slow part of curation (vision prefill per image, batch
# after batch). Two local passes cut the work before any API call:
#   * a decision cache keyed by content hash - re-running the same folder
#     reuses previous KEEP/DROP results instantly;
#   * a dHash near-duplicate pass - ComfyUI dumps are full of variants of
#     the same picture; duplicates are auto-dropped (quarantined like any
#     drop) without the model ever seeing them, keeping only the best
#     representative of each group for screening.

CACHE_NAME = ".curate_cache.json"
# dHash bits within this distance count as "the same picture"
DUP_THRESHOLD = 6


def content_key(path):
    """Stable identity for a file: sha256 of its bytes + its size.
    Renames do not matter; edits do. '' on unreadable files."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return f"{h.hexdigest()[:20]}:{os.path.getsize(path)}"
    except OSError:
        return ""


def load_cache(cache_path):
    """{content_key: decision-entry} from a previous run; {} when absent
    or corrupt (the cache is best-effort, never fatal)."""
    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(cache_path, data):
    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        return True
    except OSError:
        return False


def dhash(path, hash_size=8):
    """64-bit perceptual hash (difference hash): grayscale, downscale to
    (hash_size+1) x hash_size, one bit per 'left pixel darker than right'.
    Resized / re-encoded variants of the same picture hash nearly equal;
    different pictures differ in many bits. None when unreadable."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            g = im.convert("L").resize((hash_size + 1, hash_size),
                                       Image.LANCZOS)
            px = list(g.getdata())
        w = hash_size + 1
        bits = 0
        for row in range(hash_size):
            base = row * w
            for col in range(hash_size):
                bits = (bits << 1) | (1 if px[base + col] <
                                      px[base + col + 1] else 0)
        return bits
    except Exception:
        return None


def hamming(a, b):
    """Number of differing bits between two hashes."""
    try:
        return bin(int(a) ^ int(b)).count("1")
    except (TypeError, ValueError):
        return 64


def find_near_duplicates(paths, threshold=DUP_THRESHOLD):
    """Group paths whose dHashes are within `threshold` bits of each other
    (single-linkage union-find). Returns [[path, ...], ...] groups with 2+
    members; unreadable images simply join no group."""
    hashed = []
    for p in paths:
        h = dhash(p)
        if h is not None:
            hashed.append((p, h))
    parent = list(range(len(hashed)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(hashed)):
        for j in range(i + 1, len(hashed)):
            if hamming(hashed[i][1], hashed[j][1]) <= threshold:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj
    groups = {}
    for i, (p, _h) in enumerate(hashed):
        groups.setdefault(find(i), []).append(p)
    return [g for g in groups.values() if len(g) > 1]


def best_of_group(group):
    """The representative a duplicate group sends to the model: the largest
    file (a decent proxy for resolution/quality), name as the tie-break."""
    try:
        return max(group, key=lambda p: (os.path.getsize(p), p))
    except OSError:
        return group[0]
