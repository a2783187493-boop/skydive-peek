#!/usr/bin/env python3
"""A/B benchmark: old CLI path (screencapture + skydive_native) vs resident skydive-peek daemon.

Sections (--only fullscreen,fixture,step,synthetic,resources):
  fullscreen : one full-screen step = capture + PIL load + info + OCR (old) vs one daemon `ocr`
               RPC that does capture->downscale->Vision in-process (new), interleaved, N each.
  fixture    : OCR of the 6 pipeline synthetic fixtures: skydive_native CLI vs daemon ocr_file.
  step       : real pipeline StreamingSession.step(source="full", mode="rule", dry_run=True)
               run in subprocesses with SKYDIVE_PEEK=0 (old) / 1 (new), interleaved rounds.
  synthetic  : pipeline bench.run_synthetic(modes=("rule",)) old vs new (accuracy + latency).
  resources  : daemon RSS / idle CPU / CPU-seconds per OCR request.

Run:  ~/claude-code/scratch/pipeline/.venv/bin/python bench.py [--n 10] [--only ...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIPE_ROOT = Path(os.environ.get("SKYDIVE_PIPELINE_DIR") or (HERE.parent / "pipeline"))
PIPE_PY = str(PIPE_ROOT / ".venv" / "bin" / "python")
OUT_DIR = HERE / "out"
sys.path.insert(0, str(HERE))
import client as C  # noqa: E402

FIXTURES = ["browser_account.png", "finder_documents.png", "mail_compose.png",
            "music_player.png", "settings_appearance.png", "spreadsheet_budget.png"]


def pct(vals: list[float]) -> dict:
    xs = sorted(float(v) for v in vals if v is not None)
    if not xs:
        return {"n": 0}
    n = len(xs)
    p90 = xs[min(n - 1, int(round(0.9 * (n - 1))))]

    def r(v):
        return round(v, 1)

    return {"n": n, "p25": r(xs[max(0, int(round(0.25 * (n - 1))))]), "p50": r(statistics.median(xs)),
            "p90": r(p90), "min": r(xs[0]), "max": r(xs[-1]), "mean": r(sum(xs) / n)}


# ---------------------------------------------------------------- full-screen step
def old_fullscreen_step(tmpdir: Path) -> dict:
    from PIL import Image
    nb = C.native_binary()
    out = tmpdir / "old_full.png"
    t0 = time.perf_counter()
    t = time.perf_counter()
    subprocess.run(["/usr/sbin/screencapture", "-x", "-t", "png", str(out)], check=True, timeout=20)
    cap = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    img = Image.open(out).convert("RGB")
    img.load()
    pil = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    info = json.loads(subprocess.run([nb, "info"], capture_output=True, text=True, timeout=30).stdout or "{}")
    info_ms = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    ocr = json.loads(subprocess.run([nb, "ocr", str(out), "--maxdim", "1280", "--lang", "en-US", "--minh", "0.004"],
                                    capture_output=True, text=True, timeout=120).stdout or "{}")
    ocr_ms = (time.perf_counter() - t) * 1000
    total = (time.perf_counter() - t0) * 1000
    return {"capture_ms": round(cap, 1), "pil_ms": round(pil, 1), "info_ms": round(info_ms, 1),
            "ocr_cli_ms": round(ocr_ms, 1), "ocr_internal_ms": ocr.get("ms"), "total_ms": round(total, 1),
            "items": len(ocr.get("items", [])), "img": [img.width, img.height],
            "logical": [info.get("width"), info.get("height")]}


def new_fullscreen_step(cl: C.PeekClient) -> dict:
    r = C.ocr(lang="en-US", maxdim=1280, minh=0.004, client=cl)
    return {"total_ms": r.get("wall_ms"), "capture_ms": r.get("capture_ms"), "downscale_ms": r.get("downscale_ms"),
            "ocr_ms": r.get("ocr_ms"), "items": len(r.get("items", [])), "ok": r.get("ok"), "via": r.get("via"),
            "img": [r.get("ow"), r.get("oh")], "logical": [r.get("logical_w"), r.get("logical_h")]}


def bench_fullscreen(n: int, log=print) -> dict:
    cl = C.default_client()
    if not cl.ensure_daemon():
        raise SystemExit("daemon not reachable")
    tmpdir = OUT_DIR / "tmp_full"
    tmpdir.mkdir(parents=True, exist_ok=True)
    old_rows, new_rows = [], []
    for i in range(n):
        o = old_fullscreen_step(tmpdir); old_rows.append(o)
        time.sleep(0.15)
        nw = new_fullscreen_step(cl); new_rows.append(nw)
        time.sleep(0.15)
        log(f"[fullscreen] {i:2d}  old total={o['total_ms']:7.1f} (cap {o['capture_ms']:.0f} + pil {o['pil_ms']:.0f} + info {o['info_ms']:.0f} + ocr_cli {o['ocr_cli_ms']:.0f})  "
            f"new total={nw['total_ms']:7.1f} (cap {nw['capture_ms']} + down {nw['downscale_ms']} + ocr {nw['ocr_ms']})")
    keys_old = ("total_ms", "capture_ms", "pil_ms", "info_ms", "ocr_cli_ms")
    keys_new = ("total_ms", "capture_ms", "downscale_ms", "ocr_ms")
    res = {
        "n": n,
        "old": {k: pct([r[k] for r in old_rows]) for k in keys_old},
        "new": {k: pct([r[k] for r in new_rows]) for k in keys_new},
        "old_items": [r["items"] for r in old_rows], "new_items": [r["items"] for r in new_rows],
        "old_img": old_rows[-1]["img"], "new_img": new_rows[-1]["img"],
        "old_logical": old_rows[-1]["logical"], "new_logical": new_rows[-1]["logical"],
    }
    STALL = 1000.0   # vision call > 1 s = system-wide Vision stall (hits both paths)
    oc = [r for r in old_rows if (r["ocr_internal_ms"] or 0) < STALL]
    nc = [r for r in new_rows if (r["ocr_ms"] or 0) < STALL]
    res["stalls_old"] = n - len(oc); res["stalls_new"] = n - len(nc)
    res["old_clean"] = {k: pct([r[k] for r in oc]) for k in keys_old} if oc else {}
    res["new_clean"] = {k: pct([r[k] for r in nc]) for k in keys_new} if nc else {}
    o50, n50 = res["old"]["total_ms"]["p50"], res["new"]["total_ms"]["p50"]
    res["speedup_p50"] = round(o50 / n50, 2) if n50 else None
    res["saved_ms_p50"] = round(o50 - n50, 1)
    if oc and nc:
        res["speedup_clean_p50"] = round(res["old_clean"]["total_ms"]["p50"] / res["new_clean"]["total_ms"]["p50"], 2)
        res["saved_clean_ms_p50"] = round(res["old_clean"]["total_ms"]["p50"] - res["new_clean"]["total_ms"]["p50"], 1)
    log(f"[fullscreen] SUMMARY all: old p50={o50}ms new p50={n50}ms saved={res['saved_ms_p50']}ms speedup={res['speedup_p50']}x  (stalls old={res['stalls_old']} new={res['stalls_new']})")
    if oc and nc:
        log(f"[fullscreen] SUMMARY non-stalled: old p50={res['old_clean']['total_ms']['p50']}ms new p50={res['new_clean']['total_ms']['p50']}ms "
            f"saved={res['saved_clean_ms_p50']}ms speedup={res['speedup_clean_p50']}x (n_old={len(oc)} n_new={len(nc)})")
    return res


# ---------------------------------------------------------------- fixture OCR (file)
def bench_fixture(n: int, log=print) -> dict:
    cl = C.default_client()
    if not cl.ensure_daemon():
        raise SystemExit("daemon not reachable")
    nb = C.native_binary()
    fdir = PIPE_ROOT / "results" / "fixtures" / "synthetic"
    per_fix = {}
    old_all, new_all = [], []
    for name in FIXTURES:
        fp = fdir / name
        olds, news = [], []
        match = True
        for i in range(n):
            t = time.perf_counter()
            o = json.loads(subprocess.run([nb, "ocr", str(fp), "--maxdim", "1280", "--lang", "en-US", "--minh", "0.004"],
                                          capture_output=True, text=True, timeout=120).stdout or "{}")
            olds.append((time.perf_counter() - t) * 1000)
            t = time.perf_counter()
            nw = C.ocr(path=fp, maxdim=1280, lang="en-US", minh=0.004, client=cl)
            news.append((time.perf_counter() - t) * 1000)
            ot = [it["text"] for it in o.get("items", [])]
            nt = [it["text"] for it in nw.get("items", [])]
            if ot != nt:
                match = False
            time.sleep(0.1)
        per_fix[name] = {"old": pct(olds), "new": pct(news), "old_clean": pct([x for x in olds if x < 1000.0]),
                         "new_clean": pct([x for x in news if x < 1000.0]), "items": len(ot), "items_identical": match}
        old_all += olds; new_all += news
        log(f"[fixture] {name:24s} old p50={per_fix[name]['old']['p50']:6.1f}  new p50={per_fix[name]['new']['p50']:6.1f}  "
            f"items={len(ot)} identical={match}")
    oc = [x for x in old_all if x < 1000.0]; nc = [x for x in new_all if x < 1000.0]
    res = {"n_per_fixture": n, "old": pct(old_all), "new": pct(new_all), "per_fixture": per_fix,
           "old_clean": pct(oc), "new_clean": pct(nc), "stalls_old": len(old_all) - len(oc), "stalls_new": len(new_all) - len(nc),
           "speedup_p50": round(pct(old_all)["p50"] / pct(new_all)["p50"], 2),
           "speedup_clean_p50": round(pct(oc)["p50"] / pct(nc)["p50"], 2) if (oc and nc) else None}
    log(f"[fixture] SUMMARY old p50={res['old']['p50']}ms  new p50={res['new']['p50']}ms  speedup={res['speedup_p50']}x | non-stalled: old={res['old_clean'].get('p50')} new={res['new_clean'].get('p50')} speedup={res['speedup_clean_p50']}x")
    return res


# ---------------------------------------------------------------- workers (subprocess; clean env)
def _worker_env(peek: str, out_dir: Path) -> dict:
    env = os.environ.copy()
    env["SKYDIVE_PEEK"] = peek
    env["SKYDIVE_OUT_DIR"] = str(out_dir)
    env["PYTHONPATH"] = str(PIPE_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env.setdefault("SKYDIVE_PEEK_SHOT_FMT", "jpg")
    return env


def run_worker(kind: str, peek: str, out_dir: Path, n: int = 5, out_json: Path | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_json or (out_dir / f"worker_{kind}_{peek}.json")
    env = _worker_env(peek, out_dir)
    p = subprocess.run([PIPE_PY, str(HERE / "bench.py"), "--worker", kind, "--peek", peek,
                        "--n", str(n), "--out-json", str(out_json)],
                       capture_output=True, text=True, env=env, cwd=str(PIPE_ROOT), timeout=900)
    if not out_json.exists():
        raise RuntimeError(f"worker {kind} peek={peek} failed: rc={p.returncode} {p.stderr[-500:]}")
    return json.loads(out_json.read_text())


def bench_step(n: int, log=print) -> dict:
    cl = C.default_client()
    if not cl.ensure_daemon():
        raise SystemExit("daemon not reachable")
    rounds = max(1, n // 5)
    old_rows, new_rows = [], []
    for r in range(rounds):
        o = run_worker("pipeline-step", "0", OUT_DIR / "step_old", n=5)
        old_rows += o["recs"]
        for rec in o["recs"][-2:]:
            log(f"[step] old r{r}: cap={rec['capture_ms']} gate={rec['gate_ms']} ocr={rec['ocr_ms']} som={rec['som_ms']} total={rec['see_to_click_ms']} elems={rec['n_elements']}")
        nw = run_worker("pipeline-step", "1", OUT_DIR / "step_new", n=5)
        new_rows += nw["recs"]
        for rec in nw["recs"][-2:]:
            log(f"[step] new r{r}: cap={rec['capture_ms']} gate={rec['gate_ms']} ocr={rec['ocr_ms']} som={rec['som_ms']} total={rec['see_to_click_ms']} elems={rec['n_elements']}")

    def agg(rows):
        return {k: pct([r[k] for r in rows if r.get(k) is not None])
                for k in ("capture_ms", "gate_ms", "ocr_ms", "som_ms", "see_to_click_ms")}

    STALL = 1000.0
    oc = [r for r in old_rows if (r.get("ocr_vision_ms") or 0) < STALL]
    nc = [r for r in new_rows if (r.get("ocr_vision_ms") or 0) < STALL]
    res = {"n": len(old_rows), "old": agg(old_rows), "new": agg(new_rows),
           "old_elems": [r["n_elements"] for r in old_rows], "new_elems": [r["n_elements"] for r in new_rows],
           "stalls_old": len(old_rows) - len(oc), "stalls_new": len(new_rows) - len(nc),
           "old_clean": agg(oc) if oc else {}, "new_clean": agg(nc) if nc else {}}
    o50 = res["old"]["see_to_click_ms"]["p50"]; n50 = res["new"]["see_to_click_ms"]["p50"]
    res["speedup_p50"] = round(o50 / n50, 2) if n50 else None
    res["saved_ms_p50"] = round(o50 - n50, 1)
    if oc and nc:
        res["speedup_clean_p50"] = round(res["old_clean"]["see_to_click_ms"]["p50"] / res["new_clean"]["see_to_click_ms"]["p50"], 2)
        res["saved_clean_ms_p50"] = round(res["old_clean"]["see_to_click_ms"]["p50"] - res["new_clean"]["see_to_click_ms"]["p50"], 1)
    log(f"[step] SUMMARY all: see_to_click old p50={o50}ms new p50={n50}ms saved={res['saved_ms_p50']}ms speedup={res['speedup_p50']}x (stalls old={res['stalls_old']} new={res['stalls_new']})")
    if oc and nc:
        log(f"[step] SUMMARY non-stalled: old p50={res['old_clean']['see_to_click_ms']['p50']}ms new p50={res['new_clean']['see_to_click_ms']['p50']}ms "
            f"saved={res['saved_clean_ms_p50']}ms speedup={res['speedup_clean_p50']}x (n_old={len(oc)} n_new={len(nc)})")
    return res


def bench_synthetic(log=print) -> dict:
    cl = C.default_client()
    if not cl.ensure_daemon():
        raise SystemExit("daemon not reachable")
    o = run_worker("synthetic", "0", OUT_DIR / "synth_old")
    nw = run_worker("synthetic", "1", OUT_DIR / "synth_new")
    res = {"old": o["summary"], "new": nw["summary"],
           "old_detail": o.get("detail"), "new_detail": nw.get("detail"),
           "old_coverage": o.get("coverage"), "new_coverage": nw.get("coverage")}
    o50 = res["old"]["latency_ms"].get("see_to_click_ms", {}).get("p50")
    n50 = res["new"]["latency_ms"].get("see_to_click_ms", {}).get("p50")
    res["speedup_p50"] = round(o50 / n50, 2) if (o50 and n50) else None
    res["accuracy_equal"] = res["old"].get("accuracy") == res["new"].get("accuracy")
    log(f"[synthetic] old acc={res['old'].get('accuracy')} routes={res['old'].get('routes')} see_to_click p50={o50} ocr p50={res['old']['latency_ms'].get('ocr_ms', {}).get('p50')}")
    log(f"[synthetic] new acc={res['new'].get('accuracy')} routes={res['new'].get('routes')} see_to_click p50={n50} ocr p50={res['new']['latency_ms'].get('ocr_ms', {}).get('p50')}")
    od, nd = res["old_detail"] or {}, res["new_detail"] or {}
    log(f"[synthetic] old detail: ocr_all={od.get('ocr_ms_all', {}).get('p50')} nonstalled={od.get('ocr_ms_nonstalled', {}).get('p50')} stalls={od.get('n_stalls')} "
        f"see_to_click_ns={od.get('see_to_click_ms_nonstalled', {}).get('p50')} n_ok={od.get('n_correct')}/{od.get('n')}")
    log(f"[synthetic] new detail: ocr_all={nd.get('ocr_ms_all', {}).get('p50')} nonstalled={nd.get('ocr_ms_nonstalled', {}).get('p50')} stalls={nd.get('n_stalls')} "
        f"see_to_click_ns={nd.get('see_to_click_ms_nonstalled', {}).get('p50')} n_ok={nd.get('n_correct')}/{nd.get('n')}")
    log(f"[synthetic] SUMMARY accuracy_equal={res['accuracy_equal']} speedup={res['speedup_p50']}x")
    return res


# ---------------------------------------------------------------- daemon resources
def _cpu_seconds(pid: int) -> float | None:
    try:
        out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    m = re.match(r"(?:(\d+)-)?(\d+):(\d+):([\d.]+)$", out) or re.match(r"(\d+):([\d.]+)$", out)
    if not m:
        return None
    g = m.groups()
    if len(g) == 4:
        return int(g[0] or 0) * 86400 + int(g[1]) * 3600 + int(g[2]) * 60 + float(g[3])
    return int(g[0]) * 60 + float(g[1])


def _rss_kb(pid: int) -> int | None:
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
        return int(out) if out else None
    except Exception:
        return None


def bench_resources(n: int = 20, idle_s: float = 3.0, log=print) -> dict:
    cl = C.default_client()
    if not cl.ensure_daemon():
        raise SystemExit("daemon not reachable")
    inf = cl.info()
    pid = int(inf["pid"])
    # settle
    C.ocr(lang="en-US", maxdim=1280, minh=0.004, client=cl)
    rss_idle = _rss_kb(pid)
    c0 = _cpu_seconds(pid); t0 = time.time(); time.sleep(idle_s); c1 = _cpu_seconds(pid); t1 = time.time()
    idle_cpu_pct = round((c1 - c0) / (t1 - t0) * 100.0, 2) if (c0 is not None and c1 is not None) else None
    walls = []
    for i in range(n):
        r = C.ocr(lang="en-US", maxdim=1280, minh=0.004, client=cl)
        walls.append(r.get("wall_ms"))
    c2 = _cpu_seconds(pid)
    rss_after = _rss_kb(pid)
    cpu_ms_per_req = round((c2 - c1) / n * 1000.0, 1) if (c2 is not None and c1 is not None) else None
    res = {"pid": pid, "rss_idle_mb": round(rss_idle / 1024, 1) if rss_idle else None,
           "rss_after_mb": round(rss_after / 1024, 1) if rss_after else None,
           "idle_cpu_pct": idle_cpu_pct, "cpu_ms_per_ocr_req": cpu_ms_per_req,
           "ocr_wall_ms": pct(walls), "daemon": {k: inf.get(k) for k in ("version", "uptime_s", "warm_ms", "cg_available", "sc_warm", "stats")}}
    log(f"[resources] pid={pid} RSS idle={res['rss_idle_mb']}MB after-{n}-ocr={res['rss_after_mb']}MB idle_cpu={idle_cpu_pct}% "
        f"cpu_ms/ocr={cpu_ms_per_req} ocr wall p50={res['ocr_wall_ms'].get('p50')}ms")
    return res


# ---------------------------------------------------------------- worker entry points
def worker_main(args):
    out = []
    if args.worker == "pipeline-step":
        from skydive_pipeline.config import load_config
        from skydive_pipeline.session import StreamingSession
        cfg = load_config()
        sess = StreamingSession(cfg, mode="rule", dry_run=True, confirm_policy="auto_approve",
                                telemetry_path=Path(args.out_json).with_suffix(".jsonl"))
        for i in range(args.n):
            if i:
                time.sleep(0.25)
            rec = sess.step("Click the Save button", source="full", force=True)
            keep = ("capture_ms", "gate_ms", "gate_reason", "ocr_ms", "ocr_vision_ms", "som_ms", "n_elements",
                    "route", "see_to_click_ms", "skipped", "frame_kind")
            out.append({k: rec.get(k) for k in keep})
        Path(args.out_json).write_text(json.dumps({"recs": out, "peek": args.peek}))
    elif args.worker == "synthetic":
        from skydive_pipeline.bench import run_synthetic
        from skydive_pipeline.config import load_config
        cfg = load_config()
        r = run_synthetic(cfg, modes=("rule",), log=lambda s: print(s, file=sys.stderr))
        summary = r["modes"]["rule"]
        cov = {k: {kk: v.get(kk) for kk in ("ocr_matched", "gt_text", "ocr_recall", "som_elements", "ocr_ms")}
               for k, v in r["ocr_coverage"].items()}
        recs = r["per_task"]["rule"]
        ocr_x = [x.get("ocr_ms") for x in recs if x.get("ocr_ms") is not None]
        s2c = [x.get("see_to_click_ms") for x in recs if x.get("see_to_click_ms") is not None]
        thin = [x for x in ocr_x if x < 1000.0]
        detail = {"ocr_ms_all": pct(ocr_x), "see_to_click_ms_all": pct(s2c),
                  "ocr_ms_nonstalled": pct(thin), "n_stalls": len(ocr_x) - len(thin),
                  "see_to_click_ms_nonstalled": pct([x.get("see_to_click_ms") for x in recs if (x.get("ocr_ms") or 0) < 1000.0]),
                  "n_correct": sum(1 for x in recs if x.get("correct")), "n": len(recs),
                  "n_elements": pct([x.get("n_elements") for x in recs if x.get("n_elements") is not None])}
        Path(args.out_json).write_text(json.dumps({"summary": summary, "coverage": cov, "detail": detail, "peek": args.peek}, default=str))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="fullscreen,fixture,step,synthetic,resources")
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--out", default=str(OUT_DIR / "bench_results.json"))
    ap.add_argument("--worker", default=None)
    ap.add_argument("--peek", default="0")
    ap.add_argument("--out-json", default=None)
    args = ap.parse_args()
    if args.worker:
        return worker_main(args)
    only = [s.strip() for s in args.only.split(",") if s.strip()]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    result = {"meta": {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "host": os.uname().nodename,
                       "loadavg": list(os.getloadavg()),
                       "daemon": C.info() if C.ping() else None}}
    if "fullscreen" in only:
        result["fullscreen"] = bench_fullscreen(args.n)
    if "fixture" in only:
        result["fixture"] = bench_fixture(max(2, args.n // 2))
    if "step" in only:
        result["step"] = bench_step(args.n)
    if "synthetic" in only:
        result["synthetic"] = bench_synthetic()
    if "resources" in only:
        result["resources"] = bench_resources()
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    print(f"[bench] wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())