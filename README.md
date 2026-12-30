# Roleplay Stage

**A desktop client for visual-first AI roleplay.**

A large language model does not only *chat* with you — it **directs a staged
scene**. Artwork fills the screen, narration floats over it, and the model
raises locations and characters *mid-reply* through a small direction protocol
(`[SHOW: id]`) that the client composites, pans, zooms and pages through in
real time.

- **Stage-first hierarchy.** The stage is the primary substrate; text is
  narration layered over it — not the source the images are derived from.
- **Curated, not guessed per turn.** A fixed, trusted gallery means the visual
  channel is consistent: no per-turn drift, no untrustworthy decoration.
- **Single-model play loop.** Runs on whatever chat backend you already run —
  no second generative model in the loop, no VRAM/disk hardware tax.
- **Content is data.** *Scene cards* — images, typed catalog, scene
  instruction card, manifest and optional narrator voices — that user author
  with a built-in toolchain and share as a single zip.

MIT License · ~9,400 lines of Python.

---

## How it works

### The direction protocol

The model is taught, through its system prompt, to run a per-turn staging
checklist *before* writing narration:

1. **Place** — if a location image matches where this turn happens, emit
   `[SHOW: place-id]`.
2. **Character** — if a character image appears, acts, speaks or is featured,
   emit `[SHOW: character-id]` for each.
3. **Two-marker protocol** — the place marker goes first, the character
   second, each on its own line. The client then composites the character
   **on top of** the place (transparent cutout) or **insets** it beside it
   (opaque image).

Every catalog image carries a typed `kind` (`place` or `character`), and the
full catalog is injected into the system prompt — the model stages against
real assets, not imagination. Markers may be raised on the first line of a
reply or mid-sentence; the controller holds back partial fragments so a
marker never leaks into the visible narration. The art rises; the text stays
clean.

### The single-model play loop

The image model's work — if any — happens **once, at authoring time**
(curating a card offline, in batches, human-in-the-loop), never per turn. At
play time the client talks to **one** chat backend; the hardware floor is
whatever you already run for chat. The chat model may receive gallery images
as *vision input* — that is the same model reading, not a second model
generating.

### Why not just generate images live?

Live-generated images drift in character, style and detail; keyword-triggered static images are consistent but
they are *reaction to text* — decoration around a conversation, complimentary to the text.
The hierarchy — staged images that text narrates — consistent art and the visual leading instead of following.

---

## Features

**Stage**
- Fullscreen stage (F11): art fills the view; narration floats over it on a
  scrim with live-adjustable opacity (**Ctrl+wheel**, **Ctrl+±**, **Ctrl+0**)
- Drag pans, wheel zooms, double-click re-fits; aspect-aware cover/fit with
  clean letterbox bars — never stretched; HiDPI-aware (the on-screen bitmap
  is rebuilt from the original art at device pixels, and wheel-zoom
  re-renders from the original too)
- "Fill screen / Original 1:1" fit toggle; Expand pops the current picture
  out into its own window
- Type-anywhere hidden prompt (Enter sends, Esc clears then exits);
  click-to-advance paging with an on-stage hint
- Thinking pill: while the model works, the live tail of its reasoning floats
  above the narration in a separate accent-coloured panel — click-through,
  and gone the instant reply text lands
- Dark and bright themes (persisted)

**Play**
- Paced streaming playback: configurable speed, pause/resume, Stop cuts the
  stream and keeps what was written
- Watch mode (autoplay): the model runs everything — scene, cast, and the
  player character; beats alternate and you watch the engine perform the
  scene
- Start: begins the session; **Synthesize** (in the Card Maker footer) runs
  one briefing turn that bootstraps a card with the entire gallery attached
  as real images; a catalog guard protects curation on write-back, with a
  persistent `catalog.json.bak` rollback copy
- Context-budget metering: what the *next* request will cost, measured from
  the actual payload (system prompt plus every history message, text and
  image parts alike); the server's exact `usage` replaces the estimate when
  reported; ⚠ past 85%; hover shows the full breakdown

**Authoring**
- **Card Maker** — create cards from a `pack.json` manifest; add/label/remove
  images (kind, description, tags); thumbnail preview; background removal on
  a worker thread with a **Device:** cpu/gpu choice beside **Remove bg**
  (remembered in `config.json`); zip export/install; live gallery sync;
  undo/redo of every card change via checkpoint snapshots; Synthesize button
  that teaches the model the selected pack's card + gallery in one briefing turn
- **Mask tool** (node-editor style) — brush / eraser / magic-wand
  (right-drag erases), feathering, invert/clear; masks saved as plain PNGs;
  "Apply as transparent" writes a real cutout, repoints the catalog entry,
  and chains onto the result
- **Image Curator** — turns a dump of generations into one coherent card:
  batch vision screening by a cheap `caption` backend, dHash near-duplicate
  auto-drop, manual Keep/Drop overrides that win over the model, final
  coherence pick; drops are quarantined to `_rejected/`, never hard-deleted

---

## Quick start

**Windows**

