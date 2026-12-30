# Roleplay Stage — Design Document

**December 2026 · MIT License · Roleplay Stage authors · ~9,400 lines of Python**

A desktop client for visual-first AI roleplay. This document states what the
project is, why it exists, how it is built, and where it is going.

---

## 1. Introduction

Roleplay Stage is a desktop client for visual-first AI roleplay. A large
language model does not only *chat* with the player — it **directs a staged
scene**. Artwork fills the screen, narration floats over it, and the model
raises locations and characters *mid-reply* through a small direction
protocol (`[SHOW: id]`), which the client composites, pans, zooms and pages
through in real time.

The design rests on five commitments:

1. **Stage-first hierarchy.** The stage is the primary substrate: it exists,
   and it changes. Text is narration layered *over* the directed stage — not
   the source the images are derived from.
2. **Reliable grounding.** Visual assets are fixed, designed and curated —
   a trusted gallery — never guessed per turn. A primary channel cannot be
   built on per-turn guesses, so the visual channel is consistent by
   construction.
3. **Single-model play loop.** At play time the client talks to **one** chat
   backend: whatever the player already runs. No second generative model in
   the loop, no image-model hardware tax.
4. **The model is the director.** Every turn the model runs a staging
   checklist and re-composes the scene in response to the player.
5. **Content is data.** *Scene cards* — images, typed catalog, scene
   instruction card, manifest, optional narrator voices — that players
   author with a built-in toolchain and share as single-zip cards.

**The inversion, in one line.** Other clients derive images from text; this
project stages images that text narrates.

The boundary that keeps this honest: **this is not a cutscene.** The stage
re-composes on every player turn. Interactivity is untouched; only the
medium hierarchy inverts. The player converses, and the model re-stages the
scene in response.

**Terminology.** *The client* is the product as a whole — the desktop
application a player installs and runs. *The engine* is the GUI-free runtime
core inside it (the `stage/` package). *A scene card* is the shareable pack
format (§3.6). The engine survived a complete frontend migration
(tkinter → Qt) unchanged.

---

## 2. The Problem

### 2.1 Text-only roleplay is a single-medium experience

Some people prefer text. That is fine, and it stays valid. But a text-only
client offers nothing to two other audiences. There are moments where you
want to *see* the scene — the place, the character, the moment — visuals and
scenes **curated by others**. And there are people who simply do not engage
with a text-only story; the visual medium is how they want the experience.

The demand, stated fully: not "more images" but a **visual medium with
persistence** — scenes that exist as places, characters who are visually the
same person across a whole story, a setting that is *there* whether or not
the text mentions it. The industry asked "how do I attach images to a
chat?" instead of "what would make an image a medium?" — and kept
answering the wrong question.

### 2.2 The bolt-ons that were tried — and why they stay complementary

The obvious fix — give the chat some visuals — has been tried many times,
and it fails the same way every time. Not because of image quality, but
because of *position*.

Live generation is the most visible attempt. Live-generated images are
**inconsistent**: every generation drifts in character, style and detail,
contradicting the previous picture. So they can never be trusted as a
medium, and collapse into something **complementary to text** — decoration
on the chat, not an experience of its own.

The keyword-trigger mechanism shows a different failure. Character images
and backgrounds are tied to the conversation by keyword — a regex or trigger
script shows a portrait when the text matches. Those images are not
generated, so they do not drift; they are perfectly consistent. They are
*still* complementary, because the trigger gives away the hierarchy: **the
image is a reaction to text.** The text decides when the picture appears;
the picture only follows. A static bolt-on portrait or background is the
same story — decoration around a conversation, summoned by it, never
leading it.

Lexical triggers also mis-fire by construction: a regex cannot tell a bat
from a baseball bat, and "I was in the tavern yesterday" triggers the
tavern even when nothing is staged there. Matching a string is not staging
a scene. (Similarity-based matching improves this; it still matches text
*after the fact*, and still cannot judge scene state — a remembered tavern
sits as close to the tavern description as a present one.)

So the failure is universal across mechanisms — live generation, keyword
triggers, static portraits. In every case the visual is *derived from* text
and *attached to* the chat loop: it reacts to the conversation, it does not
carry it. That position is what makes it a complement.

 Live
