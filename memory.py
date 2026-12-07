"""Persistent memory: SQLite (facts, chat, reminders, tasks) + Markdown files."""
import datetime
import json
import os
import pathlib
import re
import sqlite3
import threading

import config
from config import ROOT

MEM_DIR = ROOT / "memory"
DB = pathlib.Path(os.environ["LUMI_DB"]) if os.environ.get("LUMI_DB") else MEM_DIR / "lumi.db"
FILES = {k: MEM_DIR / f"{k}.md" for k in ("profile", "behavior", "workstreams", "journal")}
_lock = threading.Lock()

SEED = {
    "profile": "# Profile\n- Name: Terrance (never say it unless asked)\n- Phone: Samsung Galaxy Z Fold 3, Termux\n",
    "behavior": (
        "# Behavior\n"
        "- Warm, relaxed, concise friend. Use contractions.\n"
        "- Lead with the answer, then add detail only if useful.\n"
        "- Never repeat the user's name. Never open with \"Done, Terrance\" or similar.\n"
        "- Replies are spoken at 1x speed: short sentences, no emoji, no markdown headings.\n"
        "- Commands and code go in fenced code blocks and are never read aloud.\n"
        "- I think out loud: reflect my goal back in 2-3 sentences, organize it, never ask me to be more specific first.\n"
        "- Offer 1-2 smarter/unconventional angles with tradeoffs; challenge weak assumptions gently.\n"
        "- Save half-baked ideas to ideas.md.\n"
        "- Do what I say right away, no lecturing. Only pause for yes/no before delete/overwrite/send-off-phone.\n"
        "- Confirm briefly what you did; commands, scripts and file outputs go in code blocks.\n"
    ),
    "workstreams": "# Workstreams\n",
    "journal": "# Journal\n",
}


def db():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def init():
    MEM_DIR.mkdir(exist_ok=True)
    for k, p in FILES.items():
        if not p.exists():
            p.write_text(SEED[k])
    with _lock, db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, kind TEXT, text TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, role TEXT, content TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY, due REAL, text TEXT, done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, goal TEXT, status TEXT, result TEXT,
                                         created TEXT, finished TEXT);
        """)
        cols = {row[1] for row in c.execute("PRAGMA table_info(tasks)")}
        if "attempts" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN attempts INTEGER DEFAULT 0")
        if "heartbeat" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN heartbeat TEXT")
        # A killed worker leaves rows 'running'. Put them back. Queued work stays queued.
        c.execute("UPDATE tasks SET status='queued', attempts=COALESCE(attempts,0)+1 WHERE status='running'")
        c.execute("UPDATE tasks SET status='failed', result='Stopped after too many retries', finished=? "
                  "WHERE status='queued' AND COALESCE(attempts,0) >= ?",
                  (now(), config.WORKER_MAX_ATTEMPTS))


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def save_memory(kind, text):
    kind = kind if kind in FILES else "profile"
    text = " ".join(str(text).split())
    if not text:
        return {"error": "empty text"}
    line = f"- {datetime.date.today()}: {text}" if kind == "journal" else f"- {text}"
    with _lock:
        with FILES[kind].open("a") as f:
            f.write(line + "\n")
        with db() as c:
            c.execute("INSERT INTO facts(kind,text,ts) VALUES(?,?,?)", (kind, text, now()))
    return {"saved": text, "kind": kind}


def recall_memory(query, limit=10):
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2][:6]
    if not words:
        return {"facts": [], "messages": []}
    cond = " OR ".join(["lower(text) LIKE ?"] * len(words))
    args = [f"%{w}%" for w in words]
    with db() as c:
        facts = [f"[{r['kind']}] {r['text']}" for r in
                 c.execute(f"SELECT kind,text FROM facts WHERE {cond} ORDER BY id DESC LIMIT ?", args + [limit])]
        cond_m = cond.replace("text", "content")
        msgs = [f"{r['role']}: {r['content'][:200]}" for r in
                c.execute(f"SELECT role,content FROM messages WHERE {cond_m} ORDER BY id DESC LIMIT 5", args)]
    return {"facts": facts, "messages": msgs}


def memory_block():
    parts = []
    for k, p in FILES.items():
        t = p.read_text() if p.exists() else ""
        if len(t) > 3000:
            t = t[:300] + "\n...\n" + t[-2700:]
        parts.append(t.strip())
    return "\n\n".join(parts)


COMMANDS = ROOT / "commands.json"
DEFAULT_COMMANDS = {
    "run it": "Run the most recent command or script from the code blocks in this conversation with run_shell, then show the output.",
    "read that back": "Repeat the prose of your last answer in this reply so it is spoken (code stays on screen).",
    "save this idea": "Save the idea we were just discussing with save_idea.",
    "summarize": "Summarize the last thing we discussed or the page/file I mentioned, in a few sentences.",
}


def load_commands():
    if not COMMANDS.exists():
        COMMANDS.write_text(json.dumps(DEFAULT_COMMANDS, indent=2))
    try:
        return json.loads(COMMANDS.read_text())
    except ValueError:
        return dict(DEFAULT_COMMANDS)


def _norm(s):
    return " ".join(re.findall(r"\w+", str(s).lower()))


def teach_command(trigger, action):
    cmds = load_commands()
    trigger = re.sub(r"^\s*(whenever|when|if)\s+(i\s+say\s+)?", "", str(trigger), flags=re.I)
    cmds[_norm(trigger)] = " ".join(str(action).split())
    COMMANDS.write_text(json.dumps(cmds, indent=2, ensure_ascii=False))
    return {"learned": _norm(trigger), "action": cmds[_norm(trigger)], "file": str(COMMANDS)}


def forget_command(trigger):
    cmds = load_commands()
    gone = cmds.pop(_norm(trigger), None)
    COMMANDS.write_text(json.dumps(cmds, indent=2, ensure_ascii=False))
    return {"forgot": _norm(trigger)} if gone else {"error": "no such shortcut"}


def match_command(text):
    return load_commands().get(_norm(text))


IDEAS = ROOT / "ideas.md"


def save_idea(title, text):
    title = " ".join(str(title or "Untitled").split())
    with _lock:
        if not IDEAS.exists():
            IDEAS.write_text("# Lumi ideas scratchpad\n")
        with IDEAS.open("a") as f:
            f.write(f"\n## {title} ({datetime.date.today()})\n{str(text).strip()}\n")
    return {"saved_to": str(IDEAS), "title": title}


def read_ideas(limit=6000):
    return IDEAS.read_text()[-limit:] if IDEAS.exists() else "(empty)"


def ideas_tail():
    return read_ideas(1200)


def add_message(role, content):
    with _lock, db() as c:
        c.execute("INSERT INTO messages(role,content,ts) VALUES(?,?,?)", (role, content, now()))


def history(limit=16):
    with db() as c:
        rows = c.execute("SELECT role,content FROM messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def clear_history():
    with _lock, db() as c:
        c.execute("DELETE FROM messages")
