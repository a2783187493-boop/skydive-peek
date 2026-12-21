"""Offline smoke tests (no network / LLM calls): frame gate, SoM, rule selector, risk gate, snap."""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image, ImageDraw  # noqa: E402
from skydive_pipeline.actions import Action, ConfirmationGate, classify_risk, detect_open_app  # noqa: E402
from skydive_pipeline.config import load_config  # noqa: E402
from skydive_pipeline.frames import Frame, FrameGate, changed_ratio, dhash, hamming, load_frame  # noqa: E402
from skydive_pipeline.selector import RuleSelector  # noqa: E402
from skydive_pipeline.som import Element, build_elements, render_som, snap_to_element, som_text  # noqa: E402
from skydive_pipeline.synthetic import in_gt, make_screens  # noqa: E402
from skydive_pipeline.telemetry import percentile, summarize  # noqa: E402


def test_percentile():
    assert percentile([], 50) is None
    assert percentile([1, 2, 3, 4, 5], 50) == 3.0
    assert percentile([1, 2, 3, 4, 5], 100) == 5.0
    s = summarize([10, 20, 30])
    assert s["n"] == 3 and s["min"] == 10 and s["max"] == 30


def test_frame_gate():
    cfg = load_config()
    a = Image.new("RGB", (640, 400), (240, 240, 240))
    b = a.copy()
    ImageDraw.Draw(b).rectangle([50, 50, 250, 120], fill=(10, 120, 255))
    fa = Frame("a", a, 0.0, 1.0)
    fb = Frame("b", b, 0.0, 1.0)
    g = FrameGate(cfg)
    r1 = g.check(fa)
    r2 = g.check(fb)       # changed -> pass
    r3 = g.check(Frame("b2", b, 0.0, 1.0))        # identical -> skip
    assert r1.passed and r1.reason == "first"
    assert r2.passed and r2.ratio > 0.004
    assert (not r3.passed) and r3.reason == "unchanged"
    assert hamming(dhash(a), dhash(a)) == 0 and dhash(a) != dhash(b)
    assert changed_ratio(a, a) == 0.0


def test_som_and_rule():
    ocr = {"ok": True, "items": [
        {"text": "Send", "conf": 0.99, "x": 0.10, "y": 0.10, "w": 0.08, "h": 0.04},
        {"text": "Save Draft", "conf": 0.99, "x": 0.30, "y": 0.10, "w": 0.12, "h": 0.04},
        {"text": "Profile", "conf": 0.99, "x": 0.50, "y": 0.10, "w": 0.08, "h": 0.04},
        {"text": "Save Profile", "conf": 0.99, "x": 0.50, "y": 0.20, "w": 0.12, "h": 0.04},
        {"text": "low", "conf": 0.10, "x": 0.0, "y": 0.0, "w": 0.1, "h": 0.1},
    ]}
    els = build_elements(ocr, logical_w=1000, logical_h=500, min_conf=0.35)
    assert len(els) == 4 and all(e.role == "text" for e in els)
    txt = som_text(els)
    assert '[1] text "Send"' in txt or "[1] text" in txt
    rs = RuleSelector()
    p = rs.pick("Click the Save Draft button", els)
    assert p and els[p.element_id - 1].text == "Save Draft"
    p = rs.pick('press "Send" now', els)
    assert p and els[p.element_id - 1].text == "Send"
    p = rs.pick("save my profile changes", els)          # token-gap match
    assert p and els[p.element_id - 1].text == "Save Profile"
    p = rs.pick("throw away this draft", els)             # no lexical overlap -> None (LLM's turn)
    assert p is None
    snapped, d = snap_to_element(140, 60, els)
    assert snapped is not None and snapped.text == "Send" and d == 0.0
    snapped, d = snap_to_element(900, 480, els)
    assert snapped is None
    # render_som does not crash
    img = Image.new("RGB", (1000, 500), (255, 255, 255))
    out = ROOT / "results" / "som" / "_smoke_som.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    assert render_som(img, els, str(out)) == str(out) and out.exists()


