"""Image helpers shared by the view, the model feed and the card maker:
text extraction, data URLs, transparency checks, fitting and the stage
compositing (character over place, or inset beside it).
"""

def content_text(msg):
    """Extract plain text from a message whose content may be a part list."""
    c = msg.get("content", "")
    if isinstance(c, str):
        return c
    return " ".join(p.get("text", "") for p in c if isinstance(p, dict))


# (path, mtime, size, max_side) -> data URL. The gallery is re-encoded on
# every session start / synthesis / retry; the cache makes repeat sends free.
# Keyed on mtime+size, so an edited picture re-encodes on its own.
# Bounded FIFO: the OLDEST entry is evicted at the cap, so a gallery bigger
# than the cap keeps its recent pictures cached instead of wiping everything
# (a wipe made the NEXT send re-encode the whole gallery again).
from collections import OrderedDict
_URL_CACHE = OrderedDict()
_URL_CACHE_MAX = 64          # a few MB of base64 at 512px; oldest evicted


def image_data_url(path, max_side=512):
    """Return an image file as a data URL for vision input.

    With Pillow available the image is downscaled and re-encoded as JPEG
    (smaller, faster for the vision encoder). Without Pillow the original
    bytes are sent as-is (PNG/JPEG/GIF), so the app still works. Results
    are cached per (file, mtime, size, max_side).
    """
    import base64
    import os
    key = None
    try:
        st = os.stat(path)
        key = (os.path.normcase(str(path)), st.st_mtime_ns, st.st_size,
               int(max_side))
        hit = _URL_CACHE.get(key)
        if hit is not None:
            _URL_CACHE.move_to_end(key)
            return hit
    except OSError:
        key = None
    try:
        import io
        from PIL import Image
        with Image.open(path) as img:
            img = img.convert("RGB")
            img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
        url = ("data:image/jpeg;base64,"
               + base64.b64encode(buf.getvalue()).decode("ascii"))
    except ImportError:
        # only the no-Pillow fallback needs the original bytes: reading the
        # whole file up front doubled the I/O of every gallery send
        with open(path, "rb") as f:
            raw = f.read()
        if raw[:4] == b"\x89PNG":
            mime = "image/png"
        elif raw[:2] == b"\xff\xd8":
            mime = "image/jpeg"
        elif raw[:3] == b"GIF":
            mime = "image/gif"
        else:
            mime = "application/octet-stream"
        url = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
    if key is not None:
        while len(_URL_CACHE) >= _URL_CACHE_MAX:
            _URL_CACHE.popitem(last=False)
        _URL_CACHE[key] = url
    return url


def _looks_like_image_error(e):
    s = str(e).lower()
    return any(k in s for k in ("image", "vision", "multimodal", "base64", "400"))


def has_transparency(path):
    """True when the image file carries meaningful transparent pixels.

    Drives the dual-image stage display mode: a character cutout with real
    alpha is overlaid onto the place scene; anything else (JPEGs, opaque
    PNGs) is shown as an inset instead. Unreadable files count as opaque.
    """
    try:
        from PIL import Image
        with Image.open(path) as img:
            # fast path: formats that cannot carry alpha (JPEGs, opaque RGB
            # PNGs) skip converting and scanning the whole picture
            if (img.mode not in ("RGBA", "LA", "PA", "RGBa")
                    and "transparency" not in img.info):
                return False
            rgba = img.convert("RGBA")
            lo, _hi = rgba.getchannel("A").getextrema()
        return lo < 250
    except Exception:
        return False


def _fit_image(img, max_side):
    """Downscale so the longest side <= max_side (Lanczos, never JPEG draft
    mode, never upscale). max_side None/0 -> the original, untouched."""
    from PIL import Image
    if not max_side:
        return img
    w, h = img.size
    longest = max(w, h)
    if longest <= max_side:
        return img
    ratio = max_side / float(longest)
    return img.resize((max(1, round(w * ratio)), max(1, round(h * ratio))),
                      Image.LANCZOS)


