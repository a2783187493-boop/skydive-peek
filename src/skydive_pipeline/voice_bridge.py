"""Voice -> streaming-pipeline bridge.

Uses the voice loop's transcription stack (Silero VAD + SenseVoice-Small from
`scratch/voice/voice_loop.py`) to feed `StreamingSession.step(instruction=transcript)` and records
the latency chain from **end of speech to action start**:

    end of speech -> VAD endpoint (hangover) -> final ASR -> step() -> selection -> exec_begin

Modes (all local / offline; no TTS or chat LLM is invoked here):
  --wav PATH       16 kHz PCM wav fed as a real-time simulated microphone (default) or --fast
  --mic            live microphone via sounddevice (needs an input device + mic permission)
  --text TEXT      skip VAD/ASR (debug / CI)

Safety: the pipeline session defaults to dry_run (selection only, simulated click). Pass
--execute to allow real actions (not used in tests). Live-screen steps are opt-in via
--source full / window; deterministic runs can use --source image:<fixture.png>.

Examples:
  skydive_voice --wav wav/wire_save_draft.wav --source image:../pipeline/results/fixtures/synthetic/mail_compose.png --mode rule
  skydive_voice --wav wav/wire_open_calc.wav --source full --mode rule --dry-run       # live screen, no real click
  skydive_voice --text "Click the Save Draft button" --source image:.../mail_compose.png
  skydive_voice --mic --once
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
import wave
from pathlib import Path

# ----------------------------------------------------------------------------- voice stack bootstrap
def _voice_dir() -> Path:
    cands = [os.environ.get("SKYDIVE_VOICE_DIR"),
             str(Path(__file__).resolve().parents[3] / "voice"),
             str(Path.home() / "claude-code" / "scratch" / "voice")]
    for c in cands:
        if c and (Path(c) / "voice_loop.py").is_file():
            return Path(c)
    raise RuntimeError("voice directory not found (set SKYDIVE_VOICE_DIR)")


VOICE_DIR: Path | None = None


def _bootstrap_voice():
    """Make voice_loop.py + the voice venv's sherpa-onnx/sounddevice importable from this venv."""
    global VOICE_DIR
    if VOICE_DIR is not None:
        return VOICE_DIR
    vdir = _voice_dir()
    for sp in sorted((vdir / ".venv" / "lib").glob("python*/site-packages")):
        if sp.is_dir() and str(sp) not in sys.path:
            sys.path.append(str(sp))
    if str(vdir) not in sys.path:
        sys.path.insert(0, str(vdir))
    VOICE_DIR = vdir
    return vdir


def _make_vad(threshold: float = 0.5, silence: float = 0.30):
    import sherpa_onnx
    import voice_loop
    cfg = sherpa_onnx.VadModelConfig(
        silero_vad=sherpa_onnx.SileroVadModelConfig(
            model=os.path.join(voice_loop.ROOT, "models", "vad", "silero_vad.onnx"),
            threshold=threshold, min_silence_duration=silence, min_speech_duration=0.20,
            window_size=voice_loop.VAD_WIN, max_speech_duration=30,
        ),
        sample_rate=voice_loop.SR, num_threads=1, provider="cpu", debug=False,
    )
    return sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)


# ----------------------------------------------------------------------------- pipeline session
def _make_session(args, cfg):
    from .session import StreamingSession
    sess = StreamingSession(
        cfg, mode=args.mode, confirm_policy=args.confirm, dry_run=not args.execute,
        telemetry_path=(cfg.out_dir / "telemetry_voice_bridge.jsonl") if args.telemetry else None,
        ax_first=True if args.ax_first else None,
        incremental=True if args.incremental else None,
    )
    return sess


def _step_kwargs(args):
    kw: dict = {"force": True}
    if args.source.startswith("image:"):
        kw["frame_path"] = args.source.split(":", 1)[1]
    else:
        kw["source"] = args.source
    return kw


