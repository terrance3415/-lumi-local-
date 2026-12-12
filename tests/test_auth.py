"""PIN storage and session tests for Lumi authentication."""
import json
import tempfile
import unittest
from types import SimpleNamespace

import config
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


    def test_scheduled_authorization_requires_passkey(self):
        token = auth.create_session("pin")
        result = auth.schedule_session(token, 8 * 60 * 60)
        self.assertFalse(result["ok"])
        self.assertIn("fingerprint/passkey", result["error"])

    def test_scheduled_authorization_has_fixed_expiry(self):
        with patch("auth.time.time", return_value=1000):
            token = auth.create_session("passkey")
            result = auth.schedule_session(token, 4 * 60 * 60)
        self.assertTrue(result["ok"])
        self.assertEqual(result["scheduled_until"], 15400)
        with patch("auth.time.time", return_value=1200):
            self.assertTrue(auth.is_authenticated(token))
            self.assertTrue(auth.scheduled_session(token))
            self.assertGreater(auth.session_cookie_max_age(token), 0)
        with patch("auth.time.time", return_value=15401):
            self.assertFalse(auth.is_authenticated(token))

    def test_scheduled_authorization_rejects_invalid_duration(self):
        token = auth.create_session("passkey")
        self.assertFalse(auth.schedule_session(token, 30 * 60)["ok"])
        self.assertFalse(auth.schedule_session(token, 13 * 60 * 60)["ok"])
        self.assertFalse(auth.schedule_session(token, True)["ok"])

    def test_owner_can_cancel_scheduled_authorization(self):
        token = auth.create_session("passkey")
        self.assertTrue(auth.schedule_session(token, 4 * 60 * 60)["ok"])
        self.assertTrue(auth.cancel_schedule(token)["ok"])
        self.assertFalse(auth.scheduled_session(token))


    def test_passkey_registration_requests_platform_user_verification(self):
        request = SimpleNamespace(headers={"host": f"localhost:{config.PORT}"})
        options = auth.registration_options(request)
        self.assertEqual(options["rp"]["id"], "localhost")
        selection = options["authenticatorSelection"]
        self.assertEqual(selection["authenticatorAttachment"], "platform")
        self.assertEqual(selection["userVerification"], "required")

    def test_passkeys_require_localhost_origin(self):
        request = SimpleNamespace(headers={"host": f"127.0.0.1:{config.PORT}"})
        with self.assertRaisesRegex(ValueError, "localhost"):
            auth.registration_options(request)

    def test_disabled_by_default_until_owner_sets_pin(self):
        self.assertFalse(auth.enabled())
        self.assertTrue(auth.setup_pin("123456")["ok"])
        self.assertTrue(auth.enabled())


if __name__ == "__main__":
    unittest.main()
