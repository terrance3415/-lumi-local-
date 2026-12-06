"""Phone access over a mocked adb. No device required."""
import json
import os
import unittest
from unittest.mock import patch

import phone_access
import tools

UI_A = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node text="Cash out" content-desc="" bounds="[0,80][400,160]">
    <node text="Transfer history" content-desc="" bounds="[0,200][800,280]"/>
    <node text="" content-desc="Back" bounds="[0,0][80,80]"/>
  </node>
  <node text="$20 to Bank" content-desc="" bounds="[40,400][600,480]"/>
</hierarchy>
"""
UI_B = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node text="Transfer history" bounds="[0,80][800,160]"/>
  <node text="$5 to Shop" bounds="[40,300][600,380]"/>
</hierarchy>
"""


class ParseTests(unittest.TestCase):
    def test_ui_lines_in_order(self):
        self.assertEqual(phone_access.ui_lines(UI_A), ["Cash out", "Transfer history", "Back", "$20 to Bank"])

    def test_bounds_center(self):
        self.assertEqual(phone_access._bounds_center("[10,20][30,60]"), (20, 40))


class AdbTests(unittest.TestCase):
    def setUp(self):
        self._pause = phone_access.SCROLL_PAUSE
        self._open_pause = phone_access.OPEN_PAUSE
        phone_access.SCROLL_PAUSE = 0
        phone_access.OPEN_PAUSE = 0
        self.env = patch.dict(os.environ, {"ADB_PORT": "37123", "ADB_HOST": "127.0.0.1"}, clear=False)
        self.env.start()
        self.calls = []
        self.xmls = [UI_A, UI_B, UI_B]
        self.online = True

        def fake(args, timeout=25, binary=False):
            self.calls.append(list(args))
            if args[:1] == ["devices"]:
                line = "127.0.0.1:37123\tdevice\n" if self.online else ""
                return 0, "List of devices attached\n" + line, ""
            if args[:1] == ["connect"]:
                self.online = False
                return 0, "failed to connect", ""
            if binary:
                return 0, b"\x89PNG\r\n\x1a\n", b""
            if "pm" in args and "list" in args:
                return 0, "package:com.bank.cashout\npackage:com.android.settings\n", ""
            if "monkey" in args:
                return 0, "Events injected: 1\n", ""
            if "uiautomator" in args:
                return 0, "UI hierchary dumped to: /sdcard/lumi-ui.xml\n", ""
            if "cat" in args:
                return 0, self.xmls.pop(0), ""
            if "wm" in args:
                return 0, "Physical size: 1080x2640\n", ""
            if "input" in args:
                return 0, "", ""
            return 0, "", ""

        self.adb = patch("phone_access._adb", side_effect=fake).start()
        self.which = patch("phone_access.shutil.which", return_value="/usr/bin/adb").start()

    def tearDown(self):
        phone_access.SCROLL_PAUSE = self._pause
        phone_access.OPEN_PAUSE = self._open_pause
        self.env.stop()
        self.adb.stop()
        self.which.stop()

    def test_status_online_and_not_paired(self):
        ok = phone_access.status()
        self.assertTrue(ok["ok"])
        self.assertIn("37123", ok["serial"])
        self.online = False
        with patch.dict(os.environ, {"ADB_PORT": ""}, clear=False):
            missing = phone_access.status()
        self.assertFalse(missing["ok"])
        self.assertIn("setup-phone-access.sh", missing["say"])
        stale = phone_access.status()
        self.assertFalse(stale["ok"])
        self.assertIn("setup-phone-access.sh", stale["error"])
        self.assertTrue(any(c[:1] == ["connect"] for c in self.calls))

    def test_open_uses_monkey(self):
        res = phone_access.open_app("cash out")
        self.assertTrue(res["ok"])
        self.assertEqual(res["package"], "com.bank.cashout")
        monkey = next(c for c in self.calls if "monkey" in c)
        self.assertIn("com.bank.cashout", monkey)
        self.assertIn("-p", monkey)

    def test_read_scrolls_and_dedupes(self):
        res = phone_access.read_screen("cashout", scrolls=1)
        self.assertEqual(res["package"], "com.bank.cashout")
        self.assertEqual(res["lines"], ["Cash out", "Transfer history", "Back", "$20 to Bank", "$5 to Shop"])
        self.assertEqual(res["lines"].count("Transfer history"), 1)
        swipes = [c for c in self.calls if "swipe" in c]
        self.assertEqual(len(swipes), 1)

    def test_tap_uses_bounds(self):
        res = phone_access.tap_text("Transfer history")
        self.assertTrue(res["ok"])
        self.assertEqual((res["x"], res["y"]), (400, 240))

    def test_tool_schema_and_dispatch(self):
        schema = next(s for s in tools.SCHEMAS if s["function"]["name"] == "phone")
        props = schema["function"]["parameters"]["properties"]
        self.assertTrue(props)
        self.assertIn("action", props)
        self.assertIn("phone", tools.REGISTRY)
        with patch.dict(os.environ, {"ADB_PORT": ""}, clear=False):
            raw = tools.call("phone", {"action": "status"}, {})
        body = json.loads(raw)
        self.assertFalse(body["ok"])
        self.assertIn("setup-phone-access.sh", body["say"])
        raw = tools.call("phone", {"action": "read", "target": "cash out", "scrolls": 1}, {})
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertIn("$5 to Shop", body["text"])
        self.assertEqual(body["text"].count("Transfer history"), 1)


if __name__ == "__main__":
    unittest.main()
