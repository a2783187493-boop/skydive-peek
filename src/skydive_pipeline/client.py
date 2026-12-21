"""Model clients: local Qwen4 via Splash (OpenAI-compatible streaming) + LAN VLM grounder fallback.

All clients use trust_env=False: macOS system proxies break loopback/LAN connections here.
"""
from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx
from PIL import Image

from .config import Config
from .native import osascript

# Strict JSON schema forcing the text picker to emit {"id": <integer>} only.
PICK_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "pick",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}

_ID_RE = re.compile(r'"id"\s*:\s*(-?\d+)')


def parse_partial_id(text: str) -> int | None:
    m = _ID_RE.search(text or "")
    return int(m.group(1)) if m else None


@dataclass
class StreamResult:
    text: str = ""
    reasoning: str = ""
    first_token_ms: float | None = None
    total_ms: float = 0.0
    usage: dict = field(default_factory=dict)
    timings: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)
    n_chunks: int = 0
    error: str | None = None
    first_visible_id_ms: float | None = None
    attempts: int = 0


class QwenClient:
    """Streaming client for the local Qwen4 (Splash) server."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._client = httpx.Client(
            timeout=httpx.Timeout(cfg.qwen_timeout_s, connect=5.0), trust_env=False
        )
        self.calls = 0

    def health(self) -> bool:
        try:
            r = self._client.get(f"{self.cfg.qwen_base_url.rstrip('/')}/models",
                                 headers=self._headers(), timeout=3.0)
            return r.status_code == 200
        except Exception:
            return False

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.cfg.qwen_api_key:
            h["Authorization"] = f"Bearer {self.cfg.qwen_api_key}"
        return h

    def stream_chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int | None = None,
        schema: dict | None = None,
        temperature: float = 0.0,
        enable_thinking: bool = False,
        on_delta: Callable[[str, str, float], None] | None = None,
        max_attempts: int = 4,
        retry_backoff_s: float = 0.8,
    ) -> StreamResult:
        """POST /chat/completions with SSE streaming. Calls on_delta(partial_text, chunk, dt_ms) per content delta.
        Retries connect/timeout errors (e.g. Splash restarting) while no token has been received yet."""
        body: dict = {
            "model": self.cfg.qwen_model,
            "messages": messages,
            "max_tokens": max_tokens or self.cfg.qwen_max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": temperature,
            "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
        }
        if schema:
            body["response_format"] = schema
        res = StreamResult()
        t0 = time.perf_counter()
        self.calls += 1
        attempts = 0
        while attempts < max_attempts:
            attempts += 1
            res = StreamResult()
            got_token = False
            try:
                with self._client.stream("POST", f"{self.cfg.qwen_base_url.rstrip('/')}/chat/completions",
                                         json=body, headers=self._headers()) as r:
                    if r.status_code != 200:
                        raw = r.read().decode("utf-8", "replace")
                        res.error = f"HTTP {r.status_code}: {raw[:300]}"
                        res.attempts = attempts
                        res.total_ms = (time.perf_counter() - t0) * 1000.0
                        return res
                    for line in r.iter_lines():
                        if not line:
                            continue
                        if line.startswith(":"):  # splash-keepalive
                            continue
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            j = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if j.get("usage"):
                            res.usage = j["usage"]
                        if j.get("timings"):
                            res.timings = j["timings"]
                        if j.get("metrics"):
                            res.metrics = j["metrics"]
                        for ch in j.get("choices") or []:
                            d = ch.get("delta") or {}
                            c = d.get("content")
                            if c:
                                now = time.perf_counter()
                                if res.first_token_ms is None:
                                    res.first_token_ms = (now - t0) * 1000.0
                                res.text += c
                                got_token = True
                                res.n_chunks += 1
                                if res.first_visible_id_ms is None and parse_partial_id(res.text) is not None:
                                    res.first_visible_id_ms = (now - t0) * 1000.0
                                if on_delta:
                                    on_delta(res.text, c, (now - t0) * 1000.0)
                            rc = d.get("reasoning_content")
                            if rc:
                                res.reasoning += rc
                res.attempts = attempts
                res.total_ms = (time.perf_counter() - t0) * 1000.0
                return res
            except Exception as e:  # network/timeouts
                res.error = f"{type(e).__name__}: {e}"
                res.attempts = attempts
                res.total_ms = (time.perf_counter() - t0) * 1000.0
                if got_token or attempts >= max_attempts:
                    return res
                time.sleep(retry_backoff_s * attempts)
        return res


class GrounderClient:
    """HTTP client for the LAN VLM grounders (Solfan :8790 / UI-Venus :8791)."""

    def __init__(self, cfg: Config, backend: str | None = None):
        self.cfg = cfg
        self.backend = backend or cfg.grounder_backend
        self.url = cfg.solfan_url if self.backend == "solfan" else cfg.uivenus_url
        self._client = httpx.Client(
            timeout=httpx.Timeout(cfg.grounder_timeout_s, connect=5.0), trust_env=False
        )
        self.calls = 0

    def health(self) -> bool:
        try:
            r = self._client.get(self.url.replace("/ground", "/health"), timeout=3.0)
            return r.status_code == 200
        except Exception:
            return False

    def encode(self, image: Image.Image) -> tuple[str, int, int]:
        img = image.convert("RGB")
        m = max(img.size)
        if m > self.cfg.grounder_maxdim:
            s = self.cfg.grounder_maxdim / m
            img = img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.cfg.grounder_jpeg_quality)
        return base64.b64encode(buf.getvalue()).decode("ascii"), img.width, img.height

    def ground(self, image: Image.Image, instruction: str, mode: str | None = None) -> dict:
        b64, w, h = self.encode(image)
        if mode is None:
            mode = "gated" if self.backend == "solfan" else "single"
        payload = {"image_b64": b64, "instruction": instruction, "mode": mode}
        t0 = time.perf_counter()
        self.calls += 1
        try:
            r = self._client.post(self.url, json=payload)
            dt = (time.perf_counter() - t0) * 1000.0
            j = r.json()
            j["_client_ms"] = round(dt, 1)
            j["_backend"] = self.backend
            j["_img_w"] = w
            j["_img_h"] = h
            j["_status"] = r.status_code
            return j
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}", "_client_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "_backend": self.backend, "_status": 0}


# ------------------------------------------------------------------ AX probe (best-effort)
_AX_PROBE: bool | None = None


def ax_trusted() -> bool:
    """True only if the calling process (or its responsible app) holds Accessibility permission."""
    global _AX_PROBE
    if _AX_PROBE is None:
        from .native import native_info
        _AX_PROBE = bool(native_info().get("ax_trusted", False))
    return _AX_PROBE


def osascript_ax_ok() -> bool:
    """Check whether osascript/System Events UI scripting works (needs Accessibility)."""
    rc, out, err = osascript('tell application "System Events" to get count of windows of (first process whose frontmost is true)')
    return rc == 0 and "assistive" not in (err or "").lower() and "辅助" not in (err or "")