# Roleplay Stage

> **v0.2 - two images, one stage.** Places and characters now rise together:
> transparent character cutouts composite over the place scene on a shared
> stage; rectangular art falls back to inset slots.

<p align="center">
  <img src="demo_web.gif" width="700" alt="Roleplay Stage - v0.1 demo mode">
</p>

A **visual-first roleplay engine**: the scene pack's gallery is the world.
The model sees every picture as image input, writes its own catalog from
what it saw, keeps the images in context, and raises the matching art
mid-reply - a `[SHOW: place]` line and, when a character is featured, a
`[SHOW: character]` line - as the narration unfolds. The image panel is a
**stage**: transparent cutouts composite over the place scene, rectangular
art falls back to inset slots - so the story is framed by the art, told
toward images that exist.

```
roleplay_stage.py     main app (chat + image stage)
make_demo_assets.py   generates demo scene images + a catalog.json
config.json           backend / model settings
characters/           one .txt per character (the LLM system prompt)
scenes/<scene_pack>/  one folder per scene pack:
    (images)          that pack's pictures (PNG/JPG/...)
    catalog.json      that pack's image catalog (id/kind/description/tags)
    scene.txt         that pack's scene instruction (setting, mood, rules)
```

## Run it

**Windows:** double-click `install.bat`, then `run.bat` (or `.venv\Scripts\python.exe roleplay_stage.py`).
**Linux / macOS:** `./install.sh`, then `.venv/bin/python roleplay_stage.py`.

Or, with Python and Pillow already available:

```
python roleplay_stage.py
```

The installer creates `config.json` from `config.example.json` on first
run (an existing `config.json` is left untouched). It starts in **demo
mode** (offline scripted backend) so you can test the full flow without
any API key. Type things like `visit the tavern`,
`walk into the forest`, `attack the dragon` and watch the images change.

## Scene packs

Every setting lives in its own self-contained folder under `scenes/`:

```
scenes/hogwarts/          scenes/harrowgate/
    images*.jpg               tavern.png, forest.png, ...
    catalog.json              catalog.json
    scene.txt                 scene.txt
```

- The **Scene** dropdown in the top bar switches packs. Selecting one
  reloads that pack's `catalog.json`, gallery and `scene.txt`; only the
  active pack's images are ever shown or sent to the model.
- The **↻** button next to the dropdown rescans `scenes/`: newly added
  packs appear in the menu, the active pack's catalog and `scene.txt` are
  reloaded, and if the active pack was deleted the app falls back to the
  first available one.
- `scene.txt` is the **scene instruction** - distinct from the character
  instructions in `characters/`. The character file is the LLM's persona/
  system prompt; `scene.txt` describes the setting (location, mood, NPCs,
  rules) and is injected into every request alongside the character file.
  The **Scene card** button opens and saves the active pack's `scene.txt`.
- On startup the app selects the first pack alphabetically; set
  `"scene": "hogwarts"` in `config.json` to prefer a specific one.
- New pack = new folder under `scenes/` with images, a `catalog.json`
  (or none - Synthesize creates it) and a `scene.txt`. Press **↻** (or
  restart) and it appears in the dropdown.

## Connect a real LLM

Edit `config.json` (created by the installer from `config.example.json`):

```json
{
  "backend": "openai_compatible",
  "openai_compatible": {
    "base_url": "http://localhost:11434/v1",   // Ollama
    "api_key": "ollama",
    "model": "llama3.1:8b",
    "temperature": 0.9
  }
}
```

Works with anything that speaks `/chat/completions`:

| Provider        | base_url                                  | api_key            |
|-----------------|-------------------------------------------|--------------------|
| **Unsloth Studio** | `http://127.0.0.1:8888/v1` | key from Settings > API |
| Ollama          | `http://localhost:11434/v1`               | `ollama`           |
| LM Studio       | `http://localhost:1234/v1`                | anything           |
| OpenAI          | `https://api.openai.com/v1`               | your OpenAI key    |
| OpenRouter      | `https://openrouter.ai/api/v1`            | your OR key        |
| llama.cpp server| `http://localhost:8080/v1`                | anything           |