generation adds symptoms (and a second model — the local tax of §2.3), but
even a perfectly consistent, locally stored image stays complementary as
long as it is wired as a response to text. Better image models cure one
symptom and leave the disease untouched. You cannot polish a complement
into a co-equal — position decides, not quality.

### 2.3 The local tax

A local client that attempts live visuals inherits all of the above and
adds constraints cloud never faces. Critically, it must run **two different
models** — a text model for the roleplay *and* an image model for the
visuals — on the same consumer hardware. That means VRAM contention or
serial loading, tens of GB of disk, and two runtimes to install and
maintain. A live-generation setup is the concrete case: a chat model, a
vision model and a node-based image stack — a ~50 GB package, 8–16 GB VRAM
minimum, ~50 GB of disk. The visual layer is the most expensive part of
the experience, and still untrustworthy, because it is re-guessed every
turn. Cost and inconsistency share one root: a second generative model in
the play loop. Quantized models, slow generation, context windows images
eat alive — the local visual layer is the weakest layer, doubly so.

A second model also splits the project's state in two. The brain that
decides what appears and the brain that narrates no longer share one
context, so the screen and the prose drift apart unless they are
synchronized every turn — and every sync is another chance to desync. One
mind that directs and narrates cannot contradict its own screen.

### 2.4 Goal

Make the visual medium in AI roleplay a true first-class channel —
consistent because designed and curated at authoring time; shareable as cards; directed by the model — on a **single-model
play loop** on local hardware. Text-preference
loses nothing; visual-preference finally gets its medium.

---

## 3. System Design

### 3.1 The direction protocol

The model is taught, through its system prompt, to run a per-turn staging
checklist *before* writing narration:

1. **Place** — which location image matches where this turn happens? If
   yes, emit `[SHOW: place-id]`.
2. **Character** — which character image(s) appear, act, speak or are
   featured? If yes, emit `[SHOW: character-id]` for each.
3. **Two-marker protocol** — if both match, the place marker goes **first**,
   the character **second**, each on its own line. The client then
   composites the character **on top of** the place (transparent cutout) or
   **insets** it beside it (opaque image).

Every catalog image carries a typed `kind` — `place` or `character` — and
the full catalog is injected into the system prompt, so the model stages
against real assets, not imagination.

**Normative syntax.**

```
[SHOW: <id>]        Raise a catalog image by id; own line; case-insensitive;
                    id = [A-Za-z0-9_-]+; place marker BEFORE character marker
                    when both are raised in one reply.
```

**Mid-stream filtering.** Markers may be raised on the first line of a
reply or mid-sentence. The controller parses complete markers
(`IMAGE_MARKER_RE`) and holds back partial fragments (`MARKER_PART_RE`
matches an incomplete `[SHOW: …` prefix character by character), so a
marker never leaks into the visible narration. The art rises; the text
stays clean.

**Compositing.** A character image with meaningful alpha (alpha-channel
minimum < 250) is a cutout: bottom-centred, large, overlaid on the place
scene. An opaque character image is inset as a small framed thumbnail —
never stretched over the scene. Composites are built at original
resolution; only the model feed receives a downscaled copy.

**Why this is the durable part.** The protocol is source-agnostic: it does
not care whether the art is a curated asset or a fresh generation. The
model still decides what appears, in what combination, when. That is why
the protocol — not the fixed gallery — is the contribution: it survives the
evolution of image-source technology. The gallery was the
consistency mechanism for *now*, not the identity.

### 3.2 Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│  CLIENT  (qtapp/ — PySide6 presentation)                        │
│  MainWindow · StageView (fullscreen stage) · Expand popup       │
│  Card Maker · Mask Tool · Image Curator UI · theme (dark/bright)│
└──────────────────────────▲──────────────────────────────────────┘
                           │ Qt signals / method contract
┌──────────────────────────┴──────────────────────────────────────┐
│  BRIDGE  (qtapp/controller.py — StageController)                │
│  conversation state · prompt building · streaming + marker      │
│  filtering · paced playback · watch mode · catalog write-back   │
│  guard · context-budget metering                                │
│  threading: worker thread → queue → 60 ms pump → 30 ms replay   │
└──────────────────────────▲──────────────────────────────────────┘
                           │ plain Python calls