def _handle_transcript(sess, args, transcript: str, *, t_speech_end: float | None,
                       t_eos_vad: float | None, t_final_asr: float | None, log=print) -> dict:
    """Run StreamingSession.step(instruction=transcript) and time speech_end -> action start."""
    transcript = (transcript or "").strip()
    marks: dict = {}

    def on_event(ev: dict):
        tp = ev.get("type")
        t = ev.get("t")
        if tp == "exec_begin" and "action_begin" not in marks:
            marks["action_begin"] = t
        if tp == "exec_done" and "exec_done" not in marks:
            marks["exec_done"] = t
        if tp == "rule_hit" and "select_done" not in marks:
            marks["select_done"] = t

    sess.on_event = on_event
    t_step_begin = time.perf_counter()
    rec = sess.step(transcript, **_step_kwargs(args))
    t_step_end = time.perf_counter()

    t_action = marks.get("action_begin")
    if t_action is None:
        # no action emitted (no element selected / confirm denied): report time to step return
        t_action = t_step_end
        action_emitted = False
    else:
        action_emitted = True

    def ms(a, b):
        return round((a - b) * 1000.0, 1) if (a is not None and b is not None) else None

    out = {
        "transcript": transcript,
        "route": rec.get("route"),
        "route_reason": rec.get("route_reason"),
        "target_text": rec.get("target_text"),
        "target_box": rec.get("target_box"),
        "click_point": rec.get("click_point"),
        "action": rec.get("action"),
        "executed": rec.get("executed"),
        "simulated": rec.get("simulated"),
        "error": rec.get("error"),
        "action_emitted": action_emitted,
        "pipeline_see_to_click_ms": rec.get("see_to_click_ms"),
        "pipeline_ocr_ms": rec.get("ocr_ms"),
        "pipeline_select_ms": rec.get("select_ms"),
        "step_to_action_ms": ms(t_action, t_step_begin),
        "step_to_return_ms": ms(t_step_end, t_step_begin),
    }
    if t_speech_end is not None:
        out.update({
            "t_speech_end_to_vad_ms": ms(t_eos_vad, t_speech_end),
            "t_vad_to_asr_ms": ms(t_final_asr, t_eos_vad),
            "t_asr_to_step_ms": ms(t_step_begin, t_final_asr),
            "speech_end_to_step_ms": ms(t_step_begin, t_speech_end),
            "speech_end_to_action_ms": ms(t_action, t_speech_end),
            "speech_end_to_action_emitted_ms": ms(t_action, t_speech_end) if action_emitted else None,
            "speech_end_to_return_ms": ms(t_step_end, t_speech_end),
        })
    if log is not None:
        e2a = out.get("speech_end_to_action_ms")
        log(f"[bridge] transcript={transcript!r} route={out['route']}/{out['route_reason']} "
            f"target={out['target_text']!r} action={out['action']} "
            f"speech_end→action={e2a}ms (step→action={out['step_to_action_ms']}ms, "
            f"pipeline see→click={out['pipeline_see_to_click_ms']}ms, simulated={out['simulated']})")
    return out


