"""Card maker backend: pack manifests (pack.json), pack creation and the
catalog image operations (add/remove/repoint/kind) behind the Card Maker UI.
"""

import json
import os
import re
import shutil
from .catalog import IMAGE_EXTS, load_catalog, normalize_id, normalize_kind, save_catalog
from . import paths
from .paths import load_json
from .scene import scene_dir


MANIFEST_NAME = "pack.json"


def manifest_path(scene=None):
    """Absolute path of a pack's pack.json manifest."""
    return os.path.join(scene_dir(scene), MANIFEST_NAME)


def load_manifest(scene=None):
    """Read a pack's manifest; missing/old files yield sane defaults."""
    data = load_json(manifest_path(scene), {})
    if not isinstance(data, dict):
        data = {}
    tags = data.get("tags") or []
    if isinstance(tags, str):
        tags = re.split(r"[,;]", tags)
    return {
        "title": str(data.get("title", "")),
        "author": str(data.get("author", "")),
        "tags": [str(t).strip() for t in tags if str(t).strip()],
        "pitch": str(data.get("pitch", "")),
        "opening": str(data.get("opening", "")),
    }


def save_manifest(manifest, scene=None, path=None):
    """Write a pack's manifest: title, author, tags, pitch, opening hint.

    The manifest is what makes a pack a shareable "card": everything a player
    (and the app) needs to know about the card beyond the images themselves.
    """
    path = path or manifest_path(scene)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tags = manifest.get("tags") or []
    if isinstance(tags, str):
        tags = re.split(r"[,;]", tags)
    data = {
        "title": str(manifest.get("title", "")).strip(),
        "author": str(manifest.get("author", "")).strip(),
        "tags": [str(t).strip() for t in tags if str(t).strip()],
        "pitch": str(manifest.get("pitch", "")).strip(),
        "opening": str(manifest.get("opening", "")).strip(),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return data


def create_pack(name):
    """Create scenes/<name>/ with a starter pack.json manifest.

    Returns the pack folder; raises ValueError on an unusable name. Existing
    packs and manifests are left untouched, so this is safe to re-run.
    """
    name = str(name or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("pack name must be non-empty and contain no "
                         "path separators")
    folder = os.path.join(paths.SCENES_DIR, name)
    os.makedirs(folder, exist_ok=True)
    if not os.path.exists(os.path.join(folder, MANIFEST_NAME)):
        save_manifest({}, scene=name)
    return folder


def add_images_to_pack(paths, scene, kind="place"):
    """Copy image files into scenes/<scene>/ and give each one a catalog
    entry carrying the chosen kind.

    Returns [(basename, catalog_id), ...] for the files taken in. Re-adding a
    file just re-tags its existing entry, so this is safe to repeat.
    """
    kind = normalize_kind(kind)
    sdir = scene_dir(scene)
    os.makedirs(sdir, exist_ok=True)
    cat = load_catalog(scene)
    added = []
    for src in paths:
        if not src or not os.path.isfile(src):
            continue
        base = os.path.basename(src)
        if not base.lower().endswith(IMAGE_EXTS):
            continue
        dest = os.path.join(sdir, base)
        if os.path.normcase(os.path.abspath(src)) != os.path.normcase(dest):
            shutil.copy2(src, dest)
        rid = normalize_id(os.path.splitext(base)[0]) or "image"
        entry = cat.get(rid)
        if entry is None:
            cat[rid] = {"id": rid, "file": dest, "description": "",
                        "tags": [], "kind": kind}
        else:
            entry["kind"] = kind
        added.append((base, rid))
    if added:
        save_catalog(list(cat.values()), scene)
    return added


def remove_from_catalog(scene, img_id):
    """Drop a catalog entry (the image file itself stays on disk)."""
    cat = load_catalog(scene)
    if img_id not in cat:
        return False
    del cat[img_id]
    save_catalog(list(cat.values()), scene)
    return True


def set_catalog_kind(scene, img_id, kind):
    """Re-tag one catalog entry as "place" or "character"."""
    cat = load_catalog(scene)
    if img_id not in cat:
        return False
    cat[img_id]["kind"] = normalize_kind(kind)
    save_catalog(list(cat.values()), scene)
    return True


def _split_tags(tags):
    """Accept a list or a comma/semicolon/slash-separated tag string."""
    if isinstance(tags, str):
        tags = re.split(r"[,;/]", tags)
    return [str(t).strip() for t in (tags or []) if str(t).strip()]


def set_image_info(scene, base, description="", tags=None, kind="place"):
    """Write the creator's own metadata for one image in a pack.

    Updates the catalog entry that points at scenes/<scene>/<base> - the
    description, tags and kind the Card Maker's detail panel edits - or
    creates a fresh entry when the image is still unlabeled (id derived from
    the file name, made unique against entries that point at other files).
    Returns (img_id, created).
    """
    base = os.path.basename(str(base or ""))
    if not base:
        raise ValueError("no image selected")
    sdir = scene_dir(scene)
    dest = os.path.join(sdir, base)
    cat = load_catalog(scene)
    norm = os.path.normcase(base)
    img_id = None
    for candidate, e in cat.items():
        if os.path.normcase(os.path.basename(e.get("file", ""))) == norm:
            img_id = candidate
            break
    created = img_id is None
    if created:
        root = normalize_id(os.path.splitext(base)[0]) or "image"
        img_id = root
        suffix = 2
        while img_id in cat and os.path.normcase(
                os.path.basename(cat[img_id].get("file", ""))) != norm:
            img_id = f"{root}_{suffix}"
            suffix += 1
        cat[img_id] = {"id": img_id, "file": dest, "description": "",
                       "tags": [], "kind": "place"}
    entry = cat[img_id]
    entry["id"] = img_id
    entry["description"] = str(description or "").strip()
    entry["tags"] = _split_tags(tags)
    entry["kind"] = normalize_kind(kind)
    save_catalog(list(cat.values()), scene)
    return img_id, created


def catalog_id_for_file(scene, base):
    """The catalog id whose entry points at scenes/<scene>/<base>, else None."""
    for img_id, e in load_catalog(scene).items():
        if os.path.normcase(os.path.basename(e.get("file", ""))) == \
                os.path.normcase(base):
            return img_id
    return None


def repoint_catalog_file(scene, base, new_path):
    """Point the catalog entry that currently holds scenes/<scene>/<base> at
    new_path (used by the cutout/mask flows). False when no entry holds that
    file."""
    cat = load_catalog(scene)
    for e in cat.values():
        if os.path.normcase(os.path.basename(e.get("file", ""))) == \
                os.path.normcase(base):
            e["file"] = new_path
            break
    else:
        return False
    save_catalog(list(cat.values()), scene)
    return True
