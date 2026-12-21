"""Frame representation + change-gated frame pipeline (dHash + pixel-diff ratio)."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps

from . import native
from .config import Config


@dataclass
class Frame:
    path: str
    image: Image.Image            # RGB pixels
    ts: float
    capture_ms: float
    kind: str = "full"            # full | window | file
    meta: dict = field(default_factory=dict)
    # logical size (points) for mapping element boxes; defaults to pixel size
    logical_w: float = 0.0
    logical_h: float = 0.0

    def __post_init__(self):
        if not self.logical_w:
            self.logical_w = float(self.image.width)
        if not self.logical_h:
            self.logical_h = float(self.image.height)

    @property
    def px_per_pt(self) -> tuple[float, float]:
        return (self.image.width / self.logical_w, self.image.height / self.logical_h)


def load_frame(path: str | Path, *, kind: str = "file", meta: dict | None = None) -> Frame:
    t0 = time.perf_counter()
    img = Image.open(path).convert("RGB")
    img.load()
    ms = (time.perf_counter() - t0) * 1000.0
    return Frame(path=str(path), image=img, ts=time.time(), capture_ms=ms, kind=kind, meta=meta or {})


def _peek_shot_fmt() -> tuple[str, str]:
    """(fmt, ext) for daemon shots. SKYDIVE_PEEK_SHOT_FMT=png|jpg (default jpg: ~27 ms save vs ~280 ms PNG)."""
    fmt = (os.environ.get("SKYDIVE_PEEK_SHOT_FMT") or "jpg").strip().lower()
    return ("jpg", "jpg") if fmt in ("jpg", "jpeg") else ("png", "png")


def capture_full(cfg: Config, out_dir: str | Path) -> Frame:
    # optional fast path: resident skydive-peek daemon (CG capture ~19 ms + jpg save ~27 ms, no
    # per-frame native_info); falls back to the original screencapture + native_info path.
    if native.peek_enabled():
        fmt, ext = _peek_shot_fmt()
        out = Path(out_dir) / f"frame_full_{int(time.time() * 1000)}.{ext}"
        shot = native.capture_shot(out, fmt=fmt)
        if shot is not None:
            t0 = time.perf_counter()
            img = Image.open(out).convert("RGB")
            img.load()
            load_ms = (time.perf_counter() - t0) * 1000.0
            return Frame(path=str(out), image=img, ts=time.time(),
                         capture_ms=float(shot.get("wall_ms") or shot.get("total_ms") or 0.0), kind="full",
                         meta={"w": img.width, "h": img.height, "via": "peek", "fmt": fmt,
                               "shot_capture_ms": shot.get("capture_ms"), "save_ms": shot.get("save_ms"),
                               "load_ms": round(load_ms, 1), "source_used": shot.get("source_used")},
                         logical_w=float(shot.get("logical_w") or img.width),
                         logical_h=float(shot.get("logical_h") or img.height))
    out = Path(out_dir) / f"frame_full_{int(time.time() * 1000)}.png"
    ms = native.capture_full(out)
    img = Image.open(out).convert("RGB")
    img.load()
    info = native.native_info()
    return Frame(path=str(out), image=img, ts=time.time(), capture_ms=ms, kind="full",
                 meta={"w": img.width, "h": img.height},
                 logical_w=float(info.get("width", img.width)), logical_h=float(info.get("height", img.height)))


def capture_window_by_id(win: dict, out_dir: str | Path) -> Frame:
    """Capture a specific window by id (immune to focus stealing by other apps)."""
    if native.peek_enabled():
        fmt, ext = _peek_shot_fmt()
        out = Path(out_dir) / f"frame_win_{win['id']}_{int(time.time() * 1000)}.{ext}"
        shot = native.capture_shot(out, fmt=fmt, window_id=int(win["id"]))
        if shot is not None:
            img = Image.open(out).convert("RGB")
            img.load()
            return Frame(path=str(out), image=img, ts=time.time(),
                         capture_ms=float(shot.get("wall_ms") or shot.get("total_ms") or 0.0), kind="window",
                         meta={"window_id": win["id"], "owner": win.get("owner", ""), "name": win.get("name", ""),
                               "pid": win.get("pid"), "wx": win["x"], "wy": win["y"], "ww": win["w"], "wh": win["h"],
                               "via": "peek", "fmt": fmt},
                         logical_w=float(win["w"]), logical_h=float(win["h"]))
    out = Path(out_dir) / f"frame_win_{win['id']}_{int(time.time() * 1000)}.png"
    ms = native.capture_window(int(win["id"]), out)
    img = Image.open(out).convert("RGB")
    img.load()
    return Frame(path=str(out), image=img, ts=time.time(), capture_ms=ms, kind="window",
                 meta={"window_id": win["id"], "owner": win.get("owner", ""), "name": win.get("name", ""),
                       "pid": win.get("pid"), "wx": win["x"], "wy": win["y"], "ww": win["w"], "wh": win["h"]},
                 logical_w=float(win["w"]), logical_h=float(win["h"]))


def capture_front_window(cfg: Config, out_dir: str | Path) -> Frame | None:
    """Capture the frontmost app's main window. Returns None if no suitable window."""
    win = native.frontmost_window()
    if not win:
        return None
    return capture_window_by_id(win, out_dir)


