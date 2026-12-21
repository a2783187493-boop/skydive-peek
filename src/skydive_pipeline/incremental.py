"""Incremental perception for the streaming pipeline: stream wait_change gating + region OCR merge.

Opt-in (`SKYDIVE_INCREMENTAL=1` / `StreamingSession(incremental=True)` / CLI `--incremental`).

Live path uses the resident perception daemon's SCStream (perception_daemon v1.1.0, reached through
native.py -> peek_client()):

  * every step first long-polls `wait_change(since_gen=last_processed_gen, timeout_ms=...)`;
    on timeout (`changed=false`) perception is skipped and the cached SoM element table is reused
    -> **0 OCR** for a static screen;
  * on change the daemon returns `region` = logical `[x, y, w, h]` bbox of the changed tiles;
    if the region is small enough (`region area / screen area <= incremental_max_region_frac`)
    only that region is OCR'd (daemon `ocr` with `region` + `from_stream`, items normalized to the
    crop) and merged into the cached full-screen SoM; otherwise full-screen OCR runs;
  * any daemon/stream failure (`ok=false`, `stream_unavailable`) silently falls back to the
    original capture -> FrameGate -> full OCR path.

`FixtureStreamBackend` is an offline stand-in for the daemon over fixture screens (synthetic bench
and smoke tests): switching screens bumps `gen` + records the pixel-diff bbox; region OCR runs real
Vision OCR on the cropped fixture image.
"""
from __future__ import annotations

import os
import tempfile
import time

from PIL import Image, ImageChops

from . import native
from .frames import Frame, load_frame
from .som import Element, build_elements

DEFAULT_MAX_REGION_FRAC = 0.35


# =====================================================================================
# Region OCR -> full-screen SoM merge
# =====================================================================================
def _intersects(e: Element, region) -> bool:
    rx, ry, rw, rh = region
    x1 = max(e.x, rx)
    y1 = max(e.y, ry)
    x2 = min(e.x + e.w, rx + rw)
    y2 = min(e.y + e.h, ry + rh)
    return (x2 - x1) > 0.5 and (y2 - y1) > 0.5


def build_region_elements(ocr_resp: dict, region, *, min_conf: float = 0.35, max_n: int = 80) -> list[Element]:
    """Region-OCR response (items normalized to the region crop) -> Elements in global logical pts."""
    rx, ry, rw, rh = (float(v) for v in region)
    els = build_elements(ocr_resp, logical_w=rw, logical_h=rh, min_conf=min_conf, max_n=max_n)
    return [Element(0, e.role, e.text, e.x + rx, e.y + ry, e.w, e.h, source=e.source, conf=e.conf)
            for e in els]


def merge_region_elements(cached: list[Element], region_elements: list[Element], region,
                          *, logical_w: float, logical_h: float, max_n: int = 80) -> list[Element]:
    """Keep cached elements that do not intersect `region`, insert the fresh region OCR elements,
    renumber ids in reading order (row bands of 24 pt, then x) and cap at max_n."""
    kept = [e for e in cached if not _intersects(e, region)]
    merged = kept + region_elements
    merged.sort(key=lambda e: (round(e.y / 24.0), e.x))
    if len(merged) > max_n:
        merged = sorted(merged, key=lambda e: e.conf, reverse=True)[:max_n]
        merged.sort(key=lambda e: (round(e.y / 24.0), e.x))
    return [Element(i, e.role, e.text, e.x, e.y, e.w, e.h, source=e.source, conf=e.conf,
                    ref=e.ref, enabled=e.enabled, focused=e.focused)
            for i, e in enumerate(merged, start=1)]


def region_frac(region, logical_w: float, logical_h: float) -> float:
    if not region or logical_w <= 0 or logical_h <= 0:
        return 1.0
    return max(0.0, min(1.0, float(region[2]) * float(region[3]) / (logical_w * logical_h)))


