"""Python client for the resident `skydive-peek` perception daemon (capture + Vision OCR).

Daemon: one warm Swift process speaking newline-delimited JSON over a Unix socket
(default /tmp/skydive_peek.sock).  This module gives:

  * PeekClient          — persistent-connection RPC client, thread-safe, auto-(re)start
  * ocr() / shot()      — high-level calls with automatic fallback to the old CLI path
                          (screencapture + skydive_native ocr) when the daemon is down/errors
  * info() / windows() / ping() / stop_daemon()

Environment:
  SKYDIVE_PEEK_SOCK        socket path        (default /tmp/skydive_peek.sock)
  SKYDIVE_PEEK_BIN         daemon binary      (default <this dir>/bin/skydive-peek)
  SKYDIVE_PEEK_LOG         daemon log file    (default /tmp/skydive_peek.log)
  SKYDIVE_PEEK_AUTOSTART   "0" to never spawn the daemon (default: spawn on demand)
  SKYDIVE_PEEK_START_WAIT  seconds to wait for a freshly spawned daemon (default 15)
  SKYDIVE_NATIVE_BIN       skydive_native CLI used by the fallback OCR path
  SCREENCAPTURE_BIN        screencapture binary (default /usr/sbin/screencapture)

Drop-in shapes (same keys as skydive_native):
  ocr() / ocr_file() -> {ok, w, h, ow, oh, ms, items:[{text,conf,x,y,w,h}], elements:[{text,conf,bbox:[x,y,w,h]}], ...}
      items    : normalized xywh (origin top-left) — multiply by logical_w/logical_h for points
      elements : pixel bbox in the captured image (ow x oh)
  shot() -> {ok, path, w, h, ow, oh, logical_w, logical_h, capture_ms, save_ms, total_ms, via}
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SOCK = "/tmp/skydive_peek.sock"
DEFAULT_BIN = HERE / "bin" / "skydive-peek"
DEFAULT_LOG = "/tmp/skydive_peek.log"
_NATIVE_CANDIDATES = (
    HERE / "bin" / "skydive_native",
    HERE.parent / "bin" / "skydive_native",
    HERE.parent / "native" / "skydive_native",
)


class PeekError(RuntimeError):
    pass


def _env_true(name: str, default: bool = True) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() not in ("0", "false", "off", "no", "")


def native_binary() -> str | None:
    for c in (os.environ.get("SKYDIVE_NATIVE_BIN"), *map(str, _NATIVE_CANDIDATES)):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return None


# =====================================================================================
# PeekClient
# =====================================================================================
class PeekClient:
    def __init__(self, sock_path: str | None = None, bin_path: str | None = None,
                 log_path: str | None = None, timeout: float = 20.0,
                 autostart: bool | None = None, start_wait: float | None = None):
        self.sock_path = sock_path or os.environ.get("SKYDIVE_PEEK_SOCK") or DEFAULT_SOCK
        self.bin_path = bin_path or os.environ.get("SKYDIVE_PEEK_BIN") or str(DEFAULT_BIN)
        self.log_path = log_path or os.environ.get("SKYDIVE_PEEK_LOG") or DEFAULT_LOG
        self.timeout = float(timeout)
        self.autostart = _env_true("SKYDIVE_PEEK_AUTOSTART", True) if autostart is None else bool(autostart)
        self.start_wait = float(os.environ.get("SKYDIVE_PEEK_START_WAIT", "15") if start_wait is None else start_wait)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._rbuf = b""
        self.stats = {"requests": 0, "errors": 0, "connects": 0, "spawns": 0}

    # ---------------------------------------------------------------- low level
    def _close_locked(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._rbuf = b""

    def _probe(self, timeout: float = 0.3) -> str:
        """'down' (nothing listening) | 'busy' (listening, slow to answer e.g. warming) | 'up'."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            try:
                s.connect(self.sock_path)
            except OSError:
                return "down"
            try:
                s.sendall(b'{"cmd":"ping"}\n')
                data = s.recv(4096)
            except socket.timeout:
                return "busy"
            except OSError:
                return "down"
            if not data:
                return "down"
            try:
                return "up" if json.loads(data.split(b"\n", 1)[0]).get("ok") else "busy"
            except ValueError:
                return "busy"
        finally:
            try:
                s.close()
            except OSError:
                pass

    def _spawn_locked(self) -> bool:
        binp = Path(self.bin_path)
        if not binp.is_file() or not os.access(binp, os.X_OK):
            return False
        env = os.environ.copy()
        env["SKYDIVE_PEEK_SOCK"] = self.sock_path
        env["SKYDIVE_PEEK_LOG"] = self.log_path
        try:
            logf = open(self.log_path, "ab")
        except OSError:
            logf = subprocess.DEVNULL
        try:
            subprocess.Popen([str(binp), "serve", "--sock", self.sock_path, "--log", self.log_path],
                             stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                             start_new_session=True, close_fds=True, env=env)
            self.stats["spawns"] += 1
        except OSError:
            return False
        finally:
            if logf is not subprocess.DEVNULL:
                try:
                    logf.close()
                except OSError:
                    pass
        return True

    def ensure_daemon(self, wait: float | None = None) -> bool:
        """True if a daemon is reachable (spawns one when autostart is on)."""
        st = self._probe()
        if st in ("up", "busy"):
            return True
        if not self.autostart:
            return False
        with self._lock:
            if self._probe() in ("up", "busy"):
                return True
            if not self._spawn_locked():
                return False
            deadline = time.time() + (self.start_wait if wait is None else wait)
            while time.time() < deadline:
                if self._probe() in ("up", "busy"):
                    return True
                time.sleep(0.05)
            return self._probe() in ("up", "busy")

    def _connect_locked(self, connect_timeout: float = 3.0) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(connect_timeout)
        try:
            s.connect(self.sock_path)
        except OSError:
            s.close()
            raise
        self._sock = s
        self._rbuf = b""
        self.stats["connects"] += 1
        return s

    def _readline_locked(self, s: socket.socket, deadline: float) -> bytes:
        while b"\n" not in self._rbuf:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise socket.timeout("timed out")
            s.settimeout(max(0.05, remaining))
            chunk = s.recv(65536)
            if not chunk:
                raise OSError("daemon closed connection")
            self._rbuf += chunk
        line, self._rbuf = self._rbuf.split(b"\n", 1)
        return line

    def _open_fresh_locked(self, ensure: bool, deadline: float) -> socket.socket:
        if ensure:
            st = self._probe()
            if st == "down":
                if not self.autostart:
                    raise PeekError("daemon not running")
                if not self._spawn_locked():
                    raise PeekError("daemon not running (spawn failed)")
                # wait until the socket is bound (it may still be warming up; the request
                # below then waits for the warm-up to finish inside the request timeout)
                dl = min(deadline, time.time() + self.start_wait)
                while time.time() < dl and self._probe() == "down":
                    time.sleep(0.05)
        return self._connect_locked(min(3.0, max(0.2, deadline - time.time())))

    def request(self, payload: dict, timeout: float | None = None, ensure: bool = True) -> dict:
        """Send one JSON request, return the response dict with `wall_ms` (client-measured round trip)."""
        req = dict(payload)
        if "cmd" not in req:
            raise ValueError("payload needs 'cmd'")
        line = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        tmo = self.timeout if timeout is None else float(timeout)
        deadline = time.time() + tmo
        with self._lock:
            t0 = time.perf_counter()
            try:
                s = self._sock
                reused = s is not None
                if s is None:
                    s = self._open_fresh_locked(ensure, deadline)
                try:
                    s.settimeout(max(0.05, min(5.0, deadline - time.time())))
                    s.sendall(line)
                except OSError:
                    if not reused:
                        raise
                    # stale persistent connection (daemon restarted): reconnect once, resend
                    self._close_locked()
                    s = self._open_fresh_locked(ensure, deadline)
                    s.settimeout(max(0.05, min(5.0, deadline - time.time())))
                    s.sendall(line)
                raw = self._readline_locked(s, deadline)
                resp = json.loads(raw.decode("utf-8"))
                resp["wall_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
                self.stats["requests"] += 1
                return resp
            except (OSError, ValueError, PeekError, socket.timeout) as exc:
                self._close_locked()
                self.stats["errors"] += 1
                raise PeekError(f"{type(exc).__name__}: {exc}") from exc

    # ---------------------------------------------------------------- high-level
    def ping(self, timeout: float = 2.0) -> dict:
        return self.request({"cmd": "ping"}, timeout=timeout, ensure=False)

    def info(self) -> dict:
        return self.request({"cmd": "info"})

    def windows(self) -> list[dict]:
        r = self.request({"cmd": "windows"})
        return r.get("windows", []) if r.get("ok") else []

    def ocr(self, *, region=None, window=None, lang: str | None = None, maxdim: int = 1280,
            fast: bool = False, minh: float | None = None, source: str = "auto",
            correction: bool | None = None, from_stream: bool = False,
            timeout: float | None = None) -> dict:
        req: dict = {"cmd": "ocr", "maxdim": int(maxdim), "fast": bool(fast), "source": source}
        if region is not None:
            req["region"] = [float(v) for v in region]
        if window is not None:
            req["window"] = int(window)
        if lang is not None:
            req["lang"] = lang
        if minh is not None:
            req["minh"] = float(minh)
        if correction is not None:
            req["correction"] = bool(correction)
        if from_stream:
            req["from_stream"] = True
        return self.request(req, timeout=timeout)

    def ocr_file(self, path: str | Path, *, maxdim: int = 1280, lang: str | None = None,
                 fast: bool = False, minh: float | None = None,
                 correction: bool | None = None, timeout: float | None = None) -> dict:
        pp = Path(path)
        sp = str(pp.resolve()) if pp.exists() else str(path)   # daemon may have a different cwd
        req: dict = {"cmd": "ocr_file", "path": sp, "maxdim": int(maxdim), "fast": bool(fast)}
        if lang is not None:
            req["lang"] = lang
        if minh is not None:
            req["minh"] = float(minh)
        if correction is not None:
            req["correction"] = bool(correction)
        return self.request(req, timeout=timeout)

    def shot(self, *, path: str | Path | None = None, fmt: str = "png", quality: float | None = None,
             region=None, window=None, source: str = "auto", maxdim: int = 0,
             from_stream: bool = False, timeout: float | None = None) -> dict:
        req: dict = {"cmd": "shot", "fmt": fmt, "source": source, "maxdim": int(maxdim or 0)}
        if path is not None:
            req["path"] = str(path)
        if quality is not None:
            req["quality"] = float(quality)
        if region is not None:
            req["region"] = [float(v) for v in region]
        if window is not None:
            req["window"] = int(window)
        if from_stream:
            req["from_stream"] = True
        return self.request(req, timeout=timeout)

    def wait_change(self, *, timeout_ms: int = 2000, since_gen: int | None = None,
                    region=None, pad: float | None = None, timeout: float | None = None) -> dict:
        """Long-poll until the screen changes (relative to since_gen, or the current baseline).

        Returns {ok, changed, timed_out, gen, reason, tiles, bbox_px, bbox_logical, region, ...}.
        ok=false + error=stream_unavailable/stream_stopped means the stream is down (caller falls back).
        """
        req: dict = {"cmd": "wait_change", "timeout_ms": int(timeout_ms)}
        if since_gen is not None:
            req["since_gen"] = int(since_gen)
        if region is not None:
            req["region"] = [float(v) for v in region]
        if pad is not None:
            req["pad"] = float(pad)
        if timeout is None:
            timeout = max(5.0, timeout_ms / 1000.0 + 5.0)
        return self.request(req, timeout=timeout)

    def stream(self, action: str | None = None, timeout: float | None = None) -> dict:
        """SCStream cache status, or control with action='start'|'stop'|'restart'."""
        req: dict = {"cmd": "stream"}
        if action:
            req["action"] = action
        if timeout is None and action in ("start", "stop", "restart"):
            timeout = 15.0
        return self.request(req, timeout=timeout)

    def shutdown(self, timeout: float = 3.0) -> dict:
        with self._lock:
            self._close_locked()
        return self.request({"cmd": "shutdown"}, timeout=timeout, ensure=False)


# =====================================================================================
# CLI fallback path (the old behaviour): screencapture + skydive_native ocr
# =====================================================================================
def _cli_ocr_file(path: str | Path, *, maxdim: int = 1280, lang: str | None = None,
                  fast: bool = False, minh: float | None = None, timeout: float = 60.0) -> dict:
    binary = native_binary()
    if binary is None:
        return {"ok": False, "error": "skydive_native binary not found", "items": []}
    args = [binary, "ocr", str(path), "--maxdim", str(maxdim)]
    if lang:
        args += ["--lang", lang]
    if fast:
        args.append("--fast")
    if minh is not None:
        args += ["--minh", str(minh)]
    t0 = time.perf_counter()
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"skydive_native timeout after {timeout}s", "items": [], "wall_ms": None}
    wall = round((time.perf_counter() - t0) * 1000.0, 1)
    out = (p.stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except json.JSONDecodeError:
        data = {"ok": False, "error": f"bad json from skydive_native: {out[:160]} {p.stderr[:160]}"}
    if isinstance(data, dict):
        data.setdefault("wall_ms", wall)
    return data if isinstance(data, dict) else {"ok": False, "items": [], "wall_ms": wall}


def _cli_screencapture(out_path: str | Path, *, fmt: str = "png", region=None, window=None) -> float:
    sc = os.environ.get("SCREENCAPTURE_BIN") or "/usr/sbin/screencapture"
    args = [sc, "-x", "-t", "jpg" if fmt in ("jpg", "jpeg") else "png"]
    if window is not None:
        args += ["-o", "-l", str(int(window))]
    elif region is not None:
        x, y, w, h = (int(round(float(v))) for v in region)
        args += ["-R", f"{x},{y},{w},{h}"]
    args.append(str(out_path))
    t0 = time.perf_counter()
    subprocess.run(args, check=True, timeout=20)
    return round((time.perf_counter() - t0) * 1000.0, 1)


# =====================================================================================
# Module-level default client + drop-in ocr() / shot() with fallback
# =====================================================================================
_default_lock = threading.Lock()
_default_client: PeekClient | None = None


def default_client() -> PeekClient:
    global _default_client
    with _default_lock:
        if _default_client is None:
            _default_client = PeekClient()
        return _default_client


def reset_default_client():
    global _default_client
    with _default_lock:
        if _default_client is not None:
            _default_client._close_locked()
        _default_client = None


def _logical_size():
    """(logical_w, logical_h) of the main display via the daemon, else the skydive_native CLI."""
    try:
        inf = default_client().info()
        if inf.get("ok") and inf.get("width"):
            return float(inf["width"]), float(inf["height"])
    except Exception:
        pass
    try:
        b = native_binary()
        if b:
            p = subprocess.run([b, "info"], capture_output=True, text=True, timeout=10)
            d = json.loads(p.stdout or "{}")
            if d.get("width"):
                return float(d["width"]), float(d["height"])
    except Exception:
        pass
    return None


def ocr(*, region=None, window=None, lang: str | None = None, maxdim: int = 1280, fast: bool = False,
        minh: float | None = None, source: str = "auto", correction: bool | None = None,
        path: str | Path | None = None, client: PeekClient | None = None, fallback: bool = True,
        autostart: bool | None = None) -> dict:
    """Capture+OCR (or OCR an image file when `path` is given) via the daemon.

    Falls back to the old CLI path (screencapture + skydive_native ocr) on any daemon
    failure.  The returned dict always carries `via` = "peek" | "cli" and `wall_ms`.
    """
    c = client or default_client()
    t0 = time.perf_counter()
    reason = None
    try:
        if autostart is False and c.autostart:
            c = PeekClient(sock_path=c.sock_path, bin_path=c.bin_path, log_path=c.log_path, autostart=False)
        if path is not None:
            r = c.ocr_file(path, maxdim=maxdim, lang=lang, fast=fast, minh=minh, correction=correction)
        else:
            r = c.ocr(region=region, window=window, lang=lang, maxdim=maxdim, fast=fast, minh=minh,
                      source=source, correction=correction)
        if r.get("ok"):
            r["via"] = "peek"
            return r
        reason = f"daemon_error: {r.get('error')}"
    except Exception as exc:  # noqa: BLE001 - fallback must never mask the CLI path
        reason = f"daemon_unavailable: {type(exc).__name__}: {exc}"
    if not fallback:
        return {"ok": False, "error": reason, "items": [], "elements": [], "via": "none",
                "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
    # ---- CLI fallback (old behaviour)
    tmp = None
    try:
        target = path
        cap_ms = None
        if target is None:
            fd, tmp = tempfile.mkstemp(prefix="skydive_peek_fb_", suffix=".png")
            os.close(fd)
            cap_ms = _cli_screencapture(tmp, fmt="png", region=region, window=window)
            target = tmp
        r = _cli_ocr_file(target, maxdim=maxdim, lang=lang, fast=fast, minh=minh)
        r["via"] = "cli"
        r["fallback_reason"] = reason
        if cap_ms is not None:
            r["fallback_capture_ms"] = cap_ms
            r["wall_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            if r.get("ok") and window is None and region is None:
                ls = _logical_size()
                if ls:
                    r["logical_w"], r["logical_h"] = ls
            elif r.get("ok") and region is not None:
                r["logical_w"], r["logical_h"] = float(region[2]), float(region[3])
        return r
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"fallback_failed: {type(exc).__name__}: {exc}", "items": [],
                "via": "cli", "fallback_reason": reason,
                "wall_ms": round((time.perf_counter() - t0) * 1000.0, 1)}
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def shot(*, path: str | Path | None = None, fmt: str = "png", quality: float | None = None,
         region=None, window=None, source: str = "auto", maxdim: int = 0,
         client: PeekClient | None = None, fallback: bool = True, autostart: bool | None = None) -> dict:
    """Capture (full screen | region | window) and save to `path` via the daemon.

    Fallback: screencapture CLI.  Returns {ok, path, via, capture_ms, logical_w, logical_h, ...}.
    """
    c = client or default_client()
    t0 = time.perf_counter()
    reason = None
    try:
        if autostart is False and c.autostart:
            c = PeekClient(sock_path=c.sock_path, bin_path=c.bin_path, log_path=c.log_path, autostart=False)
        r = c.shot(path=path, fmt=fmt, quality=quality, region=region, window=window, source=source, maxdim=maxdim)
        if r.get("ok"):
            r["via"] = "peek"
            return r
        reason = f"daemon_error: {r.get('error')}"
    except Exception as exc:  # noqa: BLE001
        reason = f"daemon_unavailable: {type(exc).__name__}: {exc}"
    if not fallback:
        return {"ok": False, "error": reason, "via": "none"}
    # ---- screencapture fallback
    ext = "jpg" if fmt in ("jpg", "jpeg") else "png"
    out = str(path) if path else str(Path(tempfile.gettempdir()) / f"skydive_peek_fb_{int(time.time() * 1000)}.{ext}")
    try:
        cap_ms = _cli_screencapture(out, fmt=fmt, region=region, window=window)
        from PIL import Image  # only needed by the fallback path
        with Image.open(out) as im:
            iw, ih = im.size
        res = {"ok": True, "path": out, "fmt": ext, "w": iw, "h": ih, "ow": iw, "oh": ih,
               "capture_ms": cap_ms, "via": "cli", "fallback_reason": reason}
        if region is not None:
            res["logical_w"], res["logical_h"] = float(region[2]), float(region[3])
        else:
            ls = _logical_size()
            if ls:
                res["logical_w"], res["logical_h"] = ls
        return res
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"fallback_failed: {type(exc).__name__}: {exc}", "via": "cli",
                "fallback_reason": reason}


def info() -> dict:
    try:
        return default_client().info()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def ping() -> bool:
    try:
        return bool(default_client().ping().get("ok"))
    except Exception:  # noqa: BLE001
        return False


def stop_daemon() -> bool:
    try:
        r = default_client().shutdown()
        return bool(r.get("ok"))
    except Exception:  # noqa: BLE001
        return False


# =====================================================================================
# tiny CLI: python client.py ping|info|ocr [--region ...] [--lang ..] | shot ... | stop
# =====================================================================================
def _main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]

    def opt(name: str, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    if cmd == "ping":
        print(json.dumps({"ok": ping(), "sock": default_client().sock_path}))
        return 0
    if cmd == "info":
        print(json.dumps(info(), ensure_ascii=False, indent=1))
        return 0
    if cmd == "stop":
        print(json.dumps({"ok": stop_daemon()}))
        return 0
    if cmd == "windows":
        try:
            print(json.dumps(default_client().windows(), ensure_ascii=False)[:2000])
            return 0
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 1
    if cmd in ("ocr", "shot"):
        reg = opt("--region")
        region = [float(v) for v in reg.split(",")] if reg else None
        win = opt("--window")
        kw = dict(region=region, window=int(win) if win else None, lang=opt("--lang"),
                  maxdim=int(opt("--maxdim", 1280)),
                  source=opt("--source", "auto"), fallback=False)
        if cmd == "ocr":
            if "--fast" in rest:
                kw["fast"] = True
            r = ocr(**kw)
            if "--json" in rest:
                print(json.dumps(r, ensure_ascii=False, indent=1))
            else:
                print(f"ok={r.get('ok')} via={r.get('via')} wall_ms={r.get('wall_ms')} "
                      f"capture_ms={r.get('capture_ms')} downscale_ms={r.get('downscale_ms')} "
                      f"ocr_ms={r.get('ocr_ms')} total_ms={r.get('total_ms')} items={len(r.get('items', []))} "
                      f"elements={len(r.get('elements', []))} err={r.get('error')}")
                for el in r.get("elements", [])[:40]:
                    print(f"  {el['text']!r} conf={el['conf']:.2f} bbox={el['bbox']}")
        else:
            kw["maxdim"] = int(opt("--maxdim", 0) or 0)
            r = shot(path=opt("--path"), fmt=opt("--fmt", "png"), quality=None,
                     region=kw["region"], window=kw["window"], source=kw["source"], fallback=False)
            print(json.dumps(r, ensure_ascii=False))
        return 0 if r.get("ok") else 1
    print(f"unknown command {cmd!r}; use ping|info|windows|ocr|shot|stop")
    return 2


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))