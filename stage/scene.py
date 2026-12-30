"""Scene packs: scenes/<name>/ discovery and the scene instruction card.

A scene pack holds that scene's images, catalog.json and scene.txt; the
active pack decides what the stage shows and what the LLM is instructed to
roleplay.
"""

import os
from . import paths


def scene_dirs():
    """Sorted names of the scene packs: the subfolders of scenes/."""
    try:
        return sorted(n for n in os.listdir(paths.SCENES_DIR)
                      if os.path.isdir(os.path.join(paths.SCENES_DIR, n)))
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
    return os.path.join(paths.SCENES_DIR, resolve_scene(scene))


def load_scene_instruction(scene=None):
    """Read scenes/<scene>/scene.txt ('' when missing or unreadable).

    The scene instruction describes the scene pack (setting, mood, NPCs,
    rules); it is distinct from the narrator/LLM instructions in
    narrator/ and is injected into every request alongside them.
    """
    try:
        with open(os.path.join(scene_dir(scene), "scene.txt"),
                  "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""