def diff_region(prev_img: Image.Image | None, cur_img: Image.Image, logical_w: float, logical_h: float,
                *, level: int = 12, pad: float = 16.0):
    """(logical region [x,y,w,h] | None, changed pixel fraction) between two same-size screens."""
    if prev_img is None or prev_img.size != cur_img.size:
        return (0.0, 0.0, float(logical_w), float(logical_h)), 1.0
    diff = ImageChops.difference(prev_img.convert("L"), cur_img.convert("L"))
    mask = diff.point(lambda v: 255 if v > level else 0)
    bbox = mask.getbbox()
    hist = mask.histogram()
    n = float(mask.width * mask.height) if mask.width and mask.height else 0.0
    frac = (hist[255] / n) if n else 0.0
    if bbox is None or frac <= 0.0:
        return None, 0.0
    sx = float(logical_w) / mask.width
    sy = float(logical_h) / mask.height
    x0, y0, x1, y1 = bbox
    lx0 = max(0.0, x0 * sx - pad)
    ly0 = max(0.0, y0 * sy - pad)
    lx1 = min(float(logical_w), x1 * sx + pad)
    ly1 = min(float(logical_h), y1 * sy + pad)
    return (round(lx0, 1), round(ly0, 1), round(lx1 - lx0, 1), round(ly1 - ly0, 1)), round(frac, 5)


# =====================================================================================
# Live backend: perception daemon SCStream
# =====================================================================================
class PeekStreamBackend:
    """Live stream backend over `skydive-peek` (SCStream cache + wait_change + region OCR)."""

    name = "peek"

    def status(self) -> dict | None:
        return native.stream_status()

    def wait_change(self, *, since_gen: int | None = None, timeout_ms: int = 800,
                    pad: float | None = None, region=None) -> dict | None:
        return native.wait_change(timeout_ms=timeout_ms, since_gen=since_gen, region=region, pad=pad)

    def ocr_region(self, region, cfg) -> dict | None:
        return native.ocr_region(region, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang,
                                 fast=cfg.ocr_fast, minh=0.004, from_stream=True)

    def capture_frame(self, cfg, frame_dir) -> Frame | None:
        return None          # live capture is done by StreamingSession.capture() (peek shot)


