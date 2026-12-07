"""Separate worker. Started by jobs.spawn_worker.

LLM tasks use only the local model; explicit upscale jobs use the GPU pipeline.
"""
import json
import os
import sys
import threading
import time

import agent
import config
import drafts
import jobs
import llm
import memory
import tools
import upscale_queue

KNOWN_JOBS = {"prompt", "draft_email", "upscale"}
_last_upscale = False


def apply_limits():
    """Lower CPU priority and ask Android to reap this process before the main app."""
    applied = {"nice": False, "oom": False}
    try:
        os.nice(config.WORKER_NICE)
        applied["nice"] = True
    except OSError:
        pass
    try:
        with open(f"/proc/{os.getpid()}/oom_score_adj", "w") as f:
            f.write(str(config.WORKER_OOM_SCORE))
        applied["oom"] = True
    except OSError:
        pass
    return applied


def mem_available_kb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def rss_kb():
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def memory_ok():
    avail = mem_available_kb()
    rss = rss_kb()
    if avail is not None and avail < config.WORKER_MIN_FREE_MB * 1024:
        return False
    if rss is not None and rss > config.WORKER_MAX_RSS_MB * 1024:
        return False
    return True


def write_heartbeat():
    path = jobs.heartbeat_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()} {time.time()}\n")


def parse_job(goal):
    text = (goal or "").strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {"type": "prompt", "goal": text}
        if isinstance(data, dict) and data.get("type"):
            data["type"] = str(data["type"])
            return data
    return {"type": "prompt", "goal": text}


def _run_local(text, style=None):
    return agent.run_turn(text, mode="local", background=True, use_history=False,
                          local_only=True, style=style)["reply"]


def _finish_or_retry(task, reply):
    if (reply or "").startswith("I can't reach my local model"):
        state = jobs.requeue_task(task["id"], reply[:2000])
        tools._notify("Lumi task failed" if state == "failed" else "Lumi task waiting for the local model", reply[:200])
        return state
    return None


def run_draft(task, job):
    reply = _run_local(drafts.draft_prompt(job), style="terrance_voice")
    waiting = _finish_or_retry(task, reply)
    if waiting:
        return waiting
    subject, body = drafts.split_draft(reply, job.get("subject") or job.get("topic"))
    saved = drafts.save_draft(job.get("to") or "", subject, body)
    note = ""
    if job.get("open_on_phone"):
        note = " " + drafts.open_gmail_compose(job.get("to") or "", subject, body)
    where = saved.get("path") or saved.get("folder") or saved.get("where")
    preview = " ".join(body.split())[:400]
    result = f"Draft not sent.\nSubject: {subject}\nTo: {job.get('to') or ''}\nPreview: {preview}\nSaved: {where}.{note}"
    jobs.finish_task(task["id"], "done", result)
    tools._notify("Lumi draft saved", result[:200])
    return "done"


def _process_upscale():
    film = upscale_queue.claim_film()
    if not film:
        return None
    stopped = threading.Event()
    heartbeat_paused = False
    heartbeat_lock = threading.Lock()

    def beat():
        interval = max(0.05, min(10, config.WORKER_HANG_SEC / 3))
        while not stopped.wait(interval):
            with heartbeat_lock:
                if not heartbeat_paused:
                    try:
                        write_heartbeat()
                    except OSError:
                        pass

    def yield_other_jobs():
        nonlocal heartbeat_paused
        with heartbeat_lock:
            write_heartbeat()
            heartbeat_paused = True
        try:
            return _yield_other_jobs()
        finally:
            with heartbeat_lock:
                heartbeat_paused = False
                write_heartbeat()

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    previous_callback = upscale_queue.set_yield_callback(yield_other_jobs)
    try:
        import upscale_pipeline
        upscale_pipeline.run(film["id"])
    except Exception as e:
        return upscale_queue.finish_film(film["id"], f"{type(e).__name__}: {e}")
    else:
        return upscale_queue.finish_film(film["id"])
    finally:
        upscale_queue.set_yield_callback(previous_callback)
        stopped.set()
        thread.join()


