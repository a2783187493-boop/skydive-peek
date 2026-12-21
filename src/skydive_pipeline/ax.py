"""Accessibility (AX) tree -> SoM elements (AX-first fast path).

`dump(pid)` shells out to `bin/skydive_native axdump` (Swift / AXUIElement API; requires the helper
to hold Accessibility trust, which it does on this host). `to_som_items()` turns raw AX nodes into
the dict shape that `som.build_elements(..., ax_items=...)` already understands:
  - container roles are dropped (a window/group label would otherwise swallow OCR children in the
    SoM dedupe, since AX is treated as authoritative);
  - AX role names are mapped to compact lowercase roles ("AXButton" -> "button");
  - frames are shifted/clipped to the captured area (global screen pts for full-screen captures,
    window-local pts for `-l <windowid>` captures);
  - label priority: title > placeholder > description > value;
  - whole-document text areas (long AXValue) and duplicate boxes are dropped.
"""
from __future__ import annotations

from . import native

ROLE_MAP = {
    "AXButton": "button", "AXMenuButton": "menubutton", "AXPopUpButton": "popupbutton",
    "AXCheckBox": "checkbox", "AXRadioButton": "radiobutton", "AXMenuItem": "menuitem",
    "AXMenuBarItem": "menubaritem", "AXTextField": "textfield", "AXSearchField": "searchfield",
    "AXTextArea": "textarea", "AXStaticText": "statictext", "AXLink": "link", "AXTab": "tab",
    "AXComboBox": "combobox", "AXSlider": "slider", "AXDisclosureTriangle": "disclosure",
    "AXIncrementor": "stepper", "AXImage": "image", "AXColorWell": "colorwell",
    "AXHeading": "heading", "AXCell": "cell", "AXRow": "row",
}

CONTAINER_ROLES = {
    "AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea", "AXTabGroup",
    "AXToolbar", "AXMenuBar", "AXMenu", "AXList", "AXOutline", "AXTable", "AXBrowser", "AXWebArea",
    "AXSheet", "AXUnknown", "AXRow", "AXColumn", "AXScrollBar", "AXValueIndicator", "AXSplitter",
    "AXGrowArea", "AXRuler", "AXRulerMarker", "AXColumnHeader", "AXMenuItemMarkChar",
}

INTERACTIVE_ROLES = {
    "AXButton", "AXMenuButton", "AXPopUpButton", "AXCheckBox", "AXRadioButton", "AXMenuItem",
    "AXMenuBarItem", "AXTextField", "AXSearchField", "AXTextArea", "AXComboBox", "AXLink", "AXTab",
    "AXSlider", "AXDisclosureTriangle", "AXIncrementor", "AXColorWell",
}


def dump(pid: int | None = None, *, max_nodes: int = 800, max_depth: int = 14,
         timeout: float = 0.5, budget_s: float = 2.0) -> dict:
    """Dump the AX tree of `pid` (default: frontmost app). Returns the helper's JSON dict."""
    args = ["axdump", "--max", str(max_nodes), "--depth", str(max_depth),
            "--timeout", str(timeout), "--budget-s", str(budget_s)]
    if pid:
        args += ["--pid", str(int(pid))]
    try:
        r = native.run_native(args, timeout=budget_s + timeout * 3 + 5.0)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "items": []}
    if not isinstance(r, dict) or not r.get("ok"):
        return {"ok": False, "error": (r or {}).get("error", "axdump failed") if isinstance(r, dict) else "axdump failed",
                "items": []}
    return r


def to_som_items(raw_items: list[dict], *, origin: tuple[float, float] = (0.0, 0.0),
                 clip: tuple[float, float] | None = None, max_items: int = 120,
                 max_area_frac: float = 0.35, skip_textarea_over: int = 30,
                 pid: int | None = None) -> list[dict]:
    """Adapt raw AX nodes to SoM `ax_items` (dicts with text/role/x/y/w/h + ref/enabled/focused)."""
    ox, oy = origin
    cw, ch = clip if clip else (None, None)
    out: list[dict] = []
    seen: set[tuple] = set()
    for idx, it in enumerate(raw_items or []):
        raw_role = it.get("role", "") or ""
        if raw_role in CONTAINER_ROLES:
            continue
        role = ROLE_MAP.get(raw_role, raw_role[2:].lower() if raw_role.startswith("AX") else (raw_role.lower() or "element"))
        text = (it.get("text") or "").strip()
        value_len = int(it.get("valueLen") or len(it.get("value") or ""))
        if raw_role == "AXTextArea" and value_len > skip_textarea_over:
            continue  # whole-document text area: its value is the document, not a clickable label
        if not text:
            continue
        if len(text) > 80:
            text = text[:79] + "…"
        try:
            x = float(it["x"]) - ox
            y = float(it["y"]) - oy
            w = float(it["w"])
            h = float(it["h"])
        except Exception:  # noqa: BLE001
            continue
        if cw is not None and ch is not None:
            x1, y1 = max(0.0, x), max(0.0, y)
            x2, y2 = min(cw, x + w), min(ch, y + h)
            x, y, w, h = x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1)
            if w * h > max_area_frac * cw * ch:
                continue
        if w < 2 or h < 2:
            continue
        key = (role, round(x / 2), round(y / 2), round(w), round(h), text.lower())
        if key in seen:
            continue
        seen.add(key)
        interactive = bool(it.get("interactive", raw_role in INTERACTIVE_ROLES))
        out.append({
            "text": text, "role": role,
            "x": x, "y": y, "w": w, "h": h,
            "ref": f"ax:{pid or 0}:{idx}:{role}",
            "enabled": bool(it.get("enabled", True)),
            "focused": bool(it.get("focused", False)),
            "pressable": bool(it.get("press", False)),
            "interactive": interactive,
            "description": (it.get("description") or "").strip(),
        })
    # drop icon/image items whose label duplicates a real text control (e.g. document icon + filename)
    label_roles: dict[str, set[str]] = {}
    for d in out:
        if d["role"] != "image":
            label_roles.setdefault(d["text"].lower(), set()).add(d["role"])
    if label_roles:
        out = [d for d in out if not (d["role"] == "image" and d["text"].lower() in label_roles)]
    if len(out) > max_items:
        out.sort(key=lambda d: (not d["focused"], not d["interactive"], not d["pressable"], d["y"], d["x"]))
        out = out[:max_items]
    return out