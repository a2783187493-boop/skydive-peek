"""Action model, risk classification + confirmation gate, executor (CGEvent fast path -> osascript -> simulated).

Executor backends for click/type/key (in order):
  1. `bin/skydive_cg`  — tiny CoreGraphics event helper (~60-80 ms/call incl. process spawn; logical pts)
  2. `osascript` System Events — fallback when the CG helper is missing or fails
  3. simulated — dry_run, SKYDIVE_SIMULATE=1, fixture frames (`force_simulated`), or no permission at all
`open_app` is always real (`open -a` + AppleScript activate). Environment:
  SKYDIVE_SIMULATE=1       force simulated click/type/key (never touches the real screen)
  SKYDIVE_EXEC_BACKEND=auto|cg|osascript|simulated
Capabilities are probed with our own helper binary (never via the peek daemon: TCC trust is per-process).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import native
from .config import CG_BIN, Config
from .native import osascript
from .som import Element


@dataclass
class Action:
    kind: str                         # click | type | key | open_app | wait
    element_id: int | None = None
    text: str | None = None
    point: tuple[float, float] | None = None   # logical points
    app: str | None = None
    key: str | None = None
    risky: bool = False
    risk_reason: str = ""

    def to_dict(self) -> dict:
        return {"kind": self.kind, "element_id": self.element_id, "text": self.text,
                "point": [round(self.point[0], 1), round(self.point[1], 1)] if self.point else None,
                "app": self.app, "key": self.key, "risky": self.risky, "risk_reason": self.risk_reason}


# ------------------------------------------------------------------ open-app intent
APP_ALIASES: dict[str, str] = {
    "calculator": "Calculator", "计算器": "Calculator",
    "textedit": "TextEdit", "文本编辑": "TextEdit", "文本编辑.app": "TextEdit",
    "notes": "Notes", "备忘录": "Notes",
    "finder": "Finder", "访达": "Finder",
    "terminal": "Terminal", "终端": "Terminal",
    "system settings": "System Settings", "settings": "System Settings", "系统设置": "System Settings", "设置": "System Settings",
    "safari": "Safari", "chrome": "Google Chrome", "google chrome": "Google Chrome", "浏览器": "Google Chrome",
    "mail": "Mail", "邮件": "Mail", "calendar": "Calendar", "日历": "Calendar",
    "music": "Music", "音乐": "Music", "preview": "Preview", "预览": "Preview",
    "activity monitor": "Activity Monitor", "活动监视器": "Activity Monitor",
    "app store": "App Store", "freeform": "Freeform", "无边记": "Freeform",
    "wechat": "WeChat", "微信": "WeChat", "dingtalk": "DingTalk", "钉钉": "DingTalk",
}
_INSTALLED: list[str] | None = None


def installed_apps() -> list[str]:
    global _INSTALLED
    if _INSTALLED is None:
        names: set[str] = set()
        for d in ("/System/Applications", "/Applications", "/System/Applications/Utilities",
                  str(Path.home() / "Applications")):
            p = Path(d)
            if p.is_dir():
                for app in p.glob("*.app"):
                    names.add(app.stem)
        _INSTALLED = sorted(names)
    return _INSTALLED


_OPEN_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:open|launch|start|run)\s+(?:the\s+|app\s+)?|(?:打开|启动|开启)\s*(?:应用\s+|程序\s+)?)"
    r"(.+?)\s*(?:app|application|应用|程序)?\s*[.!！。]?\s*$", re.I)


def detect_open_app(instruction: str) -> str | None:
    m = _OPEN_RE.match(instruction.strip())
    if not m:
        return None
    cand = m.group(1).strip().strip('"\'“”「」')
    low = cand.lower()
    if low in APP_ALIASES:
        return APP_ALIASES[low]
    for app in installed_apps():
        if app.lower() == low:
            return app
    return None


# ------------------------------------------------------------------ risk gate
_RISKY_PATTERNS = [
    r"\bdelete\b", r"\bremove\b", r"\berase\b", r"\breset\b", r"\buninstall\b", r"\bsign out\b",
    r"\blog out\b", r"\bsubmit\b", r"\bsend\b", r"\bpay\b", r"\bpurchase\b", r"\bbuy\b",
    r"\bconfirm\b", r"\bclose\b", r"\bquit\b", r"\btrash\b", r"\bformat\b", r"\bshutdown\b",
    r"\brestart\b", r"\bdiscard\b",
    r"删除", r"清空", r"移除", r"重置", r"卸载", r"退出", r"发送", r"支付", r"购买", r"确认", r"关闭", r"格式化", r"丢弃",
]
_RISKY_RE = re.compile("|".join(_RISKY_PATTERNS), re.I)
_RISKY_KEYS = {"cmd+q", "cmd+w", "cmd+delete", "cmd+backspace", "shift+delete", "alt+cmd+escape"}


def classify_risk(action: Action, element: Element | None) -> tuple[bool, str]:
    if action.kind == "click" and element is not None:
        m = _RISKY_RE.search(element.text or "")
        if m:
            return True, f"click target '{element.text[:40]}' matches risky term '{m.group(0)}'"
    if action.kind == "type" and element is not None and re.search(r"password|passwd|密码|口令", element.text or "", re.I):
        return True, "typing into a password field"
    if action.kind == "key" and (action.key or "").lower() in _RISKY_KEYS:
        return True, f"risky key shortcut {action.key}"
    return False, ""


@dataclass
class GateDecision:
    allowed: bool
    risky: bool
    reason: str
    policy: str
    ms: float = 0.0


class ConfirmationGate:
    """Confirmation gate for risky actions. Non-interactive policies fail safe (deny)."""

    def __init__(self, policy: str = "auto_deny"):
        self.policy = policy  # auto_approve | auto_deny | ask
        self.log: list[dict] = []

    def confirm(self, action: Action, element: Element | None, instruction: str = "") -> GateDecision:
        t0 = time.perf_counter()
        risky, why = classify_risk(action, element)
        action.risky, action.risk_reason = risky, why
        if not risky:
            return GateDecision(True, False, "not risky", self.policy, (time.perf_counter() - t0) * 1000.0)
        if self.policy == "auto_approve":
            d = GateDecision(True, True, f"auto-approved: {why}", self.policy)
        elif self.policy == "ask":
            import sys
            if sys.stdin.isatty():
                ans = input(f"[confirm] risky action: {why}. {action.to_dict()} — allow? [y/N] ")
                d = GateDecision(ans.strip().lower() in ("y", "yes"), True, why, self.policy)
            else:
                d = GateDecision(False, True, f"denied (non-interactive): {why}", self.policy)
        else:
            d = GateDecision(False, True, f"denied: {why}", self.policy)
        d.ms = (time.perf_counter() - t0) * 1000.0
        self.log.append({"instruction": instruction, "why": why, "allowed": d.allowed})
        return d


# ------------------------------------------------------------------ executor
@dataclass
class ExecResult:
    executed: bool
    simulated: bool
    ms: float
    detail: str
    point: tuple[float, float] | None = None


_OSA_KEYCODES = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
    "left": 123, "arrowleft": 123, "right": 124, "arrowright": 124, "down": 125, "arrowdown": 125,
    "up": 126, "arrowup": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121, "forwarddelete": 117,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101,
    "f10": 109, "f11": 103, "f12": 111,
}
_OSA_MODS = {"cmd": "command down", "command": "command down", "shift": "shift down",
             "alt": "option down", "option": "option down", "opt": "option down",
             "ctrl": "control down", "control": "control down"}


def applescript_key(spec: str) -> str | None:
    """Translate a key combo spec ("cmd+q", "enter", "cmd+shift+z") to an AppleScript System Events line."""
    parts = [p for p in (spec or "").lower().split("+") if p]
    if not parts:
        return None
    mods: list[str] = []
    key = ""
    for p in parts:
        if not key and p in _OSA_MODS:
            mods.append(_OSA_MODS[p])
        else:
            key = p
    if not key:
        return None
    using = f" using {{{', '.join(mods)}}}" if mods else ""
    if key in _OSA_KEYCODES:
        return f'tell application "System Events" to key code {_OSA_KEYCODES[key]}{using}'
    if len(key) == 1:
        esc = key.replace("\\", "\\\\").replace('"', '\\"')
        return f'tell application "System Events" to keystroke "{esc}"{using}'
    return None


class Executor:
    def __init__(self, cfg: Config, dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        info = native.native_info()
        self.screen_capture = bool(info.get("screen_capture", False))
        self._local_info_cache: dict | None = None
        self._osascript_ax: bool | None = None
        self.simulate_forced = os.environ.get("SKYDIVE_SIMULATE", "").strip().lower() in ("1", "on", "true", "yes")
        self.backend = os.environ.get("SKYDIVE_EXEC_BACKEND", "auto").strip().lower() or "auto"
        self.cg_bin = Path(CG_BIN)

    def local_info(self) -> dict:
        """Probe capabilities with our own helper binary (TCC trust is per-process; the peek daemon
        reports its own, different, trust state, so never route this through it)."""
        if self._local_info_cache is None:
            try:
                r = native.run_native(["info"])
                self._local_info_cache = r if isinstance(r, dict) else {}
            except Exception:
                self._local_info_cache = {}
        return self._local_info_cache

    @property
    def ax_trusted(self) -> bool:
        return bool(self.local_info().get("ax_trusted", False))

    @property
    def post_event(self) -> bool:
        return bool(self.local_info().get("post_event", False))

    def cg_bin_ok(self) -> bool:
        """CG helper binary present (cheap check, no capability probe)."""
        return self.cg_bin.is_file() and os.access(self.cg_bin, os.X_OK)

    def cg_available(self) -> bool:
        """CG helper usable: binary present and PostEvent permission granted (probed via helper info)."""
        return self.cg_bin_ok() and self.post_event

    def _cg(self, args: list[str], timeout: float = 5.0) -> dict:
        # NB: no local_info() probe here — the helper itself checks CGPreflightPostEventAccess() and
        # returns {"ok":false,"error":"post_event_not_granted"} in ~40 ms, saving the ~115 ms probe on
        # the first real action of a session.
        if not self.cg_bin_ok():
            return {"ok": False, "error": "cg_unavailable"}
        try:
            p = subprocess.run([str(self.cg_bin), *args], capture_output=True, text=True, timeout=timeout)
            out = (p.stdout or "").strip()
            if out:
                try:
                    return json.loads(out)
                except json.JSONDecodeError:
                    pass
            return {"ok": False, "error": f"rc={p.returncode} {(p.stderr or out)[:120]}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def osascript_ax_ok(self) -> bool:
        """True only if System Events UI scripting works (needs Accessibility permission).
        NB: querying process *names* succeeds without it, so probe a UI-scripting call instead."""
        if self._osascript_ax is None:
            rc, out, err = osascript('tell application "System Events" to get count of windows of (first process whose frontmost is true)')
            self._osascript_ax = rc == 0 and "assistive" not in (err or "").lower() and "辅助" not in (err or "")
        return self._osascript_ax

    def capabilities(self) -> dict:
        cg = self.cg_available()
        osa = self.osascript_ax_ok()
        if self.dry_run or self.simulate_forced:
            backend = "simulated"
        elif self.backend == "cg":
            backend = "cg" if cg else "simulated"
        elif self.backend == "osascript":
            backend = "osascript" if osa else "simulated"
        elif self.backend == "simulated":
            backend = "simulated"
        else:
            backend = "cg" if cg else ("osascript" if osa else "simulated")
        return {"screen_capture": self.screen_capture, "ax_trusted": self.ax_trusted,
                "post_event": self.post_event, "osascript_ax": osa, "cg_helper": cg,
                "simulate_forced": self.simulate_forced, "backend": backend,
                "real_click": backend in ("cg", "osascript")}

    def execute(self, action: Action, element: Element | None = None, *,
                force_simulated: bool = False) -> ExecResult:
        t0 = time.perf_counter()

        def done(executed: bool, simulated: bool, detail: str, point=None) -> ExecResult:
            return ExecResult(executed, simulated, (time.perf_counter() - t0) * 1000.0, detail, point)

        if action.kind == "open_app":
            app = action.app or ""
            if self.dry_run:
                return done(False, True, f"dry-run: open -a {app!r}")
            try:
                subprocess.run(["open", "-a", app], check=True, timeout=10, capture_output=True)
                # optional explicit activation (LaunchServices usually activates already)
                osascript(f'tell application "{app}" to activate')
                return done(True, False, f"open -a {app!r}")
            except Exception as e:
                return done(False, False, f"open failed: {e}")

        point = action.point or ((element.cx, element.cy) if element is not None else None)
        simulated = self.dry_run or self.simulate_forced or self.backend == "simulated" or force_simulated
        why_sim = ("dry_run" if self.dry_run else
                   "SKYDIVE_SIMULATE" if self.simulate_forced else
                   "fixture frame_path (real input disabled)" if force_simulated else
                   "backend=simulated")
        use_cg = (not simulated) and self.backend in ("auto", "cg") and self.cg_bin_ok()
        use_osa = (not simulated) and self.backend in ("auto", "osascript")

        if action.kind == "click":
            if point is None:
                return done(False, False, "no point")
            cg_err = osa_err = None
            if use_cg:
                r = self._cg(["cgclick", f"{point[0]:.1f}", f"{point[1]:.1f}"])
                if r.get("ok"):
                    return done(True, False, f"cgevent click ({point[0]:.0f},{point[1]:.0f}) cg_ms={r.get('ms')}", point)
                cg_err = str(r.get("error", "cg_click_failed"))[:80]
            if use_osa and self.osascript_ax_ok():
                rc, out, err = osascript(f'tell application "System Events" to click at {{{point[0]}, {point[1]}}}')
                if rc == 0:
                    return done(True, False, f"osascript click ({point[0]:.0f},{point[1]:.0f})", point)
                osa_err = (err or f"rc={rc}")[:80]
            if simulated:
                return done(False, True, f"{why_sim}: click at ({point[0]:.0f},{point[1]:.0f})", point)
            return done(False, True, f"simulated (cg={cg_err or 'off'}, osascript={osa_err or 'off'}): "
                                      f"click at ({point[0]:.0f},{point[1]:.0f})", point)

        if action.kind == "type":
            txt = action.text or ""
            cg_err = osa_err = None
            if use_cg:
                r = self._cg(["cgtype", txt])
                if r.get("ok"):
                    return done(True, False, f"cgevent type {len(txt)} chars cg_ms={r.get('ms')}", point)
                cg_err = str(r.get("error", "cg_type_failed"))[:80]
            if use_osa and self.osascript_ax_ok():
                esc = txt.replace("\\", "\\\\").replace('"', '\\"')
                rc, out, err = osascript(f'tell application "System Events" to keystroke "{esc}"')
                if rc == 0:
                    return done(True, False, "osascript keystroke", point)
                osa_err = (err or f"rc={rc}")[:80]
            if simulated:
                return done(False, True, f"{why_sim}: type {txt!r}", point)
            return done(False, True, f"simulated (cg={cg_err or 'off'}, osascript={osa_err or 'off'}): type {txt!r}", point)

        if action.kind == "key":
            spec = (action.key or "").strip()
            cg_err = osa_err = None
            if use_cg:
                r = self._cg(["cgkey", spec])
                if r.get("ok"):
                    return done(True, False, f"cgevent key {spec} keycode={r.get('keycode')} cg_ms={r.get('ms')}", point)
                cg_err = str(r.get("error", "cg_key_failed"))[:80]
            if use_osa and self.osascript_ax_ok():
                line = applescript_key(spec)
                if line:
                    rc, out, err = osascript(line)
                    if rc == 0:
                        return done(True, False, f"osascript key {spec}", point)
                    osa_err = (err or f"rc={rc}")[:80]
            if simulated:
                return done(False, True, f"{why_sim}: key {spec}", point)
            return done(False, True, f"simulated (cg={cg_err or 'off'}, osascript={osa_err or 'off'}): key {spec}", point)

        return done(False, False, f"unknown action kind {action.kind}")