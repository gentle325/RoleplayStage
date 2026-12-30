"""Prompt building, marker parsing and the marker/briefing constants.

IMAGE_MARKER_RE / MARKER_PART_RE recognise [SHOW: id] lines (complete or
mid-stream); BRIEFING_* / SYNTH_END are the gallery-injection prompt texts.
"""

import re


IMAGE_MARKER_RE = re.compile(r"\[SHOW:\s*([A-Za-z0-9_\-]+)\s*\]", re.IGNORECASE)


BRIEFING_INTRO = (
    "You are about to receive the SCENE GALLERY: every image the app can show, "
    "attached below as actual pictures (not just labels). Study each one "
    "carefully - note its look, mood, setting and lighting. Keep these images "
    "in your context for the whole session. When your narration matches one of "
    "them, output the marker line [SHOW: id] exactly as specified in the stage "
    "rules."
)


BRIEFING_END = (
    "That completes the gallery. Now begin the roleplay with an opening scene; "
    "add a [SHOW: id] marker only if the opening visually matches a gallery "
    "image."
)


SYNTH_END = (
    "Study everything above and hold it in your context for the whole "
    "session. FIRST, build the catalog:\n"
    "\n"
    "  - For every UNLABELED image, assign a new short lowercase id based on "
    "what the picture shows and reply with one label line in this format:\n"
    "\n"
    "      LABEL: <file> | id: <id> | kind: <place|character> | "
    "description: <one line describing what you actually see in the picture, "
    "never copied from the supplied text> | tags: <comma, separated, tags>\n"
    "\n"
    "  - For every LABELED image the card is already curated: keep the "
    "supplied id, kind, description and tags exactly as they are - do NOT "
    "rewrite them and do not emit a LABEL line for them (the app restores "
    "the card's own text if you do anyway). If a labeled picture clearly "
    "contradicts its entry - e.g. a person or creature filed as 'place', or "
    "a description that fits a different picture - say so in your "
    "acknowledgement line instead, so the player can fix it deliberately.\n"
    "\n"
    "kind is 'place' for a location/scene/background and 'character' for a "
    "person or creature that can be shown on top of a place. The kind you "
    "assign decides what the stage can draw later: the stage pairs a "
    "'character' image on top of a 'place' image, so a person, creature, NPC "
    "or monster mislabeled as 'place' disappears from the two-marker "
    "protocol. When labeling an UNLABELED image that prominently shows a "
    "person or creature, use kind: character - never default a figure to "
    "'place' just to be safe.\n"
    "\n"
    "THEN reply with one short line acknowledging the scene card (if one was "
    "given), then stop and wait - do not narrate the story yet."
)


# matches a partial/incomplete "[SHOW: ..." fragment held back while streaming
MARKER_PART_RE = re.compile(r"^\[S(\s*HO(\s*W(\s*:(\s*[A-Za-z0-9_\-]*)?)?)?)?$",
                            re.IGNORECASE)


# --- watch mode (autoplay) -------------------------------------------------
# Injected into the system prompt while watch mode is on: the model runs the
# scene, the cast AND the player character, and the app auto-continues after
# every reply so the user just watches.
WATCH_MODE_PROMPT = (
    "=== WATCH MODE (AUTOPLAY) ===\n"
    "The player has switched on WATCH MODE: they are watching, not typing. "
    "You run EVERYTHING - the scene, the cast, and the player character. "
    "Beats alternate, and you must play BOTH sides:\n"
    "- When a message tells you it is the player character's turn, reply "
    "with ONLY their next move: 1-3 sentences beginning with \"You\" - what "
    "they do or say, chosen to keep the story moving. No narration of the "
    "world, no other characters, no [SHOW:] markers.\n"
    "- When the player's move arrives as a normal user message, play the "
    "world and the cast: their reactions, the consequences, and the next "
    "real step of the plot.\n"
    "- NEVER ask the player a question that waits for an answer, and never "
    "offer numbered choices to pick from - the moves are decided and "
    "supplied automatically.\n"
    "- Keep raising [SHOW: id] markers exactly as the stage rules require; "
    "the art must keep rising with the auto-played story.\n"
    "- End each narration reply on a small hook or beat; the scene then "
    "continues on its own without any input from the player."
)

