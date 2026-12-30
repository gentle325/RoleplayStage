"""Card sharing: export a whole pack as one .zip and install a card zip
back into scenes/ (zip-slip-safe, junk-filtered).
"""

import os
import shutil
import zipfile
from . import paths
from .scene import resolve_scene, scene_dir


_ZIP_JUNK_NAMES = (".DS_Store", "Thumbs.db", ".directory")


def _zip_member_junk(member):
    """True for macOS/Windows packaging junk and local rollback files
    (catalog.json.bak - the synthesis guard's backup) inside a card zip."""
    parts = member.split("/")
    return ("__MACOSX" in parts
            or parts[-1] in _ZIP_JUNK_NAMES
            or parts[-1].endswith(".bak")
            or parts[-1].startswith("._"))


def export_card_zip(scene=None, zip_path=None):
    """Zip a scene pack into a shareable card .zip; returns the zip path.

    The archive holds the pack folder verbatim - every file under
    scenes/<scene>/ (images, catalog.json, the pack.json manifest, scene.txt
    and any bundled narrator/ folder) under a single top-level folder named
    after the pack - so installing the zip recreates the folder exactly.
    """
    name = resolve_scene(scene)
    sdir = scene_dir(scene)
    if not os.path.isdir(sdir):
        raise FileNotFoundError(f"no scene pack '{name}' under scenes/")
    zip_path = zip_path or os.path.join(paths.BASE_DIR, name + ".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(sdir):
            dirs.sort()
            for fn in sorted(files):
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, sdir).replace(os.sep, "/")
                if _zip_member_junk(rel):
                    continue
                zf.write(full, f"{name}/{rel}")
    return zip_path


def install_card_zip(zip_path, dest_dir=None, name=None, replace=False):
    """Install a card .zip into scenes/; returns (pack_name, folder).

    Pack name: the archive's single top-level folder when the zip is a
    packed card folder (that is what export_card_zip writes), else the zip's
    own filename - so a flat archive of card files installs cleanly too. A
    `name` override renames the pack, unwrapping a single wrapper folder.
    Entries are sanitised against zip-slip (anything that would escape the
    target folder is skipped) and __MACOSX/.DS_Store junk is ignored. When
    the destination folder already exists and is not empty, a
    FileExistsError is raised unless `replace` is true (which removes the
    old folder first), so the caller can confirm the overwrite.
    """
    dest_dir = dest_dir or paths.SCENES_DIR
    with zipfile.ZipFile(zip_path) as zf:
        clean = [m for m in zf.namelist()
                 if not m.endswith("/") and not _zip_member_junk(m)]
        if not clean:
            raise ValueError("the zip holds no files")
        roots = {m.split("/")[0] for m in clean if "/" in m}
        loose = [m for m in clean if "/" not in m]
        if name:
            pack = str(name).strip()
            strip = next(iter(roots)) if len(roots) == 1 else None
        elif len(roots) == 1 and not loose:
            pack, strip = next(iter(roots)), next(iter(roots))
        else:
            pack = os.path.splitext(os.path.basename(zip_path))[0]
            strip = None
        if (not pack or pack in (".", "..")
                or "/" in pack or "\\" in pack):
            raise ValueError("cannot derive a usable pack name from "
                             f"'{os.path.basename(zip_path)}'")
        target = os.path.normpath(os.path.join(dest_dir, pack))
        if os.path.isdir(target) and os.listdir(target):
            if not replace:
                raise FileExistsError(
                    f"'{target}' already exists and is not empty")
            shutil.rmtree(target)      # replace: the zip's card wins verbatim
        count = 0
        for m in clean:
            rel = (m[len(strip) + 1:]
                   if strip and m.startswith(strip + "/") else m)
            dest = os.path.normpath(os.path.join(target, rel))
            if dest == target or not dest.startswith(target + os.sep):
                continue                      # zip-slip: skip the entry
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(m) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            count += 1
        if not count:
            raise ValueError("the zip held no usable files")
    return pack, target
