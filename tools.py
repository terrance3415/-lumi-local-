"""Local agent tools + JSON schemas."""
import datetime
import html
import ipaddress
import json
import os
import pathlib
import re
import shlex
import shutil
import socket
import subprocess
import time
import urllib.parse
import uuid
from html.parser import HTMLParser

import requests

import config
import memory
import smarthome as home
from styles import STYLES

ALLOWED_ROOTS = [config.HOME, pathlib.Path("/sdcard/Download").resolve()]
DENY_PARTS = {".env", ".ssh", ".gnupg", "lumi.db", "vault.enc", "auth.json", "auth.tmp"}
# Lumi may never read or alter the owner's authentication file (enrolled fingerprints, PIN hash).
PROTECTED_CMD = re.compile(r"auth\.(json|tmp)\b|LUMI_AUTH_FILE", re.I)
PENDING = {}  # id -> command awaiting user confirmation
UA = {"User-Agent": "Mozilla/5.0 (Android 13; Mobile) LumiLocal/1.0"}

# Only genuinely risky actions pause for a yes/no: deleting/wiping, overwriting, or sending data off the phone.
RISKY = re.compile(
    r"(\brm\b|\brmdir\b|\bshred\b|\bdd\b|\bmkfs|\btruncate\b|\bsudo\b|\bsu\b|\breboot\b|\bshutdown\b|\bpkill\b|"
    r"\bkillall\b|\bpkg\s+(uninstall|remove|autoclean)|\bapt(-get)?\s+(remove|purge)|\bpip3?\s+uninstall|"
    r"git\s+(reset\s+--hard|clean|push|checkout\s+--)|\|\s*(ba)?sh\b|termux-(sms-send|telephony-call|share)|"
    r"\b(scp|sftp|rsync|ssh|nc|ncat|ftp|mail|sendmail)\b|"
    r"\bcurl\b[^|;&]*(\s-X\s*(POST|PUT|DELETE|PATCH)|\s-d\b|\s--data|\s-F\b|\s--form|\s-T\b|--upload-file)|"
    r"\bwget\b[^|;&]*--post|\.env\b|\.ssh\b|\bcrontab\s+-r)")


def _existing_file(p):
    p = pathlib.Path(os.path.expanduser(p))
    p = p if p.is_absolute() else config.HOME / p
    return p.is_file() and p.stat().st_size > 0


def _overwrites(cmd):
    """True if the command would clobber an existing non-empty file (redirect, mv, cp)."""
    for m in re.finditer(r"(?<![>&\d])>\s*([^\s|;&>]+)", cmd):
        if not m.group(1).startswith("/dev/") and _existing_file(m.group(1)):
            return True
    try:
        tok = shlex.split(cmd)
    except ValueError:
        return False
    if len(tok) >= 3 and tok[0] in ("mv", "cp") and not {"-n", "--no-clobber"} & set(tok):
        return _existing_file(tok[-1])
    return False


def needs_confirm(cmd):
    return bool(RISKY.search(cmd)) or _overwrites(cmd)


def _j(**kw):
    return json.dumps(kw, ensure_ascii=False)


def safe_path(p):
    p = pathlib.Path(os.path.expanduser(str(p)))
    if not p.is_absolute():
        p = config.HOME / p
    rp = p.resolve()
    if not any(rp == a or a in rp.parents for a in ALLOWED_ROOTS):
        raise PermissionError("path must be inside ~/ or /sdcard/Download")
    if DENY_PARTS & set(rp.parts):
        raise PermissionError("that path is protected")
    return rp


# ---------------- shell ----------------
def _exec(cmd):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30, cwd=config.HOME)
        return _j(exit_code=r.returncode, stdout=r.stdout[-4000:], stderr=r.stderr[-1500:])
    except subprocess.TimeoutExpired:
        return _j(error="timed out after 30s")


def run_shell(args, ctx):
    cmd = (args.get("command") or "").strip()
    if not cmd:
        return _j(error="missing command")
    if PROTECTED_CMD.search(cmd):
        return _j(error="Lumi cannot read or change the owner's authentication data.")
    if needs_confirm(cmd):
        if ctx.get("background"):
            return _j(error="risky command refused in background task (no one to confirm)")
        pid = uuid.uuid4().hex[:8]
        PENDING[pid] = cmd
        ctx["pending"] = {"id": pid, "command": cmd}
        return _j(status="needs_user_confirmation", note="Tell the user to tap Allow in the UI.")
    return _exec(cmd)


