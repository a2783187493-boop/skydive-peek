# skydive-peek — a macOS-native perception & latency layer for GUI agents

![platform](https://img.shields.io/badge/platform-macOS-lightgrey) ![python](https://img.shields.io/badge/python-3.11%2B-blue) [![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A small, dependency-light macOS toolkit that makes a local GUI-agent loop feel like
OpenAI **Skydive** (streaming, sub-100 ms reactions): a resident capture->OCR perception
daemon, an AX-first + OCR fallback element finder, `wait_change` / incremental region OCR,
fast CGEvent input synthesis, and a voice-to-action bridge.

Built for an M1 Max Mac Studio (macOS 27, Apple Silicon); pure Swift + Python, no ML model
downloads required for the perception layer.

![architecture](charts/architecture.svg)

## Highlights (measured on the same machine)

![latency](charts/latency.svg)

| what | before | skydive-peek |
|---|---:|---:|
| screenshot (p50, 2560×1440 → 1280×720 jpg) | 35.4 ms | **4.3 ms** (ScreenCaptureKit warm frame cache, 8.2×) |
| full-screen OCR (p50, Apple Vision) | 263.9 ms | **244.9 ms** |
| incremental OCR over a 10-step live session | 2,169.8 ms total | **354.9 ms** (−84%; region OCR 51–118 ms per change step, 0 OCR on static screens) |
| see→click on change steps (live) | 207 ms | **59–125 ms** |
| click synthesis (p50) | 462–496 ms (osascript) | **90.7 ms** (CGEvent) |
| AX-first targeting (live TextEdit) | 580 ms, misses Chinese menu bars | **351 ms**, hits |
| voice → executed action (end of speech) | — | **565 ms** (Silero VAD + SenseVoice → session.step) |

## Components

```
native/skydive_peek.swift     resident daemon: Unix socket, NDJSON; cmds ping/info/windows/shot/ocr/ocr_file/stream/wait_change/shutdown
native/skydive_native.swift   one-shot helper: ocr / windows / info / axdump (AX tree)
native/skydive_cg.swift       minimal CoreGraphics event synthesizer: cgclick / cgtype / cgkey (spawn+attach ~60 ms)
src/skydive_pipeline/         streaming session: capture → frame-diff gate → Vision OCR → SoM element list →
                              text-first picker (rule → Qwen4 text LLM → VLM grounder) → confirm gate → executor →
                              telemetry (JSONL events, p50/p95)
  action.py / session.py / selector.py / client.py / som.py / frames.py / incremental.py / ax.py / voice_bridge.py
perception/                   Python client for the peek daemon + SCStream/sck benchmarks
tests/test_smoke.py           offline smoke tests (no network / LLM)
docs/                         detailed engineering reports (pipeline, acceleration, wire-up, SCStream integration)
```

Key ideas:

- **The common case never asks a model for coordinates.** Apple Vision OCR reads the screen
  locally; text is numbered into a SoM list (`[id] role "text"`); a local text-only LLM (or a
  rule matcher) picks an element **id**. Only icon-only targets and abstain cases fall back to
  a VLM grounder.
- **AX-first**: when the accessibility tree is available it answers in ~0 ms and is not fooled
  by OCR failures (e.g. Chinese menu bars).
- **`wait_change` + incremental region OCR**: the SCStream frame cache exposes a change event;
  `StreamingSession --incremental` re-OCRs only the changed region (diff bbox), reusing the
  cached SoM elements for the rest of the screen (static steps: 0 OCR).
- **Confirm gate**: risky actions (destructive/irreversible) require a policy decision
  (`auto_deny` / `auto_approve` / `ask`) before execution — fail-safe by default.
- **Streaming events**: `select_begin → rule_hit / llm_begin → llm_delta(partial_id) → llm_ready
  → confirm → exec_begin → exec_done`.

## Quick start

Requirements: macOS 14+ (tested on macOS 27, Apple Silicon), Xcode command-line tools (`swiftc`),
Python 3.11+.

```bash
# 1) build the native helpers
swiftc -O native/skydive_native.swift -o bin/skydive_native
swiftc -O native/skydive_cg.swift     -o bin/skydive_cg
mkdir -p perception/bin && swiftc -O native/skydive_peek.swift -o perception/bin/skydive-peek

# 2) python env
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export PYTHONPATH="$PWD/src"

# 3) check permissions + display
./bin/skydive info
```

Then:

```bash
./bin/skydive ocr screenshot.png                          # Vision OCR -> SoM element list
./bin/skydive demo "Click the Save button" --source window  # streaming step
./bin/skydive bench --only synthetic,real,live,cache      # full benchmark -> results/bench_results.json
```

Speak-to-act (needs microphone + speech models installed separately, see docs):

```bash
./bin/skydive_voice --source window      # VAD (Silero) + SenseVoice -> StreamingSession.step
```

Peek daemon directly:

```bash
perception/bin/skydive-peek serve &                       # /tmp/skydive_peek.sock
python3 perception/client.py shot --jpg --maxdim 1280     # 4.3 ms from the warm frame cache
python3 perception/sck_bench.py                           # SCStream frame-cache benchmark
```

## Permissions (TCC, macOS System Settings -> Privacy & Security)

| capability | needed for |
|---|---|
| Screen Recording | screenshots, ScreenCaptureKit stream, Apple Vision OCR |
| Accessibility | AX tree dump (`axdump`), CGEvent clicks/types (`skydive_cg`), System Events fallback |
| Microphone | `skydive_voice` (optional) |
| Input Monitoring | global hotkeys / input observation (optional) |

## Notes & limits

- The perception layer is **macOS-only** (ScreenCaptureKit, Apple Vision, Accessibility API);
  the Python session/selector code is portable.
- The text-first LLM picker in `client.py` speaks an OpenAI-compatible `/v1/chat/completions`
  endpoint (default `http://127.0.0.1:8080/v1`, configure via env `QWEN4_BASE_URL`); the VLM
  grounder speaks a tiny `/ground` HTTP endpoint (Solfan / UI-Venus servers in the original setup).
  Without them the rule selector + OCR still work.
- The ScreenCaptureKit frame cache lives in the `skydive-peek` daemon; if the stream is stopped,
  it transparently falls back to CGWindowList capture.
- Some numbers were measured on one machine (M1 Max, 32 GB) — see `docs/` for full logs and
  methodology.

## License

MIT — see `LICENSE`.

## Companion

- **[skydive-grounder](https://github.com/a2783187493-boop/skydive-grounder)** — the grounder side:
  a 2B open-weight GUI grounding recipe (UI-Venus-1.5-2B → 67.68% ScreenSpot-Pro full,
  93.95% ScreenSpot-v2 full) plus a 0.8B Solfan recipe (61.23% ScreenSpot-Pro full).
- **[skydive-lite](https://github.com/a2783187493-boop/skydive-lite)** — the umbrella repo: the full open-source stack (8 repos, architecture, status).
