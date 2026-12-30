#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Roleplay Stage (Qt) - entry point.
==================================
An LLM roleplay client that displays scene images when appropriate.
The engine lives in `stage/` (unchanged, tkinter-free): scene packs,
narrators, prompts, images, catalog, cards, segmentation, sharing,
backends, selftest. The native Qt frontend lives in `qtapp/`
(PySide6): controller (engine bridge), main window, fullscreen stage.

Run:      python roleplay_stage.py
Selftest: python roleplay_stage.py --selftest
"""

from qtapp.app import main

if __name__ == "__main__":
    sys_exit = main()
    raise SystemExit(sys_exit)
