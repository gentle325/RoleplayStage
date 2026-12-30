"""Headless selftest: `python roleplay_stage.py --selftest` must stay green.
Covers scene packs, catalog/label protocol, markers, backends, cutouts,
zip sharing and the card maker file operations.
"""

import json
import os
import shutil
import tempfile
import threading
import zipfile
try:  # the Qt frontend (this repo) or the old tkinter app (upstream)
    from .app import RoleplayApp
except ImportError:
    from qtapp.controller import StageController as RoleplayApp
from .backends import DemoBackend, OpenAICompatibleBackend
from .cards import MANIFEST_NAME, add_images_to_pack, catalog_id_for_file, create_pack, load_manifest, remove_from_catalog, repoint_catalog_file, save_manifest, set_catalog_kind, set_image_info
from .catalog import (apply_labels, guard_rewrites, load_catalog,
                      parse_label_lines, save_catalog, scan_unlabeled_images)
from .curate import (STORY_MARKER, apply_curation, list_source_images,
                     override_decision, parse_curation_lines, plan_batches,
                     story_prompt, write_scene_story)
from .images import (center_square_crop, compose_stage, content_text,
                     has_transparency, image_data_url, stage_fit_scale)
from .narrators import pack_narrators, resolve_narrator_path
from . import paths, segmentation
from .paths import SCENES_DIR
from .prompts import SYNTH_END, WATCH_ASK_PLAYER, build_system_prompt, load_character, parse_markers
from .scene import load_scene_instruction, resolve_scene, scene_dir, scene_dirs
from .segmentation import apply_alpha_mask, remove_background, remove_background_floodfill, wand_select
from .sharing import export_card_zip, install_card_zip


