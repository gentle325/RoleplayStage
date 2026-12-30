"""Filesystem roots and the load_json helper.

BASE_DIR is the project root (the folder holding scenes/, narrator/ and
config.json); every other module resolves paths from here.
"""

import json
import os
import sys


if getattr(sys, "frozen", False):
    # Frozen (PyInstaller) build: roots live next to the executable, not
    # inside the bundle, so scenes/, narrator/ and config.json stay
    # user-writable and the app needs no admin rights.
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))


SCENES_DIR = os.path.join(BASE_DIR, "scenes")


NARRATOR_DIR = os.path.join(BASE_DIR, "narrator")


CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default