┌──────────────────────────┴──────────────────────────────────────┐
│  ENGINE CORE  (stage/ — pure Python, GUI-free)                  │
│  scene packs · catalog + LABEL protocol · prompts · segmentation│
│  imaging (fit/composite) · curation · cards · narrators ·       │
│  sharing (zip) · config · backends (demo / OpenAI-compatible)   │
└──────────────────────────▲──────────────────────────────────────┘
                           │ HTTPS / OpenAI-compatible API
┌──────────────────────────┴──────────────────────────────────────┐
│  MODELS  llama.cpp server · Ollama · LM Studio · vLLM · cloud   │
└─────────────────────────────────────────────────────────────────┘

  CONTENT (on disk):  scenes/<card>/ {images, catalog.json, scene.txt,
                      pack.json, narrator/}   +   narrator/ (global)
                      config.json (user settings, persisted)
```

The engine core never imports Qt. The bridge preserves the exact
attribute/method contract of the original tkinter application's non-GUI
half, so `stage/selftest.py` — unchanged across the GUI migration — guards
the Qt port.

### 3.3 The single-model play loop

This is the architectural answer to the local tax (§2.3). At play time the
client talks to **one** chat backend. The image model's work — if any —
happens *once, at authoring time* (curating a card offline, in batches,
human-in-the-loop), never per turn. The visual medium is carried by curated
fixed assets, so the hardware floor is whatever the user already runs for
chat — and the demo backend needs nothing at all.

One nuance, stated honestly: the chat model may receive gallery images as
*vision input* in context — that is the same model reading, not a second
model generating. The `keep_images_in_context` toggle controls whether they
stay in history. Because staging and narration come from one context, the
displayed scene cannot desync from the prose: the markers are parsed out of
the narrating model's own stream.

### 3.4 Threading and playback

`backend.respond()` runs on a worker thread and pushes
`("tok" | "ok" | "err" | "note", …)` items onto a queue; a 60 ms `QTimer`
pump moves them to the main thread; a second 30 ms playback timer reveals
the text at the configured `stream_speed` (chars/sec). This decouples model
latency from UI responsiveness and makes pause/resume/stop trivial: Stop
cuts the stream and keeps whatever was already written.

### 3.5 Trust: synthesis and the catalog guard

**Synthesize** bootstraps a card: the scene instruction and the *entire
gallery — attached as real images* — are injected in one briefing turn. The
model is told to hold them in context for the whole session and to label
every unlabelled image with a strict line protocol
(`LABEL: <file> | id | kind | description | tags`).

**The catalog guard** (`guard_rewrites`) protects curation from model whim
on write-back: any entry that existed before — matched by id **or** file
basename, so renames are caught — is restored to its old values whenever
the model's label record changed it. Brand-new entries are kept. Every
restoration is reported in chat, and a persistent rollback copy
(`catalog.json.bak`) holds the card exactly as it stood. The design
principle in code: *the model proposes; the curator disposes.*

### 3.6 Content model: scene cards

A scene card is one folder under `scenes/` — a portable, human-inspectable
artifact: plain text and images, no database.

```
scenes/<name>/
  pack.json      manifest: title, author, tags, pitch, opening hint
  catalog.json   [{id, file, kind: place|character, description, tags}, …]
  scene.txt      the scene instruction card: setting, mood, NPCs, rules
  narrator/      (optional) card-bundled narrator voices — override global
  *.png / *.jpg  the gallery images themselves
