"""SoM (Set-of-Mark) element model built from Vision OCR (+ optional Accessibility tree).

Elements carry logical-point boxes (origin top-left) so a selected id maps directly to a click point.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont


@dataclass
class Element:
    id: int
    role: str
    text: str
    x: float
    y: float
    w: float
    h: float
    source: str = "ocr"   # ocr | ax
    conf: float = 1.0
    ref: str = ""         # AX ref (informational, e.g. "ax:<pid>:<idx>:button")
    enabled: bool = True
    focused: bool = False

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0

    @property
    def area(self) -> float:
        return max(1.0, self.w * self.h)

    def contains(self, px: float, py: float, pad: float = 0.0) -> bool:
        return (self.x - pad) <= px <= (self.x + self.w + pad) and (self.y - pad) <= py <= (self.y + self.h + pad)

    def iou(self, other: "Element") -> float:
        x1 = max(self.x, other.x); y1 = max(self.y, other.y)
        x2 = min(self.x + self.w, other.x + other.w); y2 = min(self.y + self.h, other.y + other.h)
        iw, ih = max(0.0, x2 - x1), max(0.0, y2 - y1)
        inter = iw * ih
        if inter <= 0:
            return 0.0
        return inter / (self.area + other.area - inter)


def _clean_text(t: str, max_len: int = 64) -> str:
    t = re.sub(r"\s+", " ", (t or "").strip())
    t = t.replace('"', "'")
    return t[:max_len]


def build_elements(
    ocr: dict,
    *,
    logical_w: float,
    logical_h: float,
    min_conf: float = 0.35,
    max_n: int = 80,
    ax_items: list[dict] | None = None,
) -> list[Element]:
    """Convert Vision OCR output (+ optional AX items) into numbered SoM elements.

    OCR boxes are normalized to the captured image (origin top-left); multiply by the
    logical (point) size of the frame so element ids map 1:1 to click coordinates.
    """
    raw: list[tuple[str, str, float, float, float, float, str, float, dict]] = []
    if ocr and ocr.get("ok"):
        for it in ocr.get("items", []):
            txt = _clean_text(it.get("text", ""))
            conf = float(it.get("conf", 0.0))
            if not txt or conf < min_conf:
                continue
            x = float(it["x"]) * logical_w
            y = float(it["y"]) * logical_h
            w = float(it["w"]) * logical_w
            h = float(it["h"]) * logical_h
            if w < 2 or h < 2:
                continue
            raw.append((txt, "text", x, y, w, h, "ocr", conf, {}))
    # optional Accessibility elements (only when AX trust is granted; see ax.py)
    for ax in ax_items or []:
        txt = _clean_text(ax.get("text", ""))
        if not txt:
            continue
        raw.append((txt, ax.get("role", "element"), float(ax["x"]), float(ax["y"]),
                    float(ax["w"]), float(ax["h"]), "ax", 1.0,
                    {"ref": ax.get("ref", ""), "enabled": bool(ax.get("enabled", True)),
                     "focused": bool(ax.get("focused", False)),
                     "interactive": bool(ax.get("interactive", True))}))

    # dedupe: drop OCR items overlapping an AX element (AX is authoritative for interactive roles)
    ax_els = [r for r in raw if r[6] == "ax"]
    kept = []
    for r in raw:
        if r[6] == "ax" and not r[8].get("interactive", True):
            # a label nested inside an interactive AX control (e.g. statictext inside a button)
            e = Element(0, r[1], r[0], r[2], r[3], r[4], r[5])
            if any(a is not r and a[8].get("interactive", True)
                   and Element(0, a[1], a[0], a[2], a[3], a[4], a[5]).contains(e.cx, e.cy) for a in ax_els):
                continue
        if r[6] == "ocr" and ax_els:
            e = Element(0, r[1], r[0], r[2], r[3], r[4], r[5])
            dup = False
            for a in ax_els:
                ae = Element(0, a[1], a[0], a[2], a[3], a[4], a[5])
                if e.iou(ae) > 0.5 or (ae.contains(e.cx, e.cy) and e.area <= ae.area * 1.3):
                    dup = True
                    break
            if dup:
                continue
        kept.append(r)

    # reading order (row bands of ~24pt, then x) and cap to max_n
    kept.sort(key=lambda r: (round(r[3] / 24.0), r[2]))
    if len(kept) > max_n:
        # prefer highest confidence / AX items when truncating
        kept = sorted(kept, key=lambda r: (r[6] == "ax", r[7]), reverse=True)[:max_n]
        kept.sort(key=lambda r: (round(r[3] / 24.0), r[2]))

    out: list[Element] = []
    for i, (txt, role, x, y, w, h, src, conf, meta) in enumerate(kept, start=1):
        out.append(Element(id=i, role=role, text=txt, x=x, y=y, w=w, h=h, source=src, conf=conf,
                           ref=meta.get("ref", ""), enabled=meta.get("enabled", True),
                           focused=meta.get("focused", False)))
    return out


def som_text(elements: list[Element], max_text: int = 56) -> str:
    """Compact text rendering of the SoM list sent to the text-only picker LLM."""
    lines = []
    for e in elements:
        t = e.text if len(e.text) <= max_text else e.text[: max_text - 1] + "…"
        lines.append(f'[{e.id}] {e.role} "{t}"')
    return "\n".join(lines)


def som_tokens_estimate(elements: list[Element]) -> int:
    return sum(max(4, len(e.text) // 3 + 6) for e in elements)


def render_som(image: Image.Image, elements: list[Element], out_path: str,
               logical_w: float | None = None, logical_h: float | None = None,
               max_edge: int = 1280) -> str:
    """Draw numbered boxes over the screenshot (for debugging / VLM SoM fallback)."""
    lw = logical_w or image.width
    lh = logical_h or image.height
    sx = image.width / lw
    sy = image.height / lh
    im = image.convert("RGB").copy()
    dr = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", max(12, int(14 * max(1.0, image.width / 1280))))
    except Exception:
        font = ImageFont.load_default()
    for e in elements:
        x1, y1 = e.x * sx, e.y * sy
        x2, y2 = (e.x + e.w) * sx, (e.y + e.h) * sy
        dr.rectangle([x1 - 1, y1 - 1, x2 + 1, y2 + 1], outline=(255, 40, 40), width=2)
        label = str(e.id)
        tb = dr.textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0] + 6, tb[3] - tb[1] + 4
        ly = max(0, y1 - th)
        dr.rectangle([x1, ly, x1 + tw, ly + th], fill=(255, 40, 40))
        dr.text((x1 + 3, ly + 1), label, fill=(255, 255, 255), font=font)
    if max(im.size) > max_edge:
        s = max_edge / max(im.size)
        im = im.resize((int(im.width * s), int(im.height * s)), Image.Resampling.LANCZOS)
    im.save(out_path)
    return out_path


def snap_to_element(px: float, py: float, elements: list[Element], pad: float = 8.0) -> tuple[Element | None, float]:
    """Map a raw grounder point (logical points) to the nearest SoM element if close enough.
    Returns (element or None, distance in points)."""
    best: Element | None = None
    best_d = float("inf")
    for e in elements:
        if e.contains(px, py, pad=pad):
            d = 0.0
        else:
            dx = max(e.x - px, 0.0, px - (e.x + e.w))
            dy = max(e.y - py, 0.0, py - (e.y + e.h))
            d = (dx * dx + dy * dy) ** 0.5
        if d < best_d:
            best, best_d = e, d
    radius = 36.0  # points; beyond this the raw point is trusted as-is
    if best is not None and best_d <= radius:
        return best, best_d
    return None, best_d