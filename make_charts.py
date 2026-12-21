#!/usr/bin/env python3
"""Generate charts/architecture.svg and charts/latency.svg (no external deps)."""
import os
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'charts')
os.makedirs(OUT, exist_ok=True)
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"

def esc(s): return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
def T(x, y, s, size=12, anchor='start', weight='normal', fill='#1a1a1a'):
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" text-anchor="{anchor}" font-weight="{weight}" fill="{fill}">{esc(s)}</text>'

# ---------- architecture.svg ----------
W, H = 1020, 470
b = ['<defs><marker id="ar" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto"><path d="M0,0 L8,3 L0,6 z" fill="#555"/></marker></defs>',
     T(24, 30, 'skydive-peek architecture — macOS-native streaming GUI-agent loop', 18, weight='700'),
     T(24, 50, 'One warm perception daemon (Unix socket) + a streaming session that never asks a model for coordinates in the common case.', 12, fill='#555')]

def box(x, y, w, h, title, sub='', fill='#eef4fb', stroke='#4C78A8'):
    o = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>',
         T(x + w / 2, y + (h / 2 - 2 if sub else h / 2 + 4), title, 12.5, anchor='middle', weight='700')]
    if sub: o.append(T(x + w / 2, y + h / 2 + 13, sub, 10, anchor='middle', fill='#555'))
    return o

def arrow(x1, y1, x2, y2):
    return f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="#555" stroke-width="1.6" marker-end="url(#ar)"/>'

# top row
y0 = 84
b += box(20, y0, 150, 58, 'Screen capture', 'ScreenCaptureKit 1280×720@30fps')
b += box(215, y0, 140, 58, 'frame cache', 'latest frame · 4.3 ms shot')
b += box(400, y0, 150, 58, 'OCR + AX', 'Apple Vision · AX tree (AX-first)')
b += box(595, y0, 150, 58, 'SoM elements', '[id] role "text" + boxes')
b += box(790, y0, 210, 58, 'selector cascade', 'rule → Qwen4 text → VLM grounder')
for x1, x2 in [(170, 215), (355, 400), (550, 595), (745, 790)]:
    b.append(arrow(x1, y0 + 29, x2, y0 + 29))
# second row (below selector)
y1 = y0 + 120
b += box(790, y1, 210, 58, 'confirm gate', 'risky action → ask / deny; else auto', fill='#fdf1e7', stroke='#F58518')
b.append(arrow(895, y0 + 58, 895, y1 - 2))
b += box(790, y1 + 120, 210, 58, 'executor', 'CGEvent click 90.7 ms p50 · type · key', fill='#eaf5ea', stroke='#54A24B')
b.append(arrow(895, y1 + 58, 895, y1 + 118))
b += box(595, y1 + 120, 150, 58, 'StreamingSession', 'events: select_begin → llm_delta → exec_done', fill='#f2f2f2', stroke='#888')
b.append(arrow(790, y1 + 149, 747, y1 + 149))
b += box(400, y1 + 120, 150, 58, 'wait_change +', 'incremental OCR (region only)', fill='#f2f2f2', stroke='#888')
b.append(arrow(595, y1 + 149, 552, y1 + 149))
b.append(arrow(475, y1 + 118, 475, y0 + 60))
b += box(20, y1 + 60, 150, 70, 'voice bridge', 'Silero VAD + SenseVoice → instruction', fill='#f7eefb', stroke='#9b59b6')
b.append(arrow(170, y1 + 95, 400, y1 + 95))
b.append(arrow(325, y1 + 95, 325, y0 + 60))
b += box(215, y1 + 60, 140, 70, 'telemetry', 'JSONL events, p50 / p95 timings', fill='#f2f2f2', stroke='#888')
b.append(T(24, H - 20, 'Latency (p50): shot 4.3 ms · full OCR 245 ms · incremental region OCR 51–118 ms · CGEvent click 90.7 ms · voice→action 565 ms.', 11, fill='#555'))
open(os.path.join(OUT, 'architecture.svg'), 'w').write(
    f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="{FONT}">\n'
    f'<rect width="100%" height="100%" fill="#fff"/>\n' + '\n'.join(b) + '\n</svg>\n')

# ---------- latency.svg ----------
# rows: (label, before, after, unit, note)
ROWS = [
    ('screenshot (p50)', 35.4, 4.3, 'ms', 'SCStream frame cache'),
    ('click synthesis (p50)', 494.0, 90.7, 'ms', 'CGEvent vs osascript (462–496)'),
    ('AX-first target (live TextEdit)', 580.0, 351.0, 'ms', 'AX-first vs OCR-only'),
    ('OCR over a 10-step live session (sum)', 2169.8, 354.9, 'ms', 'incremental region OCR (−84%)'),
]
W, H = 1000, 420
b = [T(24, 28, 'Measured latencies: baseline pipeline vs skydive-peek', 18, weight='700'),
     T(24, 48, 'Same Mac, same tasks. Lower is better.', 12, fill='#555')]
lx, rx = 420, 950
maxv = 2200.0
bx0 = 420
# legend
b.append(f'<rect x="700" y="20" width="12" height="12" fill="#c8c8c8"/>' + T(716, 30, 'before', 11))
b.append(f'<rect x="780" y="20" width="12" height="12" fill="#4C78A8"/>' + T(796, 30, 'skydive-peek', 11))
yy = 76
for label, before, after, unit, note in ROWS:
    b.append(T(24, yy + 14, label, 12, weight='600'))
    b.append(T(24, yy + 30, note, 10, fill='#777'))
    wb = before / maxv * (rx - bx0); wa = after / maxv * (rx - bx0)
    b.append(f'<rect x="{bx0}" y="{yy}" width="{wb:.1f}" height="14" fill="#c8c8c8" rx="2"/>')
    b.append(T(bx0 + wb + 6, yy + 12, f'{before:.0f}', 10, fill='#666'))
    b.append(f'<rect x="{bx0}" y="{yy + 18}" width="{wa:.1f}" height="14" fill="#4C78A8" rx="2"/>')
    b.append(T(bx0 + wa + 6, yy + 30, f'{after:.0f}', 10, fill='#1a1a1a', weight='700'))
    yy += 62
b.append(T(24, yy + 14, 'voice → action (new): 565 ms from end-of-speech to executed action (Silero VAD + SenseVoice + session.step).', 11, fill='#555'))
b.append(T(24, H - 16, 'Sources: pipeline/WIRE_REPORT.md, pipeline/ACCEL_REPORT.md, perception_daemon/SCK_INTEGRATION_REPORT.md.', 10, fill='#888'))
open(os.path.join(OUT, 'latency.svg'), 'w').write(
    f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="{FONT}">\n'
    f'<rect width="100%" height="100%" fill="#fff"/>\n' + '\n'.join(b) + '\n</svg>\n')
print('written', os.listdir(OUT))
