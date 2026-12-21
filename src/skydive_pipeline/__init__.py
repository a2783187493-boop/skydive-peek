"""Skydive-style streaming computer-use pipeline MVP (Stage 3).

Layers (replaceable independently):
  capture      frames.py / native.py   screen + window capture, dHash/pixel-diff frame gate
  perception   som.py + native OCR     Vision OCR -> numbered SoM elements (text-first, no coords from VLM)
  selection    selector.py / client.py rule matcher -> local Qwen SoM picker -> VLM grounder fallback
  action       actions.py              streaming action events, risk/confirmation gate, executor
  loop         session.py              persistent session, append-only KV-cache history, telemetry
  eval         synthetic.py / bench.py synthetic + real-window benchmarks
"""
__version__ = "0.1.0"