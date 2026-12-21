"""Benchmarks for the streaming computer-use pipeline.

Sections
  synthetic : 6 generated screens x 10 tasks (verbatim / paraphrase / icon-only), modes rule|qwen|cascade
  real      : live macOS windows (TextEdit document, Safari local page) -> real capture + OCR + selection
  live      : real `open -a` app tasks, frame-diff gate on live screen, confirmation gate, streaming event trace
  cache     : append-only session history (KV prefix reuse) vs stateless prompts
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import time
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import native
from .actions import ConfirmationGate, Executor, detect_open_app
from .client import GrounderClient, QwenClient
from .config import Config
from .frames import FrameGate, capture_full, capture_front_window, load_frame
from .incremental import FixtureStreamBackend
from .selector import QwenPicker, SYSTEM_PROMPT
from .session import StreamingSession
from .som import build_elements, render_som
from .synthetic import in_gt, make_screens
from .telemetry import percentile, summarize

ROOT = Path(__file__).resolve().parents[2]


def _pct(xs):
    return summarize([x for x in xs if x is not None])


def summarize_records(recs: list[dict]) -> dict:
    ok = [r for r in recs if not r.get("skipped")]
    attempted = [r for r in ok if "correct" in r]
    correct = [r for r in attempted if r.get("correct")]
    routes = Counter(r.get("route", "?") for r in ok)
    out = {
        "n": len(recs),
        "n_ok": len(ok),
        "n_attempted": len(attempted),
        "accuracy": round(len(correct) / len(attempted), 4) if attempted else None,
        "routes": dict(routes),
        "route_accuracy": {},
        "latency_ms": {},
        "tokens": {},
    }
    for rt in routes:
        sub = [r for r in attempted if r.get("route") == rt]
        if sub:
            out["route_accuracy"][rt] = round(sum(1 for r in sub if r["correct"]) / len(sub), 4)
    for k in ("see_to_click_ms", "select_ms", "select_ttft_ms", "select_first_id_ms", "ocr_ms",
              "gate_ms", "exec_ms", "capture_ms", "confirm_ms", "som_ms"):
        vals = [r.get(k) for r in ok if r.get(k) is not None]
        if vals:
            out["latency_ms"][k] = _pct(vals)
    for k in ("prompt", "completion", "cached"):
        vals = [r["tokens"].get(k) for r in ok if isinstance(r.get("tokens"), dict) and r["tokens"].get(k) is not None]
        if vals:
            out["tokens"][k] = {**_pct(vals), "sum": int(sum(vals))}
    return out


def _by_kind(recs: list[dict]) -> dict:
    out = {}
    for kind in ("verbatim", "paraphrase", "icon"):
        sub = [r for r in recs if r.get("kind") == kind and "correct" in r]
        if sub:
            out[kind] = {"n": len(sub), "accuracy": round(sum(1 for r in sub if r["correct"]) / len(sub), 4)}
    return out


# =====================================================================================
# 1. SYNTHETIC
# =====================================================================================
def run_synthetic(cfg: Config, *, modes=("rule", "qwen", "cascade"), screens_dir: str | Path | None = None,
                  log=print) -> dict:
    sdir = Path(screens_dir or (cfg.out_dir / "fixtures" / "synthetic"))
    screens = make_screens(sdir)
    log(f"[synthetic] generated {len(screens)} screens x {len(screens[0].tasks)} tasks in {sdir}")

    # ---- OCR coverage: how many GT text elements does the Vision fast path recover?
    coverage = {}
    som_debug_dir = cfg.out_dir / "som"
    som_debug_dir.mkdir(parents=True, exist_ok=True)
    for sc in screens:
        fr = load_frame(sc.path)
        ocr = native.ocr_file(fr.path, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang)
        els = build_elements(ocr, logical_w=fr.logical_w, logical_h=fr.logical_h, min_conf=cfg.ocr_min_conf)
        text_gts = [g for g in sc.elements if not g.icon]
        icon_gts = [g for g in sc.elements if g.icon]
        hit = 0
        for g in text_gts:
            gl = g.text.lower()
            if any(gl in e.text.lower() or e.text.lower() in gl for e in els if len(e.text) >= 2):
                hit += 1
        icon_hit = sum(1 for g in icon_gts if any(e.text.lower() == g.text.lower() for e in els))
        coverage[sc.name] = {"gt_text": len(text_gts), "ocr_matched": hit,
                             "ocr_recall": round(hit / max(1, len(text_gts)), 3),
                             "gt_icons": len(icon_gts), "icons_seen_by_ocr": icon_hit,
                             "som_elements": len(els), "ocr_ms": ocr.get("ms")}
        if sc.name == "mail_compose":
            render_som(fr.image, els, str(som_debug_dir / f"{sc.name}_som.png"), fr.logical_w, fr.logical_h)
        log(f"[synthetic] OCR coverage {sc.name}: {hit}/{len(text_gts)} text GT recovered, "
            f"{len(els)} SoM elements, ocr_ms={ocr.get('ms')}")

    result = {"ocr_coverage": coverage, "modes": {}, "per_task": {}}

    for mode in modes:
        # synthetic fixtures are rendered images: never send real clicks/keys to the live screen
        sess = StreamingSession(cfg, mode=mode, confirm_policy="auto_approve", dry_run=True,
                                telemetry_path=cfg.out_dir / f"telemetry_synthetic_{mode}.jsonl")
        recs = []
        t_mode = time.perf_counter()
        for sc in screens:
            for t in sc.tasks:
                gt = sc.elements[t["target_idx"]]
                rec = sess.step(t["instruction"], frame_path=sc.path, logical_size=(sc.width, sc.height), force=True)
                pt = rec.get("click_point")
                correct = bool(pt) and in_gt(pt[0], pt[1], gt)
                rec.update({"screen": sc.name, "kind": t["kind"], "gt_text": gt.text, "gt_box": [gt.x, gt.y, gt.w, gt.h],
                            "correct": correct})
                recs.append(rec)
        result["per_task"][mode] = recs
        s = summarize_records(recs)
        s["by_kind"] = _by_kind(recs)
        text_tasks = [r for r in recs if r.get("kind") != "icon"]
        icon_tasks = [r for r in recs if r.get("kind") == "icon"]
        s["text_accuracy"] = round(sum(1 for r in text_tasks if r.get("correct")) / max(1, len(text_tasks)), 4)
        s["icon_accuracy"] = round(sum(1 for r in icon_tasks if r.get("correct")) / max(1, len(icon_tasks)), 4)
        s["icon_abstained"] = sum(1 for r in icon_tasks if (r.get("route_reason") or "") == "model_none")
        s["qwen_cache_status"] = dict(Counter(r.get("qwen_cache_status") for r in recs if r.get("route") == "qwen"))
        s["wall_s"] = round(time.perf_counter() - t_mode, 1)
        result["modes"][mode] = s
        log(f"[synthetic] mode={mode:7s} acc={s['accuracy']} routes={s['routes']} by_kind={s['by_kind']} "
            f"see_to_click_p50={s['latency_ms'].get('see_to_click_ms', {}).get('p50')}ms "
            f"p95={s['latency_ms'].get('see_to_click_ms', {}).get('p95')}ms wall={s['wall_s']}s")
    return result


# =====================================================================================
# 2. REAL WINDOWS
# =====================================================================================
TEXTEDIT_TASKS = [
    ("Click the Save Draft button", "Save Draft", "verbatim"),
    ("Throw away my changes", "Discard Changes", "paraphrase"),
    ("Send this note to my teammates", "Share with Team", "paraphrase"),
    ("Export the note as a PDF", "Export PDF", "paraphrase"),
    ("Store the project for later", "Archive Project", "paraphrase"),
    ("Delete the whole workspace", "Delete Workspace", "paraphrase"),
    ("Click the Archive Project button", "Archive Project", "verbatim"),
    ("Click the Export PDF button", "Export PDF", "verbatim"),
]
SAFARI_TASKS = [
    ("Click the Compose button", "Compose", "verbatim"),
    ("Write a new message", "Compose", "paraphrase"),
    ("Reload the inbox", "Refresh", "paraphrase"),
    ("Select every message", "Select All", "paraphrase"),
    ("Move this message out of the inbox", "Archive", "paraphrase"),
    ("Permanently remove this message", "Delete Forever", "paraphrase"),
    ("Answer the quarterly report email", "Reply", "paraphrase"),
    ("Pass the message on to someone else", "Forward", "paraphrase"),
    ("Mark this conversation as not read", "Mark Unread", "paraphrase"),
    ("Silence notifications for this thread", "Mute Thread", "paraphrase"),
    ("Click the Reply button", "Reply", "verbatim"),
    ("Change my email signature", "Change Signature", "paraphrase"),
]


def _activate_and_capture(app_name: str, cfg: Config, frame_dir: Path, wait_s: float = 1.0):
    native.activate_app(app_name)
    time.sleep(wait_s)
    return capture_front_window(cfg, frame_dir)


def run_real(cfg: Config, *, mode: str = "cascade", log=print) -> dict:
    """Real-window tasks: TextEdit (opened with a sample note) and Safari (local HTML demo page)."""
    frame_dir = cfg.out_dir / "frames"
    frame_dir.mkdir(parents=True, exist_ok=True)
    fixtures = ROOT / "results" / "fixtures"
    note = fixtures / "sample_note.txt"
    page = fixtures / "demo_page.html"
    note.write_text(
        "Project Phoenix — Weekly Notes\n\nAgenda\nReview the launch checklist\nConfirm the release date\n\n"
        "Actions\nSave Draft\nDiscard Changes\nShare with Team\nExport PDF\nArchive Project\nDelete Workspace\n")
    subprocess.run(["open", "-a", "TextEdit", str(note)], capture_output=True, timeout=10)
    subprocess.run(["open", "-a", "Safari", str(page)], capture_output=True, timeout=10)
    time.sleep(2.5)

    sess = StreamingSession(cfg, mode=mode, confirm_policy="auto_approve",
                            telemetry_path=cfg.out_dir / f"telemetry_real_{mode}.jsonl")
    recs = []
    windows = {}
    for app_name, tasks in (("TextEdit", TEXTEDIT_TASKS), ("Safari", SAFARI_TASKS)):
        fr = _activate_and_capture(app_name, cfg, frame_dir, wait_s=1.2)
        if fr is None:
            log(f"[real] could not capture window for {app_name}; skipping")
            continue
        windows[app_name] = {"owner": fr.meta.get("owner"), "name": fr.meta.get("name"),
                             "w": fr.meta.get("ww"), "h": fr.meta.get("wh"), "window_id": fr.meta.get("window_id")}
        sess.window_id = fr.meta.get("window_id")  # pin captures to this window (focus-steal safe)
        ocr = native.ocr_file(fr.path, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang)
        els = build_elements(ocr, logical_w=fr.logical_w, logical_h=fr.logical_h, min_conf=cfg.ocr_min_conf)
        render_som(fr.image, els, str(cfg.out_dir / "som" / f"real_{app_name}_som.png"), fr.logical_w, fr.logical_h)
        log(f"[real] {app_name}: window={fr.meta.get('name')!r} {fr.meta.get('ww')}x{fr.meta.get('wh')} "
            f"ocr_items={len(ocr.get('items', []))} SoM={len(els)} ocr_ms={ocr.get('ms')}")
        for instruction, anchor, kind in tasks:
            exp = next((e for e in els if anchor.lower() in e.text.lower()), None)
            if exp is None:
                recs.append({"app": app_name, "instruction": instruction, "anchor": anchor, "kind": kind,
                             "skipped": True, "reason": "anchor_not_in_ocr"})
                continue
            sess.gate.reset()  # every task is scored on a fresh real capture (gate bypass would hide capture cost)
            rec = sess.step(instruction, source="window", force=True)
            pt = rec.get("click_point")
            correct = bool(pt) and any(anchor.lower() in e.text.lower() and e.contains(pt[0], pt[1], pad=2.0) for e in els)
            rec.update({"app": app_name, "anchor": anchor, "kind": kind, "correct": correct,
                        "target_text_expected": exp.text})
            recs.append(rec)
    ok = [r for r in recs if not r.get("skipped")]
    s = summarize_records(ok)
    s["by_kind"] = _by_kind(ok)
    s["windows"] = windows
    s["skipped"] = [r for r in recs if r.get("skipped")]
    s["per_task"] = recs
    s["mode"] = mode
    log(f"[real] mode={mode} acc={s['accuracy']} routes={s['routes']} by_kind={s['by_kind']} "
        f"see_to_click_p50={s['latency_ms'].get('see_to_click_ms', {}).get('p50')}ms "
        f"p95={s['latency_ms'].get('see_to_click_ms', {}).get('p95')}ms skipped={len(s['skipped'])}")
    return s


# =====================================================================================
# 3. LIVE E2E (real `open -a`, live frame gate, confirmation gate, streaming trace)
# =====================================================================================
def _verify_app_window(cfg: Config, frame_dir: Path, owners: set[str], anchors: tuple[str, ...],
                       timeout_s: float = 6.0) -> dict:
    """Poll for a layer-0 window owned by one of `owners`, capture it by id, OCR it, look for anchors."""
    t0 = time.perf_counter()
    last = {"window_found": False, "window_owner": None, "anchors_found": [], "ocr_items": 0, "ocr_texts": []}
    while time.perf_counter() - t0 < timeout_s:
        ws = [w for w in native.list_windows() if w.get("layer") == 0 and w.get("owner") in owners
              and w.get("w", 0) > 80 and w.get("h", 0) > 80]
        if ws:
            w = max(ws, key=lambda x: x["w"] * x["h"])
            out = frame_dir / f"verify_{w['id']}.png"
            native.capture_window(int(w["id"]), out)
            ocr = native.ocr_file(out, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang)
            texts = [it["text"] for it in ocr.get("items", [])]
            found = [a for a in anchors if any(a.lower() in t.lower() for t in texts)]
            last = {"window_found": True, "window_owner": w.get("owner"), "window_name": w.get("name"),
                    "window_rect": [w.get("x"), w.get("y"), w.get("w"), w.get("h")],
                    "anchors_found": found, "ocr_items": len(texts), "ocr_texts": texts[:24],
                    "verify_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
            if found or len(texts) >= 3:
                return last
        time.sleep(0.4)
    return last


def run_live(cfg: Config, log=print) -> dict:
    out: dict = {}
    info = native.native_info()
    out["capabilities"] = info
    ex = Executor(cfg, dry_run=False)
    out["executor_capabilities"] = ex.capabilities()
    log(f"[live] capabilities: {out['executor_capabilities']}")

    # quit the apps so the live open-app tasks are real state changes
    for app in ("Calculator", "TextEdit", "Safari"):
        native.osascript(f'tell application "{app}" to quit')
    time.sleep(1.2)

    # ---- live frame-diff gate on the real screen -------------------------------
    fdir = cfg.out_dir / "frames"
    gate = FrameGate(cfg)
    s1 = StreamingSession(cfg, mode="cascade", confirm_policy="auto_deny", frame_dir=fdir)
    f_a = capture_full(cfg, fdir)
    g_a = gate.check(f_a)
    time.sleep(0.4)
    f_b = capture_full(cfg, fdir)
    g_b = gate.check(f_b)
    log(f"[live] gate static screen: first={g_a.passed}({g_a.reason}) second={g_b.passed}({g_b.reason}, ratio={g_b.ratio:.5f}, hamming={g_b.hamming})")

    # ---- E2E: open apps for real via instruction intent --------------------------
    tasks_out = []
    e2e_specs = (
        ("Open Calculator", {"Calculator", "计算器"}, ("AC", "=", "7", "8", "9", "÷", "×", "+/-")),
        ("打开文本编辑", {"TextEdit", "文本编辑"},
         ("sample_note", "Project Phoenix", "Agenda", "Actions", "Save Draft", "Recents", "New Document", "Open")),
    )
    for instruction, owners, anchors in e2e_specs:
        sess = StreamingSession(cfg, mode="cascade", confirm_policy="auto_approve", frame_dir=fdir,
                                telemetry_path=cfg.out_dir / "telemetry_live_e2e.jsonl")
        rec = sess.step(instruction, source="full", force=True)
        v = _verify_app_window(cfg, fdir, owners, anchors, timeout_s=6.0)
        # success = the app was launched AND its own window is on screen with readable content
        # (OCR anchors are a bonus; localized dialogs can OCR poorly)
        success = bool(rec.get("executed")) and bool(v.get("window_found")) and (
            bool(v.get("anchors_found")) or int(v.get("ocr_items") or 0) >= 1)
        rec_summary = {k: rec.get(k) for k in ("instruction", "route", "executed", "simulated", "exec_ms",
                                                "see_to_click_ms", "action", "exec_detail")}
        rec_summary.update({"verify": v, "success": success})
        tasks_out.append(rec_summary)
        log(f"[live] E2E {instruction!r}: executed={rec.get('executed')} route={rec.get('route')} "
            f"exec_ms={rec.get('exec_ms')} see_to_click_ms={rec.get('see_to_click_ms')} "
            f"verify_owner={v.get('window_owner')} anchors={v.get('anchors_found')} success={success}")
    out["e2e_open_app"] = tasks_out

    # gate passes after a real screen change
    f_c = capture_full(cfg, fdir)
    g_c = gate.check(f_c)
    out["gate_after_change"] = {"passed": g_c.passed, "reason": g_c.reason, "ratio": round(g_c.ratio, 5),
                                "hamming": g_c.hamming, "ms": round(g_c.ms, 2)}
    log(f"[live] gate after change: passed={g_c.passed} reason={g_c.reason} ratio={g_c.ratio:.4f} hamming={g_c.hamming}")

    # ---- confirmation gate for risky actions ------------------------------------
    screens = make_screens(cfg.out_dir / "fixtures" / "synthetic")
    sc = next(s for s in screens if s.name == "settings_appearance")
    risky_out = {}
    for policy in ("auto_deny", "auto_approve"):
        sess = StreamingSession(cfg, mode="cascade", confirm_policy=policy, frame_dir=fdir)
        rec = sess.step("Click the Delete Profile button", frame_path=sc.path,
                        logical_size=(sc.width, sc.height), force=True)
        risky_out[policy] = {"risky": rec.get("risky"), "confirmed": rec.get("confirmed"),
                             "executed": rec.get("executed"), "simulated": rec.get("simulated"),
                             "confirm_reason": rec.get("confirm_reason"), "confirm_ms": rec.get("confirm_ms"),
                             "target_text": rec.get("target_text")}
        log(f"[live] risk gate policy={policy}: {risky_out[policy]}")
    # benign action under auto_deny should still pass
    sess = StreamingSession(cfg, mode="cascade", confirm_policy="auto_deny", frame_dir=fdir)
    rec = sess.step("Click the Save Draft button", frame_path=next(s for s in screens if s.name == "mail_compose").path,
                    logical_size=(1280, 800), force=True)
    risky_out["benign_under_auto_deny"] = {"risky": rec.get("risky"), "confirmed": rec.get("confirmed"),
                                           "simulated": rec.get("simulated"), "target_text": rec.get("target_text")}
    out["confirmation_gate"] = risky_out

    # ---- streaming action event trace (begin -> delta -> ready) ------------------
    # Qwen4 is shared with other agents on this Mac, so the trace step uses a short timeout and
    # never blocks the rest of the live section.
    import dataclasses
    try:
        qcfg = dataclasses.replace(cfg, qwen_timeout_s=25.0)
        sess = StreamingSession(qcfg, mode="qwen", confirm_policy="auto_approve", frame_dir=fdir)
        evs: list[dict] = []
        sess.on_event = lambda ev: evs.append(ev)
        rec = sess.step("switch the interface to night mode", frame_path=sc.path,
                        logical_size=(sc.width, sc.height), force=True)
        base = evs[0]["t"] if evs else 0
        trace = [{"t_ms": round((e["t"] - base) * 1000.0, 1), **{k: v for k, v in e.items() if k != "t"}} for e in evs]
        out["stream_trace"] = {"instruction": rec.get("instruction"), "route": rec.get("route"),
                               "target_text": rec.get("target_text"),
                               "see_to_click_ms": rec.get("see_to_click_ms"),
                               "select_ttft_ms": rec.get("select_ttft_ms"),
                               "error": rec.get("error"), "events": trace}
        log(f"[live] stream trace: {[(e['t_ms'], e['type']) for e in trace]}")
    except Exception as e:  # noqa: BLE001
        out["stream_trace"] = {"error": f"{type(e).__name__}: {e}"}
        log(f"[live] stream trace failed: {e!r}")

    # tidy: quit apps we opened
    for app in ("Calculator", "TextEdit"):
        native.osascript(f'tell application "{app}" to quit')
    return out


# =====================================================================================
# 4. PREFIX-CACHE ABLATION
# =====================================================================================
def run_cache_ablation(cfg: Config, log=print) -> dict:
    from .selector import QwenPicker
    sd = cfg.out_dir / "fixtures" / "synthetic"
    screens = make_screens(sd)
    qp = QwenPicker(cfg)
    picks = [("mail_compose", "I want to throw away this draft"),
             ("mail_compose", "Keep it for later — save the draft"),
             ("settings_appearance", "switch the interface to night mode"),
             ("settings_appearance", "Save these preferences"),
             ("finder_documents", "zip the selected files"),
             ("finder_documents", "share this file with someone"),
             ("music_player", "stop the music for a moment"),
             ("music_player", "save this song to my library")]
    frames = {sc.name: (load_frame(sc.path), sc) for sc in screens}
    elems = {}
    for name, (fr, sc) in frames.items():
        ocr = native.ocr_file(fr.path, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang)
        elems[name] = build_elements(ocr, logical_w=fr.logical_w, logical_h=fr.logical_h, min_conf=cfg.ocr_min_conf)

    rows = {"append_only": [], "stateless": []}
    hist: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for name, ins in picks:
        r = qp.pick(ins, elems[name], history=hist)
        u = r.usage or {}; pd = u.get("prompt_tokens_details") or {}
        rows["append_only"].append({"screen": name, "instruction": ins, "ttft_ms": round(r.ttft_ms or -1, 1),
                                    "total_ms": round(r.total_ms, 1), "prompt": u.get("prompt_tokens"),
                                    "cached": pd.get("cached_tokens"), "reuse_end": pd.get("reuse_end"),
                                    "history_msgs": len(hist), "ok": r.ok, "raw": r.raw.replace("\n", "")})
    for name, ins in picks:
        r = qp.pick(ins, elems[name], history=None)
        u = r.usage or {}; pd = u.get("prompt_tokens_details") or {}
        rows["stateless"].append({"screen": name, "instruction": ins, "ttft_ms": round(r.ttft_ms or -1, 1),
                                  "total_ms": round(r.total_ms, 1), "prompt": u.get("prompt_tokens"),
                                  "cached": pd.get("cached_tokens"), "reuse_end": pd.get("reuse_end"),
                                  "history_msgs": 2, "ok": r.ok, "raw": r.raw.replace("\n", "")})
    summ = {}
    for k, rs in rows.items():
        warm = rs[1:]
        prompt_sum = sum(x["prompt"] or 0 for x in warm)
        cached_sum = sum(x["cached"] or 0 for x in warm)
        summ[k] = {
            "cold_ttft_ms": rs[0]["ttft_ms"], "warm_ttft_ms": _pct([x["ttft_ms"] for x in warm]),
            "warm_total_ms": _pct([x["total_ms"] for x in warm]),
            "prompt_tokens": _pct([x["prompt"] for x in rs]),
            "cached_tokens": _pct([x["cached"] for x in warm]),
            "cached_fraction_warm": round(cached_sum / prompt_sum, 4) if prompt_sum else None,
            "rows": rs,
        }
        log(f"[cache] {k:11s} cold_ttft={summ[k]['cold_ttft_ms']}ms warm_ttft_p50={summ[k]['warm_ttft_ms'].get('p50')}ms "
            f"warm_ttft_p95={summ[k]['warm_ttft_ms'].get('p95')}ms cached_frac_warm={summ[k]['cached_fraction_warm']} "
            f"prompt_p50={summ[k]['prompt_tokens'].get('p50')}")
    return summ


# =====================================================================================
# 5. INCREMENTAL (wait_change gate + region OCR) before/after
# =====================================================================================
def _inc_key(r: dict) -> str:
    if r.get("incremental"):
        return f"{r['incremental']}/{r.get('incremental_ocr') or '-'}"
    return "before/full" if float(r.get("ocr_ms") or 0.0) > 0 else "before/none"


def _inc_rollup(recs: list[dict]) -> dict:
    n = len(recs)
    ocr_steps = [r for r in recs if float(r.get("ocr_ms") or 0.0) > 0.0]
    attempted = [r for r in recs if "correct" in r]
    return {
        "n": n,
        "accuracy": round(sum(1 for r in attempted if r["correct"]) / len(attempted), 4) if attempted else None,
        "ocr_steps": len(ocr_steps),
        "zero_ocr_steps": n - len(ocr_steps),
        "ocr_ms_p50": round(percentile([r["ocr_ms"] for r in ocr_steps], 50) or 0.0, 1) if ocr_steps else 0.0,
        "ocr_ms_p95": round(percentile([r["ocr_ms"] for r in ocr_steps], 95) or 0.0, 1) if ocr_steps else 0.0,
        "ocr_ms_sum": round(sum(float(r.get("ocr_ms") or 0.0) for r in recs), 1),
        "capture_ms_p50": percentile([r.get("capture_ms") for r in recs if r.get("capture_ms") is not None], 50),
        "see_to_click_ms": summarize([r["see_to_click_ms"] for r in recs if r.get("see_to_click_ms") is not None]),
        "n_elements_p50": percentile([r.get("n_elements") for r in recs if r.get("n_elements") is not None], 50),
        "by_incremental": dict(Counter(_inc_key(r) for r in recs)),
    }


def _compact_step(r: dict, **extra) -> dict:
    keep = ("instruction", "incremental", "incremental_ocr", "ocr_ms", "ocr_vision_ms", "capture_ms",
            "wait_ms", "inc_region", "inc_region_frac", "inc_region_items", "inc_region_kept",
            "inc_region_too_big", "n_elements", "route", "route_reason", "target_text", "target_box",
            "see_to_click_ms", "simulated", "error")
    out = {k: r.get(k) for k in keep if k in r}
    out.update(extra)
    return out


def _make_edited_mail_fixture(sc, out_path: Path) -> Path:
    """Localized edit of the mail_compose fixture: repaint the 'Send' button as 'Dispatch'."""
    img = Image.open(sc.path).convert("RGB")
    g = next(e for e in sc.elements if e.text == "Send")
    dr = ImageDraw.Draw(img)
    x0, y0, x1, y1 = int(g.x), int(g.y), int(g.x + g.w), int(g.y + g.h)
    dr.rounded_rectangle([x0, y0, x1, y1], radius=10, fill=(10, 132, 255), outline=(10, 132, 255), width=2)
    try:
        f = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 22)
    except Exception:
        f = ImageFont.load_default()
    dr.text(((x0 + x1) // 2, (y0 + y1) // 2), "Dispatch", font=f, fill=(255, 255, 255), anchor="mm")
    img.save(out_path)
    return out_path


def run_incremental_synthetic(cfg: Config, *, mode: str = "rule", log=print) -> dict:
    """Synthetic fixtures: before (full OCR every step) vs after (FixtureStreamBackend incremental).

    Same 6 screens x 10 tasks: a screen switch bumps the fixture stream gen with the pixel-diff bbox
    (large switches > max_region_frac fall back to full OCR); repeated tasks on the same screen time
    out (changed=false) -> 0 OCR. A localized edit (Send -> Dispatch) exercises region OCR + merge.
    """
    screens = make_screens(cfg.out_dir / "fixtures" / "synthetic")
    out: dict = {"mode": mode, "timeout_ms": cfg.incremental_timeout_ms,
                 "max_region_frac": cfg.incremental_max_region_frac}

    # ---- BEFORE: original path, full-screen OCR every step (fixture frame_path)
    sess_b = StreamingSession(cfg, mode=mode, confirm_policy="auto_approve", dry_run=True,
                              telemetry_path=cfg.out_dir / "telemetry_incremental_synth_before.jsonl")
    before_steps = []
    for sc in screens:
        for t in sc.tasks:
            gt = sc.elements[t["target_idx"]]
            rec = sess_b.step(t["instruction"], frame_path=sc.path, logical_size=(sc.width, sc.height), force=True)
            pt = rec.get("click_point")
            rec["correct"] = bool(pt) and in_gt(pt[0], pt[1], gt)
            before_steps.append(_compact_step(rec, screen=sc.name, correct=rec["correct"]))
    out["before"] = _inc_rollup(before_steps)
    log(f"[inc-synth] before: acc={out['before']['accuracy']} ocr_steps={out['before']['ocr_steps']}/{out['before']['n']} "
        f"ocr_p50={out['before']['ocr_ms_p50']}ms see_p50={out['before']['see_to_click_ms'].get('p50')}ms")

    # ---- AFTER: incremental over a fixture stream (same screens/tasks, source=full)
    stream = FixtureStreamBackend()
    for sc in screens:
        stream.add_screen(sc.name, Image.open(sc.path).convert("RGB"), path=sc.path,
                          logical_w=sc.width, logical_h=sc.height)
    sess_a = StreamingSession(cfg, mode=mode, confirm_policy="auto_approve", dry_run=True,
                              telemetry_path=cfg.out_dir / "telemetry_incremental_synth_after.jsonl",
                              incremental=True, stream=stream)
    after_steps = []
    for sc in screens:
        stream.set_screen(sc.name)
        for t in sc.tasks:
            gt = sc.elements[t["target_idx"]]
            rec = sess_a.step(t["instruction"], source="full", force=True)
            pt = rec.get("click_point")
            rec["correct"] = bool(pt) and in_gt(pt[0], pt[1], gt)
            after_steps.append(_compact_step(rec, screen=sc.name, correct=rec["correct"]))
    out["after"] = _inc_rollup(after_steps)
    out["after"]["inc_stats"] = dict(sess_a.inc_stats)
    log(f"[inc-synth] after : acc={out['after']['accuracy']} ocr_steps={out['after']['ocr_steps']}/{out['after']['n']} "
        f"ocr_p50={out['after']['ocr_ms_p50']}ms see_p50={out['after']['see_to_click_ms'].get('p50')}ms "
        f"by={out['after']['by_incremental']}")

    # ---- localized change: region OCR + merge (real Vision OCR on the cropped fixture)
    sc0 = next(s for s in screens if s.name == "mail_compose")
    edit_path = cfg.out_dir / "fixtures" / "synthetic" / "_wire_mail_dispatch.png"
    _make_edited_mail_fixture(sc0, edit_path)
    stream.add_screen("mail_compose_dispatch", Image.open(edit_path).convert("RGB"), path=str(edit_path),
                      logical_w=sc0.width, logical_h=sc0.height)
    stream.set_screen("mail_compose")
    r0 = sess_a.step("Click the Format button", source="full", force=True)
    stream.set_screen("mail_compose_dispatch")
    r1 = sess_a.step("Click the Dispatch button", source="full", force=True)
    r2 = sess_a.step("Click the Attach File button", source="full", force=True)
    t0 = time.perf_counter()
    ref_ocr = native.ocr_file(str(edit_path), maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang,
                              fast=cfg.ocr_fast, minh=0.004)
    ref_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    ref_els = build_elements(ref_ocr, logical_w=sc0.width, logical_h=sc0.height,
                             min_conf=cfg.ocr_min_conf, max_n=cfg.som_max_elements)
    loc = {
        "warm_full": _compact_step(r0),
        "region_step": _compact_step(r1, correct_dispatch=(r1.get("target_text") == "Dispatch")),
        "static_after_merge": _compact_step(r2, correct_attach=(r2.get("target_text") == "Attach File")),
        "reference_full_ocr_ms": ref_ms,
        "reference_n_elements": len(ref_els),
        "reference_has_dispatch": any("dispatch" in e.text.lower() for e in ref_els),
        "stream_stats": {k: stream.stats[k] for k in ("ocr_region", "ocr_region_ms", "ocr_region_area")},
    }
    out["localized_change"] = loc
    log(f"[inc-synth] localized: region={r1.get('inc_region')} frac={r1.get('inc_region_frac')} "
        f"region_ocr={r1.get('ocr_ms')}ms vs full={ref_ms}ms items={r1.get('inc_region_items')} "
        f"kept={r1.get('inc_region_kept')} target={r1.get('target_text')!r} "
        f"static_target={r2.get('target_text')!r}")
    out["steps_before"] = before_steps
    out["steps_after"] = after_steps
    return out


# ---------------------------------------------------------------- live (real) incremental bench
INC_RTF_A = [("Save Draft", "Click the Save Draft button"),
             ("Discard Changes", "Click the Discard Changes button"),
             ("Share with Team", "Click the Share with Team button"),
             ("Export PDF", "Click the Export PDF button"),
             ("Archive Project", "Click the Archive Project button"),
             ("Delete Workspace", "Click the Delete Workspace button")]
INC_RTF_B = [("Reply", "Click the Reply button"),
             ("Forward", "Click the Forward button"),
             ("Mark Unread", "Click the Mark Unread button"),
             ("Mute Thread", "Click the Mute Thread button"),
             ("Change Signature", "Click the Change Signature button"),
             ("Select All", "Click the Select All button")]
INC_WIN_BOUNDS = "{100, 80, 980, 660}"       # 880 x 580 logical pts (~14% of a 2560x1440 screen)


def _write_big_rtf(path: Path, lines: list[str], half_points: int = 72):
    body = "\\par\n".join(f"\\fs{half_points} " + l.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
                          for l in lines)
    path.write_text("{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0 Helvetica;}}\\f0\\fs" + str(half_points) + " " + body + "\\par}")


def _osa(script: str):
    return subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)


def _proc_running(name: str) -> bool:
    return bool(subprocess.run(["pgrep", "-x", name], capture_output=True).stdout.strip())


def run_incremental_real(cfg: Config, *, log=print) -> dict:
    """Live full-screen incremental bench (needs SKYDIVE_PEEK=1; uses dry_run -> no real clicks).

    Two big-font RTF documents in a compact TextEdit window (880x580 at 100,80) stand in for two
    "screens": switching documents (open doc B / close doc B) is a real screen change, so
    wait_change reports its bbox region and the session does region OCR + merge; repeated tasks on
    one document hit the wait_change timeout -> static reuse (0 OCR). A non-incremental session runs
    the same tasks for the before numbers (full OCR each step). Everything is cleaned up at the end
    (our docs closed, apps we started quit, Claude re-activated).
    """
    out: dict = {"peek": native.peek_enabled(), "timeout_ms": cfg.incremental_timeout_ms,
                 "max_region_frac": cfg.incremental_max_region_frac, "window_bounds": INC_WIN_BOUNDS}
    if not native.peek_enabled():
        out["skipped"] = "SKYDIVE_PEEK=1 not set"
        log("[inc-real] SKYDIVE_PEEK=1 not set; skipping live incremental bench")
        return out
    frame_dir = cfg.out_dir / "frames"
    frame_dir.mkdir(parents=True, exist_ok=True)
    rtf_a = cfg.out_dir / "fixtures" / "wire_big_note.rtf"
    rtf_b = cfg.out_dir / "fixtures" / "wire_big_note_b.rtf"
    _write_big_rtf(rtf_a, [a for a, _ in INC_RTF_A])
    _write_big_rtf(rtf_b, [a for a, _ in INC_RTF_B])
    pre = {"textedit": _proc_running("TextEdit"), "calculator": _proc_running("Calculator"),
           "frontmost_before": native.frontmost().get("frontmost")}
    out["pre"] = pre
    log(f"[inc-real] pre: {pre}")

    def open_doc(path: Path, new_instance: bool):
        flags = ["-na"] if new_instance else ["-a"]
        subprocess.run(["open", *flags, "TextEdit", str(path)], capture_output=True, timeout=10)
        time.sleep(2.2)
        _osa(f'tell application "TextEdit" to set bounds of front window to {INC_WIN_BOUNDS}')
        native.activate_app("TextEdit")
        time.sleep(1.5)

    def btn(rec_: dict, anchor: str) -> bool:
        return anchor.lower() in (rec_.get("target_text") or "").lower()

    try:
        open_doc(rtf_a, new_instance=not pre["textedit"])
        w = native.frontmost_window() or {}
        out["window"] = {k: w.get(k) for k in ("owner", "name", "x", "y", "w", "h")}

        sess_b = StreamingSession(cfg, mode="rule", confirm_policy="auto_approve", dry_run=True,
                                  telemetry_path=cfg.out_dir / "telemetry_incremental_real_before.jsonl")
        sess_a = StreamingSession(cfg, mode="rule", confirm_policy="auto_approve", dry_run=True,
                                  telemetry_path=cfg.out_dir / "telemetry_incremental_real_after.jsonl",
                                  incremental=True)

        def run_phase(tag: str, tasks: list[tuple[str, str]], n_before: int, n_after: int):
            before, after = [], []
            # BEFORE (non-incremental): full OCR every step
            for anchor, ins in tasks[:n_before]:
                r = sess_b.step(ins, source="full", force=True)
                before.append(_compact_step(r, anchor=anchor, correct=btn(r, anchor)))
            # AFTER (incremental): the first step after a change processes it, the rest are static
            for anchor, ins in tasks[:n_after]:
                r = sess_a.step(ins, source="full", force=True)
                after.append(_compact_step(r, anchor=anchor, correct=btn(r, anchor)))
            return before, after

        # ---- phase A: doc A visible (baseline + static reuse)
        a_before, a_after = run_phase("docA", INC_RTF_A, 6, 6)
        log(f"[inc-real] docA before: {[_inc_key(x) for x in a_before]}")
        log(f"[inc-real] docA after : {[_inc_key(x) for x in a_after]} targets={[x.get('target_text') for x in a_after]}")

        # ---- phase B: open doc B over doc A (real screen change -> wait_change region)
        open_doc(rtf_b, new_instance=False)
        # reference: full-screen OCR on the doc B state (same frame class as the incremental baseline)
        fr_ref = capture_full(cfg, frame_dir)
        t0 = time.perf_counter()
        ocr_ref = native.ocr_file(fr_ref.path, maxdim=cfg.ocr_maxdim, lang=cfg.ocr_lang,
                                  fast=cfg.ocr_fast, minh=0.004)
        ref_full_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        ref_els = build_elements(ocr_ref, logical_w=fr_ref.logical_w, logical_h=fr_ref.logical_h,
                                 min_conf=cfg.ocr_min_conf, max_n=cfg.som_max_elements)
        b_before, b_after = run_phase("docB", INC_RTF_B, 2, 6)
        log(f"[inc-real] docB before: {[_inc_key(x) for x in b_before]}")
        log(f"[inc-real] docB after : {[_inc_key(x) for x in b_after]} region={b_after[0].get('inc_region')} "
            f"frac={b_after[0].get('inc_region_frac')} ocr={b_after[0].get('ocr_ms')} "
            f"targets={[x.get('target_text') for x in b_after]}")

        # ---- phase C: close doc B -> doc A visible again (second real change)
        _osa('tell application "TextEdit" to close front window saving no')
        native.activate_app("TextEdit")
        time.sleep(1.5)
        c_before, c_after = run_phase("docA_back", INC_RTF_A[4:] + INC_RTF_A[:4], 2, 4)
        log(f"[inc-real] docA-back before: {[_inc_key(x) for x in c_before]}")
        log(f"[inc-real] docA-back after : {[_inc_key(x) for x in c_after]} region={c_after[0].get('inc_region')} "
            f"frac={c_after[0].get('inc_region_frac')} ocr={c_after[0].get('ocr_ms')} "
            f"targets={[x.get('target_text') for x in c_after]}")

        before_all = a_before + b_before + c_before
        after_all = a_after + b_after + c_after
        out["before"] = _inc_rollup(before_all)
        out["after"] = _inc_rollup(after_all)
        out["after"]["inc_stats"] = dict(sess_a.inc_stats)
        out["reference_docB_full_ocr_ms"] = ref_full_ms
        out["reference_docB_n_elements"] = len(ref_els)
        out["phases"] = {"docA": {"before": a_before, "after": a_after},
                         "docB": {"before": b_before, "after": b_after},
                         "docA_back": {"before": c_before, "after": c_after}}
        log(f"[inc-real] before: acc={out['before']['accuracy']} ocr_steps={out['before']['ocr_steps']}/{out['before']['n']} "
            f"ocr_p50={out['before']['ocr_ms_p50']}ms see_p50={out['before']['see_to_click_ms'].get('p50')}ms")
        log(f"[inc-real] after : acc={out['after']['accuracy']} ocr_steps={out['after']['ocr_steps']}/{out['after']['n']} "
            f"ocr_p50={out['after']['ocr_ms_p50']}ms see_p50={out['after']['see_to_click_ms'].get('p50')}ms "
            f"by={out['after']['by_incremental']}")
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
        log(f"[inc-real] error: {e!r}")
    finally:
        # cleanup: close only OUR documents; quit TextEdit only if we started it; restore Claude
        _osa('tell application "TextEdit" to close (every document whose name is "wire_big_note.rtf") saving no')
        _osa('tell application "TextEdit" to close (every document whose name is "wire_big_note_b.rtf") saving no')
        if not pre["textedit"]:
            _osa('tell application "TextEdit" to quit')
        time.sleep(0.6)
        native.activate_app("Claude")
        time.sleep(0.6)
        post = {"frontmost": native.frontmost().get("frontmost"),
                "textedit_running": _proc_running("TextEdit")}
        post["frontmost_claude"] = (post["frontmost"] == "Claude")
        out["post"] = post
        log(f"[inc-real] post: {post}")
    return out


def run_incremental_compare(cfg: Config, *, log=print) -> dict:
    out: dict = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "peek": native.peek_enabled(),
                 "timeout_ms": cfg.incremental_timeout_ms,
                 "max_region_frac": cfg.incremental_max_region_frac}
    out["synthetic"] = run_incremental_synthetic(cfg, log=log)
    out["real"] = run_incremental_real(cfg, log=log)
    path = cfg.out_dir / "wire_incremental.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    log(f"[incremental] wrote {path}")
    return out


# =====================================================================================
# ORCHESTRATOR
# =====================================================================================
def _health(cfg: Config) -> dict:
    q = QwenClient(cfg); g_s = GrounderClient(cfg, "solfan"); g_u = GrounderClient(cfg, "uivenus")
    return {"qwen": q.health(), "solfan": g_s.health(), "uivenus": g_u.health()}


def run_all(cfg: Config, *, only: list[str] | None = None, modes=("rule", "qwen", "cascade"), log=print) -> dict:
    only = only or ["synthetic", "real", "live", "cache"]
    out: dict = {"meta": {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "host": platform.platform(),
                          "machine": platform.machine(), "python": platform.python_version(),
                          "qwen_model": cfg.qwen_model, "qwen_base_url": cfg.qwen_base_url,
                          "grounder_backend": cfg.grounder_backend, "health": _health(cfg),
                          "capabilities": native.native_info()}}
    log(f"[bench] meta: {json.dumps(out['meta'])}")
    if "synthetic" in only:
        out["synthetic"] = run_synthetic(cfg, modes=modes, log=log)
    if "real" in only:
        out["real"] = run_real(cfg, log=log)
    if "live" in only:
        out["live"] = run_live(cfg, log=log)
    if "cache" in only:
        out["cache_ablation"] = run_cache_ablation(cfg, log=log)
    if "incremental" in only:
        out["incremental"] = run_incremental_compare(cfg, log=log)
    path = cfg.out_dir / "bench_results.json"
    # merge with existing results so partial runs accumulate
    if path.exists():
        try:
            old = json.loads(path.read_text())
            for k, v in out.items():
                if k == "meta" or k not in old:
                    old[k] = v
                elif isinstance(v, dict) and isinstance(old.get(k), dict):
                    old[k].update(v)
            out = old
            out["meta"] = {**old.get("meta", {}), **out["meta"]}
        except Exception:
            pass
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    log(f"[bench] wrote {path}")
    return out