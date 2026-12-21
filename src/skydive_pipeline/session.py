"""Streaming agent session: persistent KV-cache history, frame-diff gating, streaming action events
(begin -> delta -> ready), confirmation gate, action exec, per-step telemetry.

Optional incremental perception (opt-in: `--incremental` / `SKYDIVE_INCREMENTAL=1` /
`StreamingSession(incremental=True)`): every live full-screen step first long-polls the perception
daemon's SCStream `wait_change(since_gen=last_gen)`; on timeout the cached SoM is reused with 0 OCR;
on change only the changed bbox `region` is OCR'd and merged into the cached SoM (regions larger than
`incremental_max_region_frac` of the screen fall back to full OCR). Any daemon error falls back to
the original capture -> FrameGate -> full OCR path.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import ax, native
from .actions import Action, ConfirmationGate, Executor, detect_open_app
from .client import GrounderClient, QwenClient
from .config import Config
from .frames import Frame, FrameGate, capture_front_window, capture_full, capture_window_by_id, load_frame
from .incremental import build_region_elements, merge_region_elements
from .selector import QwenPicker, RuleSelector, SelectorChain, SYSTEM_PROMPT, VlmGrounderPicker
from .som import Element, build_elements
from .telemetry import Telemetry

STREAM_EVENTS = ("select_begin", "rule_hit", "rule_miss", "llm_begin", "llm_delta", "llm_ready",
                 "fallback_start", "fallback_ready", "fallback_failed", "confirm", "exec_begin", "exec_done")


class StreamingSession:
    def __init__(
        self,
        cfg: Config,
        *,
        mode: str = "cascade",
        source: str = "full",              # full | window
        dry_run: bool = False,
        confirm_policy: str = "auto_deny",
        grounder_backend: str | None = None,
        telemetry_path: str | Path | None = None,
        frame_dir: str | Path | None = None,
        on_event=None,
        share_qwen: QwenClient | None = None,
        share_grounder: GrounderClient | None = None,
        ax_first: bool | None = None,
        ax_merge: bool | None = None,
        incremental: bool | None = None,
        stream=None,
    ):
        self.cfg = cfg
        self.mode = mode
        self.source = source
        # AX-first: try the Accessibility tree first (rule/Qwen on AX elements) and skip OCR when it
        # hits. AX merge: when OCR does run on a live frame, merge AX items into the SoM. Both are
        # opt-in (CLI --ax-first / --ax-merge or SKYDIVE_AX_FIRST=1 / SKYDIVE_AX_MERGE=1).
        self.ax_first = bool(cfg.ax_first if ax_first is None else ax_first)
        self.ax_merge = bool(cfg.ax_merge if ax_merge is None else ax_merge)
        self.ax_pid: int | None = None   # optional explicit PID override for AX dumps
        # Incremental perception (stream wait_change gate + region OCR), opt-in.
        self.incremental = bool(cfg.incremental if incremental is None else incremental)
        self.stream = stream
        if self.incremental and self.stream is None:
            from .incremental import PeekStreamBackend
            self.stream = PeekStreamBackend()
        self._inc_gen: int | None = None          # last stream gen whose screen is in the cache
        self._inc_elems: list[Element] = []       # cached full-screen SoM
        self._inc_ocr_only: bool = False          # cache is pure OCR -> region merge allowed
        self._inc_frame: Frame | None = None
        self._inc_logical: tuple[float, float] = (0.0, 0.0)
        self.inc_stats = {"static_skips": 0, "region_ocr": 0, "full_ocr": 0,
                          "region_fallbacks": 0, "stream_fallbacks": 0}
        self.frame_dir = Path(frame_dir or (cfg.out_dir / "frames"))
        self.frame_dir.mkdir(parents=True, exist_ok=True)
        self.on_event = on_event
        self.qwen_client = share_qwen or QwenClient(cfg)
        self.grounder_client = share_grounder or GrounderClient(cfg, grounder_backend)
        self.qwen = QwenPicker(cfg, client=self.qwen_client)
        self.vlm = VlmGrounderPicker(cfg, client=self.grounder_client)
        self.rule = RuleSelector()
        self.chain = SelectorChain(cfg, mode=mode, qwen=self.qwen, rule=self.rule, vlm=self.vlm)
        self.gate = FrameGate(cfg)
        self.executor = Executor(cfg, dry_run=dry_run)
        self.confirm_gate = ConfirmationGate(confirm_policy)
        self.telemetry = Telemetry(telemetry_path)
        # Append-only conversation history: every Qwen pick extends the same prefix -> KV cache reuse.
        self.history: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.history_tokens_est = len(SYSTEM_PROMPT) // 3
        self.last_elements: list[Element] = []
        self.last_frame: Frame | None = None
        self.last_pick = None
        self.events: list[dict] = []
        # Optional window pinning for source="window": when set, every capture grabs this exact
        # window id (immune to another app stealing focus mid-session).
        self.window_id: int | None = None

    # ------------------------------------------------------------ events
    def _emit(self, ev: dict):
        ev = {**ev, "t": time.perf_counter()}   # absolute timestamp always wins over any relative "t"
        self.events.append(ev)
        if self.on_event:
            self.on_event(ev)

    # ------------------------------------------------------------ capture
    def capture(self, source: str | None = None, frame_path: str | None = None,
                logical_size: tuple[float, float] | None = None, meta: dict | None = None) -> Frame:
        source = source or self.source
        if frame_path:
            fr = load_frame(frame_path, kind="file", meta=meta or {})
            if logical_size:
                fr.logical_w, fr.logical_h = logical_size
            return fr
        if source == "window":
            if self.window_id is not None:
                w = next((w for w in native.list_windows() if w.get("id") == self.window_id), None)
                if w is not None:
                    return capture_window_by_id(w, self.frame_dir)
            fr = capture_front_window(self.cfg, self.frame_dir)
            if fr is not None:
                return fr
        return capture_full(self.cfg, self.frame_dir)

    # ------------------------------------------------------------ AX helpers
    def _ax_context(self, fr: Frame) -> dict | None:
        """PID + coordinate mapping for an AX dump matching this live frame.
        Full-screen frames leave pid=None so the Swift helper picks the frontmost app itself
        (saves a ~125 ms `skydive_native info` spawn per step)."""
        pid = self.ax_pid
        origin = (0.0, 0.0)
        clip = (fr.logical_w, fr.logical_h)
        if fr.kind == "window":
            origin = (float(fr.meta.get("wx", 0.0)), float(fr.meta.get("wy", 0.0)))
            clip = (float(fr.meta.get("ww") or fr.logical_w), float(fr.meta.get("wh") or fr.logical_h))
            if pid is None:
                pid = fr.meta.get("pid")
                if pid is None and fr.meta.get("window_id") is not None:
                    w = next((w for w in native.list_windows() if w.get("id") == fr.meta.get("window_id")), None)
                    pid = (w or {}).get("pid")
            if not pid:
                return None
        return {"pid": int(pid) if pid else None, "origin": origin, "clip": clip}

    def _ax_dump_items(self, ctx: dict) -> tuple[list[dict], dict]:
        t0 = time.perf_counter()
        raw = ax.dump(ctx.get("pid"))
        ms = (time.perf_counter() - t0) * 1000.0
        rpid = raw.get("pid") or ctx.get("pid")
        items = ax.to_som_items(raw.get("items", []), origin=ctx["origin"], clip=ctx["clip"],
                                pid=int(rpid) if rpid else None)
        meta = {"ax_ms": round(ms, 1), "ax_items": len(items), "ax_pid": rpid,
                "ax_app": raw.get("app", ""), "ax_dump_ms": raw.get("ms"),
                "ax_truncated": bool(raw.get("truncated"))}
        if not raw.get("ok"):
            meta["ax_error"] = raw.get("error")
        return items, meta

    # ------------------------------------------------------------ incremental helpers
    @staticmethod
    def _clamp_region(wc: dict, fr: Frame | None):
        """Logical [x, y, w, h] change region from a wait_change response, clipped to the display."""
        reg = wc.get("region")
        lw = float(wc.get("logical_w") or (fr.logical_w if fr is not None else 0.0) or 0.0)
        lh = float(wc.get("logical_h") or (fr.logical_h if fr is not None else 0.0) or 0.0)
        if not reg or len(reg) != 4 or lw <= 0 or lh <= 0:
            return None, None
        x, y, w, h = (float(v) for v in reg)
        x0 = max(0.0, x)
        y0 = max(0.0, y)
        x1 = min(lw, x + w)
        y1 = min(lh, y + h)
        if x1 - x0 < 1.0 or y1 - y0 < 1.0:
            return None, None
        return (x0, y0, x1 - x0, y1 - y0), (x1 - x0) * (y1 - y0) / (lw * lh)

    def _region_cache_ok(self, fr: Frame) -> bool:
        return (bool(self._inc_elems) and self._inc_ocr_only
                and abs(self._inc_logical[0] - fr.logical_w) < 1.0
                and abs(self._inc_logical[1] - fr.logical_h) < 1.0)

    def _set_inc_cache(self, elements: list[Element], fr: Frame, gen: int | None):
        self._inc_elems = list(elements)
        self._inc_ocr_only = bool(elements) and all(e.source == "ocr" for e in elements)
        self._inc_frame = fr
        self._inc_logical = (float(fr.logical_w), float(fr.logical_h))
        if gen is not None:
            self._inc_gen = int(gen)

    # ------------------------------------------------------------ history compaction
    def _maybe_trim_history(self):
        est = sum(len(m.get("content", "")) // 3 for m in self.history)
        if est > self.cfg.history_soft_limit_tokens and len(self.history) > 5:
            # keep system + last 2 (user, assistant) pairs; KV prefix will be re-warmed on next call
            self.history = [self.history[0]] + self.history[-4:]
        self.history_tokens_est = sum(len(m.get("content", "")) // 3 for m in self.history)

    # ------------------------------------------------------------ one step
    def step(
        self,
        instruction: str,
        *,
        frame: Frame | None = None,
        frame_path: str | None = None,
        source: str | None = None,
        logical_size: tuple[float, float] | None = None,
        force: bool = False,
    ) -> dict:
        t_start = time.perf_counter()
        rec: dict = {"instruction": instruction, "skipped": False, "mode": self.mode}
        src = source or self.source
        live = frame is None and frame_path is None

        # 0) incremental pre-gate: long-poll the stream for changes since the last processed gen.
        #    inc == "static"  -> unchanged (timeout): reuse cached SoM, 0 OCR.
        #    inc == "changed" -> change event with a region hint; capture + (region) OCR below.
        #    inc is None      -> baseline / non-incremental / stream unavailable: original path.
        inc: str | None = None
        wc: dict | None = None
        inc_active = bool(self.incremental and self.stream is not None and live and src != "window")
        if inc_active:
            if self._inc_gen is not None and self._inc_elems and self._inc_frame is not None:
                wc = self.stream.wait_change(since_gen=self._inc_gen,
                                             timeout_ms=self.cfg.incremental_timeout_ms,
                                             pad=self.cfg.incremental_pad)
                if isinstance(wc, dict) and wc.get("ok"):
                    inc = "changed" if wc.get("changed") else "static"
                else:
                    rec["incremental"] = "stream_unavailable"
                    self.inc_stats["stream_fallbacks"] += 1
                    wc = None
                    self._inc_gen = None
            else:
                # baseline: snapshot the gen BEFORE capture so a change that lands during
                # capture/OCR still yields an immediate changed=true on the next step
                try:
                    st = self.stream.status()
                except Exception:
                    st = None
                if (isinstance(st, dict) and st.get("ok", False)
                        and st.get("running", True) is not False and st.get("gen") is not None):
                    self._inc_gen = int(st["gen"])
                else:
                    rec["incremental"] = "stream_unavailable"
                    self.inc_stats["stream_fallbacks"] += 1
                    self._inc_gen = None

        fr: Frame | None = None
        if inc == "static":
            # 1)+2) unchanged screen: no capture, no gate, no OCR — reuse the cached frame/SoM
            fr = self._inc_frame
            rec["capture_ms"] = 0.0
            rec["frame_kind"] = fr.kind
            rec["incremental"] = "static"
            rec["wait_ms"] = wc.get("elapsed_ms")
            rec.update({"gate_passed": False, "gate_reason": "incremental_unchanged",
                        "gate_hamming": wc.get("hamming"), "gate_ratio": None, "gate_ms": 0.0})
            self.inc_stats["static_skips"] += 1
            self._emit({"type": "wait_change", "changed": False, "gen": wc.get("gen"),
                        "ms": wc.get("elapsed_ms"), "timeout_ms": self.cfg.incremental_timeout_ms})
            self._emit({"type": "gate", "passed": False, "reason": "incremental_unchanged",
                        "ratio": None, "hamming": None, "ms": 0.0})
        else:
            # 1) capture --------------------------------------------------
            t0 = time.perf_counter()
            if frame is not None:
                fr = frame
                rec["capture_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            elif frame_path is not None:
                fr = self.capture(source=source, frame_path=frame_path, logical_size=logical_size)
                rec["capture_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            else:
                fr = None
                if inc_active and hasattr(self.stream, "capture_frame"):
                    try:
                        fr = self.stream.capture_frame(self.cfg, self.frame_dir)
                    except Exception:
                        fr = None
                if fr is not None:
                    rec["capture_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                else:
                    fr = self.capture(source=source, logical_size=logical_size)
                    rec["capture_ms"] = round(fr.capture_ms, 1)
            rec["frame_kind"] = fr.kind
            self.last_frame = fr
            self._emit({"type": "capture", "ms": rec["capture_ms"], "kind": fr.kind})

            # 2) gate: stream change event (incremental) or local frame-diff gate ------
            if inc == "changed":
                rec.update({"gate_passed": True,
                            "gate_reason": "incremental_" + str(wc.get("reason") or "changed"),
                            "gate_hamming": wc.get("hamming"), "gate_ratio": wc.get("ratio"),
                            "gate_ms": 0.0, "incremental": "changed",
                            "wait_ms": wc.get("elapsed_ms"), "inc_tiles": wc.get("tiles")})
                self._emit({"type": "wait_change", "changed": True, "gen": wc.get("gen"),
                            "ms": wc.get("elapsed_ms"), "region": wc.get("region"),
                            "bbox_logical": wc.get("bbox_logical"), "reason": wc.get("reason"),
                            "tiles": wc.get("tiles")})
                self._emit({"type": "gate", "passed": True, "reason": rec["gate_reason"],
                            "ratio": round(float(wc.get("ratio") or 0.0), 5),
                            "hamming": wc.get("hamming"), "ms": 0.0})
            else:
                g = self.gate.check(fr)
                rec.update({"gate_passed": g.passed, "gate_reason": g.reason, "gate_hamming": g.hamming,
                            "gate_ratio": round(g.ratio, 5), "gate_ms": round(g.ms, 2)})
                self._emit({"type": "gate", "passed": g.passed, "reason": g.reason, "ratio": round(g.ratio, 5),
                            "hamming": g.hamming, "ms": round(g.ms, 2)})
                if not g.passed and not force:
                    rec.update({"skipped": True, "see_to_click_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                                "route": "gate_skip"})
                    self.telemetry.record(rec)
                    return rec

        # 3) perception: open-app intent needs no perception at all; else AX-first and/or OCR
        app = detect_open_app(instruction)
        elements: list[Element] = []
        pick = None
        action = None
        ctx = self._ax_context(fr) if (live and (self.ax_first or self.ax_merge)) else None
        ax_items_cached: list[dict] | None = None
        region_hint = None
        frac: float | None = None
        if inc == "changed" and app is None:
            reg, frac = self._clamp_region(wc, fr)
            rec["inc_region"] = [round(v, 1) for v in reg] if reg else None
            rec["inc_region_frac"] = round(frac, 4) if frac is not None else None
            if reg is None or (frac is not None and frac > float(self.cfg.incremental_max_region_frac)):
                rec["inc_region_too_big"] = True
            else:
                region_hint = reg

        if app:
            rec["ocr_ms"] = 0.0
            rec["som_ms"] = 0.0
            rec["n_elements"] = 0
            rec["perception_skipped"] = "intent_open_app"
            self.last_elements = []
            self._emit({"type": "som", "n": 0, "ocr_ms": 0.0, "som_ms": 0.0, "skipped": "intent_open_app"})
            action = Action(kind="open_app", app=app)
            rec["route"] = "intent_open_app"
            rec["select_ms"] = 0.0
            self._emit({"type": "intent", "kind": "open_app", "app": app})
        elif inc == "static":
            elements = self._inc_elems
            self.last_elements = elements
            rec["ocr_skipped"] = True
            rec["ocr_ms"] = 0.0
            rec["som_ms"] = 0.0
            rec["n_elements"] = len(elements)
            rec["perception_skipped"] = "incremental_unchanged"
            rec["incremental_ocr"] = "static_reuse"
            self._emit({"type": "som", "n": len(elements), "ocr_ms": 0.0, "som_ms": 0.0,
                        "skipped": "incremental_unchanged", "via": "incremental_reuse"})
        else:
            # 3a) AX-first: dump the AX tree, try rule/Qwen on AX elements only; skip OCR on a hit
            if self.ax_first and ctx is not None:
                rec["ax_first"] = True
                ax_items_cached, ax_meta = self._ax_dump_items(ctx)
                rec.update(ax_meta)
                ax_els = build_elements({}, logical_w=fr.logical_w, logical_h=fr.logical_h,
                                        ax_items=ax_items_cached, max_n=self.cfg.som_max_elements)
                rec["ax_elements"] = len(ax_els)
                if ax_els:
                    if self.mode in ("rule", "cascade"):
                        r = self.rule.pick(instruction, ax_els)
                        if r is not None:
                            r.reason = "ax_" + (r.reason or "rule")
                            pick = r
                            self._emit({"type": "rule_hit", "element_id": r.element_id, "reason": r.reason})
                    if pick is None and self.mode in ("cascade", "qwen"):
                        q = self.qwen.pick(instruction, ax_els, history=self.history, on_event=self._emit)
                        if q.ok:
                            q.reason = "ax_" + (q.reason or "qwen")
                            pick = q
                if pick is not None and pick.ok:
                    elements = ax_els
                    self.last_elements = elements
                    rec.update({"ocr_ms": 0.0, "ocr_skipped": True, "som_ms": 0.01,
                                "n_elements": len(elements), "ocr_vision_ms": None})
                    self._emit({"type": "som", "n": len(elements), "ocr_ms": 0.0, "som_ms": 0.01, "via": "ax"})
                else:
                    pick = None
                    rec["ax_fallback"] = True

            # 3b) OCR perception path (always when AX-first is off; fallback when AX-first misses)
            if pick is None:
                used_region = False
                if region_hint is not None and self._region_cache_ok(fr):
                    # incremental region OCR: only the changed bbox, merged into the cached SoM
                    t0 = time.perf_counter()
                    try:
                        rresp = self.stream.ocr_region(region_hint, self.cfg)
                    except Exception:
                        rresp = None
                    region_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    if isinstance(rresp, dict) and rresp.get("ok") and isinstance(rresp.get("items"), list):
                        t0 = time.perf_counter()
                        reg_els = build_region_elements(rresp, region_hint, min_conf=self.cfg.ocr_min_conf,
                                                        max_n=self.cfg.som_max_elements)
                        elements = merge_region_elements(self._inc_elems, reg_els, region_hint,
                                                         logical_w=fr.logical_w, logical_h=fr.logical_h,
                                                         max_n=self.cfg.som_max_elements)
                        rec["ocr_ms"] = region_ms
                        rec["som_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                        rec["n_elements"] = len(elements)
                        rec["ocr_vision_ms"] = rresp.get("ms")
                        rec["ocr_region"] = [round(v, 1) for v in region_hint]
                        rec["inc_region_frac"] = round(frac, 4) if frac is not None else None
                        rec["inc_region_items"] = len(rresp.get("items", []))
                        rec["inc_region_kept"] = len(elements) - len(reg_els)
                        rec["incremental_ocr"] = "region"
                        used_region = True
                        self.inc_stats["region_ocr"] += 1
                        self.last_elements = elements
                        self._emit({"type": "som", "n": len(elements), "ocr_ms": rec["ocr_ms"],
                                    "som_ms": rec["som_ms"], "via": "region",
                                    "region": rec["ocr_region"], "items": rec["inc_region_items"]})
                    else:
                        rec["inc_region_failed"] = True
                        self.inc_stats["region_fallbacks"] += 1
                if not used_region:
                    t0 = time.perf_counter()
                    ocr = native.ocr_file(fr.path, maxdim=self.cfg.ocr_maxdim, lang=self.cfg.ocr_lang,
                                          fast=self.cfg.ocr_fast, minh=0.004)
                    rec["ocr_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                    t0 = time.perf_counter()
                    ax_items_merge: list[dict] = []
                    if self.ax_merge and live:
                        try:
                            if ax_items_cached is None:
                                if ctx is None:
                                    ctx = self._ax_context(fr)
                                if ctx is not None:
                                    ax_items_cached, ax_meta = self._ax_dump_items(ctx)
                                    rec.update(ax_meta)
                            ax_items_merge = ax_items_cached or []
                        except Exception as e:  # noqa: BLE001
                            rec["ax_error"] = f"{type(e).__name__}: {e}"
                    elements = build_elements(ocr, logical_w=fr.logical_w, logical_h=fr.logical_h,
                                              min_conf=self.cfg.ocr_min_conf, max_n=self.cfg.som_max_elements,
                                              ax_items=ax_items_merge or None)
                    rec["som_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                    rec["n_elements"] = len(elements)
                    rec["ocr_vision_ms"] = ocr.get("ms") if isinstance(ocr, dict) else None
                    self.last_elements = elements
                    if inc == "changed":
                        rec["incremental_ocr"] = ("full_region_too_big" if rec.get("inc_region_too_big")
                                                  else ("full_region_skipped" if region_hint is None
                                                        else "full_cache_not_ocr"))
                        rec["incremental"] = "changed_full"
                        self.inc_stats["full_ocr"] += 1
                    elif inc_active and self._inc_gen is not None:
                        rec["incremental"] = "baseline"
                        rec["incremental_ocr"] = "full"
                        self.inc_stats["full_ocr"] += 1
                    self._emit({"type": "som", "n": len(elements), "ocr_ms": rec["ocr_ms"], "som_ms": rec["som_ms"]})

        # incremental cache bookkeeping (after perception, before selection)
        if inc_active and app is None and elements:
            if inc == "static":
                pass                                # cache unchanged
            elif inc == "changed":
                self._set_inc_cache(elements, fr, wc.get("gen") if wc else None)
            else:
                self._set_inc_cache(elements, fr, self._inc_gen)   # baseline / stream fallback

        # 4) element selection (skipped if the open-app intent or the AX-first fast path resolved it)
        if app is None:
            if pick is None:
                pick = self.chain.select(instruction, elements, frame=fr, history=self.history, on_event=self._emit)
            self.last_pick = pick
            self._maybe_trim_history()
            rec["route"] = pick.route
            rec["route_reason"] = pick.reason
            rec["select_total_ms"] = round(pick.total_ms, 1)
            rec["select_ttft_ms"] = round(pick.ttft_ms, 1) if pick.ttft_ms is not None else None
            rec["select_first_id_ms"] = round(pick.first_id_ms, 1) if pick.first_id_ms is not None else None
            rec["select_ms"] = rec["select_total_ms"]
            u = pick.usage or {}
            pd = u.get("prompt_tokens_details") or {}
            rec["tokens"] = {"prompt": u.get("prompt_tokens"), "completion": u.get("completion_tokens"),
                             "cached": pd.get("cached_tokens"), "reuse_end": pd.get("reuse_end"),
                             "reasoning": (u.get("completion_tokens_details") or {}).get("reasoning_tokens")}
            rec["qwen_history_msgs"] = len(self.history)
            rec["qwen_history_tokens_est"] = self.history_tokens_est
            rec["qwen_queue_ms"] = round(pick.queue_ms, 1) if pick.queue_ms is not None else None
            rec["qwen_cache_status"] = pick.cache_status
            if pick.element_id is not None and 1 <= pick.element_id <= len(elements):
                el = elements[pick.element_id - 1]
                action = Action(kind="click", element_id=el.id, point=(el.cx, el.cy))
                rec["target_text"] = el.text
                rec["target_box"] = [round(el.x, 1), round(el.y, 1), round(el.w, 1), round(el.h, 1)]
                if el.ref:
                    rec["target_ref"] = el.ref
                rec["target_source"] = el.source
            elif pick.point is not None:
                action = Action(kind="click", point=pick.point)
                rec["target_text"] = None
                rec["target_box"] = None
            else:
                rec["error"] = "no_element_selected"
                rec["see_to_click_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
                self.telemetry.record(rec)
                return rec

        # 5) confirmation gate ---------------------------------------
        element = elements[action.element_id - 1] if (action.element_id and elements) else None
        t0 = time.perf_counter()
        decision = self.confirm_gate.confirm(action, element, instruction)
        rec["confirm_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        rec["risky"] = decision.risky
        rec["confirmed"] = decision.allowed
        rec["confirm_reason"] = decision.reason
        self._emit({"type": "confirm", "risky": decision.risky, "allowed": decision.allowed, "reason": decision.reason})
        if not decision.allowed:
            rec["executed"] = False
            rec["simulated"] = False
            rec["exec_ms"] = 0.0
            rec["see_to_click_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
            rec["action"] = action.to_dict()
            self.telemetry.record(rec)
            return rec

        # 6) execute ---------------------------------------------------
        self._emit({"type": "exec_begin", "action": action.to_dict()})
        # Fixture frames (synthetic screens / image: sources) never send real input to the live screen.
        ex = self.executor.execute(action, element, force_simulated=(fr.kind == "file"))
        self._emit({"type": "exec_done", "executed": ex.executed, "simulated": ex.simulated,
                    "ms": round(ex.ms, 2), "detail": ex.detail})
        rec.update({"executed": ex.executed, "simulated": ex.simulated, "exec_ms": round(ex.ms, 2),
                    "exec_detail": ex.detail, "action": action.to_dict(),
                    "click_point": [round(ex.point[0], 1), round(ex.point[1], 1)] if ex.point else None})
        rec["see_to_ready_ms"] = round((t_start and (time.perf_counter() - t_start)) * 1000.0 - ex.ms, 1)
        rec["see_to_click_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        rec["ts"] = time.time()
        self.telemetry.record(rec)
        return rec

    # ------------------------------------------------------------ multi-step convenience
    def run(self, instruction: str, *, max_steps: int = 3, settle_ms: int | None = None, **kw) -> list[dict]:
        settle = self.cfg.settle_ms if settle_ms is None else settle_ms
        out = []
        rec = self.step(instruction, **kw)
        out.append(rec)
        for _ in range(max_steps - 1):
            if rec.get("skipped") or rec.get("error") or rec.get("route") == "gate_skip":
                break
            if not rec.get("executed") and not rec.get("simulated"):
                break
            time.sleep(settle / 1000.0)
            rec = self.step(instruction)
            out.append(rec)
        return out