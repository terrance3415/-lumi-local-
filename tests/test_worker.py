"""Separate local worker: handoff, crash restart, and queue recovery."""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import agent
import config
import jobs
import memory
import worker


class QueueBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = memory.DB
        self._cmd = memory.COMMANDS
        memory.DB = pathlib.Path(self.tmp.name) / "lumi.db"
        memory.COMMANDS = pathlib.Path(self.tmp.name) / "commands.json"
        memory.init()
        self.notify = patch("tools._notify", return_value={"ok": True}).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        jobs.stop()
        memory.DB = self._db
        memory.COMMANDS = self._cmd
        self.tmp.cleanup()

    def _row(self, tid):
        with memory.db() as c:
            return dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


class HandoffTests(QueueBase):
    def test_enqueue_claim_and_finish_is_local_only(self):
        tid = jobs.enqueue("summarize my notes")
        self.assertEqual(self._row(tid)["status"], "queued")

        def run(*args, **kwargs):
            self.assertEqual(kwargs.get("mode"), "local")
            self.assertTrue(kwargs.get("local_only"))
            self.assertFalse(kwargs.get("use_history"))
            self.assertTrue(kwargs.get("background"))
            return {"reply": "notes summarized", "route": "local (worker)", "steps": 0,
                    "events": [], "pending": None, "style": "default"}

        with patch("llm.local_up", return_value=True), patch("agent.run_turn", side_effect=run):
            self.assertEqual(worker.process_one(), "done")
        row = self._row(tid)
        self.assertEqual(row["status"], "done")
        self.assertIn("notes summarized", row["result"])
        self.notify.assert_called()
        self.assertIn("finished", self.notify.call_args[0][0])

    def test_down_local_model_does_not_claim_or_use_cloud(self):
        tid = jobs.enqueue("research this")
        with patch("llm.local_up", return_value=False), patch("agent.run_turn") as run:
            self.assertEqual(worker.process_one(), "no-model")
        run.assert_not_called()
        self.assertEqual(self._row(tid)["status"], "queued")

    def test_local_only_turn_skips_the_router(self):
        with patch("llm.route") as route, patch("llm.chat", return_value={"content": "ok", "tool_calls": []}), \
                patch("memory.add_message"):
            res = agent.run_turn("hello", mode="local", background=True, use_history=False, local_only=True)
        route.assert_not_called()
        self.assertEqual(res["route"], "local (worker)")
        self.assertEqual(res["reply"], "ok")


class RecoveryTests(QueueBase):
    def test_running_returns_to_queue_and_retries_stop(self):
        with memory.db() as c:
            c.execute("INSERT INTO tasks(goal,status,created,attempts) VALUES('keep','running',?,1)", (memory.now(),))
            c.execute("INSERT INTO tasks(goal,status,created,attempts) VALUES('stay','queued',?,0)", (memory.now(),))
            c.execute("INSERT INTO tasks(goal,status,created,attempts) VALUES('drop','running',?,?)",
                      (memory.now(), config.WORKER_MAX_ATTEMPTS - 1))
        memory.init()
        rows = {r["goal"]: r for r in jobs.list_tasks(10)}
        self.assertEqual(rows["keep"]["status"], "queued")
        self.assertEqual(rows["keep"]["attempts"], 2)
        self.assertEqual(rows["stay"]["status"], "queued")
        self.assertEqual(rows["stay"]["attempts"], 0)
        self.assertEqual(rows["drop"]["status"], "failed")
        self.assertIn("retries", rows["drop"]["result"])


class LifecycleTests(QueueBase):
    def test_spawn_crash_restart_and_stop(self):
        script = pathlib.Path(self.tmp.name) / "fake_worker.py"
        script.write_text(
            "import os, sys, time, pathlib\n"
            "p = pathlib.Path(os.environ['LUMI_HEARTBEAT'])\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "p.write_text(f'{os.getpid()} {time.time()}\\n')\n"
            "sys.exit(1) if len(sys.argv) > 1 and sys.argv[1] == 'crash' else time.sleep(30)\n"
        )
        calls = {"n": 0}

        def argv():
            calls["n"] += 1
            if calls["n"] == 1:
                return [sys.executable, str(script), "crash"]
            return [sys.executable, str(script)]

        with patch("jobs.worker_argv", argv):
            jobs._stop = False
            first = jobs.supervise_once()
            for _ in range(50):
                if jobs._proc is not None and jobs._proc.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(jobs._proc.poll())
            second = jobs.supervise_once()
            self.assertNotEqual(first, second)
            self.assertTrue(jobs.worker_alive())
            hb = ""
            for _ in range(40):
                try:
                    hb = jobs.heartbeat_path().read_text()
                except OSError:
                    hb = ""
                if str(second) in hb:
                    break
                time.sleep(0.05)
            self.assertIn(str(second), hb)
            jobs.stop()
            self.assertIsNone(jobs._proc)
            self.assertFalse(os.path.exists(f"/proc/{second}"))

    def test_worker_process_leaves_task_queued_without_local_model(self):
        tid = jobs.enqueue("heavy local job")
        env = os.environ.copy()
        env["LUMI_DB"] = str(memory.DB)
        env["LOCAL_URL"] = "http://127.0.0.1:9/v1"
        proc = subprocess.run([sys.executable, str(config.ROOT / "worker.py"), "--once"],
                              env=env, cwd=str(config.ROOT), timeout=30, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        self.assertEqual(self._row(tid)["status"], "queued")

    def test_oom_write_errors_are_ignored(self):
        real_open = open

        def boom(path, mode="r", *args, **kwargs):
            if str(path).endswith("oom_score_adj") and "w" in mode:
                raise PermissionError("not root")
            return real_open(path, mode, *args, **kwargs)

        with patch("builtins.open", boom):
            applied = worker.apply_limits()
        self.assertFalse(applied["oom"])


if __name__ == "__main__":
    unittest.main()