# ----------------------------------------------------------------------------- audio sources
def _wav_frames(path: str, realtime: bool):
    import numpy as np
    import voice_loop
    SR, VAD_WIN = voice_loop.SR, voice_loop.VAD_WIN
    with wave.open(path, "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError("wav must be 16-bit PCM")
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if sr != SR:
        n2 = int(round(len(a) * SR / sr))
        a = np.interp(np.linspace(0, len(a) - 1, n2), np.arange(len(a)), a).astype(np.float32)
    a = np.concatenate([np.zeros(int(0.5 * SR), dtype=np.float32), a,
                        np.zeros(int(1.2 * SR), dtype=np.float32)])

    def gen():
        nxt = time.perf_counter()
        for i in range(0, len(a) - VAD_WIN + 1, VAD_WIN):
            t = time.perf_counter()
            yield a[i:i + VAD_WIN], t
            if realtime:
                nxt += VAD_WIN / SR
                dt = nxt - time.perf_counter()
                if dt > 0:
                    time.sleep(dt)
                else:
                    nxt = time.perf_counter()
    return gen()


def _mic_frames(device=None):
    import sounddevice as sd
    import queue
    import voice_loop
    SR, VAD_WIN = voice_loop.SR, voice_loop.VAD_WIN
    dev = device
    if dev is None:
        for i, d in enumerate(sd.query_devices()):
            if d.get("max_input_channels", 0) > 0:
                dev = i
                break
    if dev is None:
        return None, None
    q: queue.Queue = queue.Queue()

    def cb(indata, frames, tinfo, status):
        q.put((indata[:, 0].copy(), time.perf_counter()))

    def gen():
        with sd.InputStream(samplerate=SR, blocksize=VAD_WIN, channels=1, dtype="float32",
                            callback=cb, device=dev):
            while True:
                yield q.get()
    return gen(), dev


# ----------------------------------------------------------------------------- VAD + ASR loop
def run_frames(frames, args, sess, asr, *, max_utterances: int | None = None, stop_after_first: bool = False,
               log=print) -> list[dict]:
    """VAD-segment `frames` ((float32[512], t_wall) pairs), decode each utterance, drive the session."""
    import numpy as np
    import voice_loop
    SR, VAD_WIN = voice_loop.SR, voice_loop.VAD_WIN
    vad = _make_vad(args.vad_threshold, args.vad_silence)
    pre_roll = collections.deque(maxlen=24)
    in_speech = False
    frame_times: list[float] = []
    results: list[dict] = []
    asr_load_ms = getattr(asr, "load_ms", None)

    for win, t_wall in frames:
        if len(win) < VAD_WIN:
            break
        vad.accept_waveform(win)
        frame_times.append(t_wall)
        cur_in = bool(vad.is_speech_detected())
        while not vad.empty():
            seg = vad.front
            samples = np.array(seg.samples, dtype=np.float32)
            start = int(seg.start)
            vad.pop()
            in_speech = False
            if len(samples) < int(0.15 * SR):
                continue
            end_frame_idx = (start + len(samples)) // VAD_WIN
            t_speech_end = frame_times[end_frame_idx] if end_frame_idx < len(frame_times) else t_wall
            t_eos = time.perf_counter()
            t_dec0 = time.perf_counter()
            transcript = asr.transcribe(samples)
            t_final = time.perf_counter()
            if log is not None:
                log(f"[bridge] VAD segment {len(samples)/SR:.2f}s -> ASR {((t_final-t_dec0)*1000):.0f}ms: {transcript!r}")
            if not transcript.strip():
                continue
            rec = _handle_transcript(sess, args, transcript, t_speech_end=t_speech_end,
                                     t_eos_vad=t_eos, t_final_asr=t_final, log=log)
            rec["asr_decode_ms"] = round((t_final - t_dec0) * 1000.0, 1)
            rec["audio_dur_s"] = round(len(samples) / SR, 2)
            results.append(rec)
            if stop_after_first or (max_utterances is not None and len(results) >= max_utterances):
                return results
            vad = _make_vad(args.vad_threshold, args.vad_silence)
            pre_roll.clear()
            frame_times.clear()
            break
        if cur_in and not in_speech:
            in_speech = True
        elif not cur_in and not in_speech:
            pre_roll.append(win)
    if asr_load_ms is not None and results:
        results[0]["asr_load_ms"] = round(asr_load_ms, 1)
    return results


def _summarize(results: list[dict]) -> dict:
    from .telemetry import summarize
    keys = ("speech_end_to_action_ms", "speech_end_to_action_emitted_ms", "speech_end_to_step_ms",
            "t_speech_end_to_vad_ms", "t_vad_to_asr_ms", "t_asr_to_step_ms", "step_to_action_ms",
            "pipeline_see_to_click_ms")
    out = {"n": len(results), "n_action": sum(1 for r in results if r.get("action_emitted"))}
    for k in keys:
        vals = [r.get(k) for r in results if r.get(k) is not None]
        if vals:
            out[k] = summarize(vals)
    out["all_simulated"] = all(bool(r.get("simulated")) or not r.get("action_emitted") for r in results)
    return out


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="skydive_voice", description="Voice -> StreamingSession bridge (VAD+ASR -> step)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--wav", help="16k PCM wav fed as simulated microphone")
    src.add_argument("--mic", action="store_true", help="live microphone (needs an input device)")
    src.add_argument("--text", help="skip VAD/ASR, send this transcript directly to the pipeline")
    p.add_argument("--source", default="full", help="full | window | image:<fixture path>")
    p.add_argument("--mode", default="rule", choices=["rule", "qwen", "cascade", "vlm"])
    p.add_argument("--confirm", default="auto_approve", choices=["auto_approve", "auto_deny"])
    p.add_argument("--dry-run", action="store_true", help="selection only; never send real input (default)")
    p.add_argument("--execute", action="store_true", help="allow real actions (off by default: dry_run)")
    p.add_argument("--incremental", action="store_true", help="enable stream wait_change/region OCR mode")
    p.add_argument("--ax-first", action="store_true", help="AX-first selection")
    p.add_argument("--fast", action="store_true", help="wav mode without realtime pacing")
    p.add_argument("--once", action="store_true", help="stop after one utterance (mic/wav)")
    p.add_argument("--max-utterances", type=int, default=0)
    p.add_argument("--vad-threshold", type=float, default=0.5)
    p.add_argument("--vad-silence", type=float, default=0.30)
    p.add_argument("--input-device", default=None)
    p.add_argument("--telemetry", action="store_true", default=True)
    p.add_argument("--no-telemetry", dest="telemetry", action="store_false")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON summary")
    args = p.parse_args(argv)
    if args.execute and args.dry_run:
        p.error("--execute and --dry-run are mutually exclusive")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    _out = sys.stderr if args.json else sys.stdout      # keep stdout clean for the JSON payload
    log = None if args.quiet else (lambda s: print(s, file=_out, flush=True))
    from .config import load_config
    cfg = load_config()
    if args.incremental:
        cfg.incremental = True
    sess = _make_session(args, cfg)
    results: list[dict] = []
    extra: dict = {"source": args.source, "mode": args.mode, "dry_run": not args.execute}

    if args.text:
        # no audio: "speech end" = now, ASR step skipped (queue = 0)
        t0 = time.perf_counter()
        rec = _handle_transcript(sess, args, args.text, t_speech_end=t0, t_eos_vad=t0, t_final_asr=t0, log=log)
        results.append(rec)
    else:
        _bootstrap_voice()
        import voice_loop
        asr = voice_loop.SenseVoiceASR()
        extra["asr_load_ms"] = round(asr.load_ms, 1)
        max_utt = args.max_utterances or None
        if args.wav:
            if not os.path.isabs(args.wav) and not os.path.exists(args.wav):
                alt = VOICE_DIR / args.wav
                if alt.exists():
                    args.wav = str(alt)
            frames = _wav_frames(args.wav, realtime=not args.fast)
            extra["realtime"] = not args.fast
            results = run_frames(frames, args, sess, asr, max_utterances=max_utt,
                                 stop_after_first=args.once, log=log)
        elif args.mic:
            dev = int(args.input_device) if args.input_device else None
            frames, dev_used = _mic_frames(dev)
            if frames is None:
                msg = "no audio input device found (PortAudio enumerated 0 input devices)"
                if log is not None:
                    log(f"[bridge] {msg}; use --wav <file> for a simulated microphone")
                extra["error"] = "no_input_device"
                if args.json:
                    print("JSON " + json.dumps({"error": "no_input_device", "results": [], **extra}, ensure_ascii=False))
                return 2
            extra["input_device"] = dev_used
            if log is not None:
                log(f"[bridge] listening on input device {dev_used}… (Ctrl-C to quit)")
            try:
                results = run_frames(frames, args, sess, asr, max_utterances=max_utt,
                                     stop_after_first=args.once, log=log)
            except KeyboardInterrupt:
                if log is not None:
                    log("[bridge] interrupted")

    summary = _summarize(results)
    payload = {"results": results, "summary": summary,
               "config": {"mode": args.mode, "source": args.source, "dry_run": not args.execute,
                          "confirm": args.confirm, "incremental": args.incremental},
               **extra}
    if log is not None and results:
        log(f"[bridge] summary: n={summary['n']} n_action={summary['n_action']} "
            f"speech_end→action p50={summary.get('speech_end_to_action_emitted_ms', {}).get('p50')}ms "
            f"(step→action p50={summary.get('step_to_action_ms', {}).get('p50')}ms, "
            f"pipeline see→click p50={summary.get('pipeline_see_to_click_ms', {}).get('p50')}ms)")
    if args.json:
        print("JSON " + json.dumps(payload, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())