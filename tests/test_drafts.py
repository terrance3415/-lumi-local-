"""Email drafts: local worker handoff, IMAP APPEND, no send path."""
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import agent
import config
import drafts
import jobs
import memory
import tools
import worker


class DraftBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = memory.DB
        self._cmd = memory.COMMANDS
        self._drafts = drafts.DRAFTS
        memory.DB = pathlib.Path(self.tmp.name) / "lumi.db"
        memory.COMMANDS = pathlib.Path(self.tmp.name) / "commands.json"
        drafts.DRAFTS = pathlib.Path(self.tmp.name) / "drafts"
        memory.init()
        self.notify = patch("tools._notify", return_value={"ok": True}).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        memory.DB = self._db
        memory.COMMANDS = self._cmd
        drafts.DRAFTS = self._drafts
        self.tmp.cleanup()

    def _row(self, tid):
        with memory.db() as c:
            return dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


class DraftTests(DraftBase):
    def test_tool_hands_draft_to_worker_and_reports_it(self):
        raw = tools.call("draft_email_in_my_voice", {
            "to": "office@example.com",
            "subject": "Account open",
            "points": "Money is tight. Gas money matters. Please confirm in writing.",
            "thread": "They emailed on March 1.",
        }, {})
        queued = json.loads(raw)
        self.assertIn("will not send", queued["note"])
        job = json.loads(self._row(queued["task_id"])["goal"])
        self.assertEqual(job["type"], "draft_email")

        def run(*args, **kwargs):
            self.assertTrue(kwargs.get("local_only"))
            self.assertEqual(kwargs.get("mode"), "local")
            self.assertEqual(kwargs.get("style"), "terrance_voice")
            self.assertFalse(kwargs.get("use_history"))
            self.assertNotIn("app-secret-value", args[0])
            return {"reply": "Subject: Keep the account open\n\nI need this kept open.\n\nTerrance Coulter",
                    "route": "local (worker)", "steps": 0, "events": [], "pending": None, "style": "terrance_voice"}

        with patch("llm.local_up", return_value=True), patch("agent.run_turn", side_effect=run), \
                patch("drafts.save_draft", return_value={"where": "gmail", "folder": "[Gmail]/Drafts"}) as saved:
            self.assertEqual(worker.process_one(), "done")
        saved.assert_called_once()
        row = self._row(queued["task_id"])
        self.assertEqual(row["status"], "done")
        self.assertIn("Draft not sent", row["result"])
        self.assertIn("Keep the account open", row["result"])
        self.assertIn("[Gmail]/Drafts", row["result"])
        self.assertIn("draft saved", self.notify.call_args[0][0].lower())

    def test_unknown_job_type_fails_without_the_model(self):
        tid = jobs.enqueue(json.dumps({"type": "wire_money", "amount": "10"}))
        with patch("llm.local_up", return_value=True), patch("agent.run_turn") as run:
            self.assertEqual(worker.process_one(), "failed")
        run.assert_not_called()
        row = self._row(tid)
        self.assertEqual(row["status"], "failed")
        self.assertIn("Unknown job type: wire_money", row["result"])

    def test_imap_append_targets_drafts_flag(self):
        captured = {}

        class FakeIMAP:
            def login(self, user, password):
                captured["login"] = (user, password)

            def append(self, mailbox, flags, date_time, message):
                captured["append"] = (mailbox, flags, message)
                return ("OK", [b"1"])

            def logout(self):
                captured["logout"] = True

        with patch.dict(os.environ, {"GMAIL_ADDRESS": "terrance@gmail.com", "GMAIL_APP_PASSWORD": "app-secret-value"}):
            with patch("imaplib.IMAP4_SSL", return_value=FakeIMAP()):
                saved = drafts.save_draft("office@example.com", "Account open", "Please send written confirmation.")
        self.assertEqual(saved["folder"], "[Gmail]/Drafts")
        self.assertIn("Drafts", captured["append"][0])
        self.assertIn("\\Draft", captured["append"][1])
        self.assertNotIn(b"app-secret-value", captured["append"][2])
        self.assertTrue(captured["logout"])

    def test_missing_creds_write_a_local_file(self):
        with patch.dict(os.environ, {"GMAIL_ADDRESS": "", "GMAIL_APP_PASSWORD": ""}), \
                patch("drafts.gmail_creds", return_value=("", "")):
            saved = drafts.save_draft("office@example.com", "Gas money", "Money is tight.")
        eml = pathlib.Path(saved["path"])
        self.assertTrue(eml.is_file())
        self.assertEqual(eml.suffix, ".eml")
        self.assertTrue(pathlib.Path(saved["text_path"]).is_file())
        self.assertIn("Gas money", eml.read_text())
        self.assertEqual(saved["where"], "file")

    def test_queued_draft_survives_restart(self):
        raw = tools.call("draft_email_in_my_voice", {
            "to": "office@example.com", "points": "Need written confirmation.",
        }, {})
        tid = json.loads(raw)["task_id"]
        memory.init()
        self.assertEqual(self._row(tid)["status"], "queued")

    def test_style_loads_samples(self):
        samples = drafts_samples = __import__("styles").terrance_samples()
        self.assertIn("I was not ignoring you", samples)
        self.assertIn("Terrance Coulter", samples)
        self.assertIn("T&D Delivery", samples)
        self.assertIn("terrance_voice", __import__("styles").STYLES)
        prompt = agent.system_prompt(style="terrance_voice")
        self.assertIn("I was not ignoring you", prompt)
        self.assertIn("plain everyday words", prompt.lower())

    def test_compose_intent_does_not_send(self):
        args = drafts.compose_args("office@example.com", "Hello", "Body")
        self.assertNotIn("input", args)
        self.assertNotIn("keyevent", [a.lower() for a in args])
        self.assertIn("android.intent.action.SENDTO", args)

    def test_no_send_capability_in_the_tree(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        banned = ("smtplib", "users.messages.send", "messages().send", "gmail.googleapis.com")
        for path in root.glob("*.py"):
            text = path.read_text().lower()
            for needle in banned:
                self.assertNotIn(needle.lower(), text, path.name)


if __name__ == "__main__":
    unittest.main()
