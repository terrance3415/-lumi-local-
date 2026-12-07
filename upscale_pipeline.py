"""Local controller for a self-hosted SSH GPU upscaling worker."""
import hashlib
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from fractions import Fraction

import config
import upscale_queue as queue


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
SCRIPT = Path(__file__).parent / "scripts" / "upscale_gpu_worker.py"
SUPERVISOR = Path(__file__).parent / "scripts" / "upscale_process_supervisor.py"
_context = threading.local()
KNOWN_MODEL_SCALES = {
    "realesrgan-x4plus": {4}, "realesrgan-x4plus-anime": {4},
    "realesrnet-x4plus": {4}, "realesr-animevideov3": {2, 3, 4},
}


class Stopped(Exception):
    pass


def _publish(source, destination, film_id=None, metadata=None):
    """Publish without replacing a user file; fall back to a resumable copy."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    has_reservation = bool(metadata and metadata["upscale_pipeline"].get("reservation") and destination.exists())
    if rename is not None and not has_reservation:
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if not rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            return
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError(str(destination))
        if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM):
            raise OSError(error, os.strerror(error), str(destination))
    if film_id is None or metadata is None:
        raise RuntimeError("No-overwrite rename is unavailable")
    # Some Android shared-storage filesystems do not support renameat2. An
    # exclusive file plus a recorded inode allows an interrupted copy to resume.
    state = metadata["upscale_pipeline"]
    reservation = state.get("reservation")
    try:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        stat = os.fstat(fd)
        state["reservation"] = [stat.st_dev, stat.st_ino]
        try:
            _update(film_id, metadata, "verify", 0.99)
        except BaseException:
            os.close(fd)
            try:
                current = destination.lstat()
                if (current.st_dev, current.st_ino) == (stat.st_dev, stat.st_ino):
                    destination.unlink()
            except FileNotFoundError:
                pass
            raise
    except FileExistsError:
        fd = os.open(destination, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        stat = os.fstat(fd)
        if reservation != [stat.st_dev, stat.st_ino]:
            os.close(fd)
            raise FileExistsError(str(destination))
    with os.fdopen(fd, "r+b") as target, source.open("rb") as src:
        while True:
            _check(film_id)
            existing = target.read(1024 * 1024)
            if not existing:
                break
            if existing != src.read(len(existing)):
                raise FileExistsError("Reserved destination was modified")
        while True:
            _check(film_id)
            data = src.read(1024 * 1024)
            if not data:
                break
            target.write(data)
        target.flush()
        os.fsync(target.fileno())


def _check(film_id):
    if queue.get_control(film_id) in ("pause", "cancel"):
        raise Stopped()


def _timeout(name, default):
    value = int(config.env(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive number of seconds")
    return value


def _run(film_id, argv, keep_stdin=False, timeout=None):
    _check(film_id)
    program = argv[0] if argv[0] in {"ffmpeg", "ffprobe", "rsync", "ssh"} else "subprocess"
    if timeout is None:
        if argv[0] == "rsync":
            timeout = _timeout("LUMI_UPSCALE_TRANSFER_TIMEOUT", 21600)
        elif argv[0] == "ffmpeg":
            timeout = _timeout("LUMI_UPSCALE_CHUNK_TIMEOUT", 21600)
        else:
            timeout = _timeout("LUMI_UPSCALE_COMMAND_TIMEOUT", 300)
    lock_fd = getattr(_context, "lock_fd", -1)
    proc = subprocess.Popen([sys.executable, str(SUPERVISOR), str(lock_fd), *argv],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, pass_fds=(lock_fd,) if lock_fd >= 0 else ())
    output = bytearray()
    diagnostics = bytearray()
    threads = []
    def drain(stream, buffer, limit):
        while True:
            try:
                data = os.read(stream.fileno(), 65536)
            except OSError:
                return
            if not data:
                return
            if buffer is None:
                continue
            buffer.extend(data)
            if limit and len(buffer) > limit:
                del buffer[:-limit]
    for stream, buffer, limit in ((proc.stdout, output, None), (proc.stderr, diagnostics, 4096)):
        thread = threading.Thread(target=drain, args=(stream, buffer, limit), daemon=True)
        thread.start()
        threads.append(thread)
    try:
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{program} exceeded {timeout} seconds")
            time.sleep(0.25)
            _check(film_id)
        proc.stdin.close()
        for thread in threads:
            thread.join()
        _check(film_id)
        if proc.returncode:
            raise RuntimeError(f"{program} failed (exit status {proc.returncode})")
        return output.decode(errors="replace")
    except BaseException:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if not proc.stdin.closed:
            proc.stdin.close()
        for thread in threads:
            thread.join(timeout=5)
        if diagnostics:
            text = diagnostics.decode(errors="replace")
            text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
            try:
                print(f"[upscale {program} stderr] {text}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        raise
    finally:
        proc.stdout.close()
        proc.stderr.close()


def _hash(film_id, path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            _check(film_id)
            data = f.read(1024 * 1024)
            if not data:
                return digest.hexdigest()
            digest.update(data)


def _settings():
    host = config.env("UPSCALE_HOST")
    user = config.env("UPSCALE_USER")
    remote = config.env("UPSCALE_REMOTE_DIR")
    port = int(config.env("UPSCALE_PORT", "22"))
    key_value = config.env("UPSCALE_KEY")
    key = Path(key_value).expanduser()
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("UPSCALE_HOST must be a plain SSH hostname or user@hostname")
    if user:
        if "@" in host or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
            raise ValueError("Invalid UPSCALE_USER")
        host = f"{user}@{host}"
    if not 1 <= port <= 65535:
        raise ValueError("Invalid SSH port")
    if key_value and not key.is_file():
        raise ValueError("UPSCALE_KEY must name an existing private key")
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
           "-o", "ServerAliveCountMax=3", "-p", str(port)]
    if key_value:
        ssh += ["-i", str(key.resolve())]
    if (not re.fullmatch(r"/[A-Za-z0-9_./-]+", remote) or
            any(part in (".", "..") for part in remote.split("/")) or remote.rstrip("/") == ""):
        raise ValueError("UPSCALE_REMOTE_DIR must be a safe absolute path")
    remote = remote.rstrip("/")
    scale = int(config.env("LUMI_UPSCALE_SCALE", "4"))
    seconds = int(config.env("LUMI_UPSCALE_CHUNK_SECONDS", "30"))
    model = config.env("LUMI_UPSCALE_MODEL", "realesrgan-x4plus")
    if (scale not in (2, 3, 4) or scale not in KNOWN_MODEL_SCALES.get(model, {2, 3, 4})
            or seconds < 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", model)):
        raise ValueError("Invalid scale, chunk duration or model")
    return host, remote, scale, seconds, model, ssh


def _ssh(film_id, ssh, host, argv, keep_stdin=False):
    if argv[0] == "python3" and "chunk" in argv:
        timeout = _timeout("LUMI_UPSCALE_CHUNK_TIMEOUT", 21600)
    elif argv[0] == "python3" and "assemble" in argv:
        timeout = _timeout("LUMI_UPSCALE_ASSEMBLE_TIMEOUT", 21600)
    else:
        timeout = _timeout("LUMI_UPSCALE_COMMAND_TIMEOUT", 300)
    return _run(film_id, ssh + ["--", host, shlex.join(argv)], keep_stdin, timeout)


def _probe(film_id, path):
    info = json.loads(_run(film_id, ["ffprobe", "-v", "error", "-show_streams", "-show_format",
                                     "-of", "json", str(path)]))
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if not video:
        raise ValueError(f"No video stream: {path}")
    try:
        fps = Fraction(video["avg_frame_rate"])
        if fps <= 0 or fps != Fraction(video["r_frame_rate"]):
            raise ValueError()
        starts = [float(s["start_time"]) for s in info["streams"]
                  if s["codec_type"] in ("audio", "video")]
        if any(abs(start) > 0.002 for start in starts):
            raise ValueError("Nonzero stream timestamps are unsupported")
    except (ValueError, KeyError, ZeroDivisionError) as exc:
        raise ValueError(f"Unsupported frame rate or timestamps: {path}") from exc
    timestamps = _run(film_id, ["ffprobe", "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "frame=best_effort_timestamp_time",
                                "-of", "csv=p=0", str(path)])
    previous = None
    first = None
    count = 0
    for line in timestamps.splitlines():
        value = line.split(",", 1)[0].strip()
        if not value:
            continue
        try:
            timestamp = Fraction(value)
        except ValueError as exc:
            raise ValueError("Missing video timestamps") from exc
        if previous is None:
            if abs(float(timestamp)) > 0.002:
                raise ValueError("Nonzero video timestamps are unsupported")
            first = timestamp
        if previous is not None and abs(float(timestamp - previous - 1 / fps)) > 0.002:
            raise ValueError("Variable frame rate is unsupported")
        if abs(float(timestamp - first - count / fps)) > 0.002:
            raise ValueError("Variable frame rate is unsupported")
        previous = timestamp
        count += 1
    if not count:
        raise ValueError("No video frames")
    return video


def _update(film_id, metadata, stage, progress):
    _check(film_id)
    queue.update_film(film_id, stage=stage, progress=progress, metadata=metadata)


def _yield(film_id):
    _check(film_id)
    queue.yield_to_other_jobs()
    _check(film_id)


def _model_dir():
    path = config.env("UPSCALE_MODEL_DIR", "/opt/realesrgan/models")
    if (not re.fullmatch(r"/[A-Za-z0-9_./-]+", path) or
            any(part in (".", "..") for part in path.split("/")) or path.rstrip("/") == ""):
        raise ValueError("UPSCALE_MODEL_DIR must be a safe absolute path")
    return path.rstrip("/")


def run(film_id):
    """Run a film; return on pause/cancel and raise errors for the queue retry policy."""
    try:
        film_id = int(film_id)
        if film_id < 1:
            raise ValueError("Invalid film ID")
        root = Path(config.env("LUMI_UPSCALE_WORK_DIR", str(Path.home() / "lumi-upscale-work"))).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"film-{film_id}.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Previous film process is still shutting down") from exc
            _context.lock_fd = lock.fileno()
            try:
                return _run_film(film_id)
            finally:
                del _context.lock_fd
    except (Stopped, queue.FilmStopped):
        return None


def _run_film(film_id):
    film = queue.get_film(film_id)
    if not film:
        raise ValueError("Unknown film")
    for tool in ("ffmpeg", "ffprobe", "ssh", "rsync"):
        if not shutil.which(tool):
            raise RuntimeError(f"Required tool not found on PATH: {tool}")
    host, remote_root, scale, seconds, model, ssh = _settings()
    model_dir = _model_dir()
    inputs = [Path(p).expanduser().resolve(strict=True)
              for p in (film.get("metadata") or {}).get("inputs", [film["path"]])]
    if not inputs:
        raise ValueError("No video files found")
    work_root = Path(config.env("LUMI_UPSCALE_WORK_DIR", str(Path.home() / "lumi-upscale-work"))).expanduser().resolve()
    output_root = Path(config.env("UPSCALE_DELIVER_DIR", "/storage/emulated/0/Download/master-fnk-import")).expanduser().resolve()
    meta = dict(film.get("metadata") or {})
    fingerprints = [_hash(film_id, p) for p in inputs]
    signature = {"inputs": [str(p) for p in inputs], "hashes": fingerprints,
                 "scale": scale, "seconds": seconds, "model": model, "model_dir": model_dir, "remote_root": remote_root,
                 "blend": bool(film.get("blend"))}
    old = meta.get("upscale_pipeline") or {}
    token = old.get("token", "") if old.get("signature") == signature else ""
    if not re.fullmatch(r"[a-f0-9]{24}", token):
        token = secrets.token_hex(12)
    local = work_root / f"film-{film_id}-{token}"
    remote = f"{remote_root}/film-{film_id}-{token}"
    output = output_root / f"film-{film_id}-upscaled.mp4"
    if output in inputs:
        raise FileExistsError(f"Destination is an input: {output}")
    if (output.exists() and old.get("signature") == signature and
            old.get("output_path") == str(output) and old.get("output_sha256")):
        if _hash(film_id, output) == old["output_sha256"]:
            _ssh(film_id, ssh, host, ["rm", "-f", "--", f"{remote}/result.mp4"])
            old["stage"] = "done"
            queue.update_film(film_id, stage="done", progress=1.0, output=str(output), metadata=meta)
            return str(output)
    pending_copy = (old.get("signature") == signature and
                    old.get("output_path") == str(output) and old.get("reservation"))
    if output.exists() and not pending_copy:
        raise FileExistsError(f"Destination already exists: {output}")
    local.mkdir(parents=True, exist_ok=True)
    output_root.mkdir(parents=True, exist_ok=True)
    state = old if token == old.get("token") else {
        "token": token, "signature": signature, "local_work": str(local),
        "remote_work": remote, "clips": [], "stage": "validate"}
    meta["upscale_pipeline"] = state
    _update(film_id, meta, "validate", 0)
    shapes = []
    for i, path in enumerate(inputs):
        video = _probe(film_id, path)
        shapes.append((video["width"], video["height"], video["avg_frame_rate"]))
        if shapes[-1] != shapes[0]:
            raise ValueError("All clips must have the same dimensions and frame rate")
        folder = local / f"clip-{i:04d}"
        folder.mkdir(exist_ok=True)
        clip = state["clips"][i] if i < len(state["clips"]) else None
        valid = bool(clip and clip.get("chunks"))
        if valid:
            for entry in clip["chunks"]:
                chunk_path = folder / entry["name"]
                if not chunk_path.is_file() or _hash(film_id, chunk_path) != entry["sha256"]:
                    valid = False
                    break
        if not valid:
            for chunk_path in folder.glob("chunk-*.mkv"):
                chunk_path.unlink()
            _run(film_id, ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path),
                           "-map", "0:v:0", "-c", "copy", "-f", "segment", "-segment_time",
                           str(seconds), "-reset_timestamps", "1", str(folder / "chunk-%05d.mkv")])
            chunks = sorted(folder.glob("chunk-*.mkv"))
            if not chunks:
                raise RuntimeError("Splitting produced no chunks")
            clip = {"source": str(path), "fps": video["avg_frame_rate"],
                    "chunks": [{"name": c.name, "status": "split", "sha256": _hash(film_id, c)} for c in chunks]}
            if i < len(state["clips"]):
                state["clips"][i] = clip
            else:
                state["clips"].append(clip)
        _update(film_id, meta, "split", 0.1)
    rsync = ["rsync", "-ac", "--partial", "--protect-args", "-e", shlex.join(ssh), "--"]
    _ssh(film_id, ssh, host, ["mkdir", "-p", "--", remote])
    _run(film_id, rsync + [str(SCRIPT), f"{host}:{remote}/worker.py"])
    total = sum(len(c["chunks"]) for c in state["clips"])
    completed = 0
    for i, clip in enumerate(state["clips"]):
        target = f"{remote}/clip-{i:04d}"
        _ssh(film_id, ssh, host, ["mkdir", "-p", "--", target])
        _run(film_id, rsync + [clip["source"], f"{host}:{target}/original"])
        for j, chunk in enumerate(clip["chunks"]):
            path = local / f"clip-{i:04d}" / chunk["name"]
            if chunk.get("status") == "done" and chunk.get("output_sha256"):
                verified = False
                try:
                    digest = _ssh(film_id, ssh, host, ["sha256sum", "--", f"{target}/up-{j:05d}.mp4"]).split()[0]
                    verified = digest == chunk["output_sha256"]
                except (RuntimeError, IndexError):
                    pass
                if verified:
                    completed += 1
                    _yield(film_id)
                    continue
            _run(film_id, rsync + [str(path), f"{host}:{target}/{chunk['name']}"])
            chunk["status"] = "processing"
            _update(film_id, meta, "upscale", 0.1 + 0.7 * completed / total)
            _ssh(film_id, ssh, host, ["python3", "-u", f"{remote}/worker.py", "chunk", remote,
                                 "--clip", str(i), "--chunk", str(j), "--scale", str(scale),
                                 "--model", model, "--model-dir", model_dir,
                                 "--fps", clip["fps"]], keep_stdin=True)
            chunk["status"] = "done"
            chunk["output_sha256"] = _ssh(film_id, ssh, host, ["sha256sum", "--", f"{target}/up-{j:05d}.mp4"]).split()[0]
            completed += 1
            _update(film_id, meta, "upscale", 0.1 + 0.7 * completed / total)
            _yield(film_id)
    _update(film_id, meta, "assemble", 0.8)
    assemble = ["python3", "-u", f"{remote}/worker.py", "assemble", remote,
                "--clips", str(len(inputs)), "--counts", ",".join(str(len(c["chunks"])) for c in state["clips"])]
    if film.get("blend"):
        assemble += ["--blend"]
    _ssh(film_id, ssh, host, assemble, keep_stdin=True)
    expected = _ssh(film_id, ssh, host, ["sha256sum", "--", f"{remote}/result.mp4"]).split()[0]
    if not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise RuntimeError("Invalid remote checksum")
    partial = output_root / f".film-{film_id}-{token}.partial.mp4"
    _update(film_id, meta, "download", 0.9)
    _run(film_id, rsync + [f"{host}:{remote}/result.mp4", str(partial)])
    if _hash(film_id, partial) != expected:
        raise RuntimeError("Downloaded file checksum mismatch; remote data retained")
    state["output_path"] = str(output)
    state["output_sha256"] = expected
    _update(film_id, meta, "verify", 0.99)
    _check(film_id)
    _publish(partial, output, film_id, meta)
    if _hash(film_id, output) != expected:
        raise RuntimeError("Published file checksum mismatch")
    _check(film_id)
    _ssh(film_id, ssh, host, ["rm", "-f", "--", f"{remote}/result.mp4"])
    state["sha256"] = expected
    state["stage"] = "done"
    queue.update_film(film_id, stage="done", progress=1.0, output=str(output), metadata=meta)
    if config.env("LUMI_UPSCALE_REMOTE_CLEANUP", "false").lower() in ("1", "true", "yes"):
        try:
            _ssh(film_id, ssh, host, ["rm", "-rf", "--", remote])
        except RuntimeError:
            pass
    return str(output)