def test_risk_gate():
    els = [Element(1, "button", "Delete Profile", 10, 10, 100, 30),
           Element(2, "button", "Dark", 10, 60, 60, 30),
           Element(3, "field", "Password", 10, 110, 120, 30)]
    risky, why = classify_risk(Action(kind="click", point=(20, 20)), els[0])
    assert risky and "Delete" in why
    risky, _ = classify_risk(Action(kind="click", point=(20, 70)), els[1])
    assert not risky
    risky, _ = classify_risk(Action(kind="type", text="hunter2", point=(20, 120)), els[2])
    assert risky
    risky, _ = classify_risk(Action(kind="key", key="cmd+q"), None)
    assert risky
    gate = ConfirmationGate("auto_deny")
    d = gate.confirm(Action(kind="click", point=(20, 20)), els[0], "erase it")
    assert d.risky and (not d.allowed)
    d = gate.confirm(Action(kind="click", point=(20, 70)), els[1], "dark")
    assert d.allowed and not d.risky
    gate2 = ConfirmationGate("auto_approve")
    assert gate2.confirm(Action(kind="click", point=(20, 20)), els[0], "x").allowed
    assert detect_open_app("Open Calculator") == "Calculator"
    assert detect_open_app("打开计算器") == "Calculator"
    assert detect_open_app("打开 文本编辑") == "TextEdit"
    assert detect_open_app("click the Save button") is None


def test_synthetic_gts():
    cfg = load_config()
    screens = make_screens(cfg.out_dir / "fixtures" / "synthetic")
    assert len(screens) == 6
    for sc in screens:
        assert len(sc.tasks) == 10
        assert all(t["target_idx"] is not None for t in sc.tasks), sc.name
        g0 = sc.elements[0]
        assert in_gt(g0.cx, g0.cy, g0) and not in_gt(g0.cx - 100, g0.cy, g0)


def test_ax_adapter_and_roles():
    from skydive_pipeline import ax as axmod
    raw = [
        {"role": "AXWindow", "text": "Doc", "x": 100, "y": 100, "w": 800, "h": 600},
        {"role": "AXButton", "text": "Save", "x": 120, "y": 140, "w": 60, "h": 24, "press": True, "enabled": True},
        {"role": "AXStaticText", "text": "Save", "x": 120, "y": 180, "w": 60, "h": 20},
        {"role": "AXImage", "text": "note.txt", "x": 130, "y": 110, "w": 16, "h": 16},
        {"role": "AXStaticText", "text": "note.txt", "x": 150, "y": 110, "w": 70, "h": 16},
        {"role": "AXTextArea", "text": "x" * 60, "value": "x" * 60, "valueLen": 60,
         "x": 110, "y": 150, "w": 700, "h": 500},
        {"role": "AXMenu", "text": "File", "x": 0, "y": 0, "w": 40, "h": 24},
    ]
    items = axmod.to_som_items(raw, origin=(100, 100), clip=(800, 600), pid=1)
    texts = [(it["role"], it["text"]) for it in items]
    assert ("button", "Save") in texts and ("statictext", "note.txt") in texts
    assert not any(it["role"] == "image" for it in items)             # image duplicate of a label dropped
    assert not any(it["role"] == "textarea" for it in items)          # whole-document textarea dropped
    assert not any(it["role"] in ("window", "menu") for it in items)  # containers dropped
    els = build_elements({}, logical_w=800, logical_h=600, ax_items=items)
    rs = RuleSelector()
    p = rs.pick("click the Save button", els)   # button + statictext tie -> interactive wins
    assert p and els[p.element_id - 1].role == "button" and els[p.element_id - 1].source == "ax"
    # merge: an OCR item overlapping an AX button is dropped (AX authoritative)
    ocr = {"ok": True, "items": [{"text": "Save", "conf": 0.99, "x": 20 / 800, "y": 40 / 600,
                                  "w": 60 / 800, "h": 24 / 600}]}
    els2 = build_elements(ocr, logical_w=800, logical_h=600, ax_items=items)
    saves = [e for e in els2 if e.text == "Save"]
    assert len(saves) == 2 and all(e.source == "ax" for e in saves)


