"""Thin wrappers around macOS native capabilities:
   - bin/skydive_native (Swift): Vision OCR, CGWindowList, display info
   - /usr/sbin/screencapture: full-screen / window capture (no Accessibility needed)
   - osascript (AppleScript): app activation / open_app (no Accessibility needed)
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import threading
from pathlib import Path

from .config import BIN


# ---------------------------------------------------------------- perception daemon (skydive-peek)
# Opt-in switch: SKYDIVE_PEEK=1 routes OCR / capture / info / windows through the resident
# `skydive-peek` daemon (~/claude-code/scratch/perception_daemon). Every call falls back to
# the original CLI path (skydive_native / screencapture) if the daemon is missing or errors.
# SKYDIVE_PEEK unset/0 -> original behaviour, byte-for-byte.
_PEEK_LOCK = threading.Lock()
_PEEK_CLIENT = None
_PEEK_LOAD_TRIED = False


def peek_enabled() -> bool:
    return os.environ.get("SKYDIVE_PEEK", "0").strip().lower() in ("1", "on", "true", "yes", "auto")


def peek_client():
    """PeekClient when SKYDIVE_PEEK is on and client.py is importable, else None. Never raises."""
    global _PEEK_CLIENT, _PEEK_LOAD_TRIED
    if not peek_enabled():
        return None
    if _PEEK_CLIENT is not None:
        return _PEEK_CLIENT
    with _PEEK_LOCK:
        if _PEEK_LOAD_TRIED:
            return _PEEK_CLIENT
        _PEEK_LOAD_TRIED = True
        try:
            d = Path(os.environ.get("SKYDIVE_PEEK_DIR")
                     or (Path.home() / "claude-code" / "scratch" / "perception_daemon"))
            cp = d / "client.py"
            if not cp.is_file():
                return None
            spec = importlib.util.spec_from_file_location("skydive_peek_client", cp)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["skydive_peek_client"] = mod
            spec.loader.exec_module(mod)
            _PEEK_CLIENT = mod.PeekClient(
                sock_path=os.environ.get("SKYDIVE_PEEK_SOCK") or None,
                bin_path=os.environ.get("SKYDIVE_PEEK_BIN") or None,
                autostart=(os.environ.get("SKYDIVE_PEEK_AUTOSTART", "1").strip().lower()
                           not in ("0", "false", "off", "no")),
            )
        except Exception:
            _PEEK_CLIENT = None
        return _PEEK_CLIENT


def run_native(args: list[str], timeout: float = 90.0) -> dict | list:
    p = subprocess.run([str(BIN), *args], capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or "").strip()
    try:
        return json.loads(out) if out else {}
    except json.JSONDecodeError:
        return {"error": f"bad json from native: {out[:200]} {p.stderr[:200]}"}


def native_info() -> dict:
    pk = peek_client()
    if pk is not None:
        try:
            r = pk.info()
            if isinstance(r, dict) and r.get("ok"):
                return r
        except Exception:
            pass
    return run_native(["info"])


def list_windows() -> list[dict]:
    pk = peek_client()
    if pk is not None:
        try:
            r = pk.request({"cmd": "windows"})
            if isinstance(r, dict) and r.get("ok") and isinstance(r.get("windows"), list):
                return r["windows"]
        except Exception:
            pass
    r = run_native(["windows"])
    return r if isinstance(r, list) else []


def ocr_file(path: str | Path, *, maxdim: int = 1280, lang: str = "en-US",
             fast: bool = False, minh: float | None = None) -> dict:
    """Run macOS Vision OCR. Returns {ok, ow, oh, ms, items:[{text,conf,x,y,w,h}]} (normalized xywh)."""
    pk = peek_client()
    if pk is not None:
        try:
            r = pk.ocr_file(str(path), maxdim=maxdim, lang=lang, fast=fast, minh=minh)
            if isinstance(r, dict) and r.get("ok"):
                r.setdefault("via", "peek")
                return r
        except Exception:
            pass
    args = ["ocr", str(path), "--maxdim", str(maxdim), "--lang", lang]
    if fast:
        args.append("--fast")
    if minh is not None:
        args += ["--minh", str(minh)]
    return run_native(args)


def stream_status() -> dict | None:
    """SCStream cache status from the peek daemon ({ok, running, gen, logical_w, logical_h, ...})."""
    pk = peek_client()
    if pk is None:
        return None
    try:
        r = pk.stream()
        return r if isinstance(r, dict) else None
    except Exception:
        return None


def wait_change(*, timeout_ms: int = 2000, since_gen: int | None = None, region=None,
                pad: float | None = None) -> dict | None:
    """Long-poll the daemon stream until the screen changes since `since_gen` (or baseline)."""
    pk = peek_client()
    if pk is None:
        return None
    try:
        r = pk.wait_change(timeout_ms=timeout_ms, since_gen=since_gen, region=region, pad=pad)
        return r if isinstance(r, dict) else None
    except Exception:
        return None


def ocr_region(region, *, maxdim: int = 1280, lang: str | None = None, fast: bool = False,
               minh: float | None = None, from_stream: bool = True) -> dict | None:
    """OCR a logical-point region `[x, y, w, h]` via the daemon (stream frame by default).
    Items are normalized to the cropped region; logical_w/logical_h = region size."""
    pk = peek_client()
    if pk is None:
        return None
    try:
        r = pk.ocr(region=[float(v) for v in region], maxdim=maxdim, lang=lang, fast=fast,
                   minh=minh, from_stream=bool(from_stream))
        if isinstance(r, dict) and r.get("ok"):
            r.setdefault("via", "peek")
            return r
    except Exception:
        pass
    return None


def capture_shot(out_path: str | Path, *, fmt: str = "png", window_id: int | None = None,
                 maxdim: int = 0) -> dict | None:
    """Daemon capture -> save. Returns the shot response dict, or None (caller falls back)."""
    pk = peek_client()
    if pk is None:
        return None
    try:
        src = os.environ.get("SKYDIVE_PEEK_SOURCE", "auto")
        if window_id is not None:
            r = pk.shot(path=str(out_path), fmt=fmt, window=int(window_id), source=src, maxdim=maxdim)
        else:
            # SKYDIVE_PEEK_FROM_STREAM=1 -> daemon serves the latest SCStream cached frame
            # (1280x720, ~4 ms) instead of a fresh full-res CG capture (~35-45 ms); the daemon
            # falls back to CG automatically if the stream is down/stale. Old clients/daemons
            # without from_stream raise TypeError -> caught below -> caller falls back to CLI.
            from_stream = os.environ.get("SKYDIVE_PEEK_FROM_STREAM", "0").strip().lower() in ("1", "on", "true", "yes")
            if from_stream:
                r = pk.shot(path=str(out_path), fmt=fmt, source=src, maxdim=maxdim, from_stream=True)
            else:
                r = pk.shot(path=str(out_path), fmt=fmt, source=src, maxdim=maxdim)
        if isinstance(r, dict) and r.get("ok") and Path(out_path).exists():
            return r
    except Exception:
        pass
    return None


def capture_full(out_path: str | Path, fmt: str = "png") -> float:
    """Full-screen capture via screencapture (or daemon). Returns elapsed ms."""
    r = capture_shot(out_path, fmt=fmt)
    if r is not None:
        return float(r.get("wall_ms") or r.get("total_ms") or 0.0)
    t0 = time.perf_counter()
    subprocess.run(["screencapture", "-x", "-t", fmt, str(out_path)], check=True, timeout=15)
    return (time.perf_counter() - t0) * 1000.0


def capture_window(window_id: int, out_path: str | Path, fmt: str = "png") -> float:
    """Single-window capture (`screencapture -l <id>`, no window shadow) or daemon. Returns elapsed ms."""
    r = capture_shot(out_path, fmt=fmt, window_id=int(window_id))
    if r is not None:
        return float(r.get("wall_ms") or r.get("total_ms") or 0.0)
    t0 = time.perf_counter()
    subprocess.run(["screencapture", "-x", "-o", "-l", str(window_id), "-t", fmt, str(out_path)],
                   check=True, timeout=15)
    return (time.perf_counter() - t0) * 1000.0


def frontmost() -> dict:
    # NB: always use the local helper, not the peek daemon: the daemon's `info` reports a stale
    # `frontmost`/`frontmost_pid` (observed: stuck on the app that was frontmost when the daemon
    # started), which would make frontmost_window() pick the wrong window.
    return run_native(["info"])


def frontmost_window() -> dict | None:
    """Return the layer-0 window belonging to the frontmost application (largest area)."""
    info = frontmost()
    pid = info.get("frontmost_pid")
    ws = [w for w in list_windows() if w.get("pid") == pid and w.get("layer") == 0
          and w.get("w", 0) > 80 and w.get("h", 0) > 80]
    if not ws:
        return None
    ws.sort(key=lambda w: w["w"] * w["h"], reverse=True)
    return ws[0]


def osascript(script: str, timeout: float = 10.0) -> tuple[int, str, str]:
    p = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def activate_app(app: str) -> tuple[bool, str]:
    """Bring an app to the front via Apple events (works without Accessibility permission)."""
    safe = app.replace('"', '\\"')
    rc, out, err = osascript(f'tell application "{safe}" to activate')
    return rc == 0, (err or out)