1. Double-click `install.bat` — creates `.venv`, installs PySide6 + Pillow.
   Background removal is optional: `install.bat rembg` (CPU) or
   `install.bat rembg-gpu` (CUDA — also needs matching CUDA/cuDNN) adds it;
   the Card Maker's **Device:** box then picks CPU or GPU per run, and a GPU
   this build cannot use falls back to CPU with a note in the log. The ~1 GB
   model downloads **once per user** into `%USERPROFILE%\.rembg`, so every
   install on the machine reuses it. On a fresh machine `install.bat` seeds
   `config.json` from `config.example.json` and never overwrites an existing
   one.
2. Double-click `run.bat`.

**Other platforms**

```
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install "rembg[cpu]"   # or "rembg[gpu]" for CUDA
.venv/bin/python roleplay_stage.py
```

Out of the box it runs on the **demo backend** — a fully offline scripted
backend; the whole app works with no model at all. To play with a real one,
edit `config.json`:

```json
"backend": "openai_compatible",
"openai_compatible": {
  "base_url": "http://127.0.0.1:8888/v1",
  "model": "your-model"
}
```

Any OpenAI-compatible server works: llama.cpp server, Ollama, LM Studio,
vLLM, OpenRouter, OpenAI.

---

## Portable build

A standalone Windows folder — no Python, no venv, no installer, no admin
rights, nothing written outside itself:

```
packaging\build_portable.bat     ->  dist\RoleplayStage\              the folder
                                      dist\RoleplayStage-Portable-*.zip  the same, zipped
```

Copy the folder anywhere — USB stick, another PC, a network share — and
double-click `RoleplayStage.exe`. `stage/paths.py` makes the executable's own
folder the data root when frozen, so `scenes/`, `narrator/`, `config.json` and
`layout.json` all live beside the exe and stay user-writable. The build seeds
`config.json` from `config.example.json`, so a build you hand to someone never
carries your `api_key` or local server URL.

| Flag | Meaning |
|---|---|
| *(none)* | release build, windowed — no console window behind the GUI |
| `--console` | console build, for tracebacks and CLI `--selftest` |
| `--selftest` | run the built bundle's own engine suite before zipping |
| `--clean` | wipe the PyInstaller cache first |
| `--demo-scenes` | ship only the `harrowgate` demo card |
| `--skip-build` | re-seed and re-zip the bundle already in `dist/` |

`Selftest.bat` inside the folder performs the same check by hand: it runs
`RoleplayStage.exe --selftest` and opens the resulting `selftest.log`.

Background removal is deliberately **not** bundled — `rembg`'s ~1 GB model
downloads once per user into `%USERPROFILE%\.rembg`, so the folder stays
small and self-contained; until then the Card Maker falls back to the built-in
flood-fill cutout.

---

## Scene cards

A card is one folder under `scenes/` — a portable, human-inspectable
artifact: plain text and images, no database.

```
scenes/<name>/
  pack.json      manifest: title, author, tags, pitch, opening hint
  catalog.json   [{id, file, kind: place|character, description, tags}, …]
  scene.txt      the scene instruction card: setting, mood, NPCs, rules
  narrator/      optional card-bundled narrator voices (override global)
  *.png / *.jpg  the gallery images themselves
```

- **Discovery** is filesystem-only: cards are the subfolders of `scenes/`;
  switching rescans and reloads everything.
- **Sharing** is one zip: export archives the card verbatim (junk filtered),
  install is zip-slip-safe. Player and creator are the same person — the
  loop is make → play → share → make again.

---

## Key configuration

| Key | Meaning |
|---|---|
| `backend` | `demo` (offline scripted) \| `openai_compatible` |
| `openai_compatible.*` | base_url, api_key, model, sampling parameters |
| `context_window` | enables the status-bar budget meter (0/missing = hidden) |
| `image_max_side` / `curate_image_max_side` | downscale limits for the model feed |
| `send_images_in_context` / `keep_images_in_context` | gallery attachment policy |
| `caption.*` | cheap screening backend for the curator |
| `stage_view_alpha` / `stage_view_fit` / `stage_view_stretch` | stage look (scrim, fit mode) |
| `stage_show_thinking` | thinking pill on/off |
| `stream_speed` | playback speed, chars/sec |
| `watch_delay_seconds` / `watch_max_turns` | autoplay pacing |
| `theme` | `dark` \| `bright` |

---

## Tests

```
python roleplay_stage.py --selftest   # engine suite: scene packs, catalog/LABEL
                                      # protocol, markers, backends, cutouts,
                                      # zip sharing, Card Maker ops, controller
                                      # contract against dummy objects
```

---

## Layout

```
qtapp/    PySide6 presentation: MainWindow, fullscreen StageView, Card
          Maker, Mask tool, Curator UI, themes, and the StageController
          bridge (streaming + marker filtering, paced playback, watch
          mode, catalog write-back guard, context metering)
stage/    GUI-free engine core: scene packs, catalog + LABEL protocol,
          prompts, segmentation, imaging (fit/composite), curation, cards,
          narrators, sharing (zip), config, backends (demo /
          OpenAI-compatible)
scenes/   installed cards
narrator/ global narrator voices
packaging/ PyInstaller spec, the portable build script, and the templates it
           ships (PORTABLE.txt, Selftest.bat)
```

The engine core never imports Qt; the bridge preserves the exact
attribute/method contract that `stage/selftest.py` guards.

---

## License

MIT — see [LICENSE](LICENSE).
