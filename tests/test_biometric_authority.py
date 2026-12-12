"""Fingerprint authority: timed override, non-overridable sensitive gate, and owner supremacy.

Uses a virtual WebAuthn authenticator (real P-256 signatures, real user-verification flag handling), so these
tests exercise the same verification code path the phone's fingerprint sensor uses.
"""
import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

import app
import auth
import config
import tools

H = {"Content-Type": "application/json"}
SENSITIVE = [
    ("GET", "/api/vault/status"), ("POST", "/api/vault/entries"), ("POST", "/api/vault/unlock"),
    ("POST", "/api/vault/save"), ("POST", "/api/vault/delete"), ("POST", "/api/vault/generate"),
    ("POST", "/api/vault/lock"), ("GET", "/api/payments/config"), ("POST", "/api/payments/links"),
    ("POST", "/api/payments/checkout"), ("GET", "/api/payments/links/plink_x"), ("GET", "/api/payments/status/cs_x"),
    ("POST", "/api/clear"), ("GET", "/api/smarthome/devices"), ("POST", "/api/smarthome/discover"),
    ("POST", "/api/settings:mode"), ("POST", "/api/settings:local_model"),
]
NORMAL = [("GET", "/api/status"), ("GET", "/api/history"), ("GET", "/api/tasks"), ("GET", "/api/voice/status")]


