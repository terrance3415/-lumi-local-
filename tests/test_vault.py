"""Vault encrypt/decrypt, lock/unlock, and a check that secrets never reach the model."""
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import agent
import memory
import vault


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._file = vault.FILE
        self._cmd = memory.COMMANDS
        vault.FILE = pathlib.Path(self.tmp.name) / "vault.enc"
        memory.COMMANDS = pathlib.Path(self.tmp.name) / "commands.json"
        vault.lock()

    def tearDown(self):
        vault.lock()
        vault.FILE = self._file
        memory.COMMANDS = self._cmd
        self.tmp.cleanup()

    def test_gcm_matches_reference(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            self.skipTest("cryptography not installed")
        key, nonce = os.urandom(32), os.urandom(12)
        pt = b"SuperSecret123"
        ct, tag = vault.gcm_encrypt(key, nonce, pt, vault.AAD)
        self.assertEqual(AESGCM(key).decrypt(nonce, ct + tag, vault.AAD), pt)
        ct0, tag0 = vault.gcm_encrypt(key, nonce, b"", vault.AAD)
        self.assertEqual(AESGCM(key).decrypt(nonce, ct0 + tag0, vault.AAD), b"")

    def test_lock_unlock_roundtrip(self):
        created = vault.unlock("correct horse")
        self.assertTrue(created["ok"] and created["created"])
        saved = vault.save_entry({"site": "Mail", "username": "t", "password": "SuperSecret123", "notes": "home"})
        self.assertTrue(saved["ok"])
        disk = vault.FILE.read_text()
        self.assertNotIn("SuperSecret123", disk)
        self.assertNotIn("correct horse", disk)
        vault.lock()
        self.assertFalse(vault.status()["unlocked"])
        self.assertFalse(vault.list_entries()["ok"])
        self.assertFalse(vault.unlock("nope-nope")["ok"])
        self.assertFalse(vault.status()["unlocked"])
        self.assertTrue(vault.unlock("correct horse")["ok"])
        rows = vault.list_entries("mail")["entries"]
        self.assertEqual(rows[0]["password"], "SuperSecret123")
        self.assertEqual(rows[0]["username"], "t")
        self.assertEqual(vault.list_entries("zzz")["entries"], [])
        self.assertTrue(vault.delete_entry(rows[0]["id"])["ok"])
        self.assertEqual(vault.list_entries()["entries"], [])
        self.assertGreaterEqual(len(vault.generate(20)), 20)

    def test_tamper_rejects(self):
        import base64
        vault.unlock("correct horse")
        vault.save_entry({"site": "A", "username": "u", "password": "SuperSecret123", "notes": ""})
        blob = json.loads(vault.FILE.read_text())
        raw = bytearray(base64.b64decode(blob["ct"] or b"\x00"))
        if not raw:
            raw = bytearray(b"\x00")
        raw[0] ^= 1
        blob["ct"] = base64.b64encode(bytes(raw)).decode()
        vault.FILE.write_text(json.dumps(blob))
        vault.lock()
        self.assertFalse(vault.unlock("correct horse")["ok"])

    def test_secrets_never_reach_the_model(self):
        vault.unlock("correct horse")
        vault.save_entry({"site": "Mail", "username": "t", "password": "SuperSecret123", "notes": ""})
        with patch("memory.add_message"), patch("memory.history", return_value=[]), \
                patch("llm.route", return_value=("local", False, "local")), \
                patch("llm.chat", return_value={"content": "hi", "tool_calls": []}) as chat:
            agent.run_turn("hello there")
        blob = json.dumps(chat.call_args[0][1])
        self.assertNotIn("SuperSecret123", blob)
        self.assertNotIn("correct horse", blob)
        self.assertNotIn("SuperSecret123", agent.system_prompt())


if __name__ == "__main__":
    unittest.main()
