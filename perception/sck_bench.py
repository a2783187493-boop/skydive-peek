#!/usr/bin/env python3
"""Benchmark / verification for the SCStream-integrated skydive-peek daemon (v1.1.0).

Tests (against the live socket, default /tmp/skydive_peek.sock):
  * regression: ping / info / windows / ocr_file fixtures
  * shot  jpg/png : normal (CG capture) vs from_stream (SCK cache) alternating
  * ocr   full    : normal vs from_stream alternating
  * from_stream with region + maxdim
  * wait_change   : static screen (must time out) / window open+close (changed + tile bbox)
  * fallback      : stream stop -> from_stream falls back to CG; stream start -> back on stream
  * resources     : daemon CPU time / RSS

Usage: python3 sck_bench.py [--n 8] [--out out/sck_integration_bench.json] [--no-ui]
"""
from __future__ import annotations

import argparse
import glob
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import client as C  # noqa: E402

FIXTURES = sorted(glob.glob(str(HERE.parent / "pipeline" / "results" / "fixtures" / "synthetic" / "*.png")))


def pct(xs):
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    return {"n": len(s), "min": round(s[0], 1), "p50": round(statistics.median(s), 1),
            "p95": round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 1),
            "max": round(s[-1], 1)}


def brief(r, keys):
    return {k: r.get(k) for k in keys if k in r}


def daemon_cpu_s(pid):
    out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    try:
        parts = [float(x) for x in out.replace("-", ":").split(":")]
        if len(parts) == 3:      # H:MM:SS.ss
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:      # M:SS.ss
            return parts[0] * 60 + parts[1]
        return parts[0]
    except Exception:
        return None


