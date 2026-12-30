"""Narrator voices: the global narrator/ folder plus per-pack bundled
narrators. While a pack with its own narrator/ folder is active, its voices
override the global ones (a name in both resolves to the pack copy).
"""

import os
from . import paths
from .scene import scene_dir


def list_narrator_files(directory):
    """Sorted .txt voice filenames inside `directory` ([] when absent)."""
    try:
        return sorted(f for f in os.listdir(directory)
                      if f.lower().endswith(".txt"))
    except OSError:
        return []


def pack_narrator_dir(scene=None):
    """Absolute path of a pack's bundled narrator folder: scenes/<scene>/narrator/."""
    return os.path.join(scene_dir(scene), "narrator")


def pack_narrators(scene=None):
    """Narrator voices a pack ships with its card ([] when it bundles none).

    A card may carry its own narrator voice(s) in a `narrator/` folder
    inside the pack; while that pack is active they take priority over the
    global narrator/ folder (see resolve_narrator_path).
    """
    return list_narrator_files(pack_narrator_dir(scene))


def resolve_narrator_path(name, scene=None):
    """Resolve a narrator voice filename to an existing file, PACK FIRST.

    The active pack's bundled narrator/ folder OVERRIDES the global
    narrator/ folder: a voice that exists in both resolves to the pack copy,
    so a card's narrator always plays with its card. A missing ".txt" suffix
    is added. Returns "" when the name exists nowhere.
    """
    name = str(name or "").strip()
    if not name:
        return ""
    if not name.lower().endswith(".txt"):
        name += ".txt"
    for directory in (pack_narrator_dir(scene), paths.NARRATOR_DIR):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    return ""