def _fit_box(img, box_w, box_h):
    """Downscale so the image fits inside (box_w, box_h) - Lanczos from the
    original pixels, no draft mode, never upscale."""
    from PIL import Image
    w, h = img.size
    if w <= box_w and h <= box_h:
        return img
    ratio = min(box_w / float(w), box_h / float(h))
    return img.resize((max(1, round(w * ratio)), max(1, round(h * ratio))),
                      Image.LANCZOS)


# cover-fit tolerance for the fullscreen stage view: when the picture's shape
# differs from the screen's by more than this ratio (cover scale / fit scale),
# filling the screen would crop too much, so the view letterboxes instead.
COVER_CROP_MAX = 1.4


def stage_fit_scale(iw, ih, cw, ch, mode="auto", crop_max=COVER_CROP_MAX):
    """Aspect-aware scale for fitting a picture into a (cw, ch) viewport.

    'cover' fills the viewport and crops the overflow (Ren'Py-style);
    'fit'   letterboxes - the whole picture stays visible, black bars on the
            short axes;
    'auto'  cover while the mismatch is gentle (cover/fit <= crop_max, e.g.
            16:9 art on a 16:10 screen), letterbox once it is large - so
            portrait or square art gets clean black bars instead of a
            zoomed-in slice, and matching-aspect art is untouched.

    The picture is NEVER stretched: one scale applies to both axes, so the
    aspect ratio is always preserved.
    """
    try:
        iw, ih = float(iw), float(ih)
        cw, ch = float(cw), float(ch)
        crop_max = max(1.0, float(crop_max))
    except (TypeError, ValueError):
        return 1.0
    if iw <= 0 or ih <= 0 or cw <= 0 or ch <= 0:
        return 1.0
    a, b = cw / iw, ch / ih
    cover, fit = max(a, b), min(a, b)
    mode = str(mode or "auto").lower()
    if mode == "cover":
        return cover
    if mode in ("fit", "contain", "letterbox"):
        return fit
    return cover if cover / fit <= crop_max else fit


def center_square_crop(img):
    """Center-crop the image to its largest square - keeps the MIDDLE of the
    picture (where the subject is). The side stage panel no longer crops (it
    aspect-fits the whole image); kept for the engine tests and for callers
    that want a square."""
    w, h = img.size
    if w == h:
        return img
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return img.crop((left, top, left + side, top + side))


def compose_stage(place_path, char_path, overlay, max_side=None):
    """Composite a character image onto a place image; returns a PIL image.

    overlay=True  -> the character (a transparent cutout) is bottom-centred
                     and large, ON TOP of the place scene.
    overlay=False -> the character is inset as a small framed thumbnail in
                     the bottom-right corner of the place scene.

    max_side caps the composite's longest side. None (the default) keeps the
    ORIGINAL resolution: the view pipeline shows originals, and only the
    model feed receives the compressed downscale (image_data_url).
    """
    from PIL import Image
    base = Image.open(place_path).convert("RGBA")
    base = _fit_image(base, max_side)
    char = Image.open(char_path).convert("RGBA")
    if overlay:
        char = _fit_box(char, max(1, int(base.width * 0.55)),
                        max(1, int(base.height * 0.85)))
        x = (base.width - char.width) // 2
        y = base.height - char.height
        base.alpha_composite(char, (x, y))
        return base
    side = min(base.width, base.height)
    thumb = max(64, int(side * 0.34))
    char = _fit_box(char, thumb, thumb)
    pad = 3
    fw, fh = char.width + 2 * pad, char.height + 2 * pad
    if fw > base.width - 10 or fh > base.height - 10:
        fit = max(24, min(base.width, base.height) - 20)
        char = _fit_box(char, fit, fit)
        fw, fh = char.width + 2 * pad, char.height + 2 * pad
    frame = Image.new("RGBA", (fw, fh), (235, 235, 235, 255))
    frame.paste(char, (pad, pad), mask=char)
    base.alpha_composite(frame, (base.width - fw - 8, base.height - fh - 8))
    return base
