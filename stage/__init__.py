# -*- coding: utf-8 -*-
"""Roleplay Stage - the engine package (pure Python, no GUI dependencies).

The engine is unchanged from the tkinter original; the frontend migrated to
native Qt (PySide6) and lives in the SIBLING `qtapp/` package:

- qtapp.controller    StageController: the headless engine bridge (conversation
                      state, prompts, streaming + [SHOW:] marker filtering,
                      paced playback, watch mode, scene packs, catalog guard).
- qtapp.main_window   MainWindow: chat, controls, side image stage.
- qtapp.stage_view    the fullscreen Ren'Py-style stage + Expand popup.
- qtapp.theme         the skins: dark QSS (default) + bright white mode.
- qtapp.app           main() - the application entry point.

How it works (unchanged):
* Scenes live in packs: `scenes/<scene_name>/` holds that scene's images,
  its own `catalog.json` and `scene.txt`. The catalog is injected into the
  LLM's system prompt; when the LLM decides the current scene matches a
  picture it outputs a marker line like:

      [SHOW: castle]

  on the FIRST line of its reply, so the picture appears before the
  narration. Places and characters are raised separately (place first,
  character second) and the stage composites them.
* Every catalog image has a kind - "place" or "character".
* Backends: "demo" (offline scripted) and "openai_compatible" (OpenAI,
  OpenRouter, Ollama, LM Studio, llama.cpp server, vLLM, ...).

Entry point: python roleplay_stage.py   (or python -m stage)
Selftest:    python roleplay_stage.py --selftest
Headless Qt smoke test:  python smoke_test.py
"""