def test_incremental_region_merge():
    from skydive_pipeline.incremental import (build_region_elements, diff_region, merge_region_elements)
    cached = [
        Element(1, "text", "Save Draft", 100, 50, 100, 20, conf=0.99),
        Element(2, "text", "Discard Changes", 100, 125, 150, 20, conf=0.99),
        Element(3, "text", "Export PDF", 500, 250, 110, 20, conf=0.99),
    ]
    region = (40.0, 30.0, 220.0, 60.0)                      # logical x,y,w,h
    resp = {"ok": True, "items": [
        {"text": "Dispatch", "conf": 0.98, "x": 0.45, "y": 0.25, "w": 0.40, "h": 0.40},
        {"text": "Cancel", "conf": 0.97, "x": 0.05, "y": 0.25, "w": 0.30, "h": 0.40},
    ]}
    reg_els = build_region_elements(resp, region, min_conf=0.35)
    assert [e.text for e in reg_els] == ["Cancel", "Dispatch"]
    # region-local -> global logical points: x = 40 + 0.45*220 = 139, y = 30 + 0.25*60 = 45
    d = next(e for e in reg_els if e.text == "Dispatch")
    assert abs(d.x - 139.0) < 1e-6 and abs(d.y - 45.0) < 1e-6
    merged = merge_region_elements(cached, reg_els, region, logical_w=1000, logical_h=500, max_n=80)
    texts = [e.text for e in merged]
    assert "Save Draft" not in texts                          # intersected region -> replaced
    assert "Discard Changes" in texts and "Export PDF" in texts   # outside region -> kept
    assert "Dispatch" in texts and "Cancel" in texts
    assert [e.id for e in merged] == list(range(1, len(merged) + 1))
    # diff_region: bbox of a localized change (+pad)
    a = Image.new("RGB", (200, 100), (240, 240, 240))
    b = a.copy()
    ImageDraw.Draw(b).rectangle([40, 20, 90, 50], fill=(10, 10, 10))
    reg, frac = diff_region(a, b, 200, 100, level=12, pad=10)
    assert reg is not None and frac > 0.0
    assert reg[0] <= 30 and reg[1] <= 10 and reg[2] >= 70 and reg[3] >= 50
    reg_same, frac_same = diff_region(a, a.copy(), 200, 100)
    assert reg_same is None and frac_same == 0.0