```

- **Discovery** is filesystem-only: cards are the subfolders of `scenes/`;
  switching rescans and reloads everything (catalog, gallery, narrator list).
- **Narrator voices** resolve *card-first*: a card's bundled `narrator/`
  folder overrides the global one, so a card's narrator always plays with
  its card.
- **Sharing** is one zip: `export_card_zip` archives the card verbatim
  under a single top-level folder (filtering `__MACOSX`, `.DS_Store`,
  `Thumbs.db`, `._*` junk and `*.bak` rollback copies); install is
  zip-slip-safe.
- **Legacy tolerance:** packs written before the `kind` field existed keep
  working (anything not exactly `"character"` is treated as `"place"`).

### 3.7 Curation pipeline

A dump of 100 generations becomes one coherent card through a staged vision
pipeline (`stage/curate.py` + the Curator UI):

1. **Batch screening** — images are shown to the model *in batches, as real
   pictures*, screened by a configurable cheap `caption` backend (separate
   `base_url`/`model`, thinking disabled).
2. **Decisions** — one line per image: `KEEP <n> | description | kind |
   reason` or `DROP <n> | … | reason`. Drops cite duplicates, bad
   generations, or off-theme weakness.
3. **Dedupe + overrides** — a decision cache plus dHash near-duplicate
   detection auto-drops; manual Keep/Drop overrides always win over the
   model.
4. **Final coherence pick** — a text-only pass selects the coherent subset.
5. **Apply** — keepers are copied into a new card; drops are **quarantined
   to `_rejected/`, never hard-deleted**; the chosen scene story is written
   to `scene.txt`.

This is where the image model's work is absorbed — offline, at authoring
time — so the play loop stays single-model (§3.3).

### 3.8 Presentation

- **Stage.** Art fills the view; narration floats over it on a scrim whose
  opacity is a live control (0–1, Ctrl+wheel / Ctrl+±/0), persisted and kept
  in sync across views. Drag pans, the wheel zooms, double-click re-fits;
  type-anywhere hidden prompt (Enter sends, Esc clears then exits);
  click-to-advance pages with an on-stage hint.
- **Fit is aspect-aware, never stretched** (`stage_fit_scale`): cover / fit /
  auto with a `crop_max` threshold; off-shape art gets clean letterbox bars.
  A "Fill screen / Original 1:1" chip toggles the mode; the on-screen bitmap
  is rebuilt **from the original** at exactly the size it occupies (PIL
  Lanczos to device pixels), and wheel-zoom re-renders from the original too.
  HiDPI: art is pre-scaled to the screen's device-pixel ratio.
- **Thinking pill.** While the model works, a separate accent-coloured panel
  floats above the narration showing the live tail of the model's reasoning
  (or "waiting for the model"); it is click-through and clears the instant
  reply text lands. It is never part of the story text.
- **Watch mode (autoplay).** The model runs everything — scene, cast, and
  the player character. Beats alternate; the player's move is generated and
  submitted automatically. The player watches the engine perform the scene.
- **Context-budget metering.** The status bar quotes what the *next*
  request will cost, measured from the actual payload — system prompt plus
  every history message, text and image parts alike. Vision tokens are
  priced at the size really sent (`image_max_side`) with a Qwen-VL-style
  encoder (~1 token per 28×28 px); when the server reports its own `usage`
  (llama.cpp, Ollama, vLLM) that exact number replaces the estimate; ⚠ past
  85%; hover shows the full breakdown.

### 3.9 Authoring toolchain

- **Card Maker** — create cards from a `pack.json` manifest; add/label/remove
  images (kind, description, tags); thumbnail preview; background removal on
  a worker thread; zip export/install; live gallery sync; **undo/redo of
  every card change** via checkpoint snapshots.
- **Mask tool** (node-editor style) — brush / eraser / magic-wand
  (right-drag erases), feathering, invert/clear, masks saved as plain PNGs
  (white = hidden); "Apply as transparent" writes a real cutout, repoints
  the catalog entry, and chains onto the result.
- **Segmentation** — `rembg` when installed (session cached; CPU or CUDA per
  the `segmentation_device` config key / the Card Maker's **Device:** box —
  a GPU this onnxruntime build cannot use falls back to CPU and says so in
  the log, and a rembg with no backend at all degrades instead of exiting
  the process); otherwise a flood-fill fallback that uses the image border's
  median colour as the background reference and marks only pixels
  **connected to the border** (connectivity keeps same-coloured subject
  regions from being eaten). A best-effort offline stand-in, not a
  replacement. The ~1 GB model is cached once per user in
  `%USERPROFILE%\.rembg`, shared by every venv on the machine.

### 3.10 Backends and tests

- **`openai_compatible`** — any OpenAI-shaped `/v1/chat/completions` server
  (OpenAI, OpenRouter, Ollama, LM Studio, llama.cpp, vLLM), with
  configurable sampling. Gallery images are attached as downscaled JPEG
  data URLs.
- **`demo`** — a fully offline scripted backend; the whole app, runs with no model.


### 3.11 Key configuration (`config.json`)

| Key | Meaning |
|---|---|
| `backend` | `demo` \| `openai_compatible` |
| `openai_compatible.*` | base_url, api_key, model, sampling parameters |
| `narrator` | active narrator voice (global or card-bundled) |
| `send_images_in_context` / `keep_images_in_context` | gallery attachment policy |
| `image_max_side` / `curate_image_max_side` | downscale limits for the model feed |
| `context_window` | 0 = hide budget; otherwise enables the status-bar meter |
| `caption.*` | cheap screening backend for the curator |
| `stage_view_alpha` | narration scrim opacity 0–1 (live-adjustable) |
| `stage_view_fit` / `stage_view_stretch` | cover/fit/auto; fill vs original 1:1 |
| `stage_show_thinking` | thinking pill on/off |
| `stream_speed` | playback speed, chars/sec |
| `watch_delay_seconds` / `watch_max_turns` | autoplay pacing |
| `theme` | `dark` \| `bright` |

`install.bat` seeds `config.json` from `config.example.json` on a fresh
machine and never overwrites an existing one.

---

## 4. Vision

### 4.1 Community: the user is a world builder

The client is not a dead end for players; it is a workshop.

- **Roleplay is bidirectional.** As a user you can make your own card/scene,
  play someone else's, and share either. Player and creator are the same
  person; the loop is make → play → share → make again.
- **For the generation artist, this is the actual shift.** Their output
  today is a dead end: scatter across folders, get posted one
  at a time and forgotten. Through the Curator + Card Maker + mask
  toolchain, that gallery becomes a **coherent, curated, playable world**.
  The artist stops emitting isolated pictures and starts building a place
  other people *inhabit and roleplay*. They become **another kind of artist
  — a world builder.**
- **Sharing is the mechanism that gives the art a life.** The curated card
  zips into a shareable file; anyone installs it and plays the world. The
  artist's work gains an existence it never had as scattered generations —
  it becomes an experience, performed by strangers, on their hardware.
- **Two creator roles, one loop:** the world builder (authors the scene)
  and the player-creator (plays it, and can build their own). The community
  is the traffic between them. "Scenes curated by others" (§2.1) becomes a
  lived reality, not a wish.

### 4.2 Limits

- The experience is **bounded by the card**: how well it is curated, and how
  well its catalog and instruction card match what the story needs. A weak
  card stages weakly. Quality follows content.
- **Staging reliability depends on the prompt/matching design** — the model
  must pick the right gallery entry every turn.
- **It depends on the model.** General chat models were never trained to be
  directors. Small local ones drop markers, mis-stage scenes, break the
  protocol. Much of today's ceiling is the ceiling of general models on this
  new task.

So: **not perfect — a beginning.** The contribution is the architecture (the
protocol, the curated-gallery model, the single-model play loop); the
experience quality grows with the cards and the models.

### 4.3 Training for the direction task

The most direct attack on the model-bounded limit (§4.2) is to train for the
task itself — and the task is unusually well-suited to it:

- The direction task is **well-defined**: scene state + catalog + history →
  narration + correct `[SHOW:]` markers.
- The grading signals are **cheap and automatic**: did the markers match the
  narration? did the two-marker protocol hold? was the right kind
  (place/character) selected? That is verifiable reward, not vibes.
- Data can be **bootstrapped**: from curated cards, generate staged
  sessions, verify and repair markers, and distil a large cloud model into a
  small local **director model**.
- The payoff attacks the exact limit that also hits hardware: a small,
  specialised model that stages *reliably* on constrained boxes.

Honest caveat: fine-tuning must serve the storytelling, and
this is roadmap, not current reality.

### 4.4 Positioning

Like its chat-first peers, Roleplay Stage is a **client**: local,
uncensored, card-driven AI roleplay. The category is shared; the niche is
not. Chat-first frontends treat art as decoration around a conversation;
Roleplay Stage treats the conversation as one input to a staged performance.

For players of visual novels and interactive drama, the stage is a familiar
surface; the novelty is that an LLM operates it live. And for the generation
artist, the card is a medium their images never had: a world, played by
others.

**The discipline of this project:** the protocol and the hierarchy are the
subject; the app is the evidence.

---

*Roleplay Stage — MIT License. Engine core: pure Python. Client:
PySide6 ≥ 6.6. Imaging: Pillow ≥ 10 (cutouts: `rembg[cpu]` or `rembg[gpu]`,
both optional).*
