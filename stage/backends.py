"""LLM backends: DemoBackend (offline scripted) and
OpenAICompatibleBackend (OpenAI/OpenRouter/Ollama/LM Studio/llama.cpp ...).
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
from .catalog import load_catalog, normalize_id, scan_unlabeled_images
from .images import content_text


class DemoBackend:
    """Offline scripted backend so everything can be tried without an API."""

    scene = None        # scene pack for demo synthesis (None = first pack)

    GREETING = (
        "[SHOW: tavern]\n"
        "Rain hammers the rooftops of Harrowgate as you push open the door of "
        "the Ember Tavern. Candlelight, laughter and the smell of stew wash "
        "over you.\n\n"
        "The barkeep looks up. \"Well met, stranger. Pull up a chair - it looks "
        "like a long night outside.\""
    )

    SCENES = [
        (("tavern", "inn", "bar", "drink", "sit", "ember"),
         "[SHOW: tavern]\n"
         "You settle onto a worn stool at the bar. The barkeep slides you a mug "
         "of something amber and warm. Around you, sailors argue about storms "
         "and something 'big' seen over the northern mountains.\n\n"
         "\"Heads up, friend,\" the barkeep mutters. \"Trouble rides north this way.\""),
        (("forest", "woods", "trees", "trail"),
         "[SHOW: forest]\n"
         "You leave the lantern-light behind and the old forest swallows you. "
         "Branches claw at your cloak; every owl-shot sounds like a warning. "
         "Somewhere ahead, a path forks toward the northern mountains."),
        (("castle", "throne", "king", "keep", "fortress"),
         "[SHOW: castle]\n"
         "The castle of Harrowgate rises above you, banners snapping in the "
         "wind. The gate guards lower their spears but do not smile. Inside, "
         "torchlight glints off a throne that has waited a very long time."),
        (("storm", "rain", "thunder", "lightning", "sea"),
         "[SHOW: storm]\n"
         "The sky splits open. Thunder rolls across the hills like a drum, and "
         "rain comes down in gray sheets. Whatever is coming, it is riding this "
         "storm."),
        (("dragon", "wyrm", "fire", "fight", "battle", "monster", "attack"),
         "[SHOW: dragon]\n"
         "The ground trembles. Wings the size of sails blot out what little "
         "light remains, and a shadow falls across you - scales like banked "
         "coals, eyes like furnace doors. The dragon has found you."),
    ]

    SYNTH_DEMO_LABELS = {
        "images.jpg": ("castle_day",
                       "Stone castle on a rocky hill under an overcast daylight sky.",
                       "place"),
        "images (1).jpg": ("castle_night",
                           "Castle at night in blue moonlight, lit windows above a viaduct bridge.",
                           "place"),
        "images (2).jpg": ("students_arrive",
                           "Robed students climbing stone steps toward the castle on a cloudy day.",
                           "place"),
        "images (3).jpg": ("great_hall",
                           "Great hall with long dining tables under floating candles and gothic arches.",
                           "place"),
        "images (4).jpg": ("stair_hall",
                           "Stair hall with a carved wooden vaulted ceiling and a lit chandelier.",
                           "place"),
        "images (5).jpg": ("portrait_office",
                           "Hall of moving portraits and display cases around a raised dais.",
                           "place"),
    }

    def _synth_reply(self):
        """Scripted synthesis answer: one LABEL line per gallery image."""
        cat = load_catalog(self.scene)
        lines = []
        for img_id in sorted(cat):
            e = cat[img_id]
            lines.append(f"LABEL: {os.path.basename(e['file'])} | id: {img_id} | "
                         f"kind: {e.get('kind', 'place')} | "
                         f"description: {e.get('description', '')} | "
                         f"tags: {', '.join(e.get('tags', []))}")
        for path in scan_unlabeled_images(cat, self.scene):
            name = os.path.basename(path)
            rid, desc, rkind = self.SYNTH_DEMO_LABELS.get(
                name,
                (normalize_id(os.path.splitext(name)[0]) or "scene_pic",
                 f"Scene picture '{name}' from the gallery.", "place"))
            lines.append(f"LABEL: {name} | id: {rid} | kind: {rkind} | "
                         f"description: {desc} | "
                         f"tags: {rid.replace('_', ', ')}")
        lines.append("Scene card acknowledged; the gallery is learned.")
        return "\n".join(lines)

    def _curation_reply(self, messages):
        """Scripted screening: keep odd-numbered images, drop the rest."""
        text = content_text(messages[-1]) if messages else ""
        lines = []
        for m in re.finditer(r"Image (\d+):\s*([^\s\n]+)", text):
            n, name = int(m.group(1)), m.group(2).strip()
            if n % 2 == 1:
                lines.append(f"KEEP {n} | Demo pick of {name}. | "
                             "kind: place | offline demo screening")
            else:
                lines.append(f"DROP {n} | Demo duplicate of {name}. | "
                             "offline demo screening")
        return "\n".join(lines) or "KEEP 1 | demo | offline"

    def _final_pick_reply(self, messages):
        """Scripted consolidation: keep the first six survivors."""
        text = content_text(messages[-1]) if messages else ""
        lines = []
        for i, m in enumerate(re.finditer(r"^\s*(\d+)\b", text, re.M)):
            dec = "KEEP" if i < 6 else "DROP"
            lines.append(f"{dec} {m.group(1)} | offline demo final pick")
        return "\n".join(lines) or "KEEP 1 | offline demo final pick"

    def _story_reply(self, messages):
        """Scripted scene.txt story for the curated card (offline demo)."""
        text = content_text(messages[-1]) if messages else ""
        theme = ""
        m = re.search(r"Card theme / pitch:\s*(.+)", text)
        if m:
            theme = m.group(1).strip().rstrip(".")
        kept = [l for l in text.splitlines() if re.match(r"^\s*\d+\s*\|", l)]
        where = theme or "a quiet border town on the demo circuit"
        lines = [
            f"The scene runs in {where}. The curated pictures are its "
            "landmarks; raise the matching art whenever a place or character "
            "from them comes up.",
        ]
        if kept:
            lines.append(
                f"The card holds {len(kept)} picture(s) - each is a place or "
                "a character the player may explore, inspect, talk to or "
                "travel toward.")
        lines.append(
            "Mood: curious, low-stakes, welcoming. The player can explore, "
            "ask questions, or begin the scene at any time.")
        return "\n".join(lines)

    def respond(self, messages, on_token=None, cancel=None, model=None,
                max_tokens=None, no_think=False):
        """The scripted offline backend: model/max_tokens/no_think are
        accepted and ignored so every caller can use one code path."""
        last = content_text(messages[-1]).lower() if messages else ""
        if "(begin the scene.)" in last:
            text = self.GREETING
        elif "build the catalog" in last or "scene gallery" in last:
            text = self._synth_reply()
        elif "=== image curation ===" in last:
            text = self._curation_reply(messages)
        elif "=== curation final pick ===" in last:
            text = self._final_pick_reply(messages)
        elif "=== curation story ===" in last:
            text = self._story_reply(messages)
        else:
            text = None
            for keywords, reply in self.SCENES:
                if any(k in last for k in keywords):
                    text = reply
                    break
            if text is None:
                text = (
                "The barkeep raises an eyebrow and waits.\n\n"
                "(This is DEMO mode - no LLM connected. Try typing things like: "
                "\"visit the tavern\", \"walk into the forest\", \"go to the castle\", "
                "\"wait for the storm\", or \"attack the dragon\". To use a real LLM, "
                "edit config.json.)"
                )
        if cancel is not None and cancel.is_set():
            return ""          # stopped before a single token was emitted
        if on_token:  # simulate streaming (incl. a fake thinking pass)
            emitted = ""
            think = "(Scanning the scene... the barkeep knows more than he lets on.)"
            for i in range(0, len(think), 24):
                if cancel is not None and cancel.is_set():
                    return emitted
                on_token("reasoning", think[i:i + 24])
                time.sleep(0.02)
            for i in range(0, len(text), 24):
                if cancel is not None and cancel.is_set():
                    return emitted          # Stop: keep what was emitted
                emitted += text[i:i + 24]
                on_token("content", text[i:i + 24])
                time.sleep(0.02)
        return text


class OpenAICompatibleBackend:
    """Works with any /chat/completions API: Ollama, OpenAI, OpenRouter,
    LM Studio, llama.cpp server, vLLM, ..."""

    def __init__(self, cfg):
        self.cfg = cfg.get("openai_compatible", {})
        # per-request socket timeout in seconds; slow local models may need
        # more than the 300 s default (anything falsy falls back to 300)
        try:
            self.timeout = float(self.cfg.get("request_timeout", 300))
        except (TypeError, ValueError):
            self.timeout = 300.0
        if not self.timeout or self.timeout <= 0:
            self.timeout = 300.0
        # the server's own token accounting for the LAST call, when it reports
        # any (OpenAI-compatible `usage`: prompt_tokens / completion_tokens /
        # total_tokens). The status bar prefers this over its own estimate;
        # None means the server stayed silent and the estimate is all we have.
        self.last_usage = None

    def respond(self, messages, on_token=None, cancel=None, model=None,
                max_tokens=None, no_think=False):
        """Streaming chat completion. Calls on_token(chunk) per delta.
        A set `cancel` event (threading.Event) stops the read loop at the
        next chunk; the text collected so far is returned as a partial.

        Per-call overrides drive the cheap passes (e.g. curator screening):
        `model` swaps in a small dedicated model, `max_tokens` caps the
        output, and `no_think` asks a reasoning model to skip the thinking
        pass (chat_template_kwargs.enable_thinking = false). Servers that
        reject the unknown field (HTTP 400/422) are retried once without
        it, so `no_think` is safe everywhere."""
        self.last_usage = None      # one call, one accounting
        payload = self._payload(messages, model=model, max_tokens=max_tokens,
                                no_think=no_think)
        url = self.cfg.get(
            "base_url", "http://localhost:11434/v1").rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.cfg.get("api_key"):
            headers["Authorization"] = "Bearer " + str(self.cfg["api_key"])
        try:
            return self._post(payload, url, headers, on_token, cancel)
        except urllib.error.HTTPError as e:
            if (no_think and e.code in (400, 422)
                    and "chat_template_kwargs" in payload):
                payload.pop("chat_template_kwargs")   # server: unknown field
                try:
                    return self._post(payload, url, headers, on_token, cancel)
                except urllib.error.HTTPError as e2:
                    body = e2.read().decode("utf-8", "replace")[:300]
                    raise RuntimeError(f"API error {e2.code}: {body}")
            body = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"API error {e.code}: {body}")
        except urllib.error.URLError as e:
            # server unreachable / timeout: explain it in user terms instead
            # of leaking a raw [WinError 10061] / socket.timeout
            reason = getattr(e, "reason", e)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason):
                raise RuntimeError(
                    f"The server at {url} did not answer within "
                    f"{int(self.timeout)} s - it may be busy or the model "
                    "may be slow to start. Retry, or raise \"request_timeout\" "
                    "in config.json.") from e
            raise RuntimeError(
                f"Cannot reach the server at {url} ({reason}). Is the LLM "
                "server running, and is \"base_url\" in config.json correct?"
            ) from e

    def _payload(self, messages, model=None, max_tokens=None, no_think=False):
        """Build the /chat/completions payload for one call."""
        payload = {
            "model": model or self.cfg.get("model", "llama3.1"),
            "messages": messages,
            "temperature": self.cfg.get("temperature", 0.9),
            "stream": True,
        }
        # Optional OpenAI/llama.cpp-style sampling params (if set).
        for key in ("top_p", "presence_penalty", "frequency_penalty",
                    "top_k", "min_p", "repetition_penalty", "stop"):
            if self.cfg.get(key) is not None:
                payload[key] = self.cfg[key]
        mt = max_tokens or self.cfg.get("max_tokens")
        if mt:
            payload["max_tokens"] = mt
        if no_think:
            # reasoning models: skip the thinking pass for this call
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return payload

    def _post(self, payload, url, headers, on_token, cancel):
        """One streaming request; falls back to a plain call when a server
        streams nothing. Raises HTTPError so the caller can (maybe) retry."""
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        parts = []
        stopped = False
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            for raw in resp:
                if cancel is not None and cancel.is_set():
                    stopped = True
                    break               # Stop: close the stream now
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue          # skips SSE comments like ": admission-wait"
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                usage = obj.get("usage")
                if isinstance(usage, dict) and usage:
                    # llama.cpp / Ollama / vLLM report the real prompt and
                    # completion token counts (vLLM only with
                    # stream_options.include_usage); keep the last one seen
                    self.last_usage = usage
                choices = obj.get("choices") or []
                delta = (choices[0].get("delta") or {}) if choices else {}
                chunk = delta.get("content") or ""
                if chunk:
                    parts.append(chunk)
                    if on_token:
                        on_token("content", chunk)
                think = (delta.get("reasoning_content")
                         or delta.get("reasoning") or "")
                if think and on_token:
                    on_token("reasoning", think)
        full = "".join(parts)
        if not full and not stopped:  # nothing streamed -> plain call fallback
            plain = dict(payload)
            plain.pop("stream", None)
            req = urllib.request.Request(
                url, data=json.dumps(plain).encode("utf-8"), headers=headers)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
            usage = data.get("usage")
            if isinstance(usage, dict) and usage:
                self.last_usage = usage
            full = data["choices"][0]["message"]["content"]
        return full
