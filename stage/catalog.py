"""The image catalog: catalog.json load/save, id/kind normalisation and the
LABEL: line protocol the LLM uses to label pictures back into the catalog.
"""

import json
import os
import re
from .paths import load_json
from .scene import scene_dir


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


def guard_rewrites(old_catalog, new_catalog):
    """Protect the curated card during synthesis: any entry that existed in
    `old_catalog` - matched by id OR file basename, so renames are caught
    too - is restored to its old values whenever the model's label record
    changed its id, kind, description or tags. Brand-new entries (files the
    old catalog never had) are kept exactly as the model labeled them.
    Returns (new_catalog, restored) where restored is a list of
    (old_id, old_entry, model_entry) tuples for the chat report."""
    old_by_file = {os.path.normcase(os.path.basename(e.get("file", ""))): i
                   for i, e in old_catalog.items()}
    restored = []
    for rec_id in list(new_catalog):
        e = new_catalog[rec_id]
        base = os.path.normcase(os.path.basename(e.get("file", "")))
        old_id = rec_id if rec_id in old_catalog else old_by_file.get(base)
        if old_id is None or old_id not in old_catalog:
            continue                          # brand-new picture: keep as-is
        old = old_catalog[old_id]
        changed = (rec_id != old_id
                   or e.get("kind") != old.get("kind", "place")
                   or (e.get("description") or "") != (old.get("description") or "")
                   or list(e.get("tags") or []) != list(old.get("tags") or []))
        if changed:
            restored.append((old_id, dict(old), dict(e)))
            new_catalog[old_id] = dict(old)
            if rec_id != old_id:
                del new_catalog[rec_id]
    return new_catalog, restored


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
