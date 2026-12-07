#!/usr/bin/env python3
"""GPU-host helper. Invoked over SSH with stdin kept open by the controller."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading


_child = None
_lock_file = None
MP4_COPY_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3", "alac"}


class WorkerError(Exception):
    pass


def _disconnect():
    global _child
    while os.read(0, 4096):
        pass
    child = _child
    if child is not None and child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    os._exit(1)


def run(args, capture=False):
    global _child
    _child = subprocess.Popen(args, start_new_session=True,
                              pass_fds=(_lock_file.fileno(),),
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=None)
    out, _ = _child.communicate()
    if _child.returncode:
        raise WorkerError(f"{args[0]} failed (exit status {_child.returncode})")
    return (out or b"").decode()


def probe(path):
    return json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
                           "-of", "json", str(path)], capture=True))


def video_info(path):
    streams = probe(path)["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    return video


def main():
    global _lock_file
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["chunk", "assemble"])
    parser.add_argument("directory")
    parser.add_argument("--clip", type=int)
    parser.add_argument("--chunk", type=int)
    parser.add_argument("--clips", type=int)
    parser.add_argument("--counts")
    parser.add_argument("--fps")
    parser.add_argument("--blend", action="store_true")
    parser.add_argument("--scale", type=int, choices=[2, 3, 4], default=4)
    parser.add_argument("--model", default="realesrgan-x4plus")
    parser.add_argument("--model-dir", default="/opt/realesrgan/models")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.model):
        raise WorkerError("Invalid model name")
    if args.model in {"realesrgan-x4plus", "realesrgan-x4plus-anime", "realesrnet-x4plus"} and args.scale != 4:
        raise WorkerError("This model requires scale 4")
    if not os.path.isabs(args.model_dir):
        raise WorkerError("Model directory must be absolute")
    root = Path(args.directory)
    _lock_file = (root / ".gpu-worker.lock").open("a+b")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise WorkerError("Remote GPU job is still running") from exc
    threading.Thread(target=_disconnect, daemon=True).start()
    if args.operation == "chunk":
        if not Path(args.model_dir).is_dir():
            raise WorkerError("Model directory does not exist")
        if args.clip is None or args.chunk is None or min(args.clip, args.chunk) < 0:
            raise WorkerError("Invalid chunk")
        src = root / f"clip-{args.clip:04d}" / f"chunk-{args.chunk:05d}.mkv"
        folder = src.parent
        frames = folder / f"frames-{args.chunk:05d}"
        enlarged = folder / f"enlarged-{args.chunk:05d}"
        # Clear abandoned frames, never input or completed outputs.
        import shutil
        shutil.rmtree(frames, ignore_errors=True)
        shutil.rmtree(enlarged, ignore_errors=True)
        frames.mkdir()
        enlarged.mkdir()
        fps = args.fps or ""
        if not re.fullmatch(r"[1-9][0-9]*/[1-9][0-9]*", fps):
            raise WorkerError("Invalid frame rate")
        output = folder / f"up-{args.chunk:05d}.mp4"
        partial = folder / f"up-{args.chunk:05d}.partial.mp4"
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:v:0",
             "-vsync", "0", str(frames / "%08d.png")])
        run(["realesrgan-ncnn-vulkan", "-i", str(frames), "-o", str(enlarged),
             "-n", args.model, "-m", args.model_dir, "-s", str(args.scale), "-f", "png"])
        if len(list(frames.glob("*.png"))) != len(list(enlarged.glob("*.png"))) or not list(enlarged.glob("*.png")):
            raise WorkerError("Upscaled frame count does not match input")
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-framerate", fps,
             "-i", str(enlarged / "%08d.png"), "-c:v", "libx264", "-pix_fmt", "yuv420p",
             "-crf", "18", str(partial)])
        os.replace(partial, output)
        shutil.rmtree(frames)
        shutil.rmtree(enlarged)
    else:
        if not args.clips or args.clips < 1:
            raise WorkerError("Invalid clip count")
        if not args.counts or not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", args.counts):
            raise WorkerError("Invalid expected chunk counts")
        counts = [int(x) for x in args.counts.split(",")]
        if len(counts) != args.clips:
            raise WorkerError("Chunk count does not match clip count")
        clips = []
        video_durations = []
        dimensions = None
        audio_info = []
        for i in range(args.clips):
            original = root / f"clip-{i:04d}" / "original"
            audio = next((s for s in probe(original)["streams"] if s["codec_type"] == "audio"), None)
            audio_info.append(audio)
        audio_shapes = {(a.get("codec_name"), a.get("sample_rate"), a.get("channels"),
                         a.get("channel_layout")) for a in audio_info if a}
        needs_normalized_audio = (args.blend or
                                  any(a and a.get("codec_name") not in MP4_COPY_AUDIO_CODECS
                                      for a in audio_info) or
                                  (any(audio_info) and (not all(audio_info) or len(audio_shapes) != 1)))
        for i in range(args.clips):
            folder = root / f"clip-{i:04d}"
            chunks = sorted(folder.glob("up-[0-9][0-9][0-9][0-9][0-9].mp4"))
            expected = [folder / f"up-{n:05d}.mp4" for n in range(counts[i])]
            if chunks != expected:
                raise WorkerError("Missing or unexpected upscaled chunks")
            for chunk in chunks:
                info = video_info(chunk)
                shape = (info["width"], info["height"], info["codec_name"],
                         info.get("pix_fmt"), info.get("r_frame_rate"))
                if dimensions is None:
                    dimensions = shape
                if shape != dimensions:
                    raise WorkerError("All clips must have compatible dimensions and frame rates")
            listing = folder / "chunks.txt"
            listing.write_text("".join(f"file '{p.name}'\n" for p in chunks))
            video = folder / "joined.mp4"
            run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "1",
                 "-i", str(listing), "-c", "copy", str(video)])
            video_durations.append(float(probe(video)["format"]["duration"]))
            original = folder / "original"
            has_audio = bool(audio_info[i])
            merged = folder / "merged.mp4"
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video)]
            if has_audio:
                cmd += ["-i", str(original), "-map", "0:v:0", "-map", "1:a:0"]
            elif needs_normalized_audio:
                duration = probe(video)["format"]["duration"]
                cmd += ["-f", "lavfi", "-t", str(duration), "-i",
                        "anullsrc=channel_layout=stereo:sample_rate=48000",
                        "-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-c:v", "copy"]
            if needs_normalized_audio:
                cmd += ["-c:a", "aac", "-ar", "48000", "-ac", "2"]
            elif has_audio:
                cmd += ["-c:a", "copy"]
            cmd += [str(merged)]
            run(cmd)
            clips.append(merged)
        partial = root / "result.partial.mp4"
        if args.blend and len(clips) > 1:
            durations = video_durations
            if any(d <= 1 for d in durations):
                raise WorkerError("Clips must be longer than the one-second blend")
            command = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
            for clip in clips:
                command += ["-i", str(clip)]
            filters = []
            for i in range(len(clips)):
                filters += [f"[{i}:v]settb=AVTB,setpts=PTS-STARTPTS,format=yuv420p[v{i}]",
                            f"[{i}:a]asetpts=PTS-STARTPTS[a{i}]"]
            video, audio = "v0", "a0"
            offset = durations[0] - 1
            for i in range(1, len(clips)):
                filters += [f"[{video}][v{i}]xfade=transition=fade:duration=1:offset={offset:.6f}[vx{i}]",
                            f"[{audio}][a{i}]acrossfade=d=1[ax{i}]"]
                video, audio = f"vx{i}", f"ax{i}"
                offset += durations[i] - 1
            command += ["-filter_complex", ";".join(filters), "-map", f"[{video}]", "-map", f"[{audio}]",
                        "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", str(partial)]
            run(command)
        else:
            listing = root / "clips.txt"
            listing.write_text("".join(f"file 'clip-{i:04d}/merged.mp4'\nduration {video_durations[i]:.6f}\n"
                                       for i in range(len(clips))))
            run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "1",
                 "-i", str(listing), "-c", "copy", str(partial)])
        os.replace(partial, root / "result.mp4")


if __name__ == "__main__":
    try:
        main()
    except WorkerError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("GPU worker failed; check host configuration.", file=sys.stderr)
        sys.exit(1)
