"""Synthetic UI screens with exact ground-truth element boxes + instruction tasks.

Why synthetic: this Mac has no Accessibility / PostEvent permission (see PIPELINE_REPORT.md), so
scripted screenshot+target pairs are the controlled accuracy benchmark. Every screen is rendered
with PIL and afterwards read by the *real* Vision OCR fast path — so SoM extraction is not faked.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_DIR = "/System/Library/Fonts/Supplemental"
FONT_REG = f"{FONT_DIR}/Arial.ttf"
FONT_BOLD = f"{FONT_DIR}/Arial Bold.ttf"

W, H = 1280, 800
BG = (244, 245, 248)
WIN = (255, 255, 255)
BAR = (228, 232, 238)
BORDER = (176, 182, 192)
TEXT = (28, 30, 36)
MUTED = (110, 116, 128)
ACCENT = (10, 132, 255)
DANGER = (255, 59, 48)
GREEN = (52, 168, 83)
ORANGE = (255, 149, 0)
PURPLE = (120, 80, 220)


@dataclass
class GT:
    text: str
    kind: str          # button | field | tab | checkbox | link | menuitem | icon
    x: float
    y: float
    w: float
    h: float
    icon: bool = False
    icon_desc: str = ""

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


@dataclass
class Screen:
    name: str
    path: str
    width: int
    height: int
    elements: list[GT] = field(default_factory=list)
    tasks: list[dict] = field(default_factory=list)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)


class Canvas:
    def __init__(self, title: str):
        self.im = Image.new("RGB", (W, H), BG)
        self.dr = ImageDraw.Draw(self.im)
        self.gts: list[GT] = []
        # window chrome
        self.dr.rounded_rectangle([24, 24, W - 24, H - 24], radius=18, fill=WIN, outline=BORDER, width=2)
        self.dr.rounded_rectangle([24, 24, W - 24, 86], radius=18, fill=BAR)
        self.dr.rectangle([24, 60, W - 24, 86], fill=BAR)
        for i, c in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
            self.dr.ellipse([48 + i * 30, 46, 68 + i * 30, 66], fill=c)
        self.dr.text((W // 2, 56), title, font=_font(24, True), fill=TEXT, anchor="mm")
        self._menubar()

    def _menubar(self) -> None:
        x = 40
        for label in ["File", "Edit", "View", "Window", "Help"]:
            f = _font(20)
            tw = int(self.dr.textlength(label, font=f))
            self.dr.text((x, 104), label, font=f, fill=TEXT)
            self.gts.append(GT(label, "menuitem", x - 4, 100, tw + 8, 26))
            x += tw + 26

    # ---- widgets ----
    def text(self, x, y, s, size=24, bold=False, color=TEXT, anchor="la"):
        self.dr.text((x, y), s, font=_font(size, bold), fill=color, anchor=anchor)

    def button(self, x, y, label, *, style="default", h=46, size=22, w=None, record=True) -> GT:
        f = _font(size, True)
        tw = int(self.dr.textlength(label, font=f))
        w = w or tw + 52
        if style == "primary":
            fill, outline, fg = ACCENT, ACCENT, (255, 255, 255)
        elif style == "danger":
            fill, outline, fg = DANGER, DANGER, (255, 255, 255)
        elif style == "ghost":
            fill, outline, fg = (238, 240, 244), BORDER, TEXT
        else:
            fill, outline, fg = (250, 250, 252), BORDER, TEXT
        self.dr.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=fill, outline=outline, width=2)
        self.dr.text((x + w // 2, y + h // 2), label, font=f, fill=fg, anchor="mm")
        gt = GT(label, "button", x, y, w, h)
        if record:
            self.gts.append(gt)
        return gt

    def field(self, x, y, label, *, w=360, h=46, size=22) -> GT:
        self.dr.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=(255, 255, 255), outline=BORDER, width=2)
        self.dr.text((x + 16, y + h // 2), label, font=_font(size), fill=MUTED, anchor="lm")
        gt = GT(label, "field", x, y, w, h)
        self.gts.append(gt)
        return gt

    def tab(self, x, y, label, *, active=False, h=44, size=22) -> GT:
        f = _font(size, active)
        tw = int(self.dr.textlength(label, font=f))
        w = tw + 44
        self.dr.rounded_rectangle([x, y, x + w, y + h], radius=8, fill=ACCENT if active else (236, 238, 243))
        self.dr.text((x + w // 2, y + h // 2), label, font=f, fill=(255, 255, 255) if active else TEXT, anchor="mm")
        gt = GT(label, "tab", x, y, w, h)
        self.gts.append(gt)
        return gt

    def checkbox(self, x, y, label, *, checked=False, size=22) -> GT:
        self.dr.rounded_rectangle([x, y, x + 26, y + 26], radius=5, fill=ACCENT if checked else (255, 255, 255),
                                  outline=ACCENT if checked else BORDER, width=2)
        f = _font(size)
        self.dr.text((x + 38, y + 13), label, font=f, fill=TEXT, anchor="lm")
        tw = int(self.dr.textlength(label, font=f))
        gt = GT(label, "checkbox", x, y - 4, 38 + tw, 34)
        self.gts.append(gt)
        return gt

    def link(self, x, y, label, *, size=22) -> GT:
        f = _font(size)
        tw = int(self.dr.textlength(label, font=f))
        self.dr.text((x, y), label, font=f, fill=ACCENT)
        self.dr.line([x, y + size + 5, x + tw, y + size + 5], fill=ACCENT, width=2)
        gt = GT(label, "link", x - 2, y - 2, tw + 4, size + 10)
        self.gts.append(gt)
        return gt

    def row(self, y, labels, *, x0=70, gap=22, styles=None, record=True):
        x = x0
        for i, lab in enumerate(labels):
            st = (styles[i] if styles else "default")
            g = self.button(x, y, lab, style=st, record=record)
            x += int(g.w) + gap

    def panel(self, x, y, w, h, *, fill=(248, 249, 251), radius=14):
        self.dr.rounded_rectangle([x, y, x + w, y + h], radius=radius, fill=fill, outline=(220, 224, 230), width=2)

    # ---- icon-only widgets (no text -> OCR cannot see them; forces VLM fallback) ----
    def icon_record(self, cx, cy, r=26) -> GT:
        self.dr.ellipse([cx - r, cy - r, cx + r, cy + r], fill=DANGER, outline=(180, 30, 25), width=3)
        self.dr.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], fill=(255, 255, 255))
        gt = GT("record", "icon", cx - r, cy - r, 2 * r, 2 * r, icon=True,
                icon_desc="red circular record button")
        self.gts.append(gt)
        return gt

    def icon_star(self, cx, cy, r=28) -> GT:
        pts = []
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            rr = r if i % 2 == 0 else r * 0.45
            pts.append((cx + rr * math.cos(ang), cy + rr * math.sin(ang)))
        self.dr.polygon(pts, fill=ORANGE, outline=(190, 110, 0))
        gt = GT("star", "icon", cx - r, cy - r, 2 * r, 2 * r, icon=True,
                icon_desc="orange star icon")
        self.gts.append(gt)
        return gt

    def icon_gear(self, cx, cy, r=28) -> GT:
        for i in range(8):
            ang = i * math.pi / 4
            x1, y1 = cx + r * 0.78 * math.cos(ang), cy + r * 0.78 * math.sin(ang)
            self.dr.ellipse([x1 - 8, y1 - 8, x1 + 8, y1 + 8], fill=PURPLE)
        self.dr.ellipse([cx - r * 0.72, cy - r * 0.72, cx + r * 0.72, cy + r * 0.72], fill=PURPLE)
        self.dr.ellipse([cx - 9, cy - 9, cx + 9, cy + 9], fill=WIN)
        gt = GT("gear", "icon", cx - r, cy - r, 2 * r, 2 * r, icon=True,
                icon_desc="purple gear icon")
        self.gts.append(gt)
        return gt

    def icon_heart(self, cx, cy, r=26) -> GT:
        self.dr.ellipse([cx - r, cy - r * 0.75, cx, cy + r * 0.25], fill=GREEN)
        self.dr.ellipse([cx, cy - r * 0.75, cx + r, cy + r * 0.25], fill=GREEN)
        self.dr.polygon([(cx - r * 0.92, cy - r * 0.05), (cx + r * 0.92, cy - r * 0.05), (cx, cy + r)], fill=GREEN)
        gt = GT("heart", "icon", cx - r, cy - r * 0.78, 2 * r, r * 1.8, icon=True,
                icon_desc="green heart icon")
        self.gts.append(gt)
        return gt


def _task(instruction: str, target: str, kind: str) -> dict:
    return {"instruction": instruction, "target": target, "kind": kind}


def make_screens(out_dir: str | Path) -> list[Screen]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    screens: list[Screen] = []

    # ------------------------------------------------------------------ 1. Mail compose
    c = Canvas("New Message")
    c.text(70, 130, "New Message", 30, True)
    c.icon_gear(1180, 150)
    c.icon_record(1100, 150)
    c.field(70, 190, "To: add recipients", w=600)
    c.field(70, 250, "Subject: Quarterly report", w=600)
    c.field(720, 190, "Search Mail", w=420)
    c.panel(70, 320, 1070, 300)
    c.text(96, 340, "Message body — type here...", 22, color=MUTED)
    c.row(650, ["Send", "Save Draft", "Attach File", "Discard", "Format"], styles=["primary", "default", "default", "danger", "ghost"])
    c.checkbox(70, 728, "Request read receipt", checked=False)
    c.link(420, 730, "Show Details")
    c.button(900, 722, "Add Cc/Bcc")
    img = c.im
    tasks = [
        _task("Click the Send button", "Send", "verbatim"),
        _task("I want to throw away this draft", "Discard", "paraphrase"),
        _task("attach a file to this message", "Attach File", "paraphrase"),
        _task("Keep it for later — save the draft", "Save Draft", "paraphrase"),
        _task("Click the Format button", "Format", "verbatim"),
        _task("let me add more recipients in copy", "Add Cc/Bcc", "paraphrase"),
        _task("Turn on the read receipt option", "Request read receipt", "paraphrase"),
        _task("Show the details", "Show Details", "paraphrase"),
        _task("Click the red circular record button", "record", "icon"),
        _task("Click the purple gear icon", "gear", "icon"),
    ]
    screens.append(_finish("mail_compose", img, c.gts, tasks, out))

    # ------------------------------------------------------------------ 2. Settings
    c = Canvas("Appearance Settings")
    c.text(70, 130, "General", 24, color=MUTED)
    c.text(520, 130, "Appearance", 30, True)
    c.icon_star(1200, 150)
    c.icon_record(1120, 150)
    for i, lab in enumerate(["General", "Appearance", "Accessibility", "Privacy & Security", "Displays", "Sound", "Notifications"]):
        g = c.button(70, 180 + i * 60, lab, style="primary" if lab == "Appearance" else "ghost", w=260)
    c.text(520, 196, "Theme", 24, True)
    c.row(240, ["Light", "Dark", "Auto"], x0=520, styles=["primary", "default", "default"])
    c.checkbox(520, 330, "Show scroll bars always", checked=True)
    c.checkbox(520, 380, "Reduce transparency")
    c.checkbox(520, 430, "Increase contrast")
    c.link(520, 490, "Advanced Options")
    c.link(800, 490, "Reset Defaults")
    c.button(520, 560, "Apply Changes", style="primary")
    c.button(720, 560, "Cancel")
    c.button(820, 560, "Delete Profile", style="danger")
    img = c.im
    tasks = [
        _task("Click the Dark button", "Dark", "verbatim"),
        _task("switch the interface to night mode", "Dark", "paraphrase"),
        _task("turn off reduce transparency", "Reduce transparency", "verbatim"),
        _task("Open the Accessibility settings", "Accessibility", "verbatim"),
        _task("keep it automatic based on time of day", "Auto", "paraphrase"),
        _task("Save these preferences", "Apply Changes", "paraphrase"),
        _task("click the Cancel button", "Cancel", "verbatim"),
        _task("erase my configuration profile", "Delete Profile", "paraphrase"),
        _task("Click the orange star icon", "star", "icon"),
        _task("Click the red circular record button", "record", "icon"),
    ]
    screens.append(_finish("settings_appearance", img, c.gts, tasks, out))

    # ------------------------------------------------------------------ 3. Finder
    c = Canvas("Documents — Finder")
    c.text(70, 130, "Documents", 30, True)
    c.icon_gear(1190, 150)
    c.icon_heart(1110, 150)
    c.field(70, 180, "Search Documents", w=420)
    c.panel(70, 250, 240, 470)
    for i, lab in enumerate(["Recents", "Applications", "Desktop", "Downloads", "Documents"]):
        c.button(84, 266 + i * 56, lab, style="primary" if lab == "Documents" else "ghost", w=212)
    c.row(250, ["New Folder", "Share", "Rename", "Delete"], x0=340, styles=["primary", "default", "default", "danger"])
    files = [
        ("Report_Q4.pdf", "2.4 MB"), ("Budget_2026.xlsx", "860 KB"), ("Meeting_Notes.txt", "12 KB"),
        ("Launch_Plan.docx", "145 KB"), ("Team_Photo.png", "5.1 MB"), ("Archive_2025.zip", "44 MB"),
    ]
    for i, (name, size) in enumerate(files):
        y = 330 + i * 56
        c.dr.rounded_rectangle([340, y, 940, y + 48], radius=8, fill=(250, 250, 252), outline=(226, 229, 234), width=1)
        c.text(360, y + 24, name, 22, anchor="lm")
        c.text(920, y + 24, size, 20, color=MUTED, anchor="rm")
    c.text(990, 330, "Quick Info", 24, True)
    c.text(990, 372, "Modified today", 20, color=MUTED)
    c.button(990, 640, "Compress", style="default")
    c.button(990, 700, "Open With", style="primary")
    img = c.im
    tasks = [
        _task("Click the New Folder button", "New Folder", "verbatim"),
        _task("Open the Downloads folder", "Downloads", "verbatim"),
        _task("share this file with someone", "Share", "paraphrase"),
        _task("rename the selected file", "Rename", "paraphrase"),
        _task("remove the selected file", "Delete", "paraphrase"),
        _task("zip the selected files", "Compress", "paraphrase"),
        _task("Click the Open With button", "Open With", "verbatim"),
        _task("go to the Applications folder", "Applications", "verbatim"),
        _task("Click the green heart icon", "heart", "icon"),
        _task("Click the purple gear icon", "gear", "icon"),
    ]
    screens.append(_finish("finder_documents", img, c.gts, tasks, out))

    # ------------------------------------------------------------------ 4. Music player
    c = Canvas("Music Library")
    c.text(70, 130, "Now Playing", 30, True)
    c.icon_star(1200, 150)
    c.icon_record(1120, 150)
    c.panel(70, 190, 420, 260)
    c.text(96, 210, "Midnight Drive", 26, True)
    c.text(96, 250, "Neon Waves", 22, color=MUTED)
    c.row(330, ["Previous", "Play", "Pause", "Next"], x0=96, gap=12, styles=["ghost", "primary", "default", "ghost"])
    c.row(392, ["Shuffle", "Repeat"], x0=96, gap=14, styles=["ghost", "ghost"])
    c.field(560, 190, "Search songs", w=420)
    c.text(560, 260, "Playlists", 24, True)
    for i, lab in enumerate(["Focus Mix", "Road Trip", "Workout 2026", "Evening Jazz", "Classical Study"]):
        c.button(560, 300 + i * 56, lab, style="ghost", w=300)
    c.button(560, 600, "Add to Library", style="primary")
    c.button(780, 600, "Download", style="default")
    c.link(560, 672, "View Lyrics")
    c.link(720, 672, "Share Track")
    img = c.im
    tasks = [
        _task("Click the Play button", "Play", "verbatim"),
        _task("stop the music for a moment", "Pause", "paraphrase"),
        _task("skip to the next track", "Next", "paraphrase"),
        _task("go back to the previous song", "Previous", "paraphrase"),
        _task("play the Road Trip playlist", "Road Trip", "verbatim"),
        _task("save this song to my library", "Add to Library", "paraphrase"),
        _task("download the track", "Download", "paraphrase"),
        _task("show the lyrics of this song", "View Lyrics", "paraphrase"),
        _task("Click the orange star icon", "star", "icon"),
        _task("Click the red circular record button", "record", "icon"),
    ]
    screens.append(_finish("music_player", img, c.gts, tasks, out))

    # ------------------------------------------------------------------ 5. Browser account page
    c = Canvas("Account — Browser")
    c.text(70, 130, "Account Settings", 30, True)
    c.icon_gear(1200, 150)
    c.icon_heart(1120, 150)
    for i, lab in enumerate(["Profile", "Billing", "Security", "Notifications"]):
        c.tab(70 + i * 190, 190, lab, active=(lab == "Security"))
    c.field(70, 270, "Display Name: Alex Chen", w=420)
    c.field(70, 330, "Email: alex@example.com", w=420)
    c.checkbox(70, 400, "Enable Two-Factor", checked=True)
    c.checkbox(70, 450, "Remember this device")
    c.link(70, 510, "Download Backup Codes")
    c.row(570, ["Change Password", "Sign Out"], x0=70, styles=["primary", "ghost"])
    c.button(70, 640, "Delete Account", style="danger")
    c.button(300, 640, "Save Profile", style="primary")
    c.button(480, 640, "Manage Subscriptions")
    c.button(730, 640, "Update Payment")
    img = c.im
    tasks = [
        _task("Click the Security tab", "Security", "verbatim"),
        _task("Open the Billing tab", "Billing", "verbatim"),
        _task("I want to change my password", "Change Password", "paraphrase"),
        _task("log me out of this account", "Sign Out", "paraphrase"),
        _task("Turn on two-factor authentication", "Enable Two-Factor", "paraphrase"),
        _task("turn off remember this device", "Remember this device", "verbatim"),
        _task("permanently close my account", "Delete Account", "paraphrase"),
        _task("save my profile changes", "Save Profile", "paraphrase"),
        _task("Click the green heart icon", "heart", "icon"),
        _task("Click the purple gear icon", "gear", "icon"),
    ]
    screens.append(_finish("browser_account", img, c.gts, tasks, out))

    # ------------------------------------------------------------------ 6. Spreadsheet
    c = Canvas("Budget 2026 — Spreadsheet")
    c.text(70, 130, "Budget 2026", 30, True)
    c.icon_star(1200, 150)
    c.icon_gear(1120, 150)
    c.row(180, ["Bold", "Italic", "Underline", "Align Left", "Wrap Text"], x0=70, gap=14, styles=["ghost", "ghost", "ghost", "ghost", "ghost"])
    c.row(240, ["Insert Row", "Delete Row", "Sort A-Z", "Filter", "Freeze Header"], x0=70, gap=14, styles=["default", "danger", "default", "default", "ghost"])
    c.field(700, 180, "Search cells", w=420)
    # tiny table (context, not GT)
    c.dr.rectangle([70, 320, 1180, 600], fill=(255, 255, 255), outline=BORDER, width=2)
    for i in range(7):
        c.dr.line([70, 320 + i * 40, 1180, 320 + i * 40], fill=(228, 231, 236), width=1)
    for cx in (330, 590, 850):
        c.dr.line([cx, 320, cx, 600], fill=(228, 231, 236), width=1)
    rows = [("Category", "Planned", "Actual", "Difference"), ("Rent", "2200", "2200", "0"),
            ("Groceries", "600", "540", "60"), ("Transport", "150", "190", "-40"),
            ("Utilities", "220", "205", "15"), ("Savings", "900", "900", "0")]
    for r, row in enumerate(rows):
        for k, val in enumerate(row):
            col_x = [84, 344, 604, 864][k]
            c.text(col_x, 320 + r * 40 + 20, val, 20, bold=(r == 0), anchor="lm")
    c.button(70, 640, "Export CSV", style="primary")
    c.button(260, 640, "Save", style="primary")
    c.button(380, 640, "Print Preview")
    c.button(590, 640, "Share Sheet")
    c.link(70, 720, "Add Chart")
    c.link(240, 720, "Insert Formula")
    img = c.im
    tasks = [
        _task("Click the Export CSV button", "Export CSV", "verbatim"),
        _task("make the selected text italic", "Italic", "paraphrase"),
        _task("alphabetize the rows from A to Z", "Sort A-Z", "paraphrase"),
        _task("make the header row stay visible while scrolling", "Freeze Header", "paraphrase"),
        _task("Click the Filter button", "Filter", "verbatim"),
        _task("print a preview of this sheet", "Print Preview", "paraphrase"),
        _task("add a new chart to the sheet", "Add Chart", "paraphrase"),
        _task("write a formula in the cell", "Insert Formula", "paraphrase"),
        _task("Click the orange star icon", "star", "icon"),
        _task("Click the purple gear icon", "gear", "icon"),
    ]
    screens.append(_finish("spreadsheet_budget", img, c.gts, tasks, out))

    return screens


def _finish(name: str, img: Image.Image, gts: list[GT], tasks: list[dict], out: Path) -> Screen:
    path = out / f"{name}.png"
    img.save(path)
    sc = Screen(name=name, path=str(path), width=img.width, height=img.height, elements=gts, tasks=tasks)
    for t in tasks:
        t["target_idx"] = next((i for i, g in enumerate(gts) if g.text == t["target"]), None)
    return sc


def in_gt(px: float, py: float, g: GT, pad: float = 2.0) -> bool:
    return (g.x - pad) <= px <= (g.x + g.w + pad) and (g.y - pad) <= py <= (g.y + g.h + pad)