class Virtual:
    """Minimal platform authenticator: ES256 key, UP+UV flags, increasing counter."""
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.counter = 0

    def record(self):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        return {"id": auth._b64(self.cred_id), "public_key": auth._b64(cose), "sign_count": 0}

    def assertion(self, challenge_b64, uv=True):
        self.counter += 1
        authdata = hashlib.sha256(b"localhost").digest() + bytes([0x01 | (0x04 if uv else 0)]) + struct.pack(">I", self.counter)
        cdj = json.dumps({"type": "webauthn.get", "challenge": challenge_b64,
                          "origin": f"http://localhost:{config.PORT}", "crossOrigin": False}).encode()
        sig = self.key.sign(authdata + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        cid = auth._b64(self.cred_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"authenticatorData": auth._b64(authdata), "clientDataJSON": auth._b64(cdj),
                             "signature": auth._b64(sig), "userHandle": None}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_store = auth.STORE
        auth.STORE = Path(self.tmp.name) / "auth.json"
        auth._sessions.clear(); auth._failures.clear(); auth._challenges.clear()
        auth.setup_pin("123456")
        self.finger = Virtual()
        data = auth._read(); data["credentials"] = [self.finger.record()]; auth._write(data)

    def tearDown(self):
        auth.STORE = self.old_store
        auth._sessions.clear(); auth._failures.clear(); auth._challenges.clear()
        self.tmp.cleanup()

    def client(self, token=None):
        c = TestClient(app.app, base_url=f"http://localhost:{config.PORT}")
        if token:
            c.cookies.set(auth.COOKIE, token)
        return c

    def pin_client(self):
        c = self.client()
        self.assertEqual(c.post("/api/auth/login", json={"pin": "123456"}, headers=H).status_code, 200)
        return c

    def fingerprint_login(self, c, uv=True):
        opts = c.post("/api/auth/passkey/login-options", json={}, headers=H).json()
        cred = self.finger.assertion(opts["challenge"], uv=uv)
        return c.post("/api/auth/passkey/verify", json={"action": "login", "credential": cred}, headers=H)

    def stepup(self, c, uv=True):
        o = c.post("/api/auth/stepup/options", json={}, headers=H)
        if o.status_code != 200:
            return o
        cred = self.finger.assertion(o.json()["challenge"], uv=uv)
        return c.post("/api/auth/stepup/verify", json={"credential": cred}, headers=H)

    def call(self, c, method, path):
        body = {}
        if ":" in path:
            path, key = path.split(":")
            body = {key: "local"}
        if method == "GET":
            return c.get(path)
        return c.post(path, json=body, headers=H)

    def fingerprint_client(self):
        c = self.client()
        self.assertEqual(self.fingerprint_login(c).status_code, 200)
        return c

    def override_client(self, seconds=3600):
        c = self.fingerprint_client()
        self.assertEqual(self.stepup(c).status_code, 200)
        r = c.post("/api/auth/override/start", json={"duration_seconds": seconds}, headers=H)
        self.assertEqual(r.status_code, 200, r.text)
        return c

    def scheduled_client(self):
        token = auth.create_session("passkey")
        auth.grant_biometric(token)
        self.assertTrue(auth.schedule_session(token, 3600)["ok"])
        return self.client(token), token


class OverrideStartTests(Base):
    def test_requires_fresh_fingerprint(self):
        pin = self.pin_client()
        r = pin.post("/api/auth/override/start", json={"duration_seconds": 3600}, headers=H)
        self.assertEqual((r.status_code, r.json()["error"]), (423, "biometric_required"))
        self.assertEqual(self.client().post("/api/auth/override/start", json={"duration_seconds": 3600},
                                            headers=H).status_code, 401)
        # a user-verification-less (e.g. presence-only) assertion earns nothing
        self.assertEqual(self.stepup(pin, uv=False).status_code, 400)
        self.assertEqual(pin.post("/api/auth/override/start", json={"duration_seconds": 3600},
                                  headers=H).status_code, 423)
        self.assertFalse(auth.status(pin.cookies.get(auth.COOKIE))["override_active"])

    def test_pin_session_can_start_only_after_real_fingerprint_stepup_and_proof_is_single_use(self):
        c = self.pin_client()
        self.assertEqual(self.stepup(c).status_code, 200)
        self.assertEqual(c.post("/api/auth/override/start", json={"duration_seconds": 900}, headers=H).status_code, 200)
        self.assertEqual(auth.status(c.cookies.get(auth.COOKIE))["override_active"], True)
        # proof was consumed: extending/restarting needs another fingerprint
        self.assertEqual(c.post("/api/auth/override/start", json={"duration_seconds": 900}, headers=H).status_code, 423)

    def test_duration_is_bounded(self):
        c = self.fingerprint_client()
        self.stepup(c)
        for bad in (899, 12 * 3600 + 1, True, "3600", None):
            r = c.post("/api/auth/override/start", json={"duration_seconds": bad}, headers=H)
            self.assertEqual(r.status_code, 400, bad)
        # bad input must not burn the fingerprint proof
        self.assertEqual(c.post("/api/auth/override/start", json={"duration_seconds": 900}, headers=H).status_code, 200)

    def test_scheduled_session_and_internal_calls_cannot_start_or_extend(self):
        sched, token = self.scheduled_client()
        for path in ("/api/auth/override/start", "/api/auth/stepup/options", "/api/auth/takeover"):
            r = sched.post(path, json={"duration_seconds": 3600}, headers=H)
            self.assertEqual((r.status_code, r.json()["error"]), (423, "owner_reauthentication_required"), path)
        # internal/Lumi-style calls straight into auth with a scheduled token
        self.assertFalse(auth.grant_biometric(token))
        self.assertEqual(auth.start_override(token, 3600)["error"], "biometric_required")
        self.assertFalse(auth.has_biometric(token))
        self.assertTrue(auth.status(token)["scheduled_active"])
        self.assertFalse(auth.status(token)["override_active"])

    def test_cannot_schedule_during_override_or_override_during_schedule(self):
        c = self.override_client()
        self.stepup(c)
        r = c.post("/api/auth/schedule", json={"duration_seconds": 3600}, headers=H)
        self.assertEqual(r.status_code, 400)


class OverrideBehaviourTests(Base):
    def test_normal_routes_need_no_reauth_and_no_inactivity_lock_while_active(self):
        c = self.override_client(3600)
        pin = self.pin_client()
        later = __import__("time").time() + 2400          # past the 30 minute inactivity window
        with patch("auth.time.time", return_value=later):
            for method, path in NORMAL:
                self.assertEqual(self.call(c, method, path).status_code, 200, path)
            self.assertEqual(pin.get("/api/status").status_code, 401)   # control: a normal session did lock
        self.assertEqual(c.get("/api/status").status_code, 200)

    def test_expiry_locks_immediately(self):
        c = self.override_client(900)
        token = c.cookies.get(auth.COOKIE)
        c.cookies.clear()
        c.cookies.set(auth.COOKIE, token)   # session cookie: the test jar must not expire it by itself
        now = __import__("time").time()
        with patch("auth.time.time", return_value=now + 899):
            self.assertEqual(c.get("/api/status").status_code, 200)
        with patch("auth.time.time", return_value=now + 901):
            r = c.get("/api/status")
            self.assertEqual((r.status_code, r.json()["error"]), (401, "authentication_required"))
        self.assertEqual(c.get("/api/status").status_code, 401)  # stays locked

    def test_end_override_locks_cleanly(self):
        c = self.override_client()
        token = c.cookies.get(auth.COOKIE)
        r = c.post("/api/auth/override/cancel", json={}, headers=H)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["locked"])
        self.assertFalse(auth.is_authenticated(token))
        c.cookies.set(auth.COOKIE, token)   # even a replayed old cookie is dead
        self.assertEqual(c.get("/api/status").status_code, 401)
        self.assertEqual(c.post("/api/auth/override/cancel", json={}, headers=H).status_code, 401)

    def test_status_reports_override(self):
        c = self.override_client(900)
        s = c.get("/api/auth/status").json()
        self.assertTrue(s["override_active"])
        self.assertGreater(s["override_until"], __import__("time").time())
        self.assertEqual((s["override_min_seconds"], s["override_max_seconds"]), (900, 43200))
        self.assertFalse(s["biometric_fresh"])