def _process_task():
    nxt = jobs.peek_task()
    if not nxt:
        return "idle"
    job = parse_job(nxt["goal"])
    if job["type"] in ("prompt", "draft_email") and not llm.local_up():
        return "no-model"
    task = jobs.claim_task()
    if not task:
        return "idle"
    if task["id"] != nxt["id"]:
        with memory.db() as c:
            c.execute("UPDATE tasks SET status='queued',heartbeat=NULL WHERE id=? AND status='running'",
                      (task["id"],))
        return "queued"
    job = parse_job(task["goal"])
    if job["type"] == "upscale":
        msg = "Upscale jobs must be submitted explicitly through the upscale interface."
        jobs.finish_task(task["id"], "failed", msg)
        return "failed"
    if job["type"] not in ("prompt", "draft_email"):
        msg = f"Unknown job type: {job['type']}. This worker only drafts email or runs a plain local task."
        jobs.finish_task(task["id"], "failed", msg)
        tools._notify("Lumi task failed", msg[:200])
        return "failed"
    try:
        if job["type"] == "draft_email":
            return run_draft(task, job)
        reply = _run_local(task["goal"])
    except Exception as e:
        reply = f"{type(e).__name__}: {e}"
        state = jobs.requeue_task(task["id"], reply[:2000])
        tools._notify("Lumi task failed" if state == "failed" else "Lumi task retrying", reply[:200])
        return state
    waiting = _finish_or_retry(task, reply)
    if waiting:
        return waiting
    jobs.finish_task(task["id"], "done", reply)
    tools._notify("Lumi task finished", (reply or "")[:200])
    return "done"


def _yield_other_jobs():
    if not memory_ok():
        return "paused"
    try:
        return _process_task()
    except Exception:
        # A separate task failure must not invalidate an upscale checkpoint.
        return "failed"


def process_one():
    """Claim and run one upscale film or existing task."""
    global _last_upscale
    write_heartbeat()
    if not memory_ok():
        return "paused"
    upscale_queue.recover()
    if not _last_upscale:
        state = _process_upscale()
        if state is not None:
            _last_upscale = True
            return state
    state = _process_task()
    if state not in ("idle", "no-model"):
        _last_upscale = False
        return state
    _last_upscale = False
    upscale_state = _process_upscale()
    if upscale_state is not None:
        _last_upscale = True
        return upscale_state
    return state


def _init_memory():
    """Initialize a fresh database without resetting tasks owned by a live worker."""
    if not memory.DB.exists():
        memory.init()
        return
    with memory.db() as c:
        exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    if not exists:
        memory.init()
        return
    with memory.db() as c:
        c.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in c.execute("PRAGMA table_info(tasks)")}
        if "attempts" not in columns:
            c.execute("ALTER TABLE tasks ADD COLUMN attempts INTEGER DEFAULT 0")
        if "heartbeat" not in columns:
            c.execute("ALTER TABLE tasks ADD COLUMN heartbeat TEXT")
        for row in c.execute("SELECT id,heartbeat,attempts FROM tasks WHERE status='running'").fetchall():
            try:
                pid = int((row["heartbeat"] or "").split("-", 1)[0])
            except ValueError:
                pid = 0
            if upscale_queue._owner_alive(pid, None):
                continue
            attempts = (row["attempts"] or 0) + 1
            if attempts >= config.WORKER_MAX_ATTEMPTS:
                c.execute("UPDATE tasks SET status='failed',attempts=?,result=?,finished=? WHERE id=?",
                          (attempts, "Stopped after too many retries", memory.now(), row["id"]))
            else:
                c.execute("UPDATE tasks SET status='queued',attempts=? WHERE id=?", (attempts, row["id"]))


def main(once=False):
    apply_limits()
    _init_memory()
    parent = os.getppid()
    while True:
        if not once and os.getppid() != parent:
            return 0
        kind = process_one()
        if once:
            return 0
        time.sleep(config.WORKER_POLL_SEC if kind != "paused" else max(config.WORKER_POLL_SEC, 5))


if __name__ == "__main__":
    sys.exit(main(once="--once" in sys.argv))
