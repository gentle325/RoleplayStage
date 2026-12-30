"""Background removal and alpha tools: rembg when installed with a
flood-fill fallback, magic-wand selection and mask application.

Cutouts run on CPU unless `device="gpu"` asks onnxruntime for CUDA. A GPU
this build cannot use is not an error: the cutout still happens, on CPU,
and `_REMBG_NOTE` says so - the UI reports it instead of failing silently.
"""

import os
import sys
from .images import has_transparency


_REMBG_SESSION = None      # cached so the model is loaded once per app run
_REMBG_SESSION_DEVICE = None   # the device that cached session was built for


_REMBG_ERROR = None        # why rembg was unavailable on the last call
_REMBG_NOTE = None         # rembg ran, but not on the device that was asked for


def remove_background_floodfill(path, out_path=None, tolerance=60):
    """Segment the subject out with a border-colour flood fill (no rembg).

    Takes the per-channel median colour of the image border as the
    background reference and marks every pixel CONNECTED TO THE BORDER
    whose colour is within `tolerance` (max per-channel RGB difference) of
    that reference as background; everything else - the subject, plus any
    border-coloured pockets it encloses - stays opaque. The connectivity
    requirement is what keeps same-coloured subject areas from being eaten;
    a plain neighbour-creep fill would follow gradients straight through
    the subject on real photos.

    Good for single subjects on plain-ish backgrounds; hair, shadows and
    busy backgrounds keep fragments. This is the offline stand-in for
    rembg, not a replacement for it.

    Returns the output path (the original file when it already carries real
    transparency). Raises RuntimeError when nothing turned out transparent.
    """
    from collections import deque
    from PIL import Image
    if has_transparency(path):
        return path
    with Image.open(path) as img:
        src = img.convert("RGB")
    w, h = src.size
    # Pillow 14 deprecates getdata(); prefer get_flattened_data() when present
    getter = getattr(src, "get_flattened_data", None)
    data = list((getter or src.getdata)())   # flat row-major RGB tuples

    border = ([data[x] for x in range(w)]
              + [data[(h - 1) * w + x] for x in range(w)]
              + [data[y * w] for y in range(h)]
              + [data[y * w + w - 1] for y in range(h)])
    ref = tuple(sorted(c[i] for c in border)[len(border) // 2]
                for i in range(3))

    def is_bg_colour(c):
        return max(abs(c[0] - ref[0]), abs(c[1] - ref[1]),
                   abs(c[2] - ref[2])) <= tolerance

    is_bg = bytearray(w * h)            # 255 = background
    q = deque()

    def seed(i):
        if not is_bg[i] and is_bg_colour(data[i]):
            is_bg[i] = 255
            q.append(i)

    for x in range(w):
        seed(x)                          # top row
        seed((h - 1) * w + x)            # bottom row
    for y in range(h):
        seed(y * w)                      # left column
        seed(y * w + w - 1)              # right column

    while q:
        i = q.popleft()
        y, x = divmod(i, w)
        for j, ok in ((i - 1, x > 0), (i + 1, x < w - 1),
                      (i - w, y > 0), (i + w, y < h - 1)):
            if ok and not is_bg[j] and is_bg_colour(data[j]):
                is_bg[j] = 255
                q.append(j)

    out = out_path or (os.path.splitext(path)[0] + "_cutout.png")
    rgba = src.convert("RGBA")
    mask = Image.frombytes("L", (w, h), bytes(is_bg))
    rgba.putalpha(mask.point(lambda v: 255 - v))   # background -> alpha 0
    rgba.save(out, format="PNG")
    if not has_transparency(out):
        try:
            os.unlink(out)
        except OSError:
            pass
        raise RuntimeError("the flood fill found no background to remove")
    return out


def _providers_for(device):
    """(providers, note) for `device`: "cpu" (default) or "gpu".

    onnxruntime only accepts providers its build actually ships, so ask it
    what is available before handing it a list: a GPU request against a
    CPU-only build would otherwise blow up at session creation (or log to
    stderr and crawl). A fallback is reported through `note`, never hidden.
    """
    want_gpu = str(device or "cpu").strip().lower().startswith("gpu")
    try:
        import onnxruntime as ort
        available = list(ort.get_available_providers())
    except Exception:
        available = []          # cannot probe; let rembg/onnxruntime decide
    if want_gpu and "CUDAExecutionProvider" in available:
        return (["CUDAExecutionProvider", "CPUExecutionProvider"], None)
    if want_gpu:
        return (["CPUExecutionProvider"],
                "GPU asked for, but this onnxruntime build has no CUDA "
                "provider (available: " + (", ".join(available) or "none")
                + ") - the cutout ran on CPU; install \"rembg[gpu]\" with a "
                  "matching CUDA/cuDNN to use the GPU")
    return (["CPUExecutionProvider"], None)


def remove_background(path, out_path=None, device=None):
    """Segment the subject out of `path` into a transparent-background PNG.

    Uses rembg when it is installed and otherwise falls back to the built-in
    border flood fill. A file that already carries real transparency is
    returned untouched.

    `device` is "cpu" (the default) or "gpu"; None takes the module default,
    which the Card Maker feeds from the "segmentation_device" config key.
    The first run downloads a ~1 GB model ONCE PER USER (into
    %USERPROFILE%\\.rembg, shared by every venv on the machine), then
    inference runs on the chosen device: CPU, or CUDA when "gpu" is one of
    the providers this onnxruntime build has.

    Returns (out_path, engine) with engine one of "already", "rembg" or
    "floodfill". When the engine degrades to floodfill, the module global
    _REMBG_ERROR explains why (rembg missing for THIS interpreter, no
    onnxruntime backend, model download failed, ...), and _REMBG_NOTE says
    why rembg ran somewhere other than the device that was asked for - so
    the UI can tell the user instead of failing silently. Raises RuntimeError
    when the result would not be transparent.
    """
    if has_transparency(path):
        return path, "already"
    global _REMBG_SESSION, _REMBG_SESSION_DEVICE, _REMBG_ERROR, _REMBG_NOTE
    _REMBG_ERROR = None
    _REMBG_NOTE = None
    device = str(device or "cpu").strip().lower()
    if not device.startswith(("cpu", "gpu")):
        device = "cpu"
    try:
        from rembg import remove, new_session
    except BaseException as e:
        # An absent rembg raises ImportError. A rembg WITHOUT an onnxruntime
        # backend - what plain "pip install rembg" gives on 2.0.9x, where the
        # runtime became an optional extra - prints its message and calls
        # sys.exit(1): a SystemExit, which is NOT an ImportError. Letting that
        # escape kills the caller's worker thread silently, and the Card Maker
        # would sit on "Segmenting..." forever waiting for a result that never
        # arrives. Both degrade to the flood fill here, with the reason
        # recorded for the UI. Ctrl-C still propagates.
        if isinstance(e, KeyboardInterrupt):
            raise
        if isinstance(e, SystemExit):
            detail = ("no onnxruntime backend - install \"rembg[cpu]\" "
                      "(or \"rembg[gpu]\" for CUDA)")
        else:
            lines = str(e).strip().splitlines()
            detail = lines[0] if lines else type(e).__name__
        _REMBG_ERROR = (f"rembg cannot run here ({type(e).__name__}: "
                        f"{detail}) - this Python is {sys.executable}")
        return remove_background_floodfill(path, out_path), "floodfill"
    out = out_path or (os.path.splitext(path)[0] + "_cutout.png")
    providers, note = _providers_for(device)
    _REMBG_NOTE = note
    try:
        from PIL import Image
        if _REMBG_SESSION is None or _REMBG_SESSION_DEVICE != device:
            try:
                _REMBG_SESSION = new_session(providers=providers)
            except TypeError:
                # older rembg: no providers kwarg - let it pick its default
                _REMBG_SESSION = new_session()
            _REMBG_SESSION_DEVICE = device
        with Image.open(path) as img:
            img.load()
            result = remove(img, session=_REMBG_SESSION)
        if result.mode != "RGBA":
            result = result.convert("RGBA")
        result.save(out, format="PNG")
    except Exception as e:
        # rembg present but broken (e.g. an offline first-run model
        # download): degrade to the built-in flood fill, not to an error -
        # but record why, so the UI can say so.
        _REMBG_ERROR = (f"rembg could not run ({type(e).__name__}: "
                        f"{str(e).strip()[:120]})")
        return remove_background_floodfill(path, out_path), "floodfill"
    if not has_transparency(out):
        _REMBG_ERROR = ("rembg returned a cutout with no transparent "
                        "pixels")
        raise RuntimeError(_REMBG_ERROR)
    return out, "rembg"


def wand_select(rgb_image, x, y, tolerance=32):
    """Magic-wand selection: every pixel CONNECTED to (x, y) whose colour is
    within `tolerance` (max per-channel RGB difference) of the seed pixel.

    Returns a flat bytearray of w*h values (255 = selected), row-major - the
    same layout Image.getdata() produces. The connectivity rule mirrors
    remove_background_floodfill: same-coloured pockets the selection cannot
    reach are not eaten.
    """
    from collections import deque
    w, h = rgb_image.size
    getter = getattr(rgb_image, "get_flattened_data", None)
    data = list((getter or rgb_image.getdata)())
    seed = data[y * w + x]

    def close(i):
        c = data[i]
        return max(abs(c[0] - seed[0]), abs(c[1] - seed[1]),
                   abs(c[2] - seed[2])) <= tolerance

    sel = bytearray(w * h)
    start = y * w + x
    if close(start):
        sel[start] = 255
        q = deque([start])
        while q:
            i = q.popleft()
            yy, xx = divmod(i, w)
            for j, ok in ((i - 1, xx > 0), (i + 1, xx < w - 1),
                          (i - w, yy > 0), (i + w, yy < h - 1)):
                if ok and not sel[j] and close(j):
                    sel[j] = 255
                    q.append(j)
    return sel


def apply_alpha_mask(path, mask, feather=0, strength=255, out_path=None):
    """Turn a brush selection into real alpha: the pixels where `mask` is
    white become transparent; black stays opaque.

    `mask` is any PIL "L" image - it is resized to the picture when the sizes
    differ, so a screen-resolution selection can be applied to the full-size
    file. `feather` (pixels) Gaussian-blurs the mask for soft edges; `strength`
    (0-255) caps how transparent the selection gets (255 = fully transparent).
    Existing alpha in the source is preserved and multiplied with the mask,
    so a cutout can be masked further without losing its own transparency.

    Saves a PNG (<stem>_masked.png by default; the original file is untouched)
    and returns its path. Raises RuntimeError when the result would still be
    fully opaque (e.g. an empty mask).
    """
    from PIL import Image, ImageChops, ImageFilter
    with Image.open(path) as img:
        img.load()
        src = img.convert("RGBA")
    w, h = src.size
    if mask.mode != "L":
        mask = mask.convert("L")
    if mask.size != (w, h):
        mask = mask.resize((w, h), Image.LANCZOS)
    if feather and feather > 0:
        mask = mask.filter(ImageFilter.GaussianBlur(feather))
    strength = max(0, min(255, int(strength)))
    if strength < 255:
        mask = mask.point(lambda v: v * strength // 255)
    alpha = ImageChops.multiply(src.getchannel("A"),
                                mask.point(lambda v: 255 - v))
    if alpha.getextrema()[0] >= 250:
        raise RuntimeError("the mask left everything opaque - paint a "
                           "selection (or raise its strength) first")
    out = out_path or (os.path.splitext(path)[0] + "_masked.png")
    result = src.copy()
    result.putalpha(alpha)
    result.save(out, format="PNG")
    return out
