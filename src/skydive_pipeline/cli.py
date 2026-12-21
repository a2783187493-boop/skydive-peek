"""CLI for the Skydive-style streaming pipeline MVP.

  skydive info
  skydive ocr <image.png>
  skydive pick "<instruction>" [--mode cascade|rule|qwen|vlm] [--source full|window|image:<path>] [--json]
  skydive demo "<instruction>" [--source full|window|image:<path>]
  skydive bench [--only synthetic,real,live,cache] [--modes rule,qwen,cascade]
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import native
from .config import load_config
from .som import build_elements


def _print_events_factory():
    t0 = time.perf_counter()

    def on_event(ev: dict):
        t = ev.get("t")
        if t is None:
            t = time.perf_counter() - t0
        elif ev.get("_rel"):
            pass
        rel = (time.perf_counter() - t0) * 1000.0
        rest = {k: v for k, v in ev.items() if k not in ("t", "_rel")}
        print(f"  [{rel:7.1f}ms] {ev.get('type', ''):14s} {json.dumps(rest, ensure_ascii=False, default=str)[:220]}")
    return on_event


def cmd_info(args):
    cfg = load_config()
    from .actions import Executor
    ex = Executor(cfg, dry_run=False)
    print(json.dumps({
        "native": native.native_info(),
        "native_local": native.run_native(["info"]),
        "executor": ex.capabilities(),
        "frontmost_window": native.frontmost_window(),
        "config": {"qwen_base_url": cfg.qwen_base_url, "qwen_model": cfg.qwen_model,
                   "solfan_url": cfg.solfan_url, "uivenus_url": cfg.uivenus_url,
                   "grounder_backend": cfg.grounder_backend,
                   "ax_first": cfg.ax_first, "ax_merge": cfg.ax_merge,
                   "incremental": cfg.incremental, "incremental_timeout_ms": cfg.incremental_timeout_ms,
                   "incremental_max_region_frac": cfg.incremental_max_region_frac,
                   "incremental_pad": cfg.incremental_pad,
                   "peek": native.peek_enabled()},
    }, ensure_ascii=False, indent=1))


def cmd_ax(args):
    from . import ax as axmod
    r = axmod.dump(args.pid, max_nodes=args.max, budget_s=args.budget)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return
    items = axmod.to_som_items(r.get("items", []), pid=(r.get("pid") or args.pid))
    print(f"ax ok={r.get('ok')} app={r.get('app')!r} pid={r.get('pid')} raw={len(r.get('items', []))} "
          f"-> som_items={len(items)} ms={r.get('ms')} truncated={r.get('truncated')} err={r.get('error')}")
    for it in items[: args.n]:
        print(f"  {it['role']:12s} {it['text']!r} center=({it['x'] + it['w'] / 2:.0f},{it['y'] + it['h'] / 2:.0f}) "
              f"press={it['pressable']} focused={it['focused']}")


def cmd_ocr(args):
    cfg = load_config()
    from PIL import Image
    img = Image.open(args.image)
    r = native.ocr_file(args.image, maxdim=args.maxdim, lang=args.lang)
    els = build_elements(r, logical_w=img.width, logical_h=img.height, min_conf=args.min_conf)
    if args.json:
        print(json.dumps({"ocr_ms": r.get("ms"), "n": len(els),
                          "elements": [e.__dict__ for e in els]}, ensure_ascii=False, indent=1))
    else:
        print(f"ocr_ms={r.get('ms')} items={len(r.get('items', []))} SoM={len(els)}")
        for e in els:
            print(f"  [{e.id:2d}] {e.role:8s} {e.text!r} center=({e.cx:.0f},{e.cy:.0f}) conf={e.conf:.2f}")


def _make_session(args, cfg, on_event):
    from .session import StreamingSession
    sess = StreamingSession(cfg, mode=args.mode, confirm_policy=args.confirm, on_event=on_event,
                            dry_run=bool(getattr(args, "dry_run", False)),
                            ax_first=True if getattr(args, "ax_first", False) else None,
                            ax_merge=True if getattr(args, "ax_merge", False) else None,
                            incremental=True if getattr(args, "incremental", False) else None)
    if getattr(args, "ax_pid", None):
        sess.ax_pid = args.ax_pid
    return sess


def cmd_pick(args):
    cfg = load_config()
    sess = _make_session(args, cfg, _print_events_factory() if not args.quiet else None)
    kw = {}
    if args.source.startswith("image:"):
        kw["frame_path"] = args.source.split(":", 1)[1]
    else:
        kw["source"] = args.source
    rec = sess.step(args.instruction, force=True, **kw)
    print(json.dumps(rec, ensure_ascii=False, indent=1, default=str))


def cmd_demo(args):
    cfg = load_config()
    print(f"[demo] instruction: {args.instruction!r}  mode={args.mode} source={args.source} confirm={args.confirm} "
          f"ax_first={args.ax_first} ax_merge={args.ax_merge} incremental={args.incremental}")
    sess = _make_session(args, cfg, _print_events_factory())
    kw = {}
    if args.source.startswith("image:"):
        kw["frame_path"] = args.source.split(":", 1)[1]
    else:
        kw["source"] = args.source
    rec = sess.step(args.instruction, force=True, **kw)
    print("\n[demo] step record:")
    keep = {k: rec.get(k) for k in ("route", "route_reason", "target_text", "target_ref", "target_source",
                                    "click_point", "risky", "confirmed", "executed", "simulated", "exec_detail",
                                    "ocr_ms", "ax_ms", "ax_items", "ax_elements", "ocr_skipped", "ax_fallback",
                                    "incremental", "incremental_ocr", "inc_region", "inc_region_frac",
                                    "n_elements", "wait_ms",
                                    "select_ms", "see_to_click_ms", "tokens", "action")}
    print(json.dumps(keep, ensure_ascii=False, indent=1, default=str))


def cmd_bench(args):
    cfg = load_config()
    from .bench import run_all
    only = [s.strip() for s in args.only.split(",")] if args.only else None
    modes = tuple(s.strip() for s in args.modes.split(",")) if args.modes else ("rule", "qwen", "cascade")
    run_all(cfg, only=only, modes=modes, log=lambda s: print(s, flush=True))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="skydive")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info").set_defaults(fn=cmd_info)

    p = sub.add_parser("ax")
    p.add_argument("--pid", type=int, default=0)
    p.add_argument("--max", type=int, default=800)
    p.add_argument("--budget", type=float, default=2.0)
    p.add_argument("--n", type=int, default=60)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ax)

    p = sub.add_parser("ocr")
    p.add_argument("image")
    p.add_argument("--maxdim", type=int, default=1280)
    p.add_argument("--lang", default="en-US")
    p.add_argument("--min-conf", type=float, default=0.35)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ocr)

    for name, fn in (("pick", cmd_pick), ("demo", cmd_demo)):
        p = sub.add_parser(name)
        p.add_argument("instruction")
        p.add_argument("--mode", default="cascade", choices=["rule", "qwen", "vlm", "cascade"])
        p.add_argument("--source", default="full")
        p.add_argument("--confirm", default="auto_deny", choices=["auto_deny", "auto_approve", "ask"])
        p.add_argument("--ax-first", action="store_true", help="try AX tree first (skip OCR on hit)")
        p.add_argument("--ax-merge", action="store_true", help="merge AX elements into the OCR SoM")
        p.add_argument("--ax-pid", type=int, default=0, help="explicit PID for AX dumps")
        p.add_argument("--incremental", action="store_true",
                       help="stream wait_change gate + region incremental OCR (SKYDIVE_INCREMENTAL=1)")
        p.add_argument("--dry-run", action="store_true", help="select only; never send real input")
        if name == "pick":
            p.add_argument("--json", action="store_true")
            p.add_argument("--quiet", action="store_true")
        p.set_defaults(fn=fn)

    p = sub.add_parser("bench")
    p.add_argument("--only", default="")
    p.add_argument("--modes", default="rule,qwen,cascade")
    p.set_defaults(fn=cmd_bench)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()