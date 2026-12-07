import json
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import config
import jobs
import memory
import upscale_queue as queue
import worker


class UpscaleQueueTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(dir=".")
        self.root = Path(self.dir.name).resolve()
        self.old_db = memory.DB
        memory.DB = self.root / "db.sqlite"
        memory.init()
        worker._last_upscale = False
        self.a = self.root / "a.mp4"
        self.b = self.root / "b.mkv"
        self.a.touch()
        self.b.touch()
        self.heartbeat = patch("worker.write_heartbeat").start()

    def tearDown(self):
        patch.stopall()
        memory.DB = self.old_db
        self.dir.cleanup()

    def create(self):
        return queue.create_job(str(self.root), blend=True)

    def test_one_film_combines_sorted_clips_and_persists(self):
        job = self.create()
        self.assertEqual(len(job["films"]), 1)
        film = job["films"][0]
        self.assertTrue(film["blend"])
        self.assertEqual(film["metadata"]["inputs"], [str(self.a), str(self.b)])
        self.assertEqual(queue.get_job(job["id"]), job)
        self.assertEqual(queue.list_jobs()[0], job)
        repeated = queue.create_job([str(self.b), str(self.a), str(self.b)])
        self.assertEqual(repeated["films"][0]["metadata"]["inputs"],
                         [str(self.b), str(self.a), str(self.b)])
        with self.assertRaises(ValueError):
            queue.create_job([str(self.root / "missing.mp4")])

    def test_pause_resume_cancel_are_durable_during_run(self):
        job = self.create()
        film = queue.claim_film()
        queue.update_film(film["id"], metadata={"inputs": [str(self.a)], "checkpoint": 3})
        queue.control_job(job["id"], "pause")
        self.assertEqual(queue.get_control(film["id"]), "pause")
        with self.assertRaises(queue.FilmStopped):
            queue.update_film(film["id"], stage="done", progress=1, output="result.mp4")
        self.assertIsNone(queue.get_film(film["id"])["output"])
        self.assertEqual(queue.finish_film(film["id"], "interrupted"), "paused")
        self.assertEqual(queue.get_film(film["id"])["metadata"]["checkpoint"], 3)
        self.assertEqual(queue.control_job(job["id"], "resume")["status"], "queued")
        queue.claim_film()
        queue.control_job(job["id"], "cancel")
        self.assertEqual(queue.finish_film(film["id"]), "cancelled")
        with self.assertRaises(ValueError):
            queue.control_job(job["id"], "resume")

    def test_failure_backoff_and_explicit_retry(self):
        job = self.create()
        film = queue.claim_film()
        with patch.object(config, "WORKER_MAX_ATTEMPTS", 2), patch("upscale_queue.time.time", return_value=100):
            self.assertEqual(queue.finish_film(film["id"], "bad"), "queued")
            self.assertEqual(queue.get_film(film["id"])["next_attempt_at"], 105)
            self.assertIsNone(queue.claim_film())
        with patch.object(config, "WORKER_MAX_ATTEMPTS", 2), patch("upscale_queue.time.time", return_value=105):
            self.assertIsNotNone(queue.claim_film())
            self.assertEqual(queue.finish_film(film["id"], "bad again"), "failed")
        retried = queue.control_job(job["id"], "retry")["films"][0]
        self.assertEqual(retried["attempts"], 0)
        self.assertIsNone(retried["next_attempt_at"])

    def test_recover_preserves_live_owner_and_control(self):
        job = self.create()
        film = queue.claim_film()
        queue.recover()
        self.assertEqual(queue.get_film(film["id"])["status"], "running")
        queue.control_job(job["id"], "pause")
        with patch("upscale_queue._owner_alive", return_value=False):
            queue.recover()
        self.assertEqual(queue.get_film(film["id"])["status"], "paused")
        self.assertEqual(queue.get_film(film["id"])["attempts"], 0)

    def test_recover_crash_retries_with_backoff(self):
        film = self.create()["films"][0]
        queue.claim_film()
        with patch("upscale_queue._owner_alive", return_value=False), \
                patch("upscale_queue.time.time", return_value=100):
            queue.recover()
        recovered = queue.get_film(film["id"])
        self.assertEqual((recovered["status"], recovered["attempts"], recovered["next_attempt_at"]),
                         ("queued", 1, 105))

    def test_upscale_runs_without_local_model_and_heartbeat_continues(self):
        self.create()
        queue.create_job([str(self.a)])
        tid = jobs.enqueue("waiting for model")

        def run(film_id):
            time.sleep(0.18)
            queue.update_film(film_id, output="result.mp4", progress=1)

        module = types.SimpleNamespace(run=run)
        with patch.dict("sys.modules", {"upscale_pipeline": module}), \
                patch.object(config, "WORKER_HANG_SEC", 0.15), \
                patch("worker.memory_ok", return_value=True), \
                patch("llm.local_up", return_value=False):
            self.assertEqual(worker.process_one(), "done")
            self.assertEqual(worker.process_one(), "done")
        self.assertGreaterEqual(self.heartbeat.call_count, 3)
        self.assertEqual(queue.list_jobs()[0]["films"][0]["output"], "result.mp4")
        self.assertEqual(jobs.list_tasks()[0]["id"], tid)
        self.assertEqual(jobs.list_tasks()[0]["status"], "queued")

    def test_legacy_task_type_cannot_create_upscale_job(self):
        jobs.enqueue(json.dumps({"type": "upscale", "paths": [str(self.a)]}))
        with patch("worker.memory_ok", return_value=True), patch("llm.local_up") as local, \
                patch("upscale_queue.create_job") as create:
            self.assertEqual(worker.process_one(), "failed")
        local.assert_not_called()
        create.assert_not_called()
        self.assertEqual(jobs.list_tasks()[0]["status"], "failed")
        self.assertEqual(queue.list_jobs(), [])

    def test_pipeline_can_yield_to_existing_task_at_checkpoint(self):
        job = self.create()
        jobs.enqueue("summarize notes")

        def run(film_id):
            self.assertEqual(queue.get_film(film_id)["status"], "running")
            self.assertEqual(queue.yield_to_other_jobs(), "done")
            self.assertEqual(jobs.list_tasks()[0]["status"], "done")
            self.assertEqual(queue.get_film(film_id)["status"], "running")

        module = types.SimpleNamespace(run=run)
        with patch.dict("sys.modules", {"upscale_pipeline": module}), \
                patch("worker.memory_ok", return_value=True), \
                patch("llm.local_up", return_value=True), \
                patch("worker._run_local", return_value="summary"), \
                patch("tools._notify"):
            self.assertEqual(worker.process_one(), "done")
        self.assertEqual(queue.get_job(job["id"])["status"], "done")
        self.assertIsNone(queue.yield_to_other_jobs())

    def test_yield_does_not_claim_task_without_local_model(self):
        self.create()
        jobs.enqueue("waiting for model")

        def run(film_id):
            self.assertEqual(queue.yield_to_other_jobs(), "no-model")

        with patch.dict("sys.modules", {"upscale_pipeline": types.SimpleNamespace(run=run)}), \
                patch("worker.memory_ok", return_value=True), \
                patch("llm.local_up", return_value=False):
            self.assertEqual(worker.process_one(), "done")
        self.assertEqual(jobs.list_tasks()[0]["status"], "queued")

    def test_heartbeat_suspends_for_yielded_task_and_resumes(self):
        self.create()
        jobs.enqueue("possibly hung prompt")

        def local(*args, **kwargs):
            before = self.heartbeat.call_count
            time.sleep(0.18)
            self.assertEqual(self.heartbeat.call_count, before)
            return "summary"

        def run(film_id):
            time.sleep(0.12)
            before = self.heartbeat.call_count
            self.assertEqual(queue.yield_to_other_jobs(), "done")
            after = self.heartbeat.call_count
            self.assertGreater(after, before)
            time.sleep(0.12)
            self.assertGreater(self.heartbeat.call_count, after)

        with patch.dict("sys.modules", {"upscale_pipeline": types.SimpleNamespace(run=run)}), \
                patch.object(config, "WORKER_HANG_SEC", 0.15), \
                patch("worker.memory_ok", return_value=True), \
                patch("llm.local_up", return_value=True), \
                patch("worker._run_local", side_effect=local), patch("tools._notify"):
            self.assertEqual(worker.process_one(), "done")

    def test_worker_initialization_does_not_requeue_live_task(self):
        tid = jobs.enqueue("live")
        claimed = jobs.claim_task()
        self.assertEqual(claimed["id"], tid)
        worker._init_memory()
        self.assertEqual(jobs.list_tasks()[0]["status"], "running")


if __name__ == "__main__":
    unittest.main()
