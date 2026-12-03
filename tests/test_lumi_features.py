"""Modes, live-voice/screen endpoints, and smart-home handlers. External calls are mocked."""
import base64
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import agent
import app
import config
import llm
import memory
import smarthome
import tools
import voice
from styles import STYLES


class DirectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cmd = memory.COMMANDS
        self._settings = dict(config.SETTINGS)
        memory.COMMANDS = pathlib.Path(self.tmp.name) / "commands.json"
        config.SETTINGS["style"] = "default"
        config.SETTINGS["mode"] = "auto"
        self.chat = patch("llm.chat", return_value={"content": "model-reply", "tool_calls": []}).start()
        self.route = patch("llm.route", return_value=("local", False, "local")).start()
        patch("memory.add_message").start()
        patch("memory.history", return_value=[]).start()

    def tearDown(self):
        patch.stopall()
        config.SETTINGS.clear()
        config.SETTINGS.update(self._settings)
        memory.COMMANDS = self._cmd
        self.tmp.cleanup()

    def test_therapist_phrases(self):
        for phrase in ("be my therapist", "switch to therapist mode", "please be my therapist", "i need a check-in"):
            config.SETTINGS["style"] = "default"
            self.chat.reset_mock()
            res = agent.run_turn(phrase)
            self.assertEqual(config.SETTINGS["style"], "therapist", phrase)
            self.assertIn("slow", res["reply"].lower(), phrase)
            self.chat.assert_not_called()

    def test_coding_mode_and_cloud_route(self):
        agent.run_turn("switch to coding mode")
        self.assertEqual(config.SETTINGS["style"], "coding")
        self.chat.assert_not_called()
        agent.run_turn("switch to cloud")
        self.assertEqual(config.SETTINGS["mode"], "cloud")

    def test_mixed_style_still_uses_the_model(self):
        res = agent.run_turn("switch to therapist mode and help me calm down")
        self.assertEqual(config.SETTINGS["style"], "therapist")
        self.assertEqual(res["reply"], "model-reply")
        self.chat.assert_called()

    def test_plain_coding_request_does_not_switch(self):
        agent.run_turn("help me code this function")
        self.assertEqual(config.SETTINGS["style"], "default")
        self.chat.assert_called()

    def test_therapist_prompt(self):
        config.SETTINGS["style"] = "therapist"
        prompt = agent.system_prompt()
        self.assertIn("not a clinician", prompt)
        self.assertIn("988", prompt)
        self.assertIn("therapist", STYLES)

    def test_home_command_skips_model(self):
        with patch("smarthome.execute", return_value={"ok": True, "say": "Turned on bedroom lights."}) as ex:
            res = agent.run_turn("turn on the bedroom lights")
        self.chat.assert_not_called()
        self.assertEqual(res["reply"], "Turned on bedroom lights.")
        self.assertEqual(ex.call_args[0][0]["action"], "on")
        self.assertEqual(res["route"], "direct:smarthome")

    def test_shortcut_wins_over_literal_phrase(self):
        memory.teach_command("turn on the lights", "Say goodnight only.")
        res = agent.run_turn("turn on the lights")
        self.chat.assert_called()
        users = [m for m in self.chat.call_args[0][1] if m["role"] == "user"]
        self.assertIn("goodnight", users[-1]["content"])
        self.assertEqual(res["reply"], "model-reply")

    def test_vault_phrase_skips_model(self):
        res = agent.run_turn("what's my github password")
        self.chat.assert_not_called()
        self.assertIn("Vault", res["reply"])
        res = agent.run_turn("open the vault")
        self.assertIn("never see", res["reply"])

    def test_screen_text_only_fallback(self):
        with patch("llm.vision_backend", return_value=(None, llm.VISION_HELP)):
            res = agent.run_turn("what is on my screen?", image="data:image/jpeg;base64,AAAA")
        self.assertIn("text-only", res["reply"])
        self.chat.assert_not_called()

    def test_screen_sends_image_to_vision_model(self):
        with patch("llm.vision_backend", return_value=("cloud", "cloud:openai vision")), \
                patch("llm.is_online", return_value=True):
            res = agent.run_turn("what is this?", image="data:image/jpeg;base64,AAAA")
        self.assertEqual(res["reply"], "model-reply")
        users = [m for m in self.chat.call_args[0][1] if m["role"] == "user"]
        content = users[-1]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg"))


