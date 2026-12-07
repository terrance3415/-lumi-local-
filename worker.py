"""Separate local-only worker. Started by jobs.spawn_worker, not by hand.

Own process and no chat history. Talks only to the local model server.
"""
import json
import os
import sys
import time

import agent
import config
import drafts
import jobs
import llm
import memory
import tools

KNOWN_JOBS = {"prompt", "draft_email"}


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


def process_one():
    """Claim and run a single task. Returns idle, paused, no-model, failed, or done."""
    write_heartbeat()
    if not memory_ok():
        return "paused"
    nxt = jobs.peek_task()
    if not nxt:
        return "idle"
    job = parse_job(nxt["goal"])
    if job["type"] not in KNOWN_JOBS:
        task = jobs.claim_task()
        if not task:
            return "idle"
        msg = f"Unknown job type: {job['type']}. This worker only drafts email or runs a plain local task."
        jobs.finish_task(task["id"], "failed", msg)
        tools._notify("Lumi task failed", msg[:200])
        return "failed"
    if not llm.local_up():
        return "no-model"
    task = jobs.claim_task()
    if not task:
        return "idle"
    job = parse_job(task["goal"])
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


def main(once=False):
    apply_limits()
    memory.init()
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
