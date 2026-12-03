"""Background task queue + reminder scheduler. Notifies via Android notification when done."""
import queue
import threading
import time

import agent
import config
import memory
import tools
import voice

_q = queue.Queue()


def enqueue(goal):
    with memory.db() as c:
        tid = c.execute("INSERT INTO tasks(goal,status,created) VALUES(?,?,?)",
                        (goal, "queued", memory.now())).lastrowid
    _q.put(tid)
    return tid


def list_tasks(limit=15):
    with memory.db() as c:
        return [dict(r) for r in c.execute(
            "SELECT id,goal,status,result,created,finished FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]


def _worker():
    while True:
        tid = _q.get()
        with memory.db() as c:
            goal = c.execute("SELECT goal FROM tasks WHERE id=?", (tid,)).fetchone()["goal"]
            c.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
        try:
            out = agent.run_turn(goal, background=True, use_history=False)["reply"]
            status = "done"
        except Exception as e:
            out, status = f"{type(e).__name__}: {e}", "failed"
        with memory.db() as c:
            c.execute("UPDATE tasks SET status=?, result=?, finished=? WHERE id=?", (status, out, memory.now(), tid))
        tools._notify("Lumi task " + ("finished" if status == "done" else "failed"), (out or "")[:200])


def _reminder_loop():
    while True:
        try:
            with memory.db() as c:
                for r in c.execute("SELECT id,text FROM reminders WHERE done=0 AND due<=?", (time.time(),)).fetchall():
                    c.execute("UPDATE reminders SET done=1 WHERE id=?", (r["id"],))
                    tools._notify("Reminder", r["text"])
                    voice.announce("Reminder: " + r["text"])
        except Exception:
            pass
        time.sleep(15)


def start():
    for t in (_worker, _reminder_loop):
        threading.Thread(target=t, daemon=True).start()