class SensitiveGateTests(Base):
    def test_sensitive_routes_reject_every_non_fingerprint_session(self):
        sessions = {"pin": self.pin_client(), "fingerprint-login": self.fingerprint_client(),
                    "override": self.override_client(), "scheduled": self.scheduled_client()[0]}
        for name, c in sessions.items():
            for method, path in SENSITIVE:
                r = self.call(c, method, path)
                self.assertEqual(r.status_code, 423, f"{name} {method} {path}")
                self.assertIn(r.json()["error"], {"biometric_required", "owner_reauthentication_required"})
            for method, path in NORMAL:
                if name != "scheduled" or path in ("/api/status", "/api/history", "/api/tasks", "/api/voice/status"):
                    self.assertEqual(self.call(c, method, path).status_code, 200, f"{name} {path}")

    def test_override_never_supersedes_gate_until_fresh_fingerprint(self):
        c = self.override_client()
        for method, path in SENSITIVE:
            r = self.call(c, method, path)
            self.assertEqual((r.status_code, r.json()["error"]), (423, "biometric_required"), path)
        self.assertEqual(self.stepup(c).status_code, 200)
        for method, path in SENSITIVE:
            if method == "GET" and path.startswith("/api/vault"):
                self.assertEqual(self.call(c, method, path).status_code, 200)
        self.assertEqual(c.get("/api/vault/status").status_code, 200)
        # the proof is short-lived
        with patch("auth.time.time", return_value=__import__("time").time() + auth.STEPUP_SECONDS + 1):
            r = c.get("/api/vault/status")
            self.assertEqual((r.status_code, r.json()["error"]), (423, "biometric_required"))
        # and the override itself is untouched by step-ups
        self.assertTrue(c.get("/api/auth/status").json()["override_active"])

    def test_settings_body_reaches_handler_and_only_routing_keys_are_gated(self):
        c = self.pin_client()
        self.assertEqual(c.post("/api/settings", json={"style": "default"}, headers=H).status_code, 200)
        self.assertEqual(c.post("/api/settings", json={"mode": "local"}, headers=H).status_code, 423)
        self.stepup(c)
        r = c.post("/api/settings", json={"mode": "local"}, headers=H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["settings"]["mode"], "local")

    def test_no_passkey_means_pin_alone_can_never_open_sensitive(self):
        data = auth._read(); data["credentials"] = []; auth._write(data)
        c = self.pin_client()
        r = c.get("/api/vault/status")
        self.assertEqual((r.status_code, r.json()["error"]), (423, "biometric_required"))
        self.assertIn("Enroll", r.json()["message"])