def run_confirmed(pid, approve):
    cmd = PENDING.pop(pid, None)
    if cmd is None:
        return {"error": "unknown or expired confirmation"}
    if not approve:
        return {"command": cmd, "output": "Cancelled."}
    return {"command": cmd, "output": _exec(cmd)}


# ---------------- files ----------------
def read_file(args, ctx):
    p = safe_path(args["path"])
    if not p.is_file():
        return _j(error="not a file")
    return _j(path=str(p), content=p.read_text(errors="replace")[:12000])


def write_file(args, ctx):
    p = safe_path(args["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if args.get("append") else "w"
    backup = None
    if mode == "w" and p.is_file() and p.stat().st_size > 0:
        # Overwrites are made reversible with a timestamped backup, so no confirmation is needed.
        backup = p.with_name(f"{p.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(p, backup)
    with p.open(mode) as f:
        f.write(args.get("content", ""))
    if args.get("executable"):
        p.chmod(0o755)
    return _j(written=str(p), bytes=p.stat().st_size, backup=str(backup) if backup else None)


def list_dir(args, ctx):
    p = safe_path(args.get("path") or "~")
    return _j(path=str(p), entries=sorted(x.name + ("/" if x.is_dir() else "") for x in p.iterdir())[:200])


# ---------------- web ----------------
def web_search(args, ctx):
    q = args["query"]
    r = requests.post("https://html.duckduckgo.com/html/", data={"q": q}, headers=UA, timeout=15)
    out = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?'
                         r'class="result__snippet"[^>]*>(.*?)</a>', r.text, re.S):
        url = m.group(1)
        if "uddg=" in url:
            url = urllib.parse.unquote(url.split("uddg=")[1].split("&")[0])
        strip = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s)).strip()
        out.append({"title": strip(m.group(2)), "url": url, "snippet": strip(m.group(3))})
        if len(out) >= 6:
            break
    return _j(results=out)


class _Text(HTMLParser):
    SKIP = {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "form"}

    def __init__(self):
        super().__init__()
        self.buf, self.skip, self.title, self._t = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "title":
            self._t = True
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr", "div"):
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "title":
            self._t = False

    def handle_data(self, d):
        if self._t:
            self.title += d
        elif not self.skip and d.strip():
            self.buf.append(d.strip() + " ")


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms, self.cur, self.label_for, self._lbl = [], None, {}, None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.cur = {"action": a.get("action", ""), "method": (a.get("method") or "get").lower(), "fields": []}
            self.forms.append(self.cur)
        elif tag in ("input", "select", "textarea") and self.cur is not None:
            if a.get("type") != "hidden":
                self.cur["fields"].append({"tag": tag, "name": a.get("name"), "type": a.get("type", "text"),
                                           "placeholder": a.get("placeholder"), "required": "required" in a})

    def handle_endtag(self, tag):
        if tag == "form":
            self.cur = None


