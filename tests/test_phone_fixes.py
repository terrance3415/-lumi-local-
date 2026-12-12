"""Phone bugs: Gemini tool schemas, .env parsing, Termux STT errors, startup, cloud error text."""
import os
import pathlib
import stat
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import agent
import config
import llm
import memory
import tools
import voice


class ToolSchemaTests(unittest.TestCase):
    def test_no_empty_properties_for_gemini(self):
        for schema in tools.SCHEMAS:
            params = schema["function"].get("parameters")
            if params is not None:
                self.assertTrue(params.get("properties"), schema["function"]["name"])
        for name in ("read_ideas", "list_commands"):
            fn = next(s["function"] for s in tools.SCHEMAS if s["function"]["name"] == name)
            self.assertNotIn("parameters", fn)

    def test_openai_strips_empty_properties_and_keeps_real_ones(self):
        sent = {}

        class Resp:
            ok = True
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}

        def post(url, json=None, headers=None, timeout=None):
            sent.update(json or {})
            return Resp()

        incoming = [
            {"type": "function", "function": {"name": "read_ideas", "description": "ideas",
                                              "parameters": {"type": "object", "properties": {}, "required": []}}},
            {"type": "function", "function": {"name": "read_file", "description": "read",
                                              "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                             "required": ["path"]}}},
        ]
        with patch("llm.requests.post", side_effect=post):
            llm._openai("https://generativelanguage.googleapis.com/v1beta/openai", "k", "gemini-2.5-flash",
                        [{"role": "user", "content": "hi"}], incoming, 5)
        by_name = {t["function"]["name"]: t["function"] for t in sent["tools"]}
        self.assertNotIn("parameters", by_name["read_ideas"])
        self.assertEqual(by_name["read_file"]["parameters"]["properties"]["path"]["type"], "string")

    def test_anthropic_keeps_empty_object_schema(self):
        anth = {t["name"]: t for t in llm._anthropic_tools(tools.SCHEMAS)}
        for name in ("read_ideas", "list_commands"):
            self.assertEqual(anth[name]["input_schema"], {"type": "object", "properties": {}})

    def test_gemini_400_is_not_truncated(self):
        detail = ("x" * 280) + " properties: should be non-empty for OBJECT type model gemini-2.5-flash"

        class Resp:
            ok = False
            status_code = 400
            text = detail

        with patch("llm.requests.post", return_value=Resp()):
            with self.assertRaises(RuntimeError) as caught:
                llm._openai("https://generativelanguage.googleapis.com/v1beta/openai", "k", "gemini", [], None, 5)
        self.assertIn("should be non-empty for OBJECT type", str(caught.exception))
        self.assertGreater(len(str(caught.exception)), 300)


class EnvTests(unittest.TestCase):
    def test_inline_comment_and_later_line_wins(self):
        text = textwrap.dedent("""
            # comment
            CLOUD_MODEL= # optional override of the provider's default model
            GROQ_API_KEY=
            LOCAL_BACKEND=llama            # llama | ollama | none
            QUOTED="keep # this"
            GROQ_API_KEY=gsk-real
        """)
        got = config._parse_env_text(text)
        self.assertEqual(got["CLOUD_MODEL"], "")
        self.assertEqual(got["LOCAL_BACKEND"], "llama")
        self.assertEqual(got["QUOTED"], "keep # this")
        self.assertEqual(got["GROQ_API_KEY"], "gsk-real")

    def test_process_env_beats_file_and_later_file_line_fills_gap(self):
        key_proc, key_file = "LUMI_TEST_PROC_KEY", "LUMI_TEST_FILE_KEY"
        os.environ[key_proc] = "from-process"
        path = pathlib.Path(tempfile.mkdtemp()) / ".env"
        path.write_text(f"{key_proc}=from-file\n{key_file}=\n{key_file}=from-file\n")
        try:
            config._load_env(path)
            self.assertEqual(os.environ[key_proc], "from-process")
            self.assertEqual(os.environ[key_file], "from-file")
        finally:
            os.environ.pop(key_proc, None)
            os.environ.pop(key_file, None)


class ListenTests(unittest.TestCase):
    def setUp(self):
        self._stt = config.SETTINGS.get("stt_engine")
        config.SETTINGS["stt_engine"] = "termux"

    def tearDown(self):
        config.SETTINGS["stt_engine"] = self._stt

    def _hear(self, stdout, code=0):
        result = type("Result", (), {"returncode": code, "stdout": stdout})()
        with patch("voice.shutil.which", return_value="/usr/bin/termux-speech-to-text"), \
                patch("voice.subprocess.run", return_value=result):
            return voice.listen()

    def test_error_no_match_is_silence(self):
        self.assertEqual(self._hear("ERROR: ERROR_NO_MATCH\n"), "")
        self.assertEqual(self._hear("ERROR_NO_MATCH"), "")
        self.assertEqual(self._hear("error: no speech"), "")
        self.assertEqual(self._hear("hello", code=1), "")

    def test_real_speech_is_kept(self):
        self.assertEqual(self._hear("turn on the lights\n"), "turn on the lights")


class CloudNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._cmd = memory.COMMANDS
        memory.COMMANDS = pathlib.Path(self.tmp.name) / "commands.json"
        patch("memory.add_message").start()
        patch("memory.history", return_value=[]).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        memory.COMMANDS = self._cmd
        self.tmp.cleanup()

    def test_cloud_failure_keeps_260_chars(self):
        err = "E" * 300

        def chat(backend, *args, **kwargs):
            if backend == "cloud":
                raise RuntimeError(err)
            return {"content": "local ok", "tool_calls": []}

        with patch("llm.route", return_value=("cloud", False, "cloud:gemini")), patch("llm.chat", side_effect=chat):
            res = agent.run_turn("hello there")
        self.assertIn("(" + "E" * 260 + ")", res["route"])
        self.assertNotIn("E" * 261, res["route"])
        self.assertEqual(res["reply"], "local ok")


class StartScriptTests(unittest.TestCase):
    def _run(self, mode):
        src = pathlib.Path(__file__).resolve().parents[1] / "start-termux.sh"
        tmp = pathlib.Path(tempfile.mkdtemp())
        script = tmp / "start-termux.sh"
        script.write_text(src.read_text())
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        bindir = tmp / "bin"
        bindir.mkdir()
        llama_log = tmp / "llama.args"
        started = tmp / "llama.started"
        ran = tmp / "python.ran"
        (bindir / "llama-server").write_text(
            "#!/bin/sh\necho \"$*\" > \"$LLAMA_LOG\"\ntouch \"$LLAMA_STARTED\"\nexit 0\n")
        (bindir / "curl").write_text("#!/bin/sh\n[ -f \"$LLAMA_STARTED\" ] && exit 0\nexit 1\n")
        (bindir / "python").write_text("#!/bin/sh\necho ran > \"$RUN_LOG\"\nexit 0\n")
        for name in ("llama-server", "curl", "python"):
            (bindir / name).chmod(0o755)
        env = os.environ.copy()
        env.update({
            "PATH": str(bindir) + os.pathsep + env.get("PATH", ""),
            "LUMI_MODE": mode,
            "LOCAL_BACKEND": "llama",
            "MODEL_FILE": "models/x.gguf",
            "LLAMA_LOG": str(llama_log),
            "LLAMA_STARTED": str(started),
            "RUN_LOG": str(ran),
            "HOME": str(tmp),
        })
        for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                    "OPENROUTER_API_KEY", "CLOUD_API_KEY"):
            env.pop(key, None)
        subprocess.run(["bash", str(script)], cwd=tmp, env=env, timeout=20, check=True)
        return llama_log, ran

    def test_cloud_skips_llama_and_local_uses_eight_k_context(self):
        text = (pathlib.Path(__file__).resolve().parents[1] / "start-termux.sh").read_text()
        self.assertIn('-np 1 -c 8192 -t 4 --jinja', text)
        self.assertNotIn('--cache-ram 0', text)
        skipped, ran = self._run("cloud")
        self.assertFalse(skipped.exists())
        self.assertTrue(ran.exists())
        used, _ = self._run("local")
        args = used.read_text()
        self.assertIn("-np 1", args)
        self.assertIn("-c 8192", args)
        self.assertNotIn("--cache-ram 0", args)

    def test_private_server_mode_skips_llama(self):
        skipped, ran = self._run("private_server")
        self.assertFalse(skipped.exists())
        self.assertTrue(ran.exists())

    def test_start_script_is_executable(self):
        path = pathlib.Path(__file__).resolve().parents[1] / "start-termux.sh"
        self.assertTrue(os.access(path, os.X_OK))


if __name__ == "__main__":
    unittest.main()
