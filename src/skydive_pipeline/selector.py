"""Element selection: text-first fast paths (rule matcher, local Qwen SoM picker) + VLM grounder fallback.

All selectors return a PickResult in which `element_id` is a SoM element id (1..N) or None.
The VLM grounder returns a raw point (logical pts) that is snapped to the nearest element when close.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .client import GrounderClient, QwenClient, StreamResult, parse_partial_id
from .config import Config
from .frames import Frame
from .som import Element, snap_to_element, som_text

# Stable system prompt -> lives at the KV-cache prefix for every pick in a session.
SYSTEM_PROMPT = (
    "You are the element picker of a computer-use agent. "
    "You receive a numbered list of on-screen UI elements, one per line: [id] role \"text\".\n"
    "Pick the element that best matches the instruction and reply with JSON {\"id\": <integer>} "
    "using that element's id, or 0 if no listed element matches.\n"
    "Rules: prefer interactive controls over static labels; map paraphrases and intents to the "
    "semantically closest label; if several elements share the same label, choose the most prominent one; "
    "ignore unrelated elements."
)

JSON_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "pick",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}


@dataclass
class PickResult:
    element_id: int | None = None
    route: str = "none"            # rule | qwen | vlm | none
    point: tuple[float, float] | None = None   # logical pts (raw grounder point or element center)
    raw: str = ""                  # raw model text / grounder json summary
    ttft_ms: float | None = None
    total_ms: float = 0.0
    first_id_ms: float | None = None
    usage: dict = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    reason: str = ""
    ok: bool = False               # valid element id or point produced
    grounder_raw: dict | None = None
    queue_ms: float | None = None
    cache_status: str | None = None


def _norm(s: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


_QUOTED_RE = re.compile(r'["“”\'‘’「」『』]([^"“”\'‘’「」『』]{1,80})["“”\'‘’「」『』]')

# AX roles that are real controls; used only to break ties between identical labels
# (e.g. a button "Save" and a static label "Save" in the merged AX/OCR SoM).
_INTERACTIVE_ROLE_NAMES = {
    "button", "menubutton", "popupbutton", "checkbox", "radiobutton", "menuitem", "menubaritem",
    "textfield", "searchfield", "textarea", "combobox", "link", "tab", "slider", "disclosure",
    "stepper", "colorwell",
}


def _prefer_interactive(cands: list[Element]) -> Element | None:
    """Return the single candidate, or the single interactive control among tied candidates."""
    if len(cands) == 1:
        return cands[0]
    inter = [e for e in cands if e.role in _INTERACTIVE_ROLE_NAMES]
    return inter[0] if len(inter) == 1 else None


class RuleSelector:
    """Zero-latency deterministic matcher: exact/quoted/substring label matching on the SoM text."""

    def pick(self, instruction: str, elements: list[Element]) -> PickResult | None:
        if not elements:
            return None
        t0 = time.perf_counter()
        norm_elems = [(e, _norm(e.text)) for e in elements]

        # 1) quoted phrases: strongest signal
        for q in _QUOTED_RE.findall(instruction):
            qn = _norm(q)
            if not qn:
                continue
            exact = [e for e, tn in norm_elems if tn == qn]
            if len(exact) == 1:
                return self._hit(exact[0], t0, "quoted_exact")
            if len(exact) > 1:
                e1 = _prefer_interactive(exact)
                if e1 is not None:
                    return self._hit(e1, t0, "quoted_exact_interactive")
            sub = [(e, tn) for e, tn in norm_elems if qn in tn or tn in qn]
            if sub:
                sub.sort(key=lambda p: -len(p[1]))
                if len(sub) == 1 or len(sub[0][1]) > len(sub[1][1]):
                    return self._hit(sub[0][0], t0, "quoted_substr")

        # 2) element label appears as a token-bounded substring of the instruction
        ins = _norm(instruction)
        scored: list[tuple[int, Element]] = []
        for e, tn in norm_elems:
            if len(tn) < 2 or " " not in ins and len(tn) < 2:
                continue
            idx = ins.find(tn)
            if idx < 0:
                continue
            left_ok = idx == 0 or (not ins[idx - 1].isalnum()) or (not tn[0].isalnum())
            end = idx + len(tn)
            right_ok = end == len(ins) or (not ins[end].isalnum()) or (not tn[-1].isalnum())
            if not (left_ok and right_ok):
                continue
            scored.append((len(tn), e))
        # 3) token-gap match: all words of a multi-word label appear in order in the
        #    instruction with at most 2 intervening words (e.g. "save my profile changes"
        #    -> "Save Profile", "attach a file to this message" -> "Attach File").
        #    It competes with direct substring matches by matched-label length.
        ins_words = ins.split(" ")
        gap_scored: list[tuple[int, Element]] = []
        for e, tn in norm_elems:
            words = tn.split(" ")
            if len(words) < 2:
                continue
            idxs: list[int] = []
            pos = 0
            ok = True
            for w in words:
                try:
                    j = ins_words.index(w, pos)
                except ValueError:
                    ok = False
                    break
                if idxs and j - idxs[-1] - 1 > 2:
                    ok = False
                    break
                idxs.append(j)
                pos = j + 1
            if ok:
                gap_scored.append((len(tn), e))
        cands = [(l, e, "substring") for l, e in scored] + [(l, e, "token_gap") for l, e in gap_scored]
        if not cands:
            return None
        # same element may match via both strategies -> dedupe by element id before tie check
        by_id: dict[int, tuple[int, Element, str]] = {}
        for l, e, why in cands:
            if e.id not in by_id:
                by_id[e.id] = (l, e, why)
        uniq = list(by_id.values())
        uniq.sort(key=lambda p: -p[0])
        top_len = uniq[0][0]
        top = [(e, why) for l, e, why in uniq if l == top_len]
        if len(top) == 1:
            return self._hit(top[0][0], t0, top[0][1])
        # ambiguous labels: prefer the single interactive AX control among the tied candidates
        e1 = _prefer_interactive([e for e, _ in top])
        if e1 is not None:
            return self._hit(e1, t0, "top_interactive")
        # otherwise defer to the LLM
        return None

    @staticmethod
    def _hit(e: Element, t0: float, reason: str) -> PickResult:
        return PickResult(element_id=e.id, route="rule", point=(e.cx, e.cy),
                          total_ms=(time.perf_counter() - t0) * 1000.0, reason=reason, ok=True)


class QwenPicker:
    """Text-first SoM picker: sends a compact element list to local Qwen4, gets back a JSON id."""

    def __init__(self, cfg: Config, client: QwenClient | None = None):
        self.cfg = cfg
        self.client = client or QwenClient(cfg)

    def messages_for(self, instruction: str, elements: list[Element], history: list[dict] | None) -> list[dict]:
        user = f"Screen elements:\n{som_text(elements)}\n\nInstruction: {instruction}"
        base = list(history) if history is not None else [{"role": "system", "content": SYSTEM_PROMPT}]
        return base + [{"role": "user", "content": user}]

    def pick(
        self,
        instruction: str,
        elements: list[Element],
        *,
        history: list[dict] | None = None,
        on_event: Callable[[dict], None] | None = None,
    ) -> PickResult:
        msgs = self.messages_for(instruction, elements, history)
        events: list[dict] = []
        st = time.perf_counter()
        state = {"partial": None, "begun": False}

        def emit(ev: dict):
            ev = {"t_rel": time.perf_counter() - st, **ev}
            events.append(ev)
            if on_event:
                on_event(ev)

        emit({"type": "select_begin", "route": "qwen", "n_elements": len(elements)})

        def on_delta(partial: str, chunk: str, dt_ms: float):
            pid = parse_partial_id(partial)
            if not state["begun"]:
                state["begun"] = True
                emit({"type": "llm_begin", "first_delta_ms": round(dt_ms, 1)})
            if pid != state["partial"]:
                state["partial"] = pid
                emit({"type": "llm_delta", "partial_id": pid, "t_ms": round(dt_ms, 1)})

        res: StreamResult = self.client.stream_chat(
            msgs, max_tokens=self.cfg.qwen_max_tokens, schema=JSON_SCHEMA, on_delta=on_delta
        )
        eid: int | None = None
        if res.error is None:
            txt = res.text.strip()
            try:
                eid = int(json.loads(txt)["id"])
            except Exception:
                eid = parse_partial_id(txt)
        valid = eid if (eid is not None and 1 <= eid <= len(elements)) else None
        emit({"type": "llm_ready", "element_id": valid, "raw_id": eid,
              "ttft_ms": round(res.first_token_ms, 1) if res.first_token_ms else None,
              "total_ms": round(res.total_ms, 1), "error": res.error})

        # append-only history -> next request reuses the whole prefix in the KV cache
        if history is not None and res.error is None:
            history.append(msgs[-1])
            history.append({"role": "assistant", "content": res.text or "{\"id\": 0}"})

        usage = res.usage or {}
        metrics = res.metrics or {}
        queue_ms = (metrics.get("request_latency") or {}).get("queue_to_start_ms")
        cache_status = (metrics.get("cache") or {}).get("status")
        reason = "ok" if valid else ("model_none" if eid == 0 else f"invalid_or_error:{eid}:{res.error}")
        return PickResult(
            element_id=valid, route="qwen", point=(elements[valid - 1].cx, elements[valid - 1].cy) if valid else None,
            raw=res.text, ttft_ms=res.first_token_ms, total_ms=res.total_ms,
            first_id_ms=res.first_visible_id_ms, usage=usage, events=events, reason=reason, ok=valid is not None,
            queue_ms=queue_ms, cache_status=cache_status,
        )


class VlmGrounderPicker:
    """Fallback: send the screenshot to a VLM grounder over HTTP, get a point, snap to nearest element."""

    def __init__(self, cfg: Config, backend: str | None = None, client: GrounderClient | None = None):
        self.cfg = cfg
        self.client = client or GrounderClient(cfg, backend)
        self.backend = self.client.backend

    def pick(self, frame: Frame, elements: list[Element], instruction: str,
             on_event: Callable[[dict], None] | None = None) -> PickResult:
        st = time.perf_counter()
        events: list[dict] = []

        def emit(ev: dict):
            ev = {"t_rel": time.perf_counter() - st, **ev}
            events.append(ev)
            if on_event:
                on_event(ev)

        emit({"type": "select_begin", "route": "vlm", "backend": self.backend})
        g = self.client.ground(frame.image, instruction)
        total_ms = (time.perf_counter() - st) * 1000.0
        if g.get("error") or "x" not in g:
            emit({"type": "fallback_failed", "error": g.get("error")})
            return PickResult(route="vlm", total_ms=total_ms, events=events, ok=False,
                              reason=f"grounder_error:{str(g.get('error'))[:80]}", grounder_raw=g)
        iw = float(g.get("w") or g.get("_img_w") or frame.image.width)
        ih = float(g.get("h") or g.get("_img_h") or frame.image.height)
        # grounder pixel coords in the (possibly downscaled) image -> logical points of the frame
        lx = float(g["x"]) / iw * frame.logical_w
        ly = float(g["y"]) / ih * frame.logical_h
        snapped, dist = snap_to_element(lx, ly, elements)
        if snapped is not None:
            point = (snapped.cx, snapped.cy)
            eid = snapped.id
        else:
            point = (lx, ly)
            eid = None
        emit({"type": "fallback_ready", "element_id": eid, "point": [round(point[0], 1), round(point[1], 1)],
              "raw_point": [round(lx, 1), round(ly, 1)], "snap_dist": round(dist, 1)})
        return PickResult(
            element_id=eid, route="vlm", point=point, total_ms=total_ms, events=events, ok=True,
            reason=f"grounder:{self.backend}:snap={eid is not None}:{round(dist, 1)}",
            raw=json.dumps({k: g.get(k) for k in ("x", "y", "x_norm", "y_norm", "zoomed", "lp1", "lp2", "ms") if k in g}),
            grounder_raw=g,
        )


class SelectorChain:
    """Composable selection policy: rule -> (Qwen SoM picker) -> VLM grounder fallback."""

    def __init__(self, cfg: Config, *, mode: str = "cascade", qwen: QwenPicker | None = None,
                 rule: RuleSelector | None = None, vlm: VlmGrounderPicker | None = None):
        self.cfg = cfg
        self.mode = mode            # rule | qwen | vlm | cascade
        self.rule = rule or RuleSelector()
        self.qwen = qwen or QwenPicker(cfg)
        self.vlm = vlm or VlmGrounderPicker(cfg)

    def select(
        self,
        instruction: str,
        elements: list[Element],
        frame: Frame | None = None,
        *,
        history: list[dict] | None = None,
        on_event: Callable[[dict], None] | None = None,
        allow_fallback: bool = True,
    ) -> PickResult:
        t0 = time.perf_counter()

        def emit(ev: dict):
            if on_event:
                on_event({"t": time.perf_counter() - t0, **ev})

        if self.mode == "rule":
            r = self.rule.pick(instruction, elements)
            if r:
                return r
            return PickResult(route="rule", reason="no_rule_match", total_ms=(time.perf_counter() - t0) * 1000.0)

        if self.mode == "vlm":
            if frame is None:
                return PickResult(route="vlm", reason="no_frame", ok=False)
            return self.vlm.pick(frame, elements, instruction, on_event)

        if self.mode in ("cascade", "qwen"):
            if self.mode == "cascade":
                r = self.rule.pick(instruction, elements)
                if r:
                    emit({"type": "rule_hit", "element_id": r.element_id, "reason": r.reason})
                    r.total_ms = (time.perf_counter() - t0) * 1000.0
                    return r
                emit({"type": "rule_miss"})
            q = self.qwen.pick(instruction, elements, history=history, on_event=on_event)
            if q.ok or self.mode == "qwen" or not allow_fallback or frame is None:
                q.total_ms = (time.perf_counter() - t0) * 1000.0
                return q
            emit({"type": "fallback_start", "why": q.reason})
            v = self.vlm.pick(frame, elements, instruction, on_event)
            v.total_ms = (time.perf_counter() - t0) * 1000.0
            return v

        raise ValueError(f"unknown selector mode: {self.mode}")