def test_incremental_session_stream():
    """Stub stream backend + stubbed OCR: baseline full OCR -> static 0-OCR reuse -> region OCR
    merge -> big region full-OCR fallback -> stream_unavailable fallback."""
    import skydive_pipeline.session as sess_mod
    from skydive_pipeline.session import StreamingSession

    cfg = load_config()
    cfg.incremental = True
    cfg.som_max_elements = 80
    img = Image.new("RGB", (500, 250), (250, 250, 250))

    def _it(text, x, y, w=0.1, h=0.04):
        return {"text": text, "conf": 0.99, "x": x, "y": y, "w": w, "h": h}

    full_items = [_it("Save Draft", 0.10, 0.10), _it("Discard Changes", 0.10, 0.25), _it("Export PDF", 0.50, 0.50)]
    full_items_2 = [_it("Share with Team", 0.60, 0.60)]

    class StubStream:
        def __init__(self):
            self.gen = 5
            self.next_wc = {"ok": True, "changed": False, "timed_out": True, "gen": 5, "elapsed_ms": 1.0,
                            "logical_w": 1000.0, "logical_h": 500.0}
            self.region_resp = None
            self.region_calls = []
            self.frame = Frame("stub.png", img, time.time(), 0.0, kind="file", meta={"via": "stub"})
            self.frame.logical_w, self.frame.logical_h = 1000.0, 500.0

        def status(self):
            return {"ok": True, "running": True, "gen": self.gen,
                    "logical_w": self.frame.logical_w, "logical_h": self.frame.logical_h}

        def wait_change(self, *, since_gen=None, timeout_ms=800, pad=None, region=None):
            return dict(self.next_wc)

        def capture_frame(self, cfg_, frame_dir):
            return self.frame

        def ocr_region(self, region, cfg_):
            self.region_calls.append(list(region))
            return self.region_resp

    stream = StubStream()
    ocr_calls = {"n": 0}
    orig_ocr = sess_mod.native.ocr_file

    def fake_ocr_file(path, **kw):
        ocr_calls["n"] += 1
        items = full_items if ocr_calls["n"] == 1 else full_items_2
        return {"ok": True, "ms": 1.0, "items": items}

    sess_mod.native.ocr_file = fake_ocr_file
    try:
        sess = StreamingSession(cfg, mode="rule", confirm_policy="auto_approve", dry_run=True,
                                incremental=True, stream=stream)
        # 1) baseline: full OCR
        r1 = sess.step("Click the Save Draft button", source="full", force=True)
        assert ocr_calls["n"] == 1 and r1["incremental"] == "baseline" and r1["incremental_ocr"] == "full"
        assert r1["target_text"] == "Save Draft" and r1["ocr_vision_ms"] == 1.0
        # 2) unchanged screen (wait_change timeout): static reuse, 0 OCR, same target
        r2 = sess.step("Click the Export PDF button", source="full", force=True)
        assert ocr_calls["n"] == 1 and r2["incremental"] == "static" and r2["incremental_ocr"] == "static_reuse"
        assert r2["ocr_ms"] == 0.0 and r2["capture_ms"] == 0.0 and r2["target_text"] == "Export PDF"
        # 3) changed small region: region OCR + merge (old element inside region replaced)
        stream.next_wc = {"ok": True, "changed": True, "timed_out": False, "gen": 6, "since_gen": 5,
                          "elapsed_ms": 0.0, "region": [40.0, 30.0, 220.0, 60.0], "logical_w": 1000.0,
                          "logical_h": 500.0, "reason": "changed_pixels", "ratio": 0.01, "hamming": 5,
                          "tiles": 2}
        stream.region_resp = {"ok": True, "ms": 0.5, "logical_w": 220.0, "logical_h": 60.0, "items": [
            {"text": "Dispatch", "conf": 0.98, "x": 0.45, "y": 0.25, "w": 0.40, "h": 0.40}]}
        r3 = sess.step("Click the Dispatch button", source="full", force=True)
        assert ocr_calls["n"] == 1 and len(stream.region_calls) == 1
        assert r3["incremental"] == "changed" and r3["incremental_ocr"] == "region"
        assert r3["target_text"] == "Dispatch" and r3["inc_region_items"] == 1 and r3["inc_region_kept"] == 2
        assert r3["n_elements"] == 3
        # static again after the merge: merged SoM reused without OCR
        stream.next_wc = {"ok": True, "changed": False, "timed_out": True, "gen": 6, "elapsed_ms": 1.0,
                          "logical_w": 1000.0, "logical_h": 500.0}
        r3b = sess.step("Click the Discard Changes button", source="full", force=True)
        assert ocr_calls["n"] == 1 and r3b["incremental"] == "static" and r3b["target_text"] == "Discard Changes"
        # 4) changed big region (> 35% of screen): full OCR fallback
        stream.next_wc = {"ok": True, "changed": True, "timed_out": False, "gen": 7, "since_gen": 6,
                          "elapsed_ms": 0.0, "region": [0.0, 0.0, 900.0, 450.0], "logical_w": 1000.0,
                          "logical_h": 500.0, "reason": "changed_hash", "ratio": 0.4, "hamming": 12, "tiles": 12}
        r4 = sess.step("Click the Share with Team button", source="full", force=True)
        assert ocr_calls["n"] == 2 and r4["incremental_ocr"] == "full_region_too_big"
        assert r4["target_text"] == "Share with Team" and r4["inc_region_too_big"] is True
        # 5) stream unavailable -> original path fallback (no stream error escapes)
        stream.next_wc = {"ok": False, "changed": False, "error": "stream_unavailable"}
        r5 = sess.step("Click the Share with Team button", source="full", force=True)
        assert r5["incremental"] == "stream_unavailable" and r5["target_text"] == "Share with Team"
        assert sess.inc_stats["static_skips"] == 2 and sess.inc_stats["region_ocr"] == 1
        assert sess.inc_stats["region_fallbacks"] == 0 and sess.inc_stats["stream_fallbacks"] == 1
    finally:
        sess_mod.native.ocr_file = orig_ocr


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t0 = time.perf_counter()
            fn()
            print(f"PASS {name} ({(time.perf_counter() - t0) * 1000:.0f}ms)")
    print("ALL SMOKE TESTS PASSED")