# =====================================================================================
# Offline backend: fixture screens standing in for the stream (bench / tests)
# =====================================================================================
class FixtureStreamBackend:
    """Offline stand-in for the SCStream daemon over a dict of fixture screens."""

    name = "fixture"

    def __init__(self, screens: dict[str, dict] | None = None, *, sleep_timeout: bool = False,
                 pad: float = 16.0):
        # screens[name] = {"path": str|None, "image": PIL.Image, "logical_w": float, "logical_h": float}
        self.screens: dict[str, dict] = screens or {}
        self.current: str | None = None
        self.gen = 0
        self.last_change: dict | None = None
        self.sleep_timeout = sleep_timeout
        self.pad = pad
        self.stats = {"set_screen": 0, "wait_change": 0, "ocr_region": 0,
                      "ocr_region_ms": [], "ocr_region_area": []}

    # ---- fixture control -------------------------------------------------
    def add_screen(self, name: str, image: Image.Image, *, path: str | None = None,
                   logical_w: float | None = None, logical_h: float | None = None):
        self.screens[name] = {"path": path, "image": image,
                              "logical_w": float(logical_w or image.width),
                              "logical_h": float(logical_h or image.height)}

    def set_screen(self, name: str) -> bool:
        """Show another fixture screen; bumps gen + records the diff bbox when pixels changed."""
        self.stats["set_screen"] += 1
        if self.current == name:
            return False
        prev = self.screens.get(self.current) if self.current else None
        cur = self.screens[name]
        if prev is not None:
            reg, frac = diff_region(prev["image"], cur["image"], cur["logical_w"], cur["logical_h"],
                                    pad=self.pad)
            if reg is not None:
                self.gen += 1
                x, y, w, h = reg
                self.last_change = {"gen": self.gen, "region": [x, y, w, h],
                                    "bbox_logical": [x, y, x + w, y + h], "ratio": frac,
                                    "reason": "changed_pixels", "tiles": None, "hamming": None}
            # identical pixels -> no new gen (screen unchanged)
        self.current = name
        return True

    def _cur(self) -> dict:
        if self.current is None:
            raise RuntimeError("FixtureStreamBackend: no screen set")
        return self.screens[self.current]

    # ---- backend protocol --------------------------------------------------
    def status(self) -> dict:
        cur = self.screens.get(self.current) if self.current else None
        return {"ok": cur is not None, "running": True, "gen": self.gen,
                "logical_w": cur["logical_w"] if cur else 0.0,
                "logical_h": cur["logical_h"] if cur else 0.0, "source": "fixture"}

    def wait_change(self, *, since_gen=None, timeout_ms: int = 800, pad=None, region=None) -> dict:
        self.stats["wait_change"] += 1
        t0 = time.perf_counter()
        cur = self._cur()
        changed = bool(since_gen is not None and self.gen > since_gen and self.last_change is not None
                       and self.last_change["gen"] == self.gen)
        if changed:
            lc = self.last_change
            return {"ok": True, "changed": True, "timed_out": False, "immediate": True,
                    "gen": self.gen, "since_gen": since_gen, "elapsed_ms": 0.0,
                    "region": list(lc["region"]), "bbox_logical": list(lc["bbox_logical"]),
                    "reason": lc["reason"], "ratio": lc["ratio"], "hamming": None, "tiles": None,
                    "logical_w": cur["logical_w"], "logical_h": cur["logical_h"], "stream_running": True}
        if self.sleep_timeout and timeout_ms:
            time.sleep(timeout_ms / 1000.0)
        return {"ok": True, "changed": False, "timed_out": True, "gen": self.gen,
                "since_gen": since_gen, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "timeout_ms": timeout_ms, "logical_w": cur["logical_w"], "logical_h": cur["logical_h"],
                "stream_running": True}

    def capture_frame(self, cfg, frame_dir) -> Frame:
        cur = self._cur()
        t0 = time.perf_counter()
        path = cur.get("path")
        if path and os.path.exists(path):
            fr = load_frame(path, kind="file", meta={"via": "fixture_stream", "screen": self.current})
        else:
            fr = Frame(path=str(path or ""), image=cur["image"].copy(), ts=time.time(),
                       capture_ms=0.0, kind="file",
                       meta={"via": "fixture_stream", "screen": self.current})
        fr.logical_w = cur["logical_w"]
        fr.logical_h = cur["logical_h"]
        fr.capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return fr

    def ocr_region(self, region, cfg) -> dict | None:
        cur = self._cur()
        img = cur["image"]
        lw, lh = cur["logical_w"], cur["logical_h"]
        sx, sy = img.width / lw, img.height / lh
        rx, ry, rw, rh = (float(v) for v in region)
        box = (max(0, int(round(rx * sx))), max(0, int(round(ry * sy))),
               min(img.width, int(round((rx + rw) * sx))), min(img.height, int(round((ry + rh) * sy))))
        if box[2] <= box[0] or box[3] <= box[1]:
            return None
        crop = img.crop(box)
        fd, tmp = tempfile.mkstemp(prefix="skydive_inc_region_", suffix=".png")
        os.close(fd)
        t0 = time.perf_counter()
        try:
            crop.save(tmp)
            ocr = native.ocr_file(tmp, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang,
                                  fast=cfg.ocr_fast, minh=0.004)
        except Exception:
            return None
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if not isinstance(ocr, dict) or not ocr.get("ok"):
            return None
        self.stats["ocr_region"] += 1
        self.stats["ocr_region_ms"].append(ms)
        self.stats["ocr_region_area"].append(round(rw * rh / (lw * lh), 4))
        return {"ok": True, "items": ocr.get("items", []), "logical_w": rw, "logical_h": rh,
                "ms": ocr.get("ms"), "wall_ms": ms, "via": "fixture",
                "crop_wh": [crop.width, crop.height]}