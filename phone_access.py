"""Wireless ADB to this phone (Termux, no root).

Pair once with ./setup-phone-access.sh. The connect port in ADB_PORT changes
after a reboot or Wi-Fi change; commands then say to run setup again.
"""
import os
import pathlib
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

import config

NOT_PAIRED = (
    "This phone is not connected over wireless debugging. The port changes after a reboot or a Wi-Fi change. "
    "Re-run ./setup-phone-access.sh (pair with the code, then connect). "
    "Settings, Developer options, Wireless debugging."
)
NO_ADB = "adb is not installed. In Termux run: pkg install android-tools && ./setup-phone-access.sh"
SECURE_NOTE = (
    "If the picture is black, that app blocks screenshots (FLAG_SECURE). "
    "On-screen text from phone read usually still works."
)
SCROLL_PAUSE = 0.35
OPEN_PAUSE = 0.8
_PKG = re.compile(r"^[A-Za-z][\w]*(\.[A-Za-z][\w]*)+$")


class PhoneError(RuntimeError):
    pass


def _host():
    return (config.env("ADB_HOST", "127.0.0.1") or "127.0.0.1").strip()


def serial():
    port = (config.env("ADB_PORT") or "").strip()
    if not port:
        raise PhoneError(NOT_PAIRED)
    return f"{_host()}:{port}"