def rss_mb(pid):
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return round(float(out) / 1024.0, 1) if out else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", default=None)
    ap.add_argument("--n", type=int, default=8)
    ap.add_argument("--out", default=str(HERE / "out" / "sck_integration_bench.json"))
    ap.add_argument("--no-ui", action="store_true", help="skip Calculator open/close change test")
    args = ap.parse_args()
    cl = C.PeekClient(sock_path=args.sock, autostart=False)
    res = {"ts": time.time(), "sock": cl.sock_path}

    # ---------------- regression / identity
    ping = cl.ping()
    info = cl.info()
    pid = info.get("pid")
    wins = cl.windows()
    res["regression"] = {
        "ping": brief(ping, ("ok", "pong", "pid", "version", "uptime_s")),
        "info": brief(info, ("ok", "pid", "version", "width", "height", "pixel_width", "pixel_height", "scale",
                             "ax_trusted", "screen_capture", "cg_available", "sc_warm", "stream_running")),
        "info_stream": info.get("stream"),
        "windows_n": len(wins),
    }
    print(f"[regress] ping ok={ping.get('ok')} pid={pid} ver={ping.get('version')} windows={len(wins)} "
          f"stream_running={info.get('stream_running')}")

    fx_walls, fx_ocr = [], []
    for f in FIXTURES:
        t0 = time.perf_counter()
        r = cl.ocr_file(f, maxdim=1280)
        fx_walls.append((time.perf_counter() - t0) * 1000.0)
        fx_ocr.append(r.get("ocr_ms", 0.0))
    res["ocr_file_fixtures"] = {"n": len(FIXTURES), "wall": pct(fx_walls), "ocr": pct(fx_ocr), "wall_raw": fx_walls}
    print(f"[ocr_file] fixtures n={len(FIXTURES)} wall p50={pct(fx_walls).get('p50')}ms max={pct(fx_walls).get('max')}ms")

    # ---------------- shot A/B
    res["shot"] = {}
    n = args.n
    for fmt in ("jpg", "png"):
        nn = n if fmt == "jpg" else max(3, n // 2)
        rows = {"normal_wall": [], "stream_wall": [], "normal_cap": [], "stream_cap": [],
                "normal_save": [], "stream_save": [], "normal_bytes": [], "stream_bytes": []}
        first = {}
        for i in range(nn):
            a = cl.shot(path=f"/tmp/skydive_peek_shots/sckbench_{fmt}_n{i}.{fmt}", fmt=fmt, source="auto")
            b = cl.shot(path=f"/tmp/skydive_peek_shots/sckbench_{fmt}_s{i}.{fmt}", fmt=fmt, from_stream=True)
            if i == 0:
                first = {"normal": brief(a, ("w", "h", "ow", "oh", "bytes", "capture_ms", "save_ms", "total_ms",
                                             "wall_ms", "source_used")),
                         "stream": brief(b, ("w", "h", "ow", "oh", "bytes", "capture_ms", "save_ms", "total_ms",
                                             "wall_ms", "source_used", "from_stream_used", "frame_age_ms",
                                             "stream_gen", "stream_w", "stream_h", "logical_w", "logical_h"))}
            rows["normal_wall"].append(a["wall_ms"]); rows["stream_wall"].append(b["wall_ms"])
            rows["normal_cap"].append(a["capture_ms"]); rows["stream_cap"].append(b["capture_ms"])
            rows["normal_save"].append(a["save_ms"]); rows["stream_save"].append(b["save_ms"])
            rows["normal_bytes"].append(a["bytes"]); rows["stream_bytes"].append(b["bytes"])
        rows["first"] = first
        rows["summary"] = {k: pct(v) for k, v in rows.items() if isinstance(v, list) and k != "normal_bytes" and k != "stream_bytes"}
        res["shot"][fmt] = rows
        print(f"[shot {fmt}] normal wall p50={pct(rows['normal_wall'])['p50']} (cap {pct(rows['normal_cap'])['p50']}, "
              f"save {pct(rows['normal_save'])['p50']}) | stream wall p50={pct(rows['stream_wall'])['p50']} "
              f"(cap {pct(rows['stream_cap'])['p50']}, save {pct(rows['stream_save'])['p50']})")

    rs = cl.shot(path="/tmp/skydive_peek_shots/sckbench_region.jpg", fmt="jpg", from_stream=True,
                 region=[100, 100, 640, 360])
    res["shot_region_from_stream"] = brief(rs, ("ok", "w", "h", "ow", "oh", "logical_w", "logical_h", "capture_ms",
                                                "save_ms", "total_ms", "wall_ms", "source_used", "from_stream_used",
                                                "frame_age_ms"))
    print(f"[shot region] {res['shot_region_from_stream']}")

    # ---------------- ocr A/B
    occ = {"normal_wall": [], "stream_wall": [], "normal_cap": [], "stream_cap": [],
           "normal_down": [], "stream_down": [], "normal_ocr": [], "stream_ocr": [],
           "normal_items": [], "stream_items": []}
    first = {}
    for i in range(args.n):
        a = cl.ocr(maxdim=1280)
        b = cl.ocr(maxdim=1280, from_stream=True)
        if i == 0:
            first = {"normal": brief(a, ("w", "h", "ow", "oh", "capture_ms", "downscale_ms", "ocr_ms", "total_ms",
                                         "wall_ms", "source_used", "n_items")),
                     "stream": brief(b, ("w", "h", "ow", "oh", "capture_ms", "downscale_ms", "ocr_ms", "total_ms",
                                         "wall_ms", "source_used", "from_stream_used", "frame_age_ms", "stream_gen",
                                         "logical_w", "logical_h"))}
            first["normal"]["n_items"] = len(a.get("items", []))
            first["stream"]["n_items"] = len(b.get("items", []))
            first["normal_texts"] = [it["text"] for it in a.get("items", [])]
            first["stream_texts"] = [it["text"] for it in b.get("items", [])]
        occ["normal_wall"].append(a["wall_ms"]); occ["stream_wall"].append(b["wall_ms"])
        occ["normal_cap"].append(a["capture_ms"]); occ["stream_cap"].append(b["capture_ms"])
        occ["normal_down"].append(a["downscale_ms"]); occ["stream_down"].append(b["downscale_ms"])
        occ["normal_ocr"].append(a["ocr_ms"]); occ["stream_ocr"].append(b["ocr_ms"])
        occ["normal_items"].append(len(a.get("items", []))); occ["stream_items"].append(len(b.get("items", [])))
    occ["first"] = first
    occ["summary"] = {k: pct(v) for k, v in occ.items() if isinstance(v, list) and "items" not in k}
    res["ocr_full"] = occ
    clean = lambda xs: [x for x in xs if x < 1000.0]  # noqa: E731
    oc = pct(clean(occ["normal_ocr"])); sc = pct(clean(occ["stream_ocr"]))
    print(f"[ocr full] normal wall p50={pct(occ['normal_wall'])['p50']} (cap {pct(occ['normal_cap'])['p50']}, "
          f"down {pct(occ['normal_down'])['p50']}, ocr {pct(occ['normal_ocr'])['p50']}) | stream wall "
          f"p50={pct(occ['stream_wall'])['p50']} (cap {pct(occ['stream_cap'])['p50']}, "
          f"down {pct(occ['stream_down'])['p50']}, ocr {pct(occ['stream_ocr'])['p50']}) | "
          f"ocr<1s: normal n={oc['n']} p50={oc.get('p50')} stream n={sc['n']} p50={sc.get('p50')}")

    ro = cl.ocr(maxdim=1280, from_stream=True, region=[0, 0, 1280, 720])
    res["ocr_region_from_stream"] = {**brief(ro, ("ok", "w", "h", "ow", "oh", "logical_w", "logical_h", "capture_ms",
                                                  "downscale_ms", "ocr_ms", "total_ms", "wall_ms", "source_used",
                                                  "from_stream_used")), "n_items": len(ro.get("items", []))}
    print(f"[ocr region] {res['ocr_region_from_stream']}")

    # ---------------- wait_change: static timeout + change events
    wc = {}
    st0 = cl.stream()
    g0 = st0["gen"]
    t0 = time.perf_counter()
    r = cl.wait_change(timeout_ms=1000)
    wall = (time.perf_counter() - t0) * 1000.0
    wc["static_full"] = {"wall_ms": round(wall, 1), **brief(r, ("ok", "changed", "timed_out", "gen", "since_gen",
                                                                "elapsed_ms", "stream_running", "error"))}
    print(f"[wait_change static] wall={wc['static_full']['wall_ms']} -> {wc['static_full']}")
    t0 = time.perf_counter()
    r = cl.wait_change(timeout_ms=500, region=[0, 0, 400, 300])
    wc["static_region"] = {"wall_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                           **brief(r, ("ok", "changed", "timed_out", "gen", "elapsed_ms", "error"))}
    print(f"[wait_change static region] {wc['static_region']}")

    if not args.no_ui:
        st = cl.stream(); g1 = st["gen"]
        box = {}
        th = threading.Thread(target=lambda: box.__setitem__("r", cl.wait_change(timeout_ms=5000, since_gen=g1)))
        th.start(); time.sleep(0.6)
        subprocess.run(["open", "-na", "Calculator"], check=False)
        th.join()
        r = box.get("r", {})
        wc["open_change"] = brief(r, ("ok", "changed", "timed_out", "immediate", "gen", "since_gen", "reason",
                                      "hamming", "ratio", "tiles", "bbox_px", "bbox_logical", "region",
                                      "frame_ts_ms", "frame_age_ms", "elapsed_ms", "w", "h", "stream_running"))
        print(f"[wait_change open Calculator] {wc['open_change']}")
        time.sleep(1.2)
        st = cl.stream(); g2 = st["gen"]
        r = cl.wait_change(timeout_ms=500, since_gen=g1)
        wc["immediate_since_old_gen"] = brief(r, ("ok", "changed", "immediate", "gen", "since_gen", "reason",
                                                  "tiles", "bbox_px", "bbox_logical", "region", "elapsed_ms"))
        print(f"[wait_change since_gen<gen immediate] {wc['immediate_since_old_gen']}")
        # wait stable then close Calculator -> change event
        box2 = {}
        th = threading.Thread(target=lambda: box2.__setitem__("r", cl.wait_change(timeout_ms=5000, since_gen=g2)))
        th.start(); time.sleep(0.5)
        subprocess.run(["osascript", "-e", 'quit app "Calculator"'], check=False)
        th.join()
        r = box2.get("r", {})
        wc["close_change"] = brief(r, ("ok", "changed", "timed_out", "immediate", "gen", "since_gen", "reason",
                                       "hamming", "ratio", "tiles", "bbox_px", "bbox_logical", "region",
                                       "frame_ts_ms", "frame_age_ms", "elapsed_ms", "w", "h", "stream_running"))
        print(f"[wait_change quit Calculator] {wc['close_change']}")
        time.sleep(0.8)
        r = cl.wait_change(timeout_ms=1000, since_gen=cl.stream().get("gen"))
        wc["static_after_close"] = brief(r, ("ok", "changed", "timed_out", "gen", "elapsed_ms"))
        print(f"[wait_change static after close] {wc['static_after_close']}")
    res["wait_change"] = wc

    # ---------------- fallback: stream stop -> from_stream falls back to CG; restart -> stream
    fb = {}
    cl.stream("stop")
    r = cl.shot(path="/tmp/skydive_peek_shots/sckbench_fb.jpg", fmt="jpg", from_stream=True)
    fb["shot_when_stopped"] = brief(r, ("ok", "w", "h", "ow", "oh", "capture_ms", "save_ms", "wall_ms",
                                        "source_used", "from_stream_requested", "from_stream_used",
                                        "stream_fallback", "stream_running"))
    r = cl.ocr(maxdim=1280, from_stream=True)
    fb["ocr_when_stopped"] = {**brief(r, ("ok", "w", "h", "ow", "oh", "capture_ms", "downscale_ms", "ocr_ms",
                                          "wall_ms", "source_used", "from_stream_requested", "from_stream_used",
                                          "stream_fallback", "stream_running")), "n_items": len(r.get("items", []))}
    r = cl.wait_change(timeout_ms=300)
    fb["wait_change_when_stopped"] = brief(r, ("ok", "changed", "error", "elapsed_ms", "stream_running"))
    rst = cl.stream("start")
    time.sleep(0.8)
    r = cl.shot(path="/tmp/skydive_peek_shots/sckbench_fb_back.jpg", fmt="jpg", from_stream=True)
    fb["shot_after_restart"] = brief(r, ("ok", "capture_ms", "save_ms", "wall_ms", "source_used",
                                         "from_stream_used", "frame_age_ms", "w", "h"))
    fb["restart"] = brief(rst, ("ok", "action", "start_ok", "running", "target_w", "target_h"))
    res["fallback"] = fb
    print(f"[fallback] stopped shot -> {fb['shot_when_stopped']}")
    print(f"[fallback] stopped wait_change -> {fb['wait_change_when_stopped']} | after restart -> {fb['shot_after_restart']}")

    # ---------------- resources
    if pid and isinstance(pid, int):
        c0 = daemon_cpu_s(pid); r0 = rss_mb(pid); time.sleep(3.0)
        c1 = daemon_cpu_s(pid); r1 = rss_mb(pid)
        res["resources"] = {"pid": pid, "rss_mb": r1, "cpu_delta_s_over_3s": None if (c0 is None or c1 is None) else round(c1 - c0, 2),
                            "cpu_pct_single_core_idle": None if (c0 is None or c1 is None) else round((c1 - c0) / 3.0 * 100.0, 2)}
    st = cl.stream()
    res["stream_final"] = brief(st, ("ok", "running", "gen", "frame_seq", "frame_w", "frame_h", "frames_total",
                                     "complete", "started", "idle", "other", "image_frames", "first_frames",
                                     "passed", "skipped", "lock_fail", "frame_age_ms", "last_callback_age_ms",
                                     "stale", "error", "restart_attempts", "last_lock_ms", "last_compute_ms"))
    res["stream_final"]["last_change"] = st.get("last_change")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, ensure_ascii=False))
    print(f"[saved] {out}")
    print(f"[stream final] {json.dumps(res['stream_final'], ensure_ascii=False)}")
    print(f"[resources] {res.get('resources')}")


if __name__ == "__main__":
    main()