# the instruction sent between autoplay beats: its reply BECOMES the player's
# next move, which the app then submits as a real user turn
WATCH_ASK_PLAYER = (
    "(Watch mode: it is the player character's turn. Write ONLY their next "
    "action or spoken line - 1 to 3 sentences beginning with \"You\". No "
    "narration of the world, no other characters speaking, no [SHOW:] "
    "markers.)"
)


def build_system_prompt(images, character_text, watch=False):
    parts = [
        character_text.strip(),
        "",
        "=== SCENE IMAGE STAGE (VISUAL PRIORITY) ===",
        "A picture gallery is displayed next to the chat. Every image has an "
        "id and a kind: 'place' (a location, scene or background) or "
        "'character' (a person or creature). The stage is a first-class part "
        "of the story, not decoration: the visuals carry as much of the "
        "experience as your words, so marking the scene is MANDATORY.",
        "",
        "Marker line format - exactly this, on its own line:",
        "",
        "    [SHOW: id]",
        "",
        "EVERY-TURN CHECKLIST - run it BEFORE writing the narration, on "
        "every single reply, in this order:",
        "  1. PLACE: which location image matches where this turn happens? "
        "If yes -> [SHOW: place-id].",
        "  2. CHARACTER: which character image(s) appear, act, speak or are "
        "featured in this turn? If yes -> [SHOW: character-id] for EACH one.",
        "  If both match, output BOTH markers - the TWO-MARKER PROTOCOL: "
        "place FIRST, character SECOND, each on its own line. The stage then "
        "composites the character on top of the place (or insets it beside "
        "it). The pair is the point: the place alone is only half the scene.",
        "",
        "Rules:",
        "- Marker lines go FIRST, each on its own line, before any narration.",
        "- NEVER drop the character marker because you already emitted the "
        "place marker. If your narration shows or features a person or "
        "creature that has a character image, its marker MUST appear too - "
        "a forgotten character is a bug, not a style choice.",
        "- Every reply should carry at least one marker. Emit none only when "
        "the scene genuinely matches nothing in the gallery (pure thought, "
        "flashback abstraction, dream). When in doubt, mark.",
        "- At most TWO markers per reply, and never the same marker twice "
        "within a turn.",
        "- Only use an image whose description genuinely fits the scene; do "
        "not spam images every turn.",
        "- Never talk about the marker itself; just place it on its own line.",
        "- Begin the roleplay with an opening scene on your first reply, and "
        "mark that opening like any other turn.",
        "",
        "Available images:",
    ]
    places = sorted(i for i in images
                    if images[i].get("kind", "place") != "character")
    characters = sorted(i for i in images
                        if images[i].get("kind", "place") == "character")
    parts.append("  Locations (kind: place):")
    if places:
        for img_id in places:
            parts.append(f"- {img_id}: {images[img_id].get('description', '')}")
    else:
        parts.append("- (none)")
    parts.append("  Characters (kind: character):")
    if characters:
        for img_id in characters:
            parts.append(f"- {img_id}: {images[img_id].get('description', '')}")
    else:
        parts.append("- (none)")
    parts.append("")
    parts.append("FINAL REMINDER before you write: re-run the checklist. "
                 "Place marker first, character marker second. Do not reply "
                 "without checking both lists - especially the characters.")
    if watch:
        # last word wins: the autoplay contract comes after the stage rules
        parts.append("")
        parts.append(WATCH_MODE_PROMPT)
    return "\n".join(parts)


def parse_markers(text):
    """Return (cleaned_text, [ids]) from an LLM reply."""
    ids = [m.group(1).lower() for m in IMAGE_MARKER_RE.finditer(text)]
    cleaned = IMAGE_MARKER_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, ids


def load_character(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "You are a helpful roleplay narrator."