def _adb(args, timeout=25, binary=False):
    exe = shutil.which("adb")
    if not exe:
        raise PhoneError(NO_ADB)
    try:
        proc = subprocess.run([exe, *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise PhoneError(f"adb timed out: {' '.join(args[:6])}") from e
    if binary:
        return proc.returncode, proc.stdout or b"", proc.stderr or b""
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    return proc.returncode, out, err


def _online(text, wanted):
    port = wanted.rsplit(":", 1)[-1]
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        if parts[0] == wanted or parts[0].endswith(":" + port):
            return True
    return False


def ensure():
    """Connect localhost if needed. Raises PhoneError when pairing has gone stale."""
    wanted = serial()
    _, out, _ = _adb(["devices"])
    if _online(out, wanted):
        return wanted
    _adb(["connect", wanted])
    _, out, _ = _adb(["devices"])
    if not _online(out, wanted):
        raise PhoneError(NOT_PAIRED)
    return wanted


def _shell(dev, *args):
    code, out, err = _adb(["-s", dev, "shell", *args])
    if code != 0:
        raise PhoneError((err or out or "adb shell failed").strip()[:400])
    return out


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


def list_packages(dev):
    text = _shell(dev, "pm", "list", "packages")
    pkgs = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            pkgs.append(line.split(":", 1)[1].strip())
    return pkgs


def match_package(query, pkgs):
    """Return (package or None, ties)."""
    q = (query or "").strip()
    if not q:
        return None, []
    if _PKG.match(q):
        return q, []
    nq = _norm(q)
    words = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 2]
    scored = []
    for pkg in pkgs:
        tail = pkg.split(".")[-1]
        nt, full = _norm(tail), _norm(pkg)
        score = 0
        if nq and (nq == nt or nq == full):
            score = 100
        elif nq and (nq in nt or nt in nq):
            score = 70
        elif nq and nq in full:
            score = 50
        elif words:
            hit = sum(1 for w in words if w in tail.lower() or w in pkg.lower())
            if hit:
                score = 20 + hit * 15
        if score:
            scored.append((score, pkg))
    if not scored:
        return None, []
    best = max(s for s, _ in scored)
    if best < 40:
        return None, []
    top = [pkg for s, pkg in scored if s == best]
    if len(top) > 1:
        return None, top
    return top[0], []


def open_app(name):
    dev = ensure()
    pkgs = list_packages(dev)
    pkg, ties = match_package(name, pkgs)
    if ties:
        raise PhoneError("Several apps match. Be more specific: " + ", ".join(ties[:6]))
    if not pkg:
        raise PhoneError(f"No installed app matches {name}.")
    _shell(dev, "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")
    if OPEN_PAUSE:
        time.sleep(OPEN_PAUSE)
    return {"ok": True, "package": pkg, "say": f"Opened {pkg}."}


def ui_lines(xml_text):
    """Readable on-screen strings in document order."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise PhoneError(f"Could not read the UI dump ({e}).") from e
    lines = []
    for node in root.iter("node"):
        for attr in ("text", "content-desc"):
            text = " ".join((node.get(attr) or "").split())
            if text and (not lines or lines[-1] != text):
                lines.append(text)
    return lines


def _bounds_center(bounds):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    if not m:
        return None
    x1, y1, x2, y2 = (int(n) for n in m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def dump_xml(dev=None):
    dev = dev or ensure()
    remote = "/sdcard/lumi-ui.xml"
    _shell(dev, "uiautomator", "dump", remote)
    return _shell(dev, "cat", remote)


def screen_size(dev):
    text = _shell(dev, "wm", "size")
    found = re.findall(r"(\d+)x(\d+)", text or "")
    if not found:
        return 1080, 2640
    w, h = found[-1]
    return int(w), int(h)


def swipe(direction="up", dev=None):
    dev = dev or ensure()
    w, h = screen_size(dev)
    x = str(w // 2)
    direction = (direction or "up").lower()
    if direction in ("down", "up-content"):
        y1, y2 = int(h * 0.30), int(h * 0.75)
    else:
        y1, y2 = int(h * 0.75), int(h * 0.30)
    _shell(dev, "input", "swipe", x, str(y1), x, str(y2), "300")
    return {"ok": True, "say": f"Scrolled {direction}."}


def tap_text(label, dev=None):
    dev = dev or ensure()
    root = ET.fromstring(dump_xml(dev))
    want = " ".join(str(label or "").lower().split())
    if not want:
        raise PhoneError("Say which text to tap.")
    for node in root.iter("node"):
        blob = " ".join(((node.get("text") or "") + " " + (node.get("content-desc") or "")).lower().split())
        if want in blob:
            center = _bounds_center(node.get("bounds"))
            if not center:
                continue
            _shell(dev, "input", "tap", str(center[0]), str(center[1]))
            return {"ok": True, "x": center[0], "y": center[1], "say": f"Tapped {label}."}
    raise PhoneError(f"I don't see \"{label}\" on the screen.")


def read_screen(target="", scrolls=3):
    """Open an app if named, then collect on-screen text, scrolling between dumps."""
    opened = open_app(target) if (target or "").strip() else None
    dev = serial()
    try:
        n = int(scrolls if scrolls is not None else 3)
    except (TypeError, ValueError):
        n = 3
    n = max(0, min(n, 8))
    lines = []

    def absorb(xml):
        for line in ui_lines(xml):
            if line not in lines:
                lines.append(line)

    absorb(dump_xml(dev))
    for _ in range(n):
        swipe("up", dev)
        if SCROLL_PAUSE:
            time.sleep(SCROLL_PAUSE)
        absorb(dump_xml(dev))
    text = "\n".join(lines)[:6000]
    return {"ok": True, "package": (opened or {}).get("package"), "lines": lines, "text": text,
            "say": f"Read {len(lines)} lines from the screen."}


def screenshot(path=None):
    dev = ensure()
    dest = pathlib.Path(os.path.expanduser(path or str(config.OUTPUT_DIR / "screen.png")))
    if not dest.is_absolute():
        dest = config.OUTPUT_DIR / dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    code, data, err = _adb(["-s", dev, "exec-out", "screencap", "-p"], binary=True)
    if code != 0 or not data.startswith(b"\x89PNG"):
        raise PhoneError((err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)).strip()[:240]
                         or "Screenshot failed. " + SECURE_NOTE)
    dest.write_bytes(data)
    return {"ok": True, "path": str(dest), "say": f"Saved a screenshot to {dest}.", "note": SECURE_NOTE}


def _shared(remote):
    raw = remote
    for prefix in ("/sdcard/", "/storage/emulated/0/"):
        if raw.startswith(prefix):
            rel = raw[len(prefix):]
            for root in (pathlib.Path.home() / "storage" / "shared", pathlib.Path("/sdcard"),
                         pathlib.Path("/storage/emulated/0")):
                cand = root / rel
                if cand.is_file():
                    return cand
    return None


def pull(remote, local=None):
    dev = ensure()
    remote = str(remote or "").strip()
    if not remote or any(c in remote for c in "\n;&|`$<>"):
        raise PhoneError("Refusing that path.")
    dest = pathlib.Path(os.path.expanduser(local or pathlib.Path(remote).name))
    if not dest.is_absolute():
        dest = config.OUTPUT_DIR / dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    shared = _shared(remote)
    if shared:
        shutil.copy2(shared, dest)
        return {"ok": True, "path": str(dest), "via": "storage", "say": f"Copied {remote}."}
    code, out, err = _adb(["-s", dev, "pull", remote, str(dest)])
    if code != 0:
        raise PhoneError((err or out or "adb pull failed").strip()[:300])
    return {"ok": True, "path": str(dest), "via": "adb", "say": f"Pulled {remote}."}


def apps(query=""):
    dev = ensure()
    pkgs = list_packages(dev)
    if (query or "").strip():
        nq = _norm(query)
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        pkgs = [p for p in pkgs if (nq and nq in _norm(p)) or any(w in p.lower() for w in words)]
    shown = pkgs[:80]
    return {"ok": True, "packages": shown, "count": len(pkgs), "say": f"Found {len(pkgs)} apps."}


def status():
    if not shutil.which("adb"):
        return {"ok": False, "error": NO_ADB, "say": NO_ADB}
    try:
        dev = ensure()
    except PhoneError as e:
        return {"ok": False, "error": str(e), "say": str(e)}
    return {"ok": True, "serial": dev, "say": f"Phone connected at {dev}."}


def dispatch(args):
    action = (args.get("action") or "status").strip().lower()
    try:
        if action == "status":
            return status()
        if action == "open":
            return open_app(args.get("target") or args.get("query") or "")
        if action == "apps":
            return apps(args.get("query") or args.get("target") or "")
        if action == "screenshot":
            return screenshot(args.get("path") or None)
        if action == "read":
            return read_screen(args.get("target") or "", args.get("scrolls"))
        if action in ("scroll", "swipe"):
            return swipe(args.get("target") or "up")
        if action == "tap":
            return tap_text(args.get("target") or args.get("query") or "")
        if action == "pull":
            return pull(args.get("target") or "", args.get("path") or None)
        return {"ok": False, "error": f"Unknown phone action {action}.", "say": f"Unknown phone action {action}."}
    except PhoneError as e:
        return {"ok": False, "error": str(e), "say": str(e)}
