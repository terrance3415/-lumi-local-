"""SQLite task queue plus a supervised local-only worker process.

Reminders stay in this process. Long tasks are claimed by worker.py.
"""
import os
import subprocess
import sys
import threading
import time

import config
import memory
import tools
import voice

_proc = None
_stop = False
_started = False
_gen = 0


def enqueue(goal):
    with memory.db() as c:
        return c.execute(
            "INSERT INTO tasks(goal,status,created,attempts) VALUES(?,?,?,0)",
            (goal, "queued", memory.now())).lastrowid


def list_tasks(limit=15):
    with memory.db() as c:
        return [dict(r) for r in c.execute(
            "SELECT id,goal,status,result,created,finished,attempts FROM tasks ORDER BY id DESC LIMIT ?",
            (limit,))]


def claim_task():
    """Atomically mark one queued row running. None if the queue is empty."""
    token = f"{os.getpid()}-{time.time()}"
    with memory.db() as c:
        cur = c.execute(
            "UPDATE tasks SET status='running', heartbeat=? "
            "WHERE id=(SELECT id FROM tasks WHERE status='queued' ORDER BY id LIMIT 1) "
            "AND status='queued'",
            (token,))
        if cur.rowcount != 1:
            return None
        row = c.execute("SELECT id, goal, attempts FROM tasks WHERE heartbeat=?", (token,)).fetchone()
    if not row:
        return None
    return {"id": row["id"], "goal": row["goal"], "attempts": row["attempts"] or 0}


def peek_task():
    """Oldest queued job, without claiming it."""
    with memory.db() as c:
        row = c.execute("SELECT id, goal FROM tasks WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    if not row:
        return None
    return {"id": row["id"], "goal": row["goal"]}


def finish_task(tid, status, result):
    with memory.db() as c:
        c.execute("UPDATE tasks SET status=?, result=?, finished=?, heartbeat=? WHERE id=?",
                  (status, result, memory.now(), memory.now(), tid))


def requeue_task(tid, message):
    """Put a failed attempt back, or fail it for good after WORKER_MAX_ATTEMPTS."""
    with memory.db() as c:
        row = c.execute("SELECT attempts FROM tasks WHERE id=?", (tid,)).fetchone()
        n = ((row["attempts"] or 0) if row else 0) + 1
        if n >= config.WORKER_MAX_ATTEMPTS:
            c.execute("UPDATE tasks SET status='failed', attempts=?, result=?, finished=? WHERE id=?",
                      (n, message, memory.now(), tid))
            return "failed"
        c.execute("UPDATE tasks SET status='queued', attempts=?, result=? WHERE id=?", (n, message, tid))
        return "queued"


def heartbeat_path():
    return config.ROOT / "logs" / "worker.heartbeat"


def worker_argv():
    return [sys.executable, str(config.ROOT / "worker.py")]


def spawn_worker():
    global _proc
    log_dir = config.ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    err = open(log_dir / "worker.log", "a")
    try:
        env = os.environ.copy()
        env["LUMI_HEARTBEAT"] = str(heartbeat_path())
        _proc = subprocess.Popen(worker_argv(), cwd=str(config.ROOT), env=env,
                                 start_new_session=True, stdout=err, stderr=err)
    finally:
        err.close()
    return _proc


def worker_alive():
    return _proc is not None and _proc.poll() is None


def heartbeat_stale():
    path = heartbeat_path()
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age > config.WORKER_HANG_SEC


def supervise_once():
    """Restart the worker when it has exited. Returns the live pid, or None if stopping."""
    global _proc
    if _stop:
        return None
    if worker_alive():
        if heartbeat_stale():
            _proc.terminate()
            try:
                _proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _proc.kill()
            _proc = None
        else:
            return _proc.pid
    spawn_worker()
    return _proc.pid if _proc else None


def _supervisor(gen):
    while gen == _gen:
        if _stop:
            return
        try:
            supervise_once()
        except Exception:
            pass
        time.sleep(config.WORKER_POLL_SEC)


def _reminder_loop(gen):
    while gen == _gen and not _stop:
        try:
            with memory.db() as c:
                for r in c.execute("SELECT id,text FROM reminders WHERE done=0 AND due<=?", (time.time(),)).fetchall():
                    c.execute("UPDATE reminders SET done=1 WHERE id=?", (r["id"],))
                    tools._notify("Reminder", r["text"])
                    voice.announce("Reminder: " + r["text"])
        except Exception:
            pass
        time.sleep(15)


def protect_main():
    """Prefer killing the worker over the chat process. Ignore if the knob is not writable."""
    try:
        with open(f"/proc/{os.getpid()}/oom_score_adj", "w") as f:
            f.write(str(config.MAIN_OOM_SCORE))
    except OSError:
        pass


def start():
    global _started, _stop, _gen
    if _started:
        return
    _stop = False
    _gen += 1
    _started = True
    protect_main()
    threading.Thread(target=_reminder_loop, args=(_gen,), daemon=True).start()
    threading.Thread(target=_supervisor, args=(_gen,), daemon=True).start()


def stop():
    global _stop, _started, _proc, _gen
    _stop = True
    _gen += 1
    proc, _proc = _proc, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    _started = False
