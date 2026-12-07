"""HTTP contract for local upscale jobs; no GPU or background worker required."""
import sqlite3
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import config


class UpscaleApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app, base_url=f"http://127.0.0.1:{config.PORT}")
        self.job = {
            "id": "job-1", "status": "queued", "blend": False,
            "films": [{"path": "/videos/a.mp4", "status": "queued", "progress": 0}],
        }

    def tearDown(self):
        self.client.close()

    def test_create_folder_and_file_list(self):
        with patch("app.upscale_queue.create_job", return_value=self.job) as create:
            response = self.client.post("/api/upscale/jobs", json={"paths": "/videos"})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json(), self.job)
            self.assertEqual(response.headers["cache-control"], "no-store")
            create.assert_called_with("/videos", blend=False)
            response = self.client.post("/api/upscale/jobs", json={
                "paths": ["/videos/a.mp4", "/videos/b.mkv"], "blend": True,
            })
            self.assertEqual(response.status_code, 201)
            create.assert_called_with(["/videos/a.mp4", "/videos/b.mkv"], blend=True)

    def test_create_rejects_bad_input_and_queue_errors(self):
        with patch("app.upscale_queue.create_job", side_effect=ValueError("no videos found")) as create:
            for body in ({}, {"paths": []}, {"paths": [""]}, {"paths": [1]},
                         {"paths": "/videos", "blend": "false"}):
                self.assertEqual(self.client.post("/api/upscale/jobs", json=body).status_code, 400)
            create.assert_not_called()
            response = self.client.post("/api/upscale/jobs", json={"paths": "/empty"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"], "no videos found")

    def test_list_detail_and_control(self):
        with patch("app.upscale_queue.list_jobs", return_value=[self.job]), \
             patch("app.upscale_queue.get_job", side_effect=[self.job, None]), \
             patch("app.upscale_queue.control_job", return_value=self.job) as control:
            self.assertEqual(self.client.get("/api/upscale/jobs").json(), [self.job])
            self.assertEqual(self.client.get("/api/upscale/jobs/job-1").json(), self.job)
            self.assertEqual(self.client.get("/api/upscale/jobs/missing").status_code, 404)
            for action in ("pause", "resume", "cancel", "retry"):
                response = self.client.post(f"/api/upscale/jobs/job-1/{action}", json={})
                self.assertEqual(response.status_code, 200)
                control.assert_called_with("job-1", action)
            self.assertEqual(self.client.post("/api/upscale/jobs/job-1/unknown", json={}).status_code, 400)

    def test_control_errors(self):
        with patch("app.upscale_queue.control_job", side_effect=KeyError("missing")):
            self.assertEqual(self.client.post("/api/upscale/jobs/missing/pause", json={}).status_code, 404)
        with patch("app.upscale_queue.control_job", side_effect=ValueError("invalid transition")):
            response = self.client.post("/api/upscale/jobs/job-1/pause", json={})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"], "invalid transition")

    def test_host_origin_and_content_type_guard(self):
        with patch("app.upscale_queue.create_job") as create:
            self.assertEqual(self.client.post("/api/upscale/jobs", json={"paths": "/videos"},
                                             headers={"host": "evil.example"}).status_code, 403)
            self.assertEqual(self.client.post("/api/upscale/jobs", json={"paths": "/videos"},
                                             headers={"origin": "http://evil.example"}).status_code, 403)
            self.assertEqual(self.client.post("/api/upscale/jobs", content='{"paths":"/videos"}',
                                             headers={"content-type": "text/plain"}).status_code, 403)
            create.assert_not_called()
            self.assertEqual(self.client.get("/api/upscale/jobs", headers={"host": "evil.example"}).status_code, 403)

    def test_queue_round_trip(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            with patch("memory.db", return_value=db), \
                 patch("upscale_queue._paths", return_value=["/videos/a.mp4"]):
                response = self.client.post("/api/upscale/jobs", json={"paths": "/videos"})
                self.assertEqual(response.status_code, 201)
                job_id = response.json()["id"]
                self.assertEqual(self.client.get(f"/api/upscale/jobs/{job_id}").json()["status"], "queued")
                for action, expected in (("pause", "paused"), ("resume", "queued"), ("cancel", "cancelled")):
                    response = self.client.post(f"/api/upscale/jobs/{job_id}/{action}", json={})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["status"], expected)
                self.assertEqual(self.client.get("/api/upscale/jobs").json()[0]["id"], job_id)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