def _check_public(url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("only http(s) URLs")
    for info in socket.getaddrinfo(u.hostname, None):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            raise PermissionError("refusing to fetch local/private addresses")


def _get_html(url, rendered):
    _check_public(url)
    if rendered:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                kw = {"executable_path": config.env("CHROMIUM_PATH")} if config.env("CHROMIUM_PATH") else {}
                b = p.chromium.launch(headless=True, args=["--no-sandbox"], **kw)
                pg = b.new_page()
                pg.goto(url, timeout=30000, wait_until="networkidle")
                h = pg.content()
                b.close()
                return h, "playwright"
        except Exception as e:  # fall back to plain curl-style fetch
            note = f"playwright unavailable ({type(e).__name__}); used plain fetch"
            return requests.get(url, headers=UA, timeout=20).text, note
    return requests.get(url, headers=UA, timeout=20).text, "requests"


def fetch_url(args, ctx):
    url, mode = args["url"], args.get("mode", "text")
    h, how = _get_html(url, bool(args.get("rendered")))
    if mode == "forms":
        p = _Forms()
        p.feed(h)
        return _j(url=url, via=how, forms=p.forms[:10])
    try:
        from readability import Document  # optional: readability-lxml
        d = Document(h)
        h2, title = d.summary(), d.title()
    except Exception:
        h2, title = h, ""
    p = _Text()
    p.feed(h2)
    text = re.sub(r"\n\s*\n+", "\n", "".join(p.buf)).strip()
    return _j(url=url, via=how, title=title or p.title.strip(), text=text[:8000], truncated=len(text) > 8000)


# ---------------- android ----------------
def notify(args, ctx):
    return _notify(args.get("title", "Lumi"), args.get("content", ""))


def _notify(title, content):
    if not shutil.which("termux-notification"):
        return _j(error="termux-notification not installed")
    subprocess.run(["termux-notification", "--title", title, "--content", content or "-"], timeout=10)
    return _j(ok=True)


def clipboard(args, ctx):
    if not shutil.which("termux-clipboard-get"):
        return _j(error="termux-api not installed")
    if args.get("action") == "set":
        subprocess.run(["termux-clipboard-set"], input=args.get("text", ""), text=True, timeout=10)
        return _j(ok=True)
    return _j(text=subprocess.run(["termux-clipboard-get"], capture_output=True, text=True, timeout=10).stdout[:4000])


def reminder(args, ctx):
    act = args.get("action", "add")
    with memory.db() as c:
        if act == "list":
            rows = c.execute("SELECT id,due,text FROM reminders WHERE done=0 ORDER BY due").fetchall()
            return _j(reminders=[{"id": r["id"], "text": r["text"],
                                  "due": datetime.datetime.fromtimestamp(r["due"]).isoformat(" ", "minutes")}
                                 for r in rows])
        if act == "cancel":
            c.execute("UPDATE reminders SET done=1 WHERE id=?", (args.get("id"),))
            return _j(ok=True)
        due = None
        if args.get("in_minutes") is not None:
            due = time.time() + float(args["in_minutes"]) * 60
        elif args.get("at"):
            at = str(args["at"])
            try:
                if re.fullmatch(r"\d{1,2}:\d{2}", at):
                    h, m = map(int, at.split(":"))
                    d = datetime.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
                    if d.timestamp() < time.time():
                        d += datetime.timedelta(days=1)
                else:
                    d = datetime.datetime.fromisoformat(at)
                due = d.timestamp()
            except ValueError:
                return _j(error="bad 'at' value; use HH:MM or ISO datetime")
        if due is None or not args.get("text"):
            return _j(error="need text and in_minutes or at")
        cur = c.execute("INSERT INTO reminders(due,text) VALUES(?,?)", (due, args["text"]))
        return _j(id=cur.lastrowid, due=datetime.datetime.fromtimestamp(due).isoformat(" ", "minutes"))


# ---------------- documents ----------------
def _out_path(p, ext):
    p = pathlib.Path(os.path.expanduser(p))
    if not p.is_absolute():
        p = config.OUTPUT_DIR / p
    if p.suffix.lower() != ext:
        p = p.with_suffix(ext)
    p = safe_path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def make_pdf(args, ctx):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    p = _out_path(args["path"], ".pdf")
    st = getSampleStyleSheet()
    esc = lambda s: html.escape(s)
    story = [Paragraph(esc(args.get("title", "Document")), st["Title"]), Spacer(1, 12)]
    for line in args.get("content", "").splitlines():
        s = line.strip()
        if not s:
            story.append(Spacer(1, 6))
        elif s.startswith("# "):
            story.append(Paragraph(esc(s[2:]), st["Heading1"]))
        elif s.startswith("## "):
            story.append(Paragraph(esc(s[3:]), st["Heading2"]))
        elif s.startswith(("- ", "* ")):
            story.append(Paragraph("• " + esc(s[2:]), st["BodyText"]))
        else:
            story.append(Paragraph(esc(s), st["BodyText"]))
    SimpleDocTemplate(str(p), pagesize=A4, title=args.get("title", "Document")).build(story)
    return _j(created=str(p))


def make_image(args, ctx):
    from PIL import Image, ImageDraw, ImageFont
    p = _out_path(args["path"], ".png")
    w = min(int(args.get("width", 1080)), 3000)
    h = min(int(args.get("height", 1080)), 3000)
    img = Image.new("RGB", (w, h), args.get("bg", "#1b1f3b"))
    d = ImageDraw.Draw(img)
    size = max(24, w // 18)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except OSError:
        try:
            font = ImageFont.load_default(size)
        except TypeError:
            font = ImageFont.load_default()
    words, lines, cur = str(args.get("text", "")).split(), [], ""
    for wd in words:
        t = (cur + " " + wd).strip()
        if d.textlength(t, font=font) > w * 0.84 and cur:
            lines.append(cur)
            cur = wd
        else:
            cur = t
    lines.append(cur)
    lh = int(size * 1.3)
    y = (h - lh * len(lines)) // 2
    for ln in lines:
        d.text(((w - d.textlength(ln, font=font)) / 2, y), ln, font=font, fill=args.get("fg", "#ffffff"))
        y += lh
    img.save(p)
    return _j(created=str(p))


def start_background_task(args, ctx):
    if ctx.get("background"):
        return _j(error="already running as a background task")
    import jobs
    return _j(task_id=jobs.enqueue(args["goal"]), note="I'll send a notification when it's finished.")


def save_memory(args, ctx):
    return _j(**memory.save_memory(args.get("kind", "profile"), args.get("text", "")))


def recall_memory(args, ctx):
    return _j(**memory.recall_memory(args.get("query", "")))


def save_idea(args, ctx):
    return _j(**memory.save_idea(args.get("title"), args.get("text", "")))


def read_ideas(args, ctx):
    return _j(ideas=memory.read_ideas())


def teach_command(args, ctx):
    return _j(**memory.teach_command(args["trigger"], args["action"]))


def forget_command(args, ctx):
    return _j(**memory.forget_command(args["trigger"]))


def list_commands(args, ctx):
    return _j(commands=memory.load_commands())


def switch_mode(args, ctx):
    out = {}
    if args.get("style") in STYLES:
        config.SETTINGS["style"] = args["style"]
        out["style"] = args["style"]
    if args.get("route") in ("auto", "local", "cloud"):
        config.SETTINGS["mode"] = args["route"]
        out["route"] = args["route"]
    return _j(**out) if out else _j(error="give style and/or route", styles=list(STYLES))


def smarthome(args, ctx):
    action = (args.get("action") or "status").lower()
    if action in ("list", "devices"):
        return _j(devices=home.public_devices())
    return _j(**home.execute({"action": action, "target": args.get("target") or "",
                              "level": args.get("level"), "unit": args.get("unit") or ""}))


def phone(args, ctx):
    import phone_access
    return _j(**phone_access.dispatch(args or {}))


def draft_email_in_my_voice(args, ctx):
    """Queue a voice draft. The worker saves it. This function does not send mail."""
    import json
    import jobs
    to = " ".join(str(args.get("to") or "").split())
    subject = " ".join(str(args.get("subject") or args.get("topic") or "").split())
    points = str(args.get("points") or args.get("key_points") or "").strip()
    thread = str(args.get("thread") or "").strip()
    if not to or not (subject or points):
        return _j(error="Need who it's to, and a subject or the key points.")
    payload = {"type": "draft_email", "to": to, "subject": subject, "points": points, "thread": thread,
               "open_on_phone": bool(args.get("open_on_phone"))}
    return _j(task_id=jobs.enqueue(json.dumps(payload)),
              note="I'll draft that in your voice and save it. I will not send it.")


def _s(name, desc, props, req=()):
    fn = {"name": name, "description": desc}
    # Gemini rejects OBJECT schemas with empty properties. Anthropic still wants one; llm.py adds it.
    if props:
        fn["parameters"] = {"type": "object", "properties": props, "required": list(req)}
    return {"type": "function", "function": fn}


_str = {"type": "string"}
SCHEMAS = [
    _s("run_shell", "Run a Termux shell command (only risky ones - delete/overwrite/send-out - need a yes/no).", {"command": _str}, ["command"]),
    _s("read_file", "Read a text file under ~/ or /sdcard/Download.", {"path": _str}, ["path"]),
    _s("write_file", "Write/append a file under ~/ or /sdcard/Download.",
       {"path": _str, "content": _str, "append": {"type": "boolean"}, "executable": {"type": "boolean"}}, ["path", "content"]),
    _s("list_dir", "List a directory.", {"path": _str}),
    _s("web_search", "DuckDuckGo web search.", {"query": _str}, ["query"]),
    _s("fetch_url", "Fetch a page as readable text, or list its forms (mode=forms). rendered=true uses headless Chromium.",
       {"url": _str, "mode": {"type": "string", "enum": ["text", "forms"]}, "rendered": {"type": "boolean"}}, ["url"]),
    _s("notify", "Show an Android notification.", {"title": _str, "content": _str}, ["content"]),
    _s("reminder", "Add/list/cancel reminders. For add give text plus in_minutes or at (HH:MM or ISO).",
       {"action": {"type": "string", "enum": ["add", "list", "cancel"]}, "text": _str,
        "in_minutes": {"type": "number"}, "at": _str, "id": {"type": "integer"}}),
    _s("clipboard", "Read or write the Android clipboard.",
       {"action": {"type": "string", "enum": ["get", "set"]}, "text": _str}, ["action"]),
    _s("save_memory", "Remember a fact/preference long-term.",
       {"kind": {"type": "string", "enum": ["profile", "behavior", "workstreams", "journal"]}, "text": _str}, ["kind", "text"]),
    _s("recall_memory", "Search long-term memory.", {"query": _str}, ["query"]),
    _s("save_idea", "Save a half-baked idea to the ideas.md scratchpad.", {"title": _str, "text": _str}, ["title", "text"]),
    _s("read_ideas", "Read the ideas.md scratchpad.", {}),
    _s("teach_command", "Save a custom voice/text shortcut: whenever the user says `trigger`, do `action`.",
       {"trigger": _str, "action": _str}, ["trigger", "action"]),
    _s("forget_command", "Delete a saved shortcut.", {"trigger": _str}, ["trigger"]),
    _s("list_commands", "List saved shortcuts.", {}),
    _s("switch_mode", "Switch response style (default/coding/brainstorm/brief/therapist) and/or model route (auto/local/cloud).",
       {"style": {"type": "string", "enum": list(STYLES)}, "route": {"type": "string", "enum": ["auto", "local", "cloud"]}}),
    _s("smarthome", "Control Tuya lights or the Nest/Home Assistant thermostat. level is brightness 0-100 or a temperature.",
       {"action": {"type": "string", "enum": ["on", "off", "dim", "status", "set_temperature", "list", "discover"]},
        "target": _str, "level": {"type": "number"}, "unit": _str}),
    _s("phone", "This Android phone over wireless ADB. read opens an app, scrolls, and returns on-screen text. "
       "target is an app name, on-screen text, a direction (up/down), or a remote file path.",
       {"action": {"type": "string", "enum": ["status", "open", "apps", "screenshot", "read", "scroll", "tap", "pull"]},
        "target": _str, "query": _str, "path": _str, "scrolls": {"type": "integer"}}, ["action"]),
    _s("make_pdf", "Create a PDF (simple markdown: #, ##, - bullets). Saved in ~/lumi-output unless path is absolute.",
       {"path": _str, "title": _str, "content": _str}, ["path", "content"]),
    _s("make_image", "Create a PNG text card.",
       {"path": _str, "text": _str, "width": {"type": "integer"}, "height": {"type": "integer"}, "bg": _str, "fg": _str},
       ["path", "text"]),
    _s("start_background_task", "Hand a long task to the separate local worker (not the cloud). The user is notified when it finishes.",
       {"goal": _str}, ["goal"]),
    _s("draft_email_in_my_voice",
       "Queue an email draft in Terrance's voice for the local worker. It saves a Gmail draft or a local file. It never sends.",
       {"to": _str, "subject": _str, "points": _str, "thread": _str, "open_on_phone": {"type": "boolean"}},
       ["to", "points"]),
]
REGISTRY = {f["function"]["name"]: globals()[f["function"]["name"]] for f in SCHEMAS}


def call(name, args, ctx):
    fn = REGISTRY.get(name)
    if not fn:
        return _j(error=f"unknown tool {name}")
    try:
        return fn(args if isinstance(args, dict) else {}, ctx)[:7000]
    except KeyError as e:
        return _j(error=f"missing argument {e}")
    except Exception as e:
        return _j(error=f"{type(e).__name__}: {e}")
