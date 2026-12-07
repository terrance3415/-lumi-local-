"""Persistent, independently scheduled video upscale jobs."""
import json
import os
import time
from pathlib import Path

import config
import memory

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
_EDITABLE = {"stage", "progress", "output", "error", "metadata"}
_yield_callback = None


class FilmStopped(Exception):
    """The film has a pending pause or cancel request."""


def set_yield_callback(callback):
    global _yield_callback
    previous, _yield_callback = _yield_callback, callback
    return previous


def yield_to_other_jobs():
    if _yield_callback is not None:
        return _yield_callback()
    return None


def _init():
    with memory.db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS upscale_jobs (
            id INTEGER PRIMARY KEY, blend INTEGER NOT NULL,
            created TEXT NOT NULL, updated TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS upscale_films (
            id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, path TEXT NOT NULL,
            status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '',
            progress REAL NOT NULL DEFAULT 0, output TEXT, error TEXT,
            metadata TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
            control TEXT, owner_pid INTEGER, owner_start TEXT, next_attempt_at REAL,
            FOREIGN KEY(job_id) REFERENCES upscale_jobs(id)
        );
        CREATE INDEX IF NOT EXISTS upscale_films_status ON upscale_films(status, id);
        """)
        c.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in c.execute("PRAGMA table_info(upscale_films)")}
        if "next_attempt_at" not in columns:
            c.execute("ALTER TABLE upscale_films ADD COLUMN next_attempt_at REAL")


def _film(row, blend):
    data = dict(row)
    data["blend"] = bool(blend)
    data["metadata"] = json.loads(data["metadata"])
    return data


def _status(films):
    statuses = {film["status"] for film in films}
    for status in ("running", "queued", "paused", "failed", "cancelled", "done"):
        if status in statuses:
            return status
    return "queued"


def _job(c, row):
    result = dict(row)
    result["blend"] = bool(result["blend"])
    result["films"] = [_film(f, result["blend"]) for f in c.execute(
        "SELECT * FROM upscale_films WHERE job_id=? ORDER BY id", (row["id"],))]
    result["status"] = _status(result["films"])
    return result


def _paths(paths):
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("Provide a video path, directory, or list of paths")
    found = []
    for entry in paths:
        if not isinstance(entry, (str, os.PathLike)) or not str(entry).strip():
            raise ValueError("Invalid input path")
        path = Path(entry).expanduser().resolve()
        if path.is_dir():
            candidates = sorted((p for p in path.iterdir()
                                 if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS),
                                key=lambda p: str(p).lower())
        elif path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
            candidates = [path]
        else:
            raise ValueError(f"Not a supported video or directory: {path}")
        for candidate in candidates:
            found.append(str(candidate.resolve()))
    if not found:
        raise ValueError("No supported video files found")
    return found


def create_job(paths, blend=False):
    inputs = _paths(paths)
    _init()
    now = memory.now()
    with memory.db() as c:
        job_id = c.execute("INSERT INTO upscale_jobs(blend,created,updated) VALUES(?,?,?)",
                           (int(bool(blend)), now, now)).lastrowid
        c.execute("INSERT INTO upscale_films(job_id,path,status,metadata) VALUES(?,?,'queued',?)",
                  (job_id, inputs[0], json.dumps({"inputs": inputs})))
    return get_job(job_id)


def list_jobs():
    _init()
    with memory.db() as c:
        rows = c.execute("SELECT * FROM upscale_jobs ORDER BY id DESC").fetchall()
        return [_job(c, row) for row in rows]


def get_job(job_id):
    _init()
    with memory.db() as c:
        row = c.execute("SELECT * FROM upscale_jobs WHERE id=?", (job_id,)).fetchone()
        return _job(c, row) if row else None


def get_film(film_id):
    _init()
    with memory.db() as c:
        row = c.execute("SELECT f.*, j.blend FROM upscale_films f "
                        "JOIN upscale_jobs j ON j.id=f.job_id WHERE f.id=?", (film_id,)).fetchone()
        return _film(row, row["blend"]) if row else None


def update_film(film_id, **fields):
    if not fields or set(fields) - _EDITABLE:
        raise ValueError("Invalid film update")
    if "metadata" in fields:
        if not isinstance(fields["metadata"], dict):
            raise ValueError("metadata must be a dict")
        fields["metadata"] = json.dumps(fields["metadata"])
    _init()
    with memory.db() as c:
        assignments = ", ".join(f"{key}=?" for key in fields)
        cur = c.execute(f"UPDATE upscale_films SET {assignments} WHERE id=? AND control IS NULL",
                        (*fields.values(), film_id))
        if not cur.rowcount:
            if not c.execute("SELECT 1 FROM upscale_films WHERE id=?", (film_id,)).fetchone():
                raise KeyError(film_id)
            raise FilmStopped(film_id)
        c.execute("UPDATE upscale_jobs SET updated=? WHERE id=(SELECT job_id FROM upscale_films WHERE id=?)",
                  (memory.now(), film_id))
    return get_film(film_id)


def get_control(film_id):
    _init()
    with memory.db() as c:
        row = c.execute("SELECT control FROM upscale_films WHERE id=?", (film_id,)).fetchone()
        if not row:
            raise KeyError(film_id)
        return row["control"]


def should_stop(film_id):
    return get_control(film_id) is not None


def control_job(job_id, action):
    if action not in {"pause", "resume", "cancel", "retry"}:
        raise ValueError("Unknown job action")
    _init()
    with memory.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM upscale_jobs WHERE id=?", (job_id,)).fetchone():
            raise KeyError(job_id)
        if action == "pause":
            cur = c.execute("UPDATE upscale_films SET status=CASE WHEN status='queued' THEN 'paused' ELSE status END, "
                            "control=CASE WHEN status='running' THEN 'pause' ELSE NULL END "
                            "WHERE job_id=? AND status IN ('queued','running') AND control IS NULL", (job_id,))
        elif action == "cancel":
            cur = c.execute("UPDATE upscale_films SET status=CASE WHEN status='running' THEN status ELSE 'cancelled' END, "
                            "control=CASE WHEN status='running' THEN 'cancel' ELSE NULL END "
                            "WHERE job_id=? AND status IN ('queued','running','paused') "
                            "AND (control IS NULL OR control='pause')", (job_id,))
        elif action == "resume":
            cur = c.execute("UPDATE upscale_films SET status='queued',control=NULL WHERE job_id=? AND status='paused'",
                            (job_id,))
        else:
            cur = c.execute("UPDATE upscale_films SET status='queued',control=NULL,attempts=0,error=NULL,next_attempt_at=NULL "
                            "WHERE job_id=? AND status='failed'", (job_id,))
        if not cur.rowcount:
            raise ValueError(f"Cannot {action} this job")
        c.execute("UPDATE upscale_jobs SET updated=? WHERE id=?", (memory.now(), job_id))
    return get_job(job_id)


def _process_start(pid):
    try:
        # /proc/<pid>/stat comm may contain spaces and parentheses.
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _owner_alive(pid, start):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    current = _process_start(pid)
    return not (start and current and start != current)


def _retry_at(attempts):
    return time.time() + min(300, 5 * 2 ** min(attempts - 1, 6))


def recover():
    """Recover abandoned films only; never interrupt another live worker."""
    _init()
    with memory.db() as c:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("SELECT * FROM upscale_films WHERE status='running'").fetchall()
        for row in rows:
            if _owner_alive(row["owner_pid"], row["owner_start"]):
                continue
            if row["control"] in ("pause", "cancel"):
                status = "paused" if row["control"] == "pause" else "cancelled"
                attempts, error = row["attempts"], row["error"]
            else:
                attempts = row["attempts"] + 1
                status = "failed" if attempts >= max(1, config.WORKER_MAX_ATTEMPTS) else "queued"
                error = "Worker stopped during processing"
            next_attempt = _retry_at(attempts) if status == "queued" else None
            c.execute("UPDATE upscale_films SET status=?, attempts=?, error=?, next_attempt_at=?, control=NULL, "
                      "owner_pid=NULL, owner_start=NULL WHERE id=?",
                      (status, attempts, error, next_attempt, row["id"]))
            c.execute("UPDATE upscale_jobs SET updated=? WHERE id=?", (memory.now(), row["job_id"]))


def claim_film():
    _init()
    with memory.db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT id FROM upscale_films WHERE status='queued' "
                        "AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY id LIMIT 1",
                        (time.time(),)).fetchone()
        if not row:
            return None
        film_id = row["id"]
        c.execute("UPDATE upscale_films SET status='running', control=NULL, next_attempt_at=NULL, owner_pid=?, owner_start=? WHERE id=?",
                  (os.getpid(), _process_start(os.getpid()), film_id))
        c.execute("UPDATE upscale_jobs SET updated=? WHERE id=(SELECT job_id FROM upscale_films WHERE id=?)",
                  (memory.now(), film_id))
    return get_film(film_id)


def finish_film(film_id, error=None):
    """Honor durable controls even when a run fails while stopping."""
    _init()
    with memory.db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM upscale_films WHERE id=?", (film_id,)).fetchone()
        if not row:
            raise KeyError(film_id)
        if row["status"] != "running" or row["owner_pid"] != os.getpid():
            return row["status"]
        attempts = row["attempts"]
        if row["control"] == "pause":
            status = "paused"
        elif row["control"] == "cancel":
            status = "cancelled"
        elif error is not None:
            attempts += 1
            status = "failed" if attempts >= max(1, config.WORKER_MAX_ATTEMPTS) else "queued"
        else:
            status = "done"
        message = (row["error"] if row["control"] in ("pause", "cancel") else
                   str(error)[:2000] if error is not None else
                   None if status == "done" else row["error"])
        next_attempt = _retry_at(attempts) if status == "queued" else None
        c.execute("UPDATE upscale_films SET status=?,attempts=?,error=?,next_attempt_at=?,control=NULL,"
                  "owner_pid=NULL,owner_start=NULL WHERE id=?", (status, attempts, message, next_attempt, film_id))
        c.execute("UPDATE upscale_jobs SET updated=? WHERE id=?", (memory.now(), row["job_id"]))
    return status
