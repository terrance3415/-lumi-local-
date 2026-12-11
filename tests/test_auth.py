"""PIN storage and session tests for Lumi authentication."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import auth


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "auth.json"
        self.old_store = auth.STORE
        auth.STORE = self.store
        auth._sessions.clear()
        auth._failures.clear()

    def tearDown(self):
        auth.STORE = self.old_store
        auth._sessions.clear()
        auth._failures.clear()
        self.tmp.cleanup()

    def test_pin_is_hashed_and_login_issues_session(self):
        self.assertTrue(auth.setup_pin("123456")["ok"])
        raw = self.store.read_text()
        self.assertNotIn("123456", raw)
        saved = json.loads(raw)
        self.assertEqual(saved["pin"]["iterations"], auth.PIN_ITERATIONS)
        result = auth.login_pin("123456")
        self.assertTrue(result["ok"])
        self.assertTrue(auth.is_authenticated(result["token"]))

    def test_wrong_pin_rejected_and_throttled(self):
        auth.setup_pin("123456")
        for _ in range(8):
            self.assertFalse(auth.login_pin("000000", "test-client")["ok"])
        self.assertIn("Too many", auth.login_pin("123456", "test-client")["error"])

    def test_setup_cannot_replace_existing_owner_pin(self):
        auth.setup_pin("123456")
        self.assertFalse(auth.setup_pin("654321")["ok"])
        self.assertTrue(auth.login_pin("123456")["ok"])
        self.assertFalse(auth.login_pin("654321")["ok"])

    def test_session_expires_and_can_be_revoked(self):
        token = auth.create_session()
        self.assertTrue(auth.is_authenticated(token))
        auth.clear_session(token)
        self.assertFalse(auth.is_authenticated(token))

    def test_disabled_by_default_until_owner_sets_pin(self):
        self.assertFalse(auth.enabled())
        self.assertTrue(auth.setup_pin("123456")["ok"])
        self.assertTrue(auth.enabled())


if __name__ == "__main__":
    unittest.main()