def find_window_by_owner(owners: set[str], min_side: int = 80) -> dict | None:
    """Find the largest layer-0 on-screen window whose owner name is in `owners`."""
    ws = [w for w in native.list_windows() if w.get("layer") == 0 and w.get("owner") in owners
          and w.get("w", 0) > min_side and w.get("h", 0) > min_side]
    if not ws:
        return None
    ws.sort(key=lambda w: w["w"] * w["h"], reverse=True)
    return ws[0]


# ---------------------------------------------------------------- diff / hashing
def dhash(img: Image.Image, hash_size: int = 16) -> int:
    """Difference hash: returns an int bitmask of (hash_size^2) bits."""
    g = ImageOps.grayscale(img).resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    px = list(g.getdata())
    bits = 0
    for row in range(hash_size):
        base = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def changed_ratio(prev: Image.Image, cur: Image.Image, *, level: int = 12, size=(96, 54)) -> float:
    """Fraction of thumbnail pixels whose grayscale value changed by more than `level`."""
    a = ImageOps.grayscale(prev).resize(size, Image.Resampling.BILINEAR)
    b = ImageOps.grayscale(cur).resize(size, Image.Resampling.BILINEAR)
    pa, pb = a.tobytes(), b.tobytes()
    n = len(pa)
    diff = sum(1 for x, y in zip(pa, pb) if abs(x - y) > level)
    return diff / n if n else 0.0


@dataclass
class GateResult:
    passed: bool
    reason: str        # first | changed_pixels | changed_hash | unchanged
    hamming: int
    ratio: float
    ms: float


class FrameGate:
    """Change-gated frame pipeline: decides if a new frame is worth re-processing."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._prev_img: Image.Image | None = None
        self._prev_hash: int | None = None
        self.stats = {"pass": 0, "skip": 0}

    def reset(self):
        self._prev_img = None
        self._prev_hash = None

    def check(self, frame: Frame) -> GateResult:
        t0 = time.perf_counter()
        h = dhash(frame.image)
        if self._prev_img is None or self._prev_hash is None:
            res = GateResult(True, "first", 0, 1.0, 0.0)
        else:
            dist = hamming(self._prev_hash, h)
            ratio = changed_ratio(self._prev_img, frame.image, level=self.cfg.diff_pixel_level)
            passed = (dist > self.cfg.diff_hash_hamming) or (ratio >= self.cfg.diff_change_ratio)
            reason = ("changed_hash" if dist > self.cfg.diff_hash_hamming else
                      "changed_pixels" if passed else "unchanged")
            res = GateResult(passed, reason, dist, ratio, 0.0)
        res.ms = (time.perf_counter() - t0) * 1000.0
        # Always update baseline so slow drifts accumulate and eventually trip the gate.
        self._prev_img = frame.image
        self._prev_hash = h
        self.stats["pass" if res.passed else "skip"] += 1
        return res