Your sampling params (`top_p`, `top_k`, `min_p`, `repetition_penalty`,
`presence_penalty`) are all supported - any of them present in
`config.json > openai_compatible` are passed straight to the server.

## Vision: the model actually SEES the gallery (on command)
Press the **Synthesize** button whenever you want the model to learn the
scene: it sends the current **scene instruction** plus every picture in the
active scene pack `scenes/<scene>/`
- **including files that have no catalog entry yet** - as real image parts
(base64, downscaled to `image_max_side`, default 512px).

**Step 1 - the model labels the images and generates the catalog.** It
replies with exactly one line per picture:

```
LABEL: <file> | id: <id> | kind: <place|character> |
description: <what it sees> | tags: <a, b, c>
```

The app parses those lines, writes/updates the pack's
`scenes/<scene>/catalog.json` (new ids are added, existing ones can be
renamed or improved) and the new pictures immediately appear as gallery
buttons and in the system prompt. `kind` is `place` for a location or
background and `character` for a person/creature that can be shown on top
of a place; entries without a `kind` default to `place`, so v0.1 packs
keep working.

A `json` block with the same fields is accepted as a fallback format.

**Step 2** the model keeps everything in its context window for the whole
session (`keep_images_in_context: true`), so scene matching is based on
what it *saw*, not label guesses. Synthesis is a command, not automatic -
click it after changing cards, art, or mid-game. Requires a vision-capable
model; if the server rejects image parts the app automatically falls back
to text-only descriptions and tells you in chat.

Config knobs: `send_images_in_context` (attach images),
`keep_images_in_context` (retain in history), `image_max_side` (downscale).

**Clear** wipes the conversation, gallery view, thinking panel and scene
history and stays idle; press **Start** to begin (or restart) a session
with a fresh opening scene - no app restart needed.

## How the image triggering works

1. Every image in a pack's `scenes/<scene>/catalog.json` has an **id**, a
   **kind** (`place` or `character`) and a **description**.
2. The active pack's catalog is injected into the LLM's system prompt.
3. When the LLM decides the scene matches, it outputs marker lines as the
   **first lines** of its reply: `[SHOW: castle]` (the place), then - if a
   character is featured - `[SHOW: barkeep]` (place first, character
   second).
4. The app strips the markers from the chat and raises the art on the
   **stage** the moment the markers complete - i.e. at the beginning of the
   reply, before the narration streams in. A transparent character cutout
   composites over the place scene; rectangular art falls back to inset
   slots (place large, character as a portrait inset). A lone marker shows
   that image alone. The player can also click gallery buttons manually.

Optional: set `"auto_keyword_images": true` to also show an image whenever
the *player's* message contains one of an image's tags.

## Adding your own images

**Easiest way:** drop the file into the pack's `scenes/<scene>/` folder
and press **Synthesize** - the model looks at the new picture, gives it an
id, description and tags, and writes the catalog entry into that pack's
`catalog.json` (the picture then shows up in the gallery). Manual catalog
editing still works too:

1. Drop a PNG/JPG into `scenes/<scene>/`.
2. Add an entry to that pack's `scenes/<scene>/catalog.json`:

```json
{
  "id": "beach",
  "file": "beach.png",
  "kind": "place",
  "description": "A sunlit beach with palm trees at sunset.",
  "tags": ["beach", "ocean", "sunset", "shore"]
}
```

3. Restart the app or switch to the pack in the Scene dropdown. Write good,
   specific descriptions - that is what the LLM uses to decide when a scene
   is "appropriate" for the image. Set `"kind": "character"` for people and
   creatures meant to appear on top of a place; a transparent PNG cutout
   composites over the place art, while rectangular images (PNG or JPG)
   fall back to inset slots.

Tip: PNG/JPG both work. JPG needs Pillow - `install.bat` installs it via
`requirements.txt`, or run `pip install pillow`.

## License

MIT - see [LICENSE](LICENSE).