class OwnerSupremacyTests(Base):
    def test_passkey_management_needs_fingerprint(self):
        second = Virtual()
        data = auth._read(); data["credentials"].append(second.record()); auth._write(data)
        keys = lambda: [(c["id"], c["public_key"]) for c in auth._read()["credentials"]]
        before = keys()
        rid = self.finger.record()["id"]
        for who, c in (("pin", self.pin_client()), ("override", self.override_client()), ("scheduled", self.scheduled_client()[0])):
            r = c.post("/api/auth/passkey/remove", json={"id": rid}, headers=H)
            self.assertEqual(r.status_code, 423, who)
            self.assertEqual(keys(), before, who)
        # adding another passkey is gated too
        pin = self.pin_client()
        self.assertEqual(pin.post("/api/auth/passkey/options", json={}, headers=H).status_code, 423)
        r = pin.post("/api/auth/passkey/verify", json={"action": "register", "credential": {}}, headers=H)
        self.assertEqual(r.status_code, 423)
        # with a fresh fingerprint the owner can remove one...
        c = self.fingerprint_client()
        self.assertEqual(self.stepup(c).status_code, 200)
        r = c.post("/api/auth/passkey/remove", json={"id": second.record()["id"]}, headers=H)
        self.assertEqual((r.status_code, r.json()["passkey_count"]), (200, 1))
        # ...but never the last one, even with a fresh fingerprint
        self.assertEqual(self.stepup(c).status_code, 200)
        r = c.post("/api/auth/passkey/remove", json={"id": rid}, headers=H)
        self.assertEqual((r.status_code, r.json()["error"]), (400, "last_passkey"))
        self.assertEqual(len(auth._read()["credentials"]), 1)

    def test_no_route_can_disable_the_lock_or_rewrite_the_pin(self):
        c = self.pin_client()
        self.assertFalse(auth.setup_pin("654321")["ok"])
        self.assertEqual(c.post("/api/auth/setup", json={"pin": "654321"}, headers=H).status_code, 400)
        self.assertTrue(auth.enabled())
        routes = {r.path for r in app.app.routes}
        self.assertFalse({p for p in routes if "disable" in p or "reset" in p})

    def test_fingerprint_signs_in_even_while_pin_is_throttled(self):
        c = self.client()
        for _ in range(8):
            self.assertEqual(c.post("/api/auth/login", json={"pin": "000000"}, headers=H).status_code, 401)
        r = c.post("/api/auth/login", json={"pin": "123456"}, headers=H)
        self.assertIn("Too many", r.json()["error"])
        self.assertEqual(self.fingerprint_login(c).status_code, 200)
        self.assertEqual(c.get("/api/status").status_code, 200)

    def test_fingerprint_sign_in_replaces_a_scheduled_session(self):
        _, token = self.scheduled_client()
        c = self.client()   # a browser still holding the scheduled cookie
        opts = c.post("/api/auth/passkey/login-options", json={}, headers=H).json()
        cred = self.finger.assertion(opts["challenge"])
        r = c.post("/api/auth/passkey/verify", json={"action": "login", "credential": cred},
                   headers={**H, "Cookie": f"{auth.COOKIE}={token}"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(auth.is_authenticated(token))
        new_token = c.cookies.get(auth.COOKIE)
        self.assertNotEqual(new_token, token)
        self.assertFalse(auth.status(new_token)["scheduled_active"])
        self.assertEqual(c.get("/api/status").status_code, 200)

    def test_takeover_ends_lumi_sessions_override_and_throttle(self):
        sched, sched_token = self.scheduled_client()
        over = self.override_client()
        over_token = over.cookies.get(auth.COOKIE)
        pin_token = self.pin_client().cookies.get(auth.COOKIE)
        for _ in range(8):
            auth.login_pin("000000", "attacker")
        owner = self.fingerprint_client()
        # takeover itself needs a fresh fingerprint
        self.assertEqual(owner.post("/api/auth/takeover", json={}, headers=H).status_code, 423)
        self.assertEqual(self.stepup(owner).status_code, 200)
        r = owner.post("/api/auth/takeover", json={}, headers=H)
        self.assertEqual((r.status_code, r.json()["sessions_ended"]), (200, 3))
        for t in (sched_token, over_token, pin_token):
            self.assertFalse(auth.is_authenticated(t))
        self.assertEqual(owner.get("/api/status").status_code, 200)
        self.assertTrue(auth.login_pin("123456", "attacker")["ok"])   # throttle cleared

    def test_lumi_scheduled_and_pin_cannot_take_over_or_end_fingerprint_authority(self):
        owner = self.override_client()
        owner_token = owner.cookies.get(auth.COOKIE)
        sched, _ = self.scheduled_client()
        pin = self.pin_client()
        self.assertEqual(sched.post("/api/auth/takeover", json={}, headers=H).status_code, 423)
        self.assertEqual(pin.post("/api/auth/takeover", json={}, headers=H).status_code, 423)
        self.assertEqual(auth.takeover(auth.create_session("pin"))["error"], "biometric_required")
        self.assertTrue(auth.is_authenticated(owner_token))
        self.assertTrue(auth.status(owner_token)["override_active"])
        # Lumi's own tools cannot read or touch the auth file
        with self.assertRaises(PermissionError):
            tools.safe_path(config.HOME / "data" / "auth.json")
        out = json.loads(tools.run_shell({"command": "cat data/auth.json"}, {}))
        self.assertIn("error", out)
        out = json.loads(tools.run_shell({"command": "echo {} > $LUMI_AUTH_FILE"}, {}))
        self.assertIn("error", out)
        self.assertEqual(len(auth._read()["credentials"]), 1)


if __name__ == "__main__":
    unittest.main()