class SpeechTests(unittest.TestCase):
    def test_code_scripts_and_paths_are_not_spoken(self):
        spoken, had = voice.clean_for_speech(
            "Done\n```bash\npython ~/lumi-local/app.py\n```\nSee models/x.gguf and ~/lumi-local/start-lumi.sh")
        self.assertTrue(had)
        self.assertNotIn("app.py", spoken)
        self.assertNotIn("python", spoken)
        self.assertNotIn("gguf", spoken)
        self.assertNotIn("start-lumi.sh", spoken)
        self.assertIn("code on screen", spoken)
        self.assertIn("Done", spoken)

    def test_shell_safety_unchanged(self):
        self.assertTrue(tools.needs_confirm("rm -rf ~/x"))
        self.assertFalse(tools.needs_confirm("echo hi"))
        with self.assertRaises(PermissionError):
            tools.safe_path("vault.enc")


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self._settings = dict(config.SETTINGS)

    def tearDown(self):
        config.SETTINGS.clear()
        config.SETTINGS.update(self._settings)

    def test_routes_exist(self):
        paths = {getattr(r, "path", "") for r in app.app.routes}
        for p in ("/api/voice/status", "/api/stt/audio", "/api/tts/speak", "/api/screen",
                  "/api/vault/unlock", "/api/vault/lock", "/api/smarthome/devices", "/api/smarthome/discover"):
            self.assertIn(p, paths)

    def test_voice_and_screen_handlers(self):
        self.assertIn("speaking", app.voice_status())
        self.assertFalse(app.voice_status()["speaking"])
        empty = app.stt_audio({"audio": ""})
        self.assertEqual(empty.status_code, 400)
        missing = app.stt_audio({"audio": base64.b64encode(b"abc").decode()})
        self.assertEqual(missing.status_code, 500)
        self.assertIn("whisper", missing.body.decode().lower())
        with patch("voice.transcribe_audio", return_value="turn on the lights"):
            self.assertEqual(app.stt_audio({"audio": "aGk="})["text"], "turn on the lights")
        info = app.screen_info()
        self.assertIn("vision", info)
        with patch("agent.run_turn", return_value={"reply": "Run it\n```\nls ~/x.sh\n```", "route": "local",
                                                    "steps": 0, "events": [], "pending": None}) as run:
            res = app.chat({"message": "look", "image": "data:image/png;base64,AAAA", "speak": False})
        self.assertIn("ls ~/x.sh", res["reply"])
        self.assertNotIn("x.sh", res["spoken"])
        self.assertIn("code on screen", res["spoken"])
        self.assertTrue(run.call_args.kwargs["image"].startswith("data:image/png"))
        self.assertEqual(app.screen({"image": ""})["error"], "no image")

    def test_style_setting(self):
        res = app.settings({"style": "therapist"})
        self.assertEqual(res["settings"]["style"], "therapist")
        self.assertEqual(config.SETTINGS["style"], "therapist")

    def test_ui_has_live_therapist_screen_and_vault(self):
        html = (config.ROOT / "ui" / "index.html").read_text()
        for s in ('id="live"', "Listening", "therapist", "getDisplayMedia", 'id="vault"',
                  "speechSynthesis", "webkitSpeechRecognition", "Interrupt", "Master password",
                  'id="tvoice"', "en-US-AvaNeural", "Do not speak this greeting"):
            self.assertIn(s, html)

    def test_edge_voice_is_primary_and_quiet(self):
        self.assertIn("en-US-AvaNeural", voice.VOICES)
        self.assertEqual(voice.resolve_voice("nope"), "en-US-AvaNeural")
        self.assertEqual(voice.resolve_voice("en-US-JennyNeural"), "en-US-JennyNeural")
        config.SETTINGS["tts_engine"] = "edge"
        config.SETTINGS["tts_voice"] = "en-US-AvaNeural"
        with patch("agent.run_turn", return_value={"reply": "Hello.", "route": "local", "steps": 0,
                                                    "events": [], "pending": None}), \
                patch("voice.speak") as sp:
            app.chat({"message": "hi", "speak": True})
        sp.assert_not_called()
        saved = app.settings({"tts_voice": "en-US-JennyNeural", "tts_engine": "edge"})
        self.assertEqual(saved["settings"]["tts_voice"], "en-US-JennyNeural")
        with patch("voice.synth_edge", return_value=b"ID3abc"):
            ok = app.tts({"text": "Hello.", "engine": "edge", "voice": "en-US-AvaNeural"})
        self.assertEqual(ok.media_type, "audio/mpeg")
        self.assertEqual(ok.body, b"ID3abc")
        with patch("voice.synth_edge", return_value=None):
            missing = app.tts({"text": "Hello.", "engine": "edge"})
        self.assertEqual(missing.status_code, 404)
        mod = types.ModuleType("edge_tts")

        class FakeComm:
            def __init__(self, text, voice, rate="+0%"):
                self.voice, self.rate = voice, rate

            async def stream(self):
                yield {"type": "audio", "data": b"mp3"}

        mod.Communicate = FakeComm
        with patch.dict(sys.modules, {"edge_tts": mod}):
            self.assertEqual(voice.synth_edge("Hello there", "en-US-JennyNeural"), b"mp3")
        with patch("voice.synth_edge", return_value=None), patch("voice.speak") as reminder:
            voice.announce("Reminder: water")
        reminder.assert_called()

    def test_http_localhost(self):
        from fastapi.testclient import TestClient
        with TestClient(app.app, base_url=f"http://127.0.0.1:{config.PORT}") as client:
            status = client.get("/api/voice/status")
            self.assertEqual(status.status_code, 200)
            self.assertIn("speaking", status.json())
            screen = client.get("/api/screen")
            self.assertEqual(screen.status_code, 200)
            audio = client.post("/api/stt/audio", json={"audio": ""})
            self.assertEqual(audio.status_code, 400)
            locked = client.post("/api/vault/lock", json={})
            self.assertEqual(locked.status_code, 200)
            self.assertFalse(locked.json()["unlocked"])
            self.assertEqual(locked.headers.get("cache-control"), "no-store")