def selftest():
    scenes = scene_dirs()
    assert scenes, f"No scene packs found under {SCENES_DIR}"
    # This is a scene test, so pin the canonical demo pack instead of trusting
    # scenes[0]: an unrelated pack that happens to sort earlier (any name!)
    # must not shift the active scene out from under the assertions below.
    scene = "harrowgate"
    assert scene in scenes, (
        f"selftest needs the '{scene}' demo scene pack under {SCENES_DIR}; "
        f"found: {scenes}")
    images = load_catalog(scene)
    instr = load_scene_instruction(scene)
    print("scene packs:", scenes, "-> active:", scene)
    print("scene instruction loaded:", len(instr), "chars")
    print("catalog images:", sorted(images) or "(none)")
    assert images, f"No images in the '{scene}' scene pack."

    text = "Hello there\n[SHOW: tavern]\nBye [show: dragon]"
    cleaned, ids = parse_markers(text)
    assert ids == ["tavern", "dragon"], ids
    assert "[SHOW" not in cleaned
    print("marker parsing OK ->", ids)

    url = image_data_url(next(iter(images.values()))["file"], 256)
    assert url.startswith("data:image/jpeg;base64,") and len(url) > 1000
    assert content_text({"content": [{"type": "text", "text": "hi"}]}) == "hi"
    assert content_text({"content": "plain"}) == "plain"
    print("vision helpers OK")

    # --- stage thumbnail: center square crop keeps the MIDDLE -------------
    from PIL import Image as _PILImage
    src = _PILImage.new("RGB", (100, 60))
    src.putpixel((50, 30), (255, 0, 0))          # exact center pixel
    sq = center_square_crop(src)
    assert sq.size == (60, 60), sq.size
    assert sq.getpixel((30, 30)) == (255, 0, 0), "crop must keep the middle"
    assert center_square_crop(_PILImage.new("RGB", (40, 40))).size == (40, 40)
    print("center square crop OK (middle preserved)")

    # --- fullscreen stage fit: portrait/square letterbox, 16:9 untouched ----
    # matching aspect: cover == fit == 1.0 (no bars, no crop, no stretch)
    assert abs(stage_fit_scale(1920, 1080, 1920, 1080, "auto") - 1.0) < 1e-9
    # gentle mismatch (16:9 art on a 16:10 screen): stays cover, tiny crop
    s1610 = stage_fit_scale(1920, 1080, 1920, 1200, "auto")
    assert abs(s1610 - 1200 / 1080) < 1e-9 and s1610 > 1.0
    # 4:3 art on 16:9: within tolerance -> still cover (modest crop)
    s43 = stage_fit_scale(1024, 768, 1920, 1080, "auto")
    assert abs(s43 - 1920 / 1024) < 1e-9
    # portrait art on a landscape screen: LETTERBOX (fit), never a slice
    sp = stage_fit_scale(1080, 1920, 1920, 1080, "auto")
    assert abs(sp - 1080 / 1920) < 1e-9
    assert 1080 * sp <= 1920 + 1e-6 and 1920 * sp <= 1080 + 1e-6
    # square art on 16:9: letterboxes too
    sq = stage_fit_scale(1024, 1024, 1920, 1080, "auto")
    assert abs(sq - 1080 / 1024) < 1e-9
    assert 1024 * sq <= 1920 + 1e-6 and 1024 * sq <= 1080 + 1e-6
    # forced modes ignore the tolerance
    assert abs(stage_fit_scale(1080, 1920, 1920, 1080, "cover")
               - 1920 / 1080) < 1e-9
    assert abs(stage_fit_scale(1080, 1920, 1920, 1080, "fit")
               - 1080 / 1920) < 1e-9
    # degenerate sizes / junk never blow up
    assert stage_fit_scale(0, 0, 1920, 1080) == 1.0
    assert stage_fit_scale(1080, 1920, -5, 1080) == 1.0
    assert stage_fit_scale("a", 1920, 1920, 1080) == 1.0
    # one scale on both axes = never stretched, whatever the mode
    for mode in ("auto", "cover", "fit"):
        sc = stage_fit_scale(1080, 1920, 1920, 1080, mode)
        w, h = 1080 * sc, 1920 * sc
        assert abs((w / h) - (1080 / 1920)) < 1e-9, mode
    print("stage fit OK (portrait letterboxes, 16:9 untouched, never stretched)")

    demo = DemoBackend()
    demo.scene = scene   # synthesize against the pinned pack, not scenes[0]
    greet = demo.respond([{"role": "user", "content": "(Begin the scene.)"}])
    assert "[SHOW: tavern]" in greet
    assert greet.startswith("[SHOW: tavern]"), "marker must lead the reply"

    # marker at the START of a reply: id reported mid-stream, stripped from chat
    class _StreamDummy:
        _sbuf = ""
        _filter_stream = RoleplayApp._filter_stream
    sd = _StreamDummy()
    ev1 = sd._filter_stream("[SHOW: tavern]\nRain ham")
    assert ev1 == [("i", "tavern"), ("t", "\nRain ham")], ev1
    ev2 = sd._filter_stream("mers")
    assert ev2 == [("t", "mers")], ev2
    ev3 = sd._filter_stream("[SHOW: dr")      # partial marker held back
    assert ev3 == [], ev3
    ev4 = sd._filter_stream("agon]\nBoom")
    assert ev4 == [("i", "dragon"), ("t", "\nBoom")], ev4
    print("stream marker ordering OK (image raised mid-stream, in order)")
    kinds = []
    demo.respond([{"role": "user", "content": "visit the tavern"}],
                 on_token=lambda k, t: kinds.append(k))
    assert "reasoning" in kinds and kinds[-1] == "content", kinds
    fight = demo.respond([{"role": "user", "content": "I attack the dragon"}])
    assert "[SHOW: dragon]" in fight
    print("demo backend OK")

    # --- stop/cancel: a set cancel event truncates demo streaming ---------
    ev0 = threading.Event()
    ev0.set()
    assert demo.respond([{"role": "user", "content": "visit the tavern"}],
                        cancel=ev0) == "", "pre-cancelled must yield nothing"
    got = []
    ev = threading.Event()

    def _tok(k, t):
        got.append(t)
        if len(got) >= 5:          # cancel from INSIDE the stream, mid-reply
            ev.set()

    part = demo.respond([{"role": "user", "content": "visit the tavern"}],
                        on_token=_tok, cancel=ev)
    full = demo.SCENES[0][1]
    assert 0 < len(part) < len(full), (len(part), len(full))
    assert part == full[:len(part)], "partial must be a clean prefix"
    print("stop/cancel OK (kept", len(part), "of", len(full), "chars)")

    sp = build_system_prompt(images, "You are a test DM.")
    for img_id in images:
        assert f"- {img_id}:" in sp, img_id
    # the character-priority rules must survive: checklist, pair protocol,
    # anti-forgetting rule and the closing reminder
    assert "EVERY-TURN CHECKLIST" in sp
    assert "TWO-MARKER PROTOCOL" in sp
    assert "NEVER drop the character marker" in sp
    assert "FINAL REMINDER" in sp
    assert sp.index("FINAL REMINDER") > sp.index("Available images:"), \
        "the reminder must come after the image lists (recency)"
    print("system prompt OK (all image ids listed + character-priority rules)")

    for img_id, entry in images.items():
        assert os.path.exists(entry["file"]), entry["file"]
    print("all catalog files exist")

    # --- synthesis labeling: model labels images & generates the catalog ----
    unlabeled = scan_unlabeled_images(images, scene)
    print("unlabeled images on disk:",
          [os.path.basename(u) for u in unlabeled] or "(none)")
    known_files = {os.path.normcase(os.path.basename(e["file"]))
                   for e in images.values()}
    for u in unlabeled:
        assert os.path.normcase(os.path.basename(u)) not in known_files

    sample = ("Sure, here are the labels:\n"
              "LABEL: tavern.png | id: tavern | description: A cozy candlelit "
              "inn, upgraded wording | tags: tavern, inn, hearth\n"
              "- LABEL: images (2).jpg | id: keep_tower | description: A stone "
              "tower at dusk | tags: tower, dusk\n"
              "LABEL: forest.png | id: dark_woods | description: renamed | "
              "tags: woods\n")
    labels = parse_label_lines(sample)
    assert len(labels) == 3, labels
    assert labels[0]["id"] == "tavern"
    assert labels[0]["tags"] == ["tavern", "inn", "hearth"]
    assert labels[1]["id"] == "keep_tower"
    assert labels[2]["tags"] == ["woods"]

    merged, applied = apply_labels(images, labels, scene)
    assert merged["tavern"]["description"].endswith("upgraded wording")
    assert "keep_tower" in merged and merged["keep_tower"]["description"]
    assert "dark_woods" in merged and "forest" not in merged
    assert sorted(a[0] for a in applied) == ["dark_woods", "keep_tower", "tavern"]
    print("label parsing + catalog merge OK ->",
          sorted(i for i, _ in applied))

    # model referencing an image by its ID instead of its filename
    id_ref = parse_label_lines("LABEL: dragon | id: dragon | "
                               "description: Wyrm sighted | tags: wyrm")
    merged_id, applied_id = apply_labels(images, id_ref, scene)
    assert applied_id == [("dragon", False)], applied_id
    assert merged_id["dragon"]["description"] == "Wyrm sighted"
    assert merged_id["dragon"]["file"] == images["dragon"]["file"]
    print("id-referenced labels OK")

    jl = parse_label_lines('```json\n[{"file": "images.jpg", "id": "castle_day", '
                           '"description": "x", "tags": ["a", "b"]}]\n```')
    assert len(jl) == 1 and jl[0]["id"] == "castle_day" and jl[0]["tags"] == ["a", "b"]
    print("json label fallback OK")

    # --- synthesis guard: the curated card survives re-captioning ----------
    old_cat = {"tavern": {"id": "tavern", "file": "tavern.png",
                          "description": "A cozy candlelit inn.",
                          "tags": ["tavern", "inn"], "kind": "place"}}
    # model rewrites the description + tags of a labeled entry -> restored
    rewritten = {"tavern": dict(old_cat["tavern"],
                                description="A gloomy dive bar.",
                                tags=["bar"])}
    guarded, restored = guard_rewrites(old_cat, rewritten)
    assert guarded["tavern"]["description"] == "A cozy candlelit inn."
    assert guarded["tavern"]["tags"] == ["tavern", "inn"]
    assert [r[0] for r in restored] == ["tavern"]
    # model re-kinds a labeled entry (the dragon case) -> restored too
    rekin = {"tavern": dict(old_cat["tavern"], kind="character")}
    guarded2, restored2 = guard_rewrites(old_cat, rekin)
    assert guarded2["tavern"]["kind"] == "place" and restored2
    # a rename of a labeled entry is reverted: old id back, new id gone
    renamed = {"alehouse": dict(old_cat["tavern"])}
    guarded3, restored3 = guard_rewrites(old_cat, renamed)
    assert set(guarded3) == {"tavern"} and restored3[0][0] == "tavern"
    assert guarded3["tavern"]["description"] == "A cozy candlelit inn."
    # brand-new pictures are kept exactly as the model labeled them
    fresh = {"tavern": dict(old_cat["tavern"]),
             "keep_tower": {"id": "keep_tower", "file": "tower.png",
                            "description": "A stone tower.", "tags": [],
                            "kind": "place"}}
    guarded4, restored4 = guard_rewrites(old_cat, fresh)
    assert set(guarded4) == {"tavern", "keep_tower"} and not restored4
    # an untouched entry is not reported
    guarded5, restored5 = guard_rewrites(old_cat, {"tavern": dict(old_cat["tavern"])})
    assert not restored5 and guarded5 == old_cat
    print("catalog guard OK (rewrites/kinds/renames reverted, new pics kept)")

    demo_reply = demo.respond([{"role": "user",
                                "content": "briefing: " + SYNTH_END}])
    demo_labels = parse_label_lines(demo_reply)
    assert demo_labels, "demo synthesis produced no LABEL lines"
    demo_merged, _ = apply_labels(images, demo_labels)
    assert set(demo_merged) >= set(images), "demo labels lost existing ids"
    print("demo synthesis labeling OK ->", sorted(demo_merged))

    with tempfile.TemporaryDirectory() as td:
        tmp_cat = os.path.join(td, "catalog.json")
        first_id = sorted(demo_merged)[0]
        first = demo_merged[first_id]
        # copy the picture next to the temp catalog so it resolves on disk
        shutil.copy(first["file"], td)
        save_catalog([first], path=tmp_cat)
        reloaded = load_catalog(path=tmp_cat)
        assert set(reloaded) == {first_id}, (sorted(reloaded), first_id)
        # entries are stored as bare filenames, not absolute paths
        with open(tmp_cat, "r", encoding="utf-8") as f:
            saved = json.load(f)
        assert all(os.sep not in e["file"] and "/" not in e["file"]
                   for e in saved["images"])
    print("catalog save/load round trip OK")

    # scene-pack helpers operate on scenes/<scene>/ and scene.txt
    old_scenes_dir = paths.SCENES_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "testpack"))
            paths.SCENES_DIR = td
            assert scene_dirs() == ["testpack"], scene_dirs()
            assert resolve_scene() == "testpack"
            assert resolve_scene("testpack") == "testpack"
            assert scene_dir("testpack") == os.path.join(td, "testpack")
            assert load_scene_instruction("testpack") == ""
            with open(os.path.join(td, "testpack", "scene.txt"), "w",
                      encoding="utf-8") as f:
                f.write("A misty harbour at dawn.")
            assert load_scene_instruction("testpack") == "A misty harbour at dawn."
            first = next(iter(images.values()))
            shutil.copy(first["file"],
                        os.path.join(td, "testpack", os.path.basename(first["file"])))
            save_catalog([first], scene="testpack")
            assert os.path.exists(os.path.join(td, "testpack", "catalog.json"))
            reloaded = load_catalog(scene="testpack")
            assert set(reloaded) == {first["id"]}, sorted(reloaded)
            assert scan_unlabeled_images(reloaded, "testpack") == []
    finally:
        paths.SCENES_DIR = old_scenes_dir
    print("scene pack helpers OK")

    # --- kind: label parsing ------------------------------------------------
    kl = parse_label_lines(
        "LABEL: barkeep.png | id: barkeep | kind: character | "
        "description: A grumpy innkeeper | tags: npc\n"
        "LABEL: room.png | id: room | kind: nonsense | description: bad | "
        "tags: t\n"
        "LABEL: hall.png | id: hall | description: No kind at all | tags: t")
    assert len(kl) == 3, kl
    assert kl[0]["kind"] == "character", kl[0]
    assert kl[1]["kind"] == "place", kl[1]        # unknown kind -> place
    assert kl[2]["kind"] is None, kl[2]           # omitted -> None (preserved)
    jk = parse_label_lines('```json\n[{"file": "a.png", "id": "a", '
                           '"kind": "character", "description": "x", '
                           '"tags": ["y"]}]\n```')
    assert jk and jk[0]["kind"] == "character", jk
    print("kind parsing OK (explicit / unknown / omitted / json)")

    # --- kind: catalog merge, preservation, backward-compat default ---------
    km, ka = apply_labels(images, [kl[0]], scene)
    assert km["barkeep"]["kind"] == "character", km["barkeep"]
    legacy = {"hero": {"id": "hero",
                       "file": os.path.join(scene_dir(scene), "hero.png"),
                       "description": "x", "tags": [], "kind": "character"}}
    rel, _ = apply_labels(
        legacy, parse_label_lines("LABEL: hero.png | id: hero | "
                                  "description: updated | tags: t"), scene)
    assert rel["hero"]["kind"] == "character", "omitted kind must not demote"
    assert rel["hero"]["description"] == "updated"
    nm, _ = apply_labels({}, parse_label_lines("LABEL: a.png | id: newone | "
                                               "description: y | tags: t"),
                         scene)
    assert nm["newone"]["kind"] == "place", "new entry defaults to place"
    print("kind merge OK (character kept, omission preserves, default place)")

    # --- kind: load_catalog backward compat + save round trip ---------------
    with tempfile.TemporaryDirectory() as td:
        legacy_cat = os.path.join(td, "catalog.json")
        with open(os.path.join(td, "old.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        with open(legacy_cat, "w", encoding="utf-8") as f:
            json.dump({"images": [{"id": "old", "file": "old.png",
                                   "description": "d", "tags": []}]}, f)
        assert load_catalog(path=legacy_cat)["old"]["kind"] == "place"
        ent = {"id": "keeper", "file": os.path.join(td, "old.png"),
               "description": "d", "tags": ["t"], "kind": "character"}
        save_catalog([ent], path=legacy_cat)
        with open(legacy_cat, "r", encoding="utf-8") as f:
            raw = json.load(f)
        assert raw["images"][0]["kind"] == "character", raw
        back = load_catalog(path=legacy_cat)
        assert back["keeper"]["kind"] == "character"
    print("kind backward compat OK (missing -> place; character round-trips)")

    # --- two-marker protocol: place raised first, character second ----------
    sd2 = _StreamDummy()
    ev = sd2._filter_stream("[SHOW: tavern]\n[SHOW: barkeep]\nThe doors open.")
    assert [e for e in ev if e[0] == "i"] == [("i", "tavern"),
                                              ("i", "barkeep")], ev
    joined = "".join(e[1] for e in ev if e[0] == "t")
    assert "SHOW" not in joined and "tavern" not in joined
    assert "barkeep" not in joined and "The doors open." in joined
    assert sd2._sbuf == ""
    sd3 = _StreamDummy()      # the second marker is held back while partial
    ev1 = sd3._filter_stream("[SHOW: tavern]\n[SHOW: bar")
    assert ev1 == [("i", "tavern"), ("t", "\n")], ev1
    assert sd3._sbuf == "[SHOW: bar"
    ev2 = sd3._filter_stream("keep]\nHi")
    assert ev2 == [("i", "barkeep"), ("t", "\nHi")], ev2
    cleaned2, ids2 = parse_markers("[SHOW: tavern]\n[SHOW: barkeep]\nHi")
    assert ids2 == ["tavern", "barkeep"], ids2
    assert "SHOW" not in cleaned2
    print("two-marker ordering OK (place first, character second, both stripped)")

    # --- marker routing by kind (dual-image stage) ---------------------------
    class _RouterDummy:
        _show_marker_image = RoleplayApp._show_marker_image

        def __init__(self):
            self.images = {
                "tavern": {"id": "tavern", "file": "t.png", "kind": "place",
                           "description": "Inn", "tags": []},
                "castle": {"id": "castle", "file": "c.png", "kind": "place",
                           "description": "Keep", "tags": []},
                "barkeep": {"id": "barkeep", "file": "b.png",
                            "kind": "character", "description": "Innkeeper",
                            "tags": []},
            }
            self._turn_shown = set()
            self._stage_place = None
            self.shown = []
            self.notes = []

        def show_image(self, entry):
            self.shown.append(("single", entry["id"]))

        def show_stage_pair(self, place, char):
            self.shown.append(("pair", place["id"], char["id"]))

        def append(self, who, text):
            self.notes.append(text)

    rd = _RouterDummy()
    rd._show_marker_image("tavern")
    rd._show_marker_image("barkeep")
    assert rd.shown == [("single", "tavern"),
                        ("pair", "tavern", "barkeep")], rd.shown
    rd._show_marker_image("barkeep")            # dedup within the turn
    assert len(rd.shown) == 2, rd.shown
    rd._turn_shown = set()                      # next turn: new place resets
    rd._show_marker_image("castle")
    assert rd.shown[-1] == ("single", "castle")
    assert rd._stage_place["id"] == "castle"
    rd2 = _RouterDummy()
    rd2._show_marker_image("barkeep")           # character alone: shown alone
    assert rd2.shown == [("single", "barkeep")], rd2.shown
    rd3 = _RouterDummy()
    rd3._show_marker_image("ghost")
    assert rd3.shown == [] and any("ghost" in n for n in rd3.notes), rd3
    print("marker routing OK (place backdrop, character pair/alone, dedup)")

    # --- dual-stage compositing (needs Pillow) ------------------------------
    from PIL import Image, ImageDraw
    with tempfile.TemporaryDirectory() as td:
        place_p = os.path.join(td, "place.png")
        Image.new("RGB", (300, 200), (40, 60, 90)).save(place_p)
        char_p = os.path.join(td, "char.png")
        char = Image.new("RGBA", (120, 180), (0, 0, 0, 0))
        ImageDraw.Draw(char).rectangle([(20, 20), (100, 160)],
                                       fill=(200, 60, 60, 255))
        char.save(char_p)
        jpg_p = os.path.join(td, "place.jpg")
        Image.new("RGB", (80, 80), (10, 20, 30)).save(jpg_p)
        assert has_transparency(char_p) is True
        assert has_transparency(place_p) is False
        assert has_transparency(jpg_p) is False
        for overlay in (True, False):
            comp = compose_stage(place_p, char_p, overlay)
            assert comp.size == (300, 200) and comp.mode == "RGBA", overlay
    print("dual-stage compositing OK")

    # --- card maker file ops --------------------------------------------------
    old_scenes_dir = paths.SCENES_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            paths.SCENES_DIR = td
            folder = create_pack("testcard")
            assert os.path.isdir(folder)
            assert os.path.exists(os.path.join(folder, MANIFEST_NAME))
            for bad in ("", "   ", "a/b", "a\\b", "."):
                try:
                    create_pack(bad)
                    raise AssertionError(f"create_pack accepted {bad!r}")
                except ValueError:
                    pass
            saved = save_manifest({"title": "Harbour", "author": "someone",
                                   "tags": "dawn, docks",
                                   "pitch": "A dock at dawn"},
                                  scene="testcard")
            assert saved["tags"] == ["dawn", "docks"], saved
            m = load_manifest("testcard")
            assert m["title"] == "Harbour" and m["author"] == "someone"
            assert m["tags"] == ["dawn", "docks"]
            assert m["pitch"] == "A dock at dawn"
            assert "license" not in saved and "license" not in m
            src = next(iter(images.values()))["file"]
            added = add_images_to_pack([src], "testcard", kind="character")
            assert len(added) == 1, added
            base, rid = added[0]
            assert os.path.exists(os.path.join(td, "testcard", base))
            cat = load_catalog(scene="testcard")
            assert cat[rid]["kind"] == "character", cat[rid]
            assert catalog_id_for_file("testcard", base) == rid
            assert set_catalog_kind("testcard", rid, "place") is True
            assert load_catalog(scene="testcard")[rid]["kind"] == "place"
            assert remove_from_catalog("testcard", rid) is True
            assert rid not in load_catalog(scene="testcard")
            assert remove_from_catalog("testcard", rid) is False
            added2 = add_images_to_pack([src], "testcard", kind="character")
            assert len(added2) == 1 and added2[0][1] == rid
            assert load_catalog(scene="testcard")[rid]["kind"] == "character"

            # set_image_info: the detail panel's write path - updates the
            # entry a file maps to (creator-written description/tags/kind)
            img_id, created = set_image_info(
                "testcard", base, description="A red harbour crane at dusk",
                tags="crane, harbour; dusk", kind="place")
            assert created is False and img_id == rid, (img_id, created)
            e = load_catalog(scene="testcard")[img_id]
            assert e["description"] == "A red harbour crane at dusk", e
            assert e["tags"] == ["crane", "harbour", "dusk"], e
            assert e["kind"] == "place", e

            # unlabeled image -> creates a new entry, id from the file name
            stray = os.path.join(td, "testcard", "Stray Shot!!.png")
            Image.new("RGB", (8, 8)).save(stray)
            img_id2, created2 = set_image_info("testcard", "Stray Shot!!.png",
                                               description="x", tags="a; b")
            assert created2 and img_id2 == "stray_shot", (img_id2, created2)
            e2 = load_catalog(scene="testcard")[img_id2]
            assert e2["tags"] == ["a", "b"] and e2["kind"] == "place"
            assert os.path.basename(e2["file"]) == "Stray Shot!!.png"

            # id collision with an entry pointing at ANOTHER file -> unique
            stray2 = os.path.join(td, "testcard", "stray_shot.png")
            Image.new("RGB", (8, 8)).save(stray2)
            img_id3, created3 = set_image_info("testcard", "stray_shot.png")
            assert created3 and img_id3 == "stray_shot_2", (img_id3, created3)
            cat3 = load_catalog(scene="testcard")
            assert cat3[img_id2]["description"] == "x"   # untouched
            assert catalog_id_for_file("testcard", "stray_shot.png") == img_id3

            # no selection -> ValueError
            try:
                set_image_info("testcard", "")
                raise AssertionError("set_image_info accepted an empty file")
            except ValueError:
                pass
    finally:
        paths.SCENES_DIR = old_scenes_dir
    print("card maker file ops OK (packs, manifests, add/kind/remove, "
          "image info)")

    # --- segmentation: transparent-background cutouts ------------------------
    with tempfile.TemporaryDirectory() as td:
        subj = os.path.join(td, "subj.png")
        sim = Image.new("RGB", (120, 120), (240, 240, 240))
        ImageDraw.Draw(sim).rectangle([(30, 30), (90, 90)], fill=(200, 40, 40))
        sim.save(subj)
        out = remove_background_floodfill(subj)
        assert out.endswith("_cutout.png") and has_transparency(out), out
        with Image.open(out) as cim:
            assert cim.mode == "RGBA"
            assert cim.getpixel((5, 5))[3] == 0, "background must be transparent"
            assert cim.getpixel((60, 60))[3] == 255, "subject must stay opaque"
        # an already-transparent file is a no-op
        out2, engine2 = remove_background(out)
        assert engine2 == "already" and out2 == out
        # dispatch: rembg when installed, built-in flood fill otherwise
        try:
            import importlib.util
            have_rembg = importlib.util.find_spec("rembg") is not None
        except Exception:
            have_rembg = False
        try:
            out3, engine3 = remove_background(subj)
        except Exception as e:
            # rembg present but broken here (e.g. an offline model download)
            assert have_rembg, f"unexpected segmentation failure: {e}"
            print("  (rembg failed here:", str(e)[:60], "- using flood fill)")
            out3, engine3 = remove_background_floodfill(subj), "floodfill"
        assert engine3 in ("rembg", "floodfill") and has_transparency(out3)
        if engine3 == "floodfill":
            # any silent degradation must carry an explanation for the UI
            assert segmentation._REMBG_ERROR, ("flood-fill fallback must record why "
                                               "rembg was unavailable")
            assert "rembg" in segmentation._REMBG_ERROR.lower()
        # catalog repointing for cutouts
        old_sd = paths.SCENES_DIR
        try:
            paths.SCENES_DIR = td
            create_pack("cutpack")
            src = next(iter(images.values()))["file"]
            base, rid = add_images_to_pack([src], "cutpack",
                                           kind="character")[0]
            cut = os.path.join(td, "cutpack", "cutout.png")
            Image.new("RGBA", (32, 32), (255, 0, 0, 0)).save(cut)
            assert repoint_catalog_file("cutpack", base, cut) is True
            assert os.path.basename(
                load_catalog(scene="cutpack")[rid]["file"]) == "cutout.png"
            assert repoint_catalog_file("cutpack", "nope.png", cut) is False
        finally:
            paths.SCENES_DIR = old_sd
    print(f"segmentation OK (transparent cutout; rembg installed: {have_rembg})")

    # --- curator: batching, decision parsing, apply ------------------------
    numbered = list(enumerate(["a.png", "b.png", "c.png"], 1))
    assert plan_batches(numbered, 2) == [[(1, "a.png"), (2, "b.png")],
                                         [(3, "c.png")]]
    parsed = parse_curation_lines(
        "KEEP 1 | A red crane at dusk. | kind: character | fits the card\n"
        "DROP 2 | near-duplicate of 1 | bad hands\n"
        "[3] KEEP | ok | reason\n"
        "Image 1: KEEP | corrected again | reason\n"
        "KEEP 4 | x | kind: character | y\n"
        "maybe keep 1 | not a decision line\n")
    assert parsed[1]["decision"] == "KEEP" and parsed[1]["kind"] is None
    assert parsed[1]["description"] == "corrected again"    # last wins
    assert parsed[2]["decision"] == "DROP" and parsed[2]["kind"] is None
    assert parsed[3]["decision"] == "KEEP"
    assert parsed[4]["kind"] == "character"
    assert len(parsed) == 4
    print("curator parsing OK (keep/drop, kind, last-wins, junk ignored)")

    old_sd = paths.SCENES_DIR
    try:
        td2 = tempfile.mkdtemp()
        paths.SCENES_DIR = td2
        src = os.path.join(td2, "src")
        os.makedirs(src)
        for nm in ("p1.png", "p2.png", "c1.png"):
            Image.new("RGB", (8, 8)).save(os.path.join(src, nm))
        files = list_source_images(src)
        assert [os.path.basename(f) for f in files] == [
            "c1.png", "p1.png", "p2.png"], files
        dec = {1: {"decision": "KEEP", "description": "d", "kind": "character",
                   "reason": ""},
               2: {"decision": "KEEP", "description": "d", "kind": "place",
                   "reason": ""},
               3: {"decision": "DROP", "description": "d", "kind": None,
                   "reason": "dup"}}
        res = apply_curation(src, dec, files, "curated")
        assert res["kept"] == 2 and res["dropped"] == 1, res
        cat = load_catalog(scene="curated")
        kinds = {os.path.basename(e["file"]): e["kind"] for e in cat.values()}
        assert kinds == {"c1.png": "character", "p1.png": "place"}, kinds
        assert os.path.exists(os.path.join(src, "_rejected", "p2.png"))
        assert not os.path.exists(os.path.join(src, "p2.png"))
    finally:
        paths.SCENES_DIR = old_sd
        shutil.rmtree(td2, ignore_errors=True)
    print("curator apply OK (keepers copied by kind, drops quarantined)")

    demo2 = DemoBackend()
    demo2.scene = scene
    msg = [{"role": "user", "content": [{"type": "text", "text":
           "=== IMAGE CURATION ===\n\nImage 1: a.png\nImage 2: b.png\n"
           "Image 3: c.png"}]}]
    got = parse_curation_lines(demo2.respond(msg))
    assert len(got) == 3 and all(v["decision"] in ("KEEP", "DROP")
                                 for v in got.values()), got
    fmsg = [{"role": "user", "content": [{"type": "text", "text":
            "=== CURATION FINAL PICK ===\n\n1 | d | kind: place | r\n"
            "2 | d | kind: place | r\n3 | d | kind: place | r"}]}]
    assert parse_curation_lines(demo2.respond(fmsg))
    print("curator demo backend OK (scripted screening + final pick)")

    # --- curator speed passes: dHash dedupe + decision cache ---------------
    from .curate import (CACHE_NAME, best_of_group, content_key, dhash,
                         find_near_duplicates, hamming, load_cache,
                         save_cache)
    with tempfile.TemporaryDirectory() as td3:
        # a smooth gradient picture and a resized variant of it
        g = Image.new("RGB", (96, 64))
        for x in range(96):
            for y in range(64):
                g.putpixel((x, y), (x * 2, y * 3, 128))
        pa = os.path.join(td3, "orig.png")
        g.save(pa)
        pb = os.path.join(td3, "variant_small.png")
        g.resize((48, 32)).save(pb)
        # a genuinely different picture: hard black/white checkerboard
        cb = Image.new("RGB", (64, 64), "black")
        d = ImageDraw.Draw(cb)
        for yy in range(0, 64, 8):
            for xx in range(0, 64, 8):
                if (xx // 8 + yy // 8) % 2 == 0:
                    d.rectangle([xx, yy, xx + 7, yy + 7], fill="white")
        pc = os.path.join(td3, "other.png")
        cb.save(pc)
        # dHash: the resized variant is near-identical, the checker is not
        assert hamming(dhash(pa), dhash(pb)) <= 6, dhash(pa) ^ dhash(pb)
        assert hamming(dhash(pa), dhash(pc)) > 12
        # grouping finds the variant pair only; the representative is the
        # largest file (the quality proxy)
        groups = find_near_duplicates([pa, pb, pc])
        assert len(groups) == 1, groups
        grp = groups[0]
        assert set(grp) == {pa, pb}, grp
        rep = best_of_group(grp)
        assert rep in grp
        assert os.path.getsize(rep) == max(os.path.getsize(p) for p in grp)
        # content keys: stable for identical bytes, distinct across files
        assert content_key(pa) == content_key(pa)
        assert content_key(pa) != content_key(pc)
        assert content_key(os.path.join(td3, "missing.png")) == ""
        # cache round trip + corrupt-cache tolerance
        cp = os.path.join(td3, CACHE_NAME)
        assert load_cache(cp) == {}
        entry = {"decision": "KEEP", "description": "a gradient",
                 "kind": "place", "reason": "fits the theme"}
        assert save_cache(cp, {content_key(pa): entry})
        assert load_cache(cp) == {content_key(pa): entry}
        with open(cp, "w", encoding="utf-8") as f:
            f.write("{corrupt!")
        assert load_cache(cp) == {}
    print("curator speed passes OK (dHash dedupe, representative, cache)")

    # --- caption pass: per-call overrides on the backends -------------------
    # the demo backend accepts (and ignores) model/max_tokens/no_think so
    # every caller can use one code path
    demo3 = DemoBackend()
    demo3.scene = scene
    out = demo3.respond([{"role": "user", "content": "visit the tavern"}],
                        model="tiny", max_tokens=200, no_think=True)
    assert "[SHOW: tavern]" in out, out
    # the real backend builds the payload with the overrides applied
    fb = OpenAICompatibleBackend({"openai_compatible": {
        "base_url": "http://x/v1", "model": "big-model", "max_tokens": 999,
        "temperature": 0.7}})
    p = fb._payload([{"role": "user", "content": "hi"}])
    assert p["model"] == "big-model" and p["max_tokens"] == 999
    assert p["temperature"] == 0.7 and "chat_template_kwargs" not in p
    p = fb._payload([{"role": "user", "content": "hi"}], model="tiny-vlm",
                    max_tokens=600, no_think=True)
    assert p["model"] == "tiny-vlm", p["model"]
    assert p["max_tokens"] == 600
    assert p["chat_template_kwargs"] == {"enable_thinking": False}, p
    print("caption pass OK (backend overrides, thinking toggle payload)")

    # --- curator: manual toggles + story pass ------------------------------
    dec2 = {1: {"decision": "KEEP", "description": "crane", "kind": "character",
                "reason": "fits"}}
    d = override_decision(dec2, 1, "DROP")
    assert d["decision"] == "DROP" and d["description"] == "crane"
    assert d["kind"] == "character" and d["reason"] == "manual override"
    override_decision(dec2, 9, "KEEP")          # index with no prior decision
    assert dec2[9]["decision"] == "KEEP" and dec2[9]["kind"] is None
    override_decision(dec2, 9, "DROP")          # repeated toggle: last wins
    assert dec2[9]["decision"] == "DROP"
    sp = story_prompt(["1 | crane | kind: character | fits"], "harbour town")
    assert STORY_MARKER in sp and "1 | crane" in sp and "harbour town" in sp
    print("curator toggle + story prompt OK (last wins, model info kept)")

    seen = []
    story = demo2.respond(
        [{"role": "user", "content": [{"type": "text", "text": sp}]}],
        on_token=lambda k, t: seen.append((k, t)))
    assert story.strip() and "harbour town" in story, story
    kinds_seen = {k for k, _ in seen}
    assert "reasoning" in kinds_seen and "content" in kinds_seen, kinds_seen
    assert "".join(t for k, t in seen if k == "content") == story
    print("curator demo story OK (thinking + output tokens streamed)")

    old_sd3 = paths.SCENES_DIR
    try:
        td3 = tempfile.mkdtemp()
        paths.SCENES_DIR = td3
        p = write_scene_story("A harbour town at dusk.", "storypack")
        assert p.endswith("scene.txt") and os.path.exists(p)
        assert load_scene_instruction("storypack").strip() == \
            "A harbour town at dusk."
        try:
            write_scene_story("x", "bad/name")
            raise AssertionError("bad pack name accepted")
        except ValueError:
            pass
    finally:
        paths.SCENES_DIR = old_sd3
        shutil.rmtree(td3, ignore_errors=True)
    print("write_scene_story OK (scenes/<pack>/scene.txt, name validated)")

    # --- mask tool: wand selection + brush mask -> real alpha ---------------
    with tempfile.TemporaryDirectory() as td:
        mp = os.path.join(td, "maskme.png")
        sim = Image.new("RGB", (120, 80), (230, 230, 230))
        ImageDraw.Draw(sim).rectangle([(20, 20), (60, 60)], fill=(200, 40, 40))
        sim.save(mp)
        # magic wand: connected-to-seed colour selection, tolerance-aware
        sel = wand_select(sim, 5, 5, tolerance=20)
        assert len(sel) == 120 * 80
        assert sel[0] == 255 and sel[5 * 120 + 5] == 255    # background
        assert sel[40 * 120 + 40] == 0                      # red subject
        assert all(v == 255 for v in wand_select(sim, 5, 5, tolerance=200))
        # brush mask -> real alpha (top half of the picture)
        m = Image.new("L", (120, 80), 0)
        ImageDraw.Draw(m).rectangle([(0, 0), (119, 39)], fill=255)
        out = apply_alpha_mask(mp, m)
        assert out.endswith("_masked.png") and has_transparency(out), out
        with Image.open(out) as im:
            assert im.mode == "RGBA"
            assert im.getpixel((60, 10))[3] == 0        # painted: transparent
            assert im.getpixel((60, 70))[3] == 255     # unpainted: opaque
        # a differently sized mask is resized to the picture
        out_small = apply_alpha_mask(
            mp, m.resize((60, 40)), out_path=os.path.join(td, "s.png"))
        with Image.open(out_small) as im:
            assert im.getpixel((30, 5))[3] == 0
            assert im.getpixel((30, 70))[3] == 255
        # feather softens the edge (mid alpha values at the boundary)
        out_f = apply_alpha_mask(mp, m, feather=6,
                                 out_path=os.path.join(td, "f.png"))
        with Image.open(out_f) as im:
            assert 0 < im.getpixel((60, 40))[3] < 255
        # strength caps how transparent the selection gets
        out_s = apply_alpha_mask(mp, m, strength=100,
                                 out_path=os.path.join(td, "st.png"))
        with Image.open(out_s) as im:
            assert im.getpixel((60, 10))[3] == 255 - (255 * 100 // 255)
        # an empty mask is an error, not a silent no-op
        try:
            apply_alpha_mask(mp, Image.new("L", (120, 80), 0),
                             out_path=os.path.join(td, "e.png"))
            raise AssertionError("empty mask should raise")
        except RuntimeError:
            pass
        # existing alpha is multiplied, not replaced: mask a cutout further
        cut = os.path.join(td, "cut.png")
        Image.new("RGBA", (120, 80), (200, 40, 40, 128)).save(cut)
        out_a = apply_alpha_mask(cut, m, out_path=os.path.join(td, "a.png"))
        with Image.open(out_a) as im:
            assert im.getpixel((60, 10))[3] == 0        # painted: gone
            assert im.getpixel((60, 70))[3] == 128     # original alpha kept
        # the masked file can itself be cut out further (engine dispatch)
        out2, engine2 = remove_background(out_a)
        assert engine2 == "already" and out2 == out_a
    print("mask tool OK (wand select, alpha mask, resize, feather, strength)")

    # --- bundled narrators: a pack ships its own voice -----------------------
    class _VarShim:
        def __init__(self, value=""):
            self._v = value

        def get(self):
            return self._v

        def set(self, v):
            self._v = v

    class _ComboShim:
        def __init__(self):
            self.values = None

        def configure(self, values=None):
            self.values = values

    class _NarrDummy:
        _refresh_narrators = RoleplayApp._refresh_narrators

        def __init__(self, scene, pref):
            self.scene = scene
            self.config = {"narrator": pref}
            self.char_var = _VarShim("")
            self.char_files = []
            self.char_combo = _ComboShim()
            self.notes = []

        def append(self, who, text):
            self.notes.append(text)

    class _CharDummy:
        _character_prompt = RoleplayApp._character_prompt

        def __init__(self, name, scene):
            self._char_name, self.scene = name, scene

    old_sd, old_nd = paths.SCENES_DIR, paths.NARRATOR_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            paths.SCENES_DIR = os.path.join(td, "scenes")
            paths.NARRATOR_DIR = os.path.join(td, "narrator")
            os.makedirs(os.path.join(td, "scenes", "npack", "narrator"))
            os.makedirs(os.path.join(td, "scenes", "plainpack"))
            os.makedirs(paths.NARRATOR_DIR)
            with open(os.path.join(td, "scenes", "npack", "narrator",
                                   "voice.txt"), "w", encoding="utf-8") as f:
                f.write("Dark harbourmaster of npack.")
            with open(os.path.join(td, "narrator", "narrator_dm.txt"), "w",
                      encoding="utf-8") as f:
                f.write("Cheerful global DM.")
            # pack listing: bundled voices vs. none
            assert pack_narrators("npack") == ["voice.txt"]
            assert pack_narrators("plainpack") == []
            # resolution: pack first, .txt auto-appended, global fallback
            pack_path = resolve_narrator_path("voice.txt", "npack")
            assert pack_path.endswith(os.path.join("scenes", "npack",
                                                   "narrator", "voice.txt"))
            assert resolve_narrator_path("voice", "npack") == pack_path
            assert resolve_narrator_path("narrator_dm.txt", "npack").endswith(
                os.path.join("narrator", "narrator_dm.txt"))
            assert resolve_narrator_path("ghost.txt", "npack") == ""
            assert resolve_narrator_path("", "npack") == ""
            # the same name in both folders: the PACK copy wins while active
            with open(os.path.join(td, "narrator", "voice.txt"), "w",
                      encoding="utf-8") as f:
                f.write("Global voice of the same name.")
            assert load_character(resolve_narrator_path("voice.txt", "npack")) \
                == "Dark harbourmaster of npack."
            assert load_character(
                resolve_narrator_path("voice.txt", "plainpack")) \
                == "Global voice of the same name."
            # _character_prompt routes through the pack-first resolution
            assert _CharDummy("voice.txt", "npack")._character_prompt() \
                == "Dark harbourmaster of npack."
            assert _CharDummy("voice.txt", "plainpack")._character_prompt() \
                == "Global voice of the same name."
            assert _CharDummy("", "npack")._character_prompt().startswith(
                "You are a roleplay narrator.")
            # _refresh_narrators: pack voices lead AND take the slot, even
            # over the config preference (the card's narrator ships with it)
            d = _NarrDummy("npack", "narrator_dm.txt")
            RoleplayApp._refresh_narrators(d, announce=True)
            assert d.char_files == ["voice.txt", "narrator_dm.txt"], d.char_files
            assert d.char_var.get() == "voice.txt", d.char_var.get()
            assert d.char_combo.values == d.char_files
            assert any("bundles narrator" in n for n in d.notes), d.notes
            # a preference that exists nowhere changes nothing either
            d2 = _NarrDummy("npack", "ghost.txt")
            RoleplayApp._refresh_narrators(d2, announce=False)
            assert d2.char_var.get() == "voice.txt", d2.char_var.get()
            assert not d2.notes
            # a selection that is already the pack voice survives the refresh
            d5 = _NarrDummy("npack", "narrator_dm.txt")
            d5.char_var.set("voice.txt")
            RoleplayApp._refresh_narrators(d5, announce=False)
            assert d5.char_var.get() == "voice.txt"
            # a pack WITHOUT bundled voices: global folder, config pref wins
            d3 = _NarrDummy("plainpack", "ghost.txt")
            RoleplayApp._refresh_narrators(d3, announce=False)
            assert d3.char_files == ["narrator_dm.txt", "voice.txt"], d3.char_files
            assert d3.char_var.get() == "narrator_dm.txt"
            assert not any("bundles" in n for n in d3.notes)
            d4 = _NarrDummy("plainpack", "voice.txt")
            RoleplayApp._refresh_narrators(d4, announce=False)
            assert d4.char_var.get() == "voice.txt"
    finally:
        paths.SCENES_DIR = old_sd
        paths.NARRATOR_DIR = old_nd
    print("bundled narrators OK (pack overrides global, dropdown, pref fallback)")

    # --- card zips: export / install / collision / flat / zip-slip -----------
    old_sd = paths.SCENES_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            paths.SCENES_DIR = os.path.join(td, "scenes")
            os.makedirs(paths.SCENES_DIR)
            create_pack("zipcard")
            save_manifest({"title": "Zip Card", "author": "tester",
                           "tags": "zip", "pitch": "A card that travels.",
                           "opening": "Start in the tavern at dusk."},
                          scene="zipcard")
            src = next(iter(images.values()))["file"]
            add_images_to_pack([src], "zipcard", kind="place")
            with open(os.path.join(paths.SCENES_DIR, "zipcard",
                                   "scene.txt"), "w", encoding="utf-8") as f:
                f.write("A card to zip.")
            os.makedirs(os.path.join(paths.SCENES_DIR, "zipcard",
                                     "narrator"))
            with open(os.path.join(paths.SCENES_DIR, "zipcard",
                                   "narrator", "dark.txt"), "w",
                      encoding="utf-8") as f:
                f.write("Grim narrator.")
            zp = os.path.join(td, "zipcard.zip")
            assert export_card_zip("zipcard", zp) == zp
            with zipfile.ZipFile(zp) as zf:
                names = zf.namelist()
            assert "zipcard/pack.json" in names and any(
                n.startswith("zipcard/narrator/") for n in names), names
            # wipe the pack, reinstall from the zip: everything comes back
            shutil.rmtree(os.path.join(paths.SCENES_DIR, "zipcard"))
            name, folder = install_card_zip(zp)
            assert name == "zipcard" and os.path.isdir(folder)
            assert load_manifest("zipcard")["opening"] == \
                "Start in the tavern at dusk."
            assert load_manifest("zipcard")["title"] == "Zip Card"
            assert load_scene_instruction("zipcard") == "A card to zip."
            assert os.path.exists(os.path.join(folder, "narrator", "dark.txt"))
            cat = load_catalog("zipcard")
            assert cat and all(os.path.exists(e["file"]) for e in cat.values())
            # collision: FileExistsError, then replace=True wins verbatim
            try:
                install_card_zip(zp)
                raise AssertionError("collision must raise FileExistsError")
            except FileExistsError:
                pass
            assert install_card_zip(zp, replace=True)[0] == "zipcard"
            # a renamed install unwraps the single wrapper folder
            n_r, f_r = install_card_zip(zp, name="renamed")
            assert n_r == "renamed" and os.path.exists(
                os.path.join(f_r, "pack.json")), (n_r, f_r)
            # flat zip (files at the archive root) -> name from the zip stem
            flat = os.path.join(td, "flatcard.zip")
            cover = os.path.join(td, "cover.png")
            Image.new("RGB", (8, 8), (1, 2, 3)).save(cover)
            with zipfile.ZipFile(flat, "w") as zf:
                zf.write(cover, "cover.png")
                zf.writestr("pack.json", json.dumps({"title": "Flat Card"}))
            n2, f2 = install_card_zip(flat)
            assert n2 == "flatcard" and os.path.exists(
                os.path.join(f2, "pack.json")), (n2, f2)
            assert load_manifest("flatcard")["title"] == "Flat Card"
            # zip-slip: an entry that escapes the target is skipped, not followed
            evil = os.path.join(td, "evil.zip")
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("evilcard/pack.json", "{}")
                zf.writestr("evilcard/../../slip.txt", "escaped")
            n3, f3 = install_card_zip(evil)
            assert n3 == "evilcard" and os.path.exists(
                os.path.join(f3, "pack.json"))
            assert not os.path.exists(os.path.join(td, "slip.txt"))
            # packaging junk is ignored; an empty zip is an error
            junky = os.path.join(td, "junky.zip")
            with zipfile.ZipFile(junky, "w") as zf:
                zf.writestr("junkycard/pack.json", "{}")
                zf.writestr("junkycard/.DS_Store", "x")
                zf.writestr("__MACOSX/junkycard/pack.json", "junk")
            n4, f4 = install_card_zip(junky)
            assert n4 == "junkycard" and os.listdir(f4) == ["pack.json"], \
                (n4, os.listdir(f4))
            empty = os.path.join(td, "empty.zip")
            with zipfile.ZipFile(empty, "w"):
                pass
            try:
                install_card_zip(empty)
                raise AssertionError("empty zip must raise")
            except ValueError:
                pass
    finally:
        paths.SCENES_DIR = old_sd
    print("card zips OK (export, install, replace, flat, zip-slip, junk)")

    # --- watch mode (autoplay): prompt injection + scheduled beats ----------
    class _RootShim:
        def __init__(self):
            self.jobs = {}
            self._n = 0

        def after(self, ms, fn):
            self._n += 1
            self.jobs[self._n] = (ms, fn)
            return self._n

        def after_cancel(self, jid):
            self.jobs.pop(jid, None)

        def run(self, jid):
            """Fire a scheduled job the way Tk would (and drop it)."""
            _ms, fn = self.jobs.pop(jid)
            fn()

    class _WatchBtn:
        def __init__(self):
            self.text, self.style = "", ""

        def configure(self, text=None, style=None):
            if text is not None:
                self.text = text
            if style is not None:
                self.style = style

    class _WatchDummy:
        set_watch = RoleplayApp.set_watch
        toggle_watch = RoleplayApp.toggle_watch
        _watch_schedule = RoleplayApp._watch_schedule
        _watch_cancel = RoleplayApp._watch_cancel
        _watch_tick = RoleplayApp._watch_tick
        _system_prompt = RoleplayApp._system_prompt

        def __init__(self, watch_max=0):
            self.images = {"tavern": {"kind": "place", "description": "Inn."}}
            self.scene = "harrowgate"
            self.scene_note = "A card."
            self._char_name = ""
            self.history = []
            self.notes = []
            self.sent = []
            self.asks = []
            self._busy = False
            self._watch_mode = False
            self._watch_job = None
            self._watch_delay = 0.01
            self._watch_max = watch_max
            self._watch_turns_done = 0
            self._watch_phase = "ask"
            self._watch_last_action = ""
            self.root = _RootShim()
            self.watch_btn = _WatchBtn()

        def _watch_ask(self):
            # stand-in for the real ask fetch: record the instruction the
            # model would receive for the player character's move
            self.asks.append(WATCH_ASK_PLAYER)

        def _character_prompt(self):
            return "You are a roleplay narrator."

        def append(self, who, text):
            self.notes.append(text)

        def _submit_text(self, text):
            self.sent.append(text)

        def _update_status(self):
            pass

        def start_session(self):
            self.sent.append("(Begin the scene.)")
            self.history.append({"role": "user", "content": "(Begin.)"})

    # the watch contract only enters the system prompt while watching, and
    # comes after the stage rules (last word wins)
    wd = _WatchDummy()
    assert "WATCH MODE" not in wd._system_prompt()
    wd._watch_mode = True
    spw = wd._system_prompt()
    assert "WATCH MODE (AUTOPLAY)" in spw
    assert spw.index("WATCH MODE") > spw.index("Available images:")
    wd.toggle_watch()      # back off again
    assert not wd._watch_mode

    # toggling on with no history starts a session (opening beat first)
    wd2 = _WatchDummy()
    wd2.set_watch(True)
    assert wd2._watch_mode and wd2.watch_btn.text == "\u23f9 Watching"
    assert wd2.sent == ["(Begin the scene.)"], wd2.sent
    wd2.set_watch(False)
    assert not wd2._watch_mode and wd2.watch_btn.text == "\u25b6 Watch"

    # toggling on mid-story schedules the first beat: the player-move ask
    wd3 = _WatchDummy()
    wd3.history = [{"role": "user", "content": "x"}]
    wd3.set_watch(True)
    assert wd3.sent == [] and wd3.asks == [] and len(wd3.root.jobs) == 1
    ms, _fn = next(iter(wd3.root.jobs.values()))
    assert ms == 10, ms                     # 0.01 s -> 10 ms
    wd3.root.run(1)
    assert wd3.asks == [WATCH_ASK_PLAYER], wd3.asks
    assert wd3._watch_phase == "act" and wd3._watch_turns_done == 1
    # the ask's reply becomes the player's move; the next beat submits it as
    # a real user turn (the LLM answering for the player)
    move = "You push the door open and step inside."
    wd3._watch_last_action = move
    wd3._watch_schedule()
    wd3.root.run(wd3._watch_job)
    assert wd3.sent == [move], wd3.sent
    assert wd3._watch_phase == "ask" and wd3.asks == [WATCH_ASK_PLAYER]
    # a beat that fires while busy is swallowed (the reply still streams)
    wd3._busy = True
    wd3._watch_schedule()
    wd3.root.run(wd3._watch_job)
    assert wd3.sent == [move]
    # switching watch off cancels a pending beat
    wd3._busy = False
    wd3._watch_schedule()
    jid = wd3._watch_job
    wd3.set_watch(False)
    assert wd3._watch_job is None and jid not in wd3.root.jobs

    # the max-turns cap ends autoplay once enough beats have played
    wd4 = _WatchDummy(watch_max=1)
    wd4.history = [{"role": "user", "content": "x"}]
    wd4.set_watch(True)
    wd4.root.run(wd4._watch_job)
    assert wd4.asks == [WATCH_ASK_PLAYER] and wd4._watch_mode
    wd4._watch_schedule()
    wd4.root.run(wd4._watch_job)
    assert not wd4._watch_mode, "the cap must switch watch mode off"
    print("watch mode OK (prompt, ask/act beats, busy guard, max turns)")

    print("\nSELFTEST PASSED")
