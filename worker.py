"""Separate local-only worker. Started by jobs.spawn_worker, not by hand.

Own process and no chat history. Talks only to the local model server.
"""
import os
import sys
import time

import agent
import config
import jobs
import llm
import memory
import tools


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


def process_one():
    """Claim and run a single task. Returns idle, paused, no-model, or done."""
    write_heartbeat()
    if not memory_ok():
        return "paused"
    if not llm.local_up():
        return "no-model"
    task = jobs.claim_task()
    if not task:
        return "idle"
    try:
        reply = agent.run_turn(task["goal"], mode="local", background=True, use_history=False,
                               local_only=True)["reply"]
    except Exception as e:
        reply = f"{type(e).__name__}: {e}"
        state = jobs.requeue_task(task["id"], reply[:2000])
        tools._notify("Lumi task failed" if state == "failed" else "Lumi task retrying", reply[:200])
        return state
    if (reply or "").startswith("I can't reach my local model"):
        state = jobs.requeue_task(task["id"], reply[:2000])
        tools._notify("Lumi task failed" if state == "failed" else "Lumi task waiting for the local model", reply[:200])
        return state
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