class SmartHomeTests(unittest.TestCase):
    def test_parse_commands(self):
        self.assertEqual(smarthome.match_direct("turn on the lights")["action"], "on")
        self.assertEqual(smarthome.match_direct("turn on the lights")["target"], "lights")
        self.assertEqual(smarthome.match_direct("turn off living room")["target"], "living room")
        dim = smarthome.match_direct("dim bedroom lights to 30%")
        self.assertEqual((dim["action"], dim["target"], dim["level"]), ("dim", "bedroom lights", 30))
        self.assertEqual(smarthome.match_direct("dim the bedroom lights to 30 percent")["level"], 30)
        nest = smarthome.match_direct("set nest to 72")
        self.assertEqual(nest["action"], "set_temperature")
        self.assertEqual(nest["level"], 72)
        self.assertEqual(smarthome.match_direct("check thermostat")["action"], "status")
        self.assertIsNone(smarthome.match_direct("help me code this function"))

    def test_unconfigured_is_guidance(self):
        with patch("smarthome.load_devices", return_value=[]), \
                patch("smarthome._ha_ready", return_value=False), \
                patch("smarthome._sdm_ready", return_value=False):
            res = smarthome.execute({"action": "on", "target": "lights"})
        self.assertFalse(res["ok"])
        self.assertIn("smarthome_devices.json", res["say"])

    def test_public_devices_hide_keys(self):
        with patch("smarthome.load_devices", return_value=[
                {"name": "bedroom", "local_key": "SECRETKEY", "type": "light", "ip": "10.0.0.2"}]):
            pub = smarthome.public_devices()
        self.assertNotIn("SECRETKEY", json.dumps(pub))
        self.assertEqual(pub[0]["ip"], "10.0.0.2")

    def test_tuya_local_and_cloud_fallback(self):
        mod = types.ModuleType("tinytuya")
        seen = {}

        class Device:
            def __init__(self, i, ip, key):
                seen["init"] = (i, ip, key)

            def set_version(self, v):
                seen["ver"] = v

            def set_socketTimeout(self, t):
                pass

            def turn_on(self, sw=1):
                seen["sw"] = sw
                return {"dps": {str(sw): True}}

        mod.Device = Device
        sys.modules["tinytuya"] = mod
        dev = {"name": "bedroom lights", "type": "light", "protocol": "tuya", "id": "abc",
               "ip": "10.0.0.8", "local_key": "kk", "version": 3.3}
        try:
            res = smarthome._tuya_local(dev, {"action": "on"})
        finally:
            sys.modules.pop("tinytuya", None)
        self.assertTrue(res["ok"])
        self.assertEqual(seen["init"][0], "abc")
        self.assertEqual(seen["sw"], 1)
        self.assertIn("bedroom", res["say"])

        with patch("smarthome._tuya_local", side_effect=ImportError("no tinytuya")), \
                patch("smarthome._tuya_cloud_ready", return_value=True), \
                patch("smarthome._tuya_cloud", return_value={"ok": True, "say": "Turned on bedroom lights."}) as cloud:
            res = smarthome._tuya(dev, {"action": "on"})
        self.assertTrue(res["ok"])
        cloud.assert_called_once()

    def test_sign_shape(self):
        with patch.dict(os.environ, {"TUYA_CLOUD_ACCESS_ID": "cid", "TUYA_CLOUD_ACCESS_SECRET": "sec"}):
            sig = smarthome._tuya_sign("GET", "/v1.0/token?grant_type=1", "", None, "1000")
        self.assertEqual(sig, sig.upper())
        self.assertEqual(len(sig), 64)

    def test_nest_setpoint_is_celsius(self):
        dev = {"name": "nest", "type": "thermostat", "protocol": "google_sdm",
               "device_name": "enterprises/p/devices/d"}
        with patch("smarthome._sdm_ready", return_value=True), \
                patch("smarthome._google_token", return_value="tok"), \
                patch("smarthome._sdm_device", return_value={"traits": {
                    "sdm.devices.traits.ThermostatMode": {"mode": "HEAT"}}}), \
                patch("smarthome.requests.post") as post:
            post.return_value.ok = True
            post.return_value.content = b"{}"
            post.return_value.json.return_value = {}
            res = smarthome._sdm_apply(dev, {"action": "set_temperature", "level": 72, "unit": "f"})
        self.assertTrue(res["ok"], res)
        body = post.call_args.kwargs["json"]
        self.assertIn("SetHeat", body["command"])
        self.assertAlmostEqual(body["params"]["heatCelsius"], 22.2, places=1)
        self.assertIn("72", res["say"])

    def test_home_assistant_dim(self):
        dev = {"name": "living room", "type": "light", "protocol": "homeassistant",
               "entity_id": "light.living_room"}
        with patch("smarthome._ha_ready", return_value=True), patch("smarthome._ha") as ha:
            res = smarthome._apply(dev, {"action": "dim", "level": 30})
        self.assertTrue(res["ok"], res)
        self.assertEqual(ha.call_args[0][0], "post")
        self.assertIn("turn_on", ha.call_args[0][1])
        self.assertEqual(ha.call_args[0][2]["brightness_pct"], 30)

    def test_tool_handler_and_discover_note(self):
        with patch("smarthome.execute", return_value={"ok": True, "say": "Turned off living room."}):
            raw = tools.call("smarthome", {"action": "off", "target": "living room"}, {})
        self.assertIn("Turned off", raw)
        with patch("smarthome._ha_ready", return_value=False), \
                patch("smarthome._sdm_ready", return_value=False), \
                patch("smarthome._tuya_cloud_ready", return_value=False), \
                patch("smarthome._lan_scan", return_value=[]):
            # Force the import branch without scanning the LAN if tinytuya happens to be present.
            info = smarthome.discover()
        self.assertTrue(info["ok"])
        self.assertTrue(info["notes"])
        self.assertFalse(any("local_key" in d for d in info["tuya_lan"] + info["tuya_cloud"]))


if __name__ == "__main__":
    unittest.main()
