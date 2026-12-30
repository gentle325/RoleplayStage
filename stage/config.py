"""config.json handling: the built-in DEFAULT_CONFIG and load_config()."""


import json
from . import paths
from .paths import load_json


DEFAULT_CONFIG = {
    "backend": "demo",
    "narrator": "narrator_dm.txt",
    "theme": "dark",               # "dark" | "bright" (the white skin)
    "auto_keyword_images": False,
    "send_images_in_context": True,   # attach real images to the briefing
    "keep_images_in_context": True,   # keep them in history for every turn
    "image_max_side": 512,            # downscale limit for sent images
    "curate_image_max_side": 384,     # smaller limit for curator screening
    "segmentation_device": "cpu",     # background-removal inference device:
                                      # "cpu" | "gpu". "gpu" asks onnxruntime
                                      # for CUDA and needs the rembg[gpu] build
                                      # (install.bat rembg-gpu) plus matching
                                      # CUDA/cuDNN; when they are missing the
                                      # cutout still runs, on CPU, and the log
                                      # says so. The ~1 GB model is cached once
                                      # per user in %USERPROFILE%\.rembg.
    "context_window": 0,              # the model's context window in tokens;
                                      # 0 = unknown, so the status bar shows
                                      # no budget (32768 for a 32k model)
    "caption": {                      # cheap per-image pass (curator)
        "base_url": "",               # "" = same server as the main backend
        "model": "",                  # "" = main model; set a small VLM here
        "max_tokens": 0,              # 0 = auto per batch (~90 tokens/line)
        "disable_thinking": True,     # no reasoning tokens for per-image work
    },
    "stage_view_alpha": 0.45,         # text-box opacity on the stage views
                                      # (0 = fully transparent, 1 = solid;
                                      # adjustable live: Ctrl+wheel / Ctrl+±)
    "stage_view_fit": "auto",         # fullscreen fit: auto | cover | fit
    "stage_view_stretch": True,       # true: art fills the screen (may upscale);
                                      # false: original pixels 1:1, letterboxed
    "stream_speed": 120,              # generation-output reveal speed, chars/s
    "watch_delay_seconds": 2.0,       # pause between watch-mode autoplay beats
    "watch_max_turns": 0,             # auto beats before watch mode stops (0 = endless)
    "openai_compatible": {
        "base_url": "http://127.0.0.1:8888/v1",    # Unsloth Studio default
        "api_key": "sk-unsloth-YOUR_KEY",
        "model": "qwen4_abliterated:UD-IQ4_XS",
        "temperature": 1.0,
        "top_p": 0.95,
        "presence_penalty": 0,
        "top_k": 20,
        "min_p": 0,
        "repetition_penalty": 1,
        "max_tokens": 700,
        "request_timeout": 300,          # seconds to wait for the server;
                                        # raise it for slow local models
    },
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    file_cfg = load_json(paths.CONFIG_PATH, {})
    for k, v in file_cfg.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg
