import json
import hashlib
import io
import ctypes
import errno
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import upscale_pipeline as pipeline


ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".upscale-test-work"


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class PipelineFixtures(unittest.TestCase):
    def setUp(self):
        if SCRATCH.exists():
            self.fail(f"Refusing to overwrite {SCRATCH}")
        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        (SCRATCH / "models").mkdir()
        fake = SCRATCH / "realesrgan-ncnn-vulkan"
        fake.write_text("#!/usr/bin/env python3\nimport pathlib, shutil, sys\n"
                        "a=sys.argv; src=pathlib.Path(a[a.index('-i')+1]); "
                        "dst=pathlib.Path(a[a.index('-o')+1]); "
                        "assert pathlib.Path(a[a.index('-m')+1]).is_dir(); "
                        "[shutil.copyfile(f,dst/f.name) for f in src.glob('*.png')]\n")
        fake.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{SCRATCH}:{os.environ['PATH']}")

    def command(self, *args):
        return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def remote(self, *args, success=True):
        if args[0] == "chunk" and "--model-dir" not in args:
            args = (*args, "--model-dir", str(SCRATCH / "models"))
        proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/upscale_gpu_worker.py"), *map(str, args)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)
        proc.wait(timeout=60)
        error = proc.stderr.read().decode()
        proc.stdin.close()
        proc.stdout.close()
        proc.stderr.close()
        if success:
            self.assertEqual(proc.returncode, 0, error)
        else:
            self.assertNotEqual(proc.returncode, 0)
        return error

    def fixture(self, index, audio):
        folder = SCRATCH / f"clip-{index:04d}"
        folder.mkdir()
        original = folder / "original"
        cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=30000/1001",
               "-t", "2.1"]
        if audio:
            cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2.1"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if audio:
            cmd += ["-c:a", "wmav2" if audio == "wmav2" else "aac"]
        cmd += ["-f", "matroska", str(original)]
        self.command(*cmd)
        self.command("ffmpeg", "-v", "error", "-i", str(original), "-map", "0:v:0", "-c", "copy",
                     str(folder / "chunk-00000.mkv"))
        self.remote("chunk", SCRATCH, "--clip", index, "--chunk", 0, "--fps", "30000/1001")
        return folder

    def test_exact_frame_rate_and_concat_mixed_audio(self):
        self.fixture(0, True)
        self.fixture(1, False)
        self.remote("assemble", SCRATCH, "--clips", 2, "--counts", "1,1")
        result = json.loads(self.command("ffprobe", "-v", "error", "-show_streams", "-show_format",
                                         "-of", "json", str(SCRATCH / "result.mp4")).stdout)
        video = next(s for s in result["streams"] if s["codec_type"] == "video")
        self.assertEqual(video["r_frame_rate"], "30000/1001")
        self.assertTrue(any(s["codec_type"] == "audio" for s in result["streams"]))
        self.assertGreater(float(result["format"]["duration"]), 3.8)
        self.assertIn("Missing or unexpected", self.remote("assemble", SCRATCH, "--clips", 2,
                                                            "--counts", "2,1", success=False))

    def test_blend(self):
        self.fixture(0, True)
        self.fixture(1, False)
        self.remote("assemble", SCRATCH, "--clips", 2, "--counts", "1,1", "--blend")
        duration = float(self.command("ffprobe", "-v", "error", "-show_entries", "format=duration",
                                      "-of", "default=nw=1:nk=1", str(SCRATCH / "result.mp4")).stdout)
        self.assertGreater(duration, 2.8)
        self.assertLess(duration, 3.7)

    def test_mp4_incompatible_audio_is_normalized(self):
        self.fixture(0, "wmav2")
        self.remote("assemble", SCRATCH, "--clips", 1, "--counts", "1")
        probe = json.loads(self.command("ffprobe", "-v", "error", "-select_streams", "a:0",
                                        "-show_entries", "stream=codec_name", "-of", "json",
                                        str(SCRATCH / "result.mp4")).stdout)
        self.assertEqual(probe["streams"][0]["codec_name"], "aac")

    def test_remote_unexpected_errors_do_not_emit_tracebacks(self):
        error = self.remote("chunk", SCRATCH / "private-missing-path", "--clip", 0,
                            "--chunk", 0, "--fps", "5/1", success=False)
        self.assertIn("GPU worker failed", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn("private-missing-path", error)

    def test_compatible_aac_is_copied(self):
        folder = self.fixture(0, True)
        self.remote("assemble", SCRATCH, "--clips", 1, "--counts", "1")
        def audio_bytes(path):
            return self.command("ffmpeg", "-v", "error", "-i", str(path),
                                "-map", "0:a:0", "-c", "copy", "-f", "adts", "pipe:1").stdout
        self.assertEqual(audio_bytes(folder / "original"), audio_bytes(SCRATCH / "result.mp4"))

    def test_split_transfer_verification_and_resume(self):
        source = SCRATCH / "source with spaces.mp4"
        self.command("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=10", "-t", "3.2", "-c:v", "libx264",
                     "-g", "10", "-sc_threshold", "0", str(source))
        remote_root = SCRATCH / "remote"
        remote_root.mkdir()
        film = {"path": str(source), "metadata": {"inputs": [str(source)]}, "blend": False}
        original_run = pipeline._run
        bad_pull = [True]
        executions = []
        deleted = []
        yields = []

        def mapped(path):
            return remote_root / path.removeprefix("/gpu/").lstrip("/")

        def ssh(film_id, ssh_args, host, argv, keep_stdin=False):
            if argv[0] == "mkdir":
                mapped(argv[-1]).mkdir(parents=True, exist_ok=True)
            elif argv[0] == "sha256sum":
                path = mapped(argv[-1])
                if not path.exists():
                    raise RuntimeError("missing")
                return hashlib.sha256(path.read_bytes()).hexdigest() + "  file\n"
            elif argv[0] == "rm":
                deleted.append(argv[-1])
                mapped(argv[-1]).unlink(missing_ok=True)
            elif argv[0] == "python3":
                args = argv[2:]
                args[0] = str(mapped(args[0]))
                args[2] = str(mapped(args[2]))
                if args[1] == "chunk":
                    args[args.index("--model-dir") + 1] = str(SCRATCH / "models")
                    executions.append(args[args.index("--chunk") + 1])
                self.remote(*args[1:])
            return ""

        def run(film_id, argv, keep_stdin=False, timeout=None):
            if argv[0] != "rsync":
                return original_run(film_id, argv, keep_stdin, timeout)
            src, dst = argv[-2:]
            src = mapped(src.split(":", 1)[1]) if src.startswith("gpu:") else Path(src)
            dst = mapped(dst.split(":", 1)[1]) if dst.startswith("gpu:") else Path(dst)
            shutil.copyfile(src, dst)
            if bad_pull[0] and src.name == "result.mp4":
                dst.write_bytes(b"corrupted")
            return ""

        def update(film_id, **kwargs):
            film.update(kwargs)

        settings = ("gpu", "/gpu", 4, 1, "realesrgan-x4plus", ["ssh"])
        env = {"LUMI_UPSCALE_WORK_DIR": str(SCRATCH / "work"),
               "UPSCALE_DELIVER_DIR": str(SCRATCH / "delivery"),
               "LUMI_UPSCALE_REMOTE_CLEANUP": "false"}
        with patch.object(pipeline.queue, "get_film", return_value=film), \
             patch.object(pipeline.queue, "get_control", return_value=None), \
             patch.object(pipeline.queue, "yield_to_other_jobs", side_effect=lambda: yields.append(True), create=True), \
             patch.object(pipeline.queue, "update_film", side_effect=update), \
             patch.object(pipeline, "_settings", return_value=settings), \
             patch.object(pipeline.shutil, "which", return_value="/usr/bin/tool"), \
             patch.object(pipeline, "_ssh", side_effect=ssh), \
             patch.object(pipeline, "_run", side_effect=run), patch.dict(os.environ, env):
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                pipeline.run(1)
            self.assertEqual(deleted, [])
            chunks = film["metadata"]["upscale_pipeline"]["clips"][0]["chunks"]
            self.assertGreater(len(chunks), 1)
            self.assertEqual(executions, [str(i) for i in range(len(chunks))])
            self.assertEqual(len(yields), len(chunks))
            bad_pull[0] = False
            result = pipeline.run(1)
            self.assertTrue(Path(result).is_file())
            self.assertEqual(executions, [str(i) for i in range(len(chunks))])
            self.assertEqual(len(yields), 2 * len(chunks))
            self.assertEqual(len(deleted), 1)
            self.assertTrue(deleted[0].endswith("/result.mp4"))
            self.assertEqual(film["stage"], "done")

    def test_disconnect_stops_remote_upscaler(self):
        folder = SCRATCH / "clip-0000"
        folder.mkdir()
        self.command("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=5", "-t", "1",
                     "-c:v", "libx264", str(folder / "chunk-00000.mkv"))
        marker = SCRATCH / "pid"
        executable = SCRATCH / "realesrgan-ncnn-vulkan"
        executable.write_text(f"#!/usr/bin/env python3\nimport os,time\n"
                              f"open({str(marker)!r},'w').write(str(os.getpid()))\ntime.sleep(60)\n")
        executable.chmod(0o755)
        proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/upscale_gpu_worker.py"),
                                 "chunk", str(SCRATCH), "--clip", "0", "--chunk", "0",
                                 "--fps", "5/1", "--model-dir", str(SCRATCH / "models")],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=self.env)
        try:
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            error = self.remote("chunk", SCRATCH, "--clip", 0, "--chunk", 0,
                                "--fps", "5/1", success=False)
            self.assertIn("Remote GPU job is still running", error)
            proc.stdin.close()
            proc.wait(timeout=10)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()

    def test_remote_lock_survives_worker_crash(self):
        folder = SCRATCH / "clip-0000"
        folder.mkdir()
        self.command("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=5", "-t", "1",
                     "-c:v", "libx264", str(folder / "chunk-00000.mkv"))
        marker = SCRATCH / "pid"
        executable = SCRATCH / "realesrgan-ncnn-vulkan"
        executable.write_text(f"#!/usr/bin/env python3\nimport os,time\n"
                              f"open({str(marker)!r},'w').write(str(os.getpid()))\ntime.sleep(60)\n")
        executable.chmod(0o755)
        proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/upscale_gpu_worker.py"),
                                 "chunk", str(SCRATCH), "--clip", "0", "--chunk", "0",
                                 "--fps", "5/1", "--model-dir", str(SCRATCH / "models")],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=self.env)
        pid = None
        try:
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            proc.kill()
            proc.wait(timeout=5)
            error = self.remote("chunk", SCRATCH, "--clip", 0, "--chunk", 0,
                                "--fps", "5/1", success=False)
            self.assertIn("Remote GPU job is still running", error)
        finally:
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()


class SafetyTests(unittest.TestCase):
    def test_subprocess_stderr_is_local_only_not_in_job_payload(self):
        import memory
        import worker
        import upscale_queue as queue

        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        source = SCRATCH / "film.mp4"
        source.touch()
        diagnostics = io.StringIO()
        secret = "PRIVATE-REMOTE-PATH-AND-CREDENTIAL"
        command = [sys.executable, "-c",
                   f"import sys; sys.stderr.write('x'*8000+'Traceback: {secret}'); sys.exit(9)"]
        with patch.object(memory, "DB", SCRATCH / "queue.db"), \
             patch.object(worker, "write_heartbeat"), patch("sys.stderr", diagnostics):
            job = queue.create_job(str(source))
            with patch.object(pipeline, "run", side_effect=lambda fid: pipeline._run(fid, command)):
                self.assertEqual(worker._process_upscale(), "queued")
            stored = queue.get_job(job["id"])
        exposed = json.dumps(stored)
        self.assertNotIn(secret, exposed)
        self.assertNotIn("Traceback", exposed)
        self.assertIn("subprocess failed (exit status 9)", exposed)
        self.assertIn(secret, diagnostics.getvalue())
        self.assertLess(len(diagnostics.getvalue()), 4200)

    def test_rejects_timestamp_drift_and_nonzero_start(self):
        info = {"streams": [{"codec_type": "video", "avg_frame_rate": "30/1",
                              "r_frame_rate": "30/1", "start_time": "0"}]}
        timestamps = "\n".join(f"{i * 0.034:.6f}" for i in range(10))
        with patch.object(pipeline, "_run", side_effect=[json.dumps(info), timestamps]):
            with self.assertRaisesRegex(ValueError, "Variable frame rate"):
                pipeline._probe(1, Path("video.mp4"))
        info["streams"][0]["start_time"] = "0.1"
        with patch.object(pipeline, "_run", return_value=json.dumps(info)):
            with self.assertRaisesRegex(ValueError, "timestamps"):
                pipeline._probe(1, Path("video.mp4"))

    def test_invalid_remote_settings(self):
        with patch.dict(os.environ, {"UPSCALE_HOST": "host;touch bad", "UPSCALE_REMOTE_DIR": "/safe"}, clear=False):
            with self.assertRaises(ValueError):
                pipeline._settings()
        with patch.dict(os.environ, {"UPSCALE_HOST": "host", "UPSCALE_REMOTE_DIR": "/safe/../bad"}, clear=False):
            with self.assertRaises(ValueError):
                pipeline._settings()

    def test_ssh_timeouts_and_host_key_checks(self):
        env = {"UPSCALE_HOST": "gpu.example", "UPSCALE_USER": "worker", "UPSCALE_PORT": "2222",
               "UPSCALE_KEY": "", "UPSCALE_REMOTE_DIR": "/srv/gpu"}
        with patch.dict(os.environ, env):
            host, _, _, _, _, ssh = pipeline._settings()
        self.assertEqual(host, "worker@gpu.example")
        for option in ("StrictHostKeyChecking=yes", "ConnectTimeout=15",
                       "ServerAliveInterval=15", "ServerAliveCountMax=3"):
            self.assertIn(option, ssh)
        self.assertEqual(ssh[-2:], ["-p", "2222"])

    def test_model_scale_and_remote_directory_validation(self):
        env = {"UPSCALE_HOST": "gpu", "UPSCALE_REMOTE_DIR": "/srv/gpu"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(pipeline._settings()[2], 4)
            self.assertEqual(pipeline._model_dir(), "/opt/realesrgan/models")
            os.environ["LUMI_UPSCALE_SCALE"] = "2"
            with self.assertRaises(ValueError):
                pipeline._settings()
            os.environ["LUMI_UPSCALE_MODEL"] = "realesr-animevideov3"
            self.assertEqual(pipeline._settings()[2], 2)
            os.environ["UPSCALE_MODEL_DIR"] = "/models/../bad"
            with self.assertRaises(ValueError):
                pipeline._model_dir()

    def test_remote_stage_specific_timeout(self):
        env = {"LUMI_UPSCALE_CHUNK_TIMEOUT": "123", "LUMI_UPSCALE_ASSEMBLE_TIMEOUT": "234",
               "LUMI_UPSCALE_COMMAND_TIMEOUT": "17"}
        with patch.dict(os.environ, env), patch.object(pipeline, "_run", return_value="") as run:
            pipeline._ssh(1, ["ssh"], "gpu", ["python3", "/worker", "chunk", "/job"], True)
            self.assertEqual(run.call_args.args[-1], 123)
            pipeline._ssh(1, ["ssh"], "gpu", ["python3", "/worker", "assemble", "/job"], True)
            self.assertEqual(run.call_args.args[-1], 234)
            pipeline._ssh(1, ["ssh"], "gpu", ["sha256sum", "/file"])
            self.assertEqual(run.call_args.args[-1], 17)

    def test_yield_rechecks_pause(self):
        with patch.object(pipeline.queue, "get_control", side_effect=[None, "pause"]), \
             patch.object(pipeline.queue, "yield_to_other_jobs", create=True) as yield_work:
            with self.assertRaises(pipeline.Stopped):
                pipeline._yield(1)
            yield_work.assert_called_once()

    def test_publish_never_overwrites(self):
        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        src, dest = SCRATCH / "part", SCRATCH / "result"
        src.write_text("new")
        dest.write_text("old")
        with self.assertRaises(FileExistsError):
            pipeline._publish(src, dest)
        self.assertEqual(dest.read_text(), "old")
        dest.unlink()
        pipeline._publish(src, dest)
        self.assertEqual(dest.read_text(), "new")

    def test_exclusive_copy_fallback_resumes(self):
        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        src, dest = SCRATCH / "part", SCRATCH / "result"
        src.write_bytes(b"a" * (2 * 1024 * 1024))
        meta = {"upscale_pipeline": {}}
        with patch.object(pipeline.ctypes, "CDLL", return_value=object()), \
             patch.object(pipeline, "_update"), \
             patch.object(pipeline, "_check", side_effect=[None, None, pipeline.Stopped()]):
            with self.assertRaises(pipeline.Stopped):
                pipeline._publish(src, dest, 1, meta)
        self.assertLess(dest.stat().st_size, src.stat().st_size)
        with patch.object(pipeline.ctypes, "CDLL", return_value=object()), \
             patch.object(pipeline, "_update"), patch.object(pipeline, "_check"):
            pipeline._publish(src, dest, 1, meta)
        self.assertEqual(dest.read_bytes(), src.read_bytes())

    def test_unsupported_rename_uses_exclusive_copy(self):
        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        src, dest = SCRATCH / "part", SCRATCH / "result"
        src.write_text("verified")

        class UnsupportedRename:
            def __call__(self, *args):
                ctypes.set_errno(errno.EOPNOTSUPP)
                return -1

        class Libc:
            renameat2 = UnsupportedRename()

        with patch.object(pipeline.ctypes, "CDLL", return_value=Libc()), \
             patch.object(pipeline, "_update"), patch.object(pipeline, "_check"):
            pipeline._publish(src, dest, 1, {"upscale_pipeline": {}})
            with self.assertRaises(FileExistsError):
                pipeline._publish(src, dest, 1, {"upscale_pipeline": {}})
        self.assertEqual(dest.read_text(), "verified")

    def test_stop_terminates_subprocess(self):
        with patch.object(pipeline.queue, "get_control", side_effect=[None, "pause"]):
            with self.assertRaises(pipeline.Stopped):
                pipeline._run(1, [sys.executable, "-c", "import time; time.sleep(60)"])

    def test_hard_timeout_terminates_subprocess(self):
        with patch.object(pipeline.queue, "get_control", return_value=None):
            started = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "exceeded"):
                pipeline._run(1, [sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)
            self.assertLess(time.monotonic() - started, 7)

    def test_controller_death_stops_child_before_lock_release(self):
        SCRATCH.mkdir()
        self.addCleanup(shutil.rmtree, SCRATCH)
        lock_path = SCRATCH / "film.lock"
        marker = SCRATCH / "pid"
        child_code = ("import os,signal,time,pathlib; "
                      "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(1), exit(0))); "
                      f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)")
        parent_code = ("import os,fcntl,sys,upscale_pipeline as p; "
                       f"fd=os.open({str(lock_path)!r}, os.O_CREAT|os.O_RDWR,0o600); "
                       "fcntl.flock(fd,fcntl.LOCK_EX); p._context.lock_fd=fd; "
                       "p.queue.get_control=lambda _: None; "
                       f"p._run(1,[sys.executable,'-c',{child_code!r}],timeout=60)")
        proc = subprocess.Popen([sys.executable, "-c", parent_code], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            pid = int(marker.read_text())
            proc.kill()
            proc.wait(timeout=5)
            with lock_path.open("a+b") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for _ in range(100):
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.05)
                else:
                    self.fail("Supervisor did not clean up and release the lock")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
