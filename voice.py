"""Voice: speech-to-text and text-to-speech (always 1x speed; code is never spoken).

Conversational audio is edge-tts (neural MP3 in the browser). The phone does not
speak on startup. termux-tts-speak is only a last resort.
"""
import asyncio
import base64
import re
import shutil
import subprocess
import tempfile
import time

import config

_proc = None
RATE = "1.0"
VOICES = ("en-US-AvaNeural", "en-US-JennyNeural", "en-US-AriaNeural", "en-US-GuyNeural")
# File paths and script names stay on screen. Spoken text skips them.
_PATH = re.compile(
    r"(?:(?:~|\.{1,2})?(?:/[\w.+@~-]+)+)"
    r"|(?:\b[\w.-]+/[\w./~-]+)"
    r"|\b[\w.-]+\.(?:py|sh|bash|js|mjs|ts|json|md|txt|gguf|onnx|bin|wav|mp3|png|jpe?g|pdf|html|css|ya?ml|toml|service|enc)\b",
    re.I,
)


def clean_for_speech(text):
    """Strip code, scripts, paths, markdown, and URLs. Returns (speakable_text, had_code)."""
    had_code = bool(re.search(r"```", text or ""))
    t = re.sub(r"```.*?(```|$)", " ", text or "", flags=re.S)
    if re.search(r"`[^`]+`", t):
        had_code = True
    t = re.sub(r"`[^`]*`", " ", t)
    t = re.sub(r"https?://\S+", " link ", t)
    t = _PATH.sub(" ", t)
    t = re.sub(r"[*_#>|~]+", "", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)
    t = " ".join(t.split())
    if had_code:
        t = (t + " I put the code on screen.").strip()
    return t, had_code


def stop():
    global _proc
    if _proc and _proc.poll() is None:
        _proc.kill()
    _proc = None


def speaking():
    return _proc is not None and _proc.poll() is None


def resolve_voice(name=None):
    name = name or config.SETTINGS.get("tts_voice") or VOICES[0]
    return name if name in VOICES else VOICES[0]


def synth_edge(text, voice=None):
    """MP3 bytes from edge-tts at 1.0x, or None if the package or network is unavailable."""
    spoken, _ = clean_for_speech(text)
    if not spoken:
        return None
    try:
        import edge_tts
    except ImportError:
        return None
    chosen = resolve_voice(voice)

    async def _run():
        buf = bytearray()
        async for chunk in edge_tts.Communicate(spoken[:3500], chosen, rate="+0%").stream():
            if chunk.get("type") == "audio":
                buf.extend(chunk.get("data") or b"")
        return bytes(buf)

    try:
        data = asyncio.run(_run())
    except Exception:
        return None
    return data or None


def _play_mp3(data):
    player = shutil.which("termux-media-player")
    if not player or not data:
        return False
    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    try:
        tmp.write(data)
        tmp.close()
        subprocess.Popen([player, "play", tmp.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def announce(text):
    """Reminder audio. Neural MP3 when possible; termux-tts only if that cannot play."""
    if _play_mp3(synth_edge(text) or b""):
        return
    speak(text, force=True)


def speak(text, force=False):
    """termux-tts-speak at 1x. Not used for normal replies unless that engine is selected."""
    global _proc
    spoken, _ = clean_for_speech(text)
    use = force or config.SETTINGS["tts_engine"] == "termux"
    if not spoken or not use or not shutil.which("termux-tts-speak"):
        return spoken
    stop()
    _proc = subprocess.Popen(["termux-tts-speak", "-r", RATE], stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _proc.stdin.write(spoken[:3500].encode())
        _proc.stdin.close()
    except OSError:
        pass
    return spoken


def synth_piper(text):
    """Return WAV bytes from Piper, or None if not configured."""
    binary, model = config.env("PIPER_BIN", "piper"), config.env("PIPER_MODEL")
    spoken, _ = clean_for_speech(text)
    if not (shutil.which(binary) and model and spoken):
        return None
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        subprocess.run([binary, "--model", model, "--output_file", f.name], input=spoken[:3500].encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True)
        return open(f.name, "rb").read()


def transcribe_audio(b64, mime="audio/webm"):
    """Whisper fallback for browsers without the Web Speech API. Raises if it isn't configured."""
    raw_b64 = str(b64 or "")
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1]
    if not raw_b64.strip():
        raise RuntimeError("empty audio")
    try:
        raw = base64.b64decode(raw_b64, validate=False)
    except Exception as e:
        raise RuntimeError("bad audio") from e
    if not raw:
        raise RuntimeError("empty audio")
    wbin, model = config.env("WHISPER_BIN", "whisper-cli"), config.env("WHISPER_MODEL")
    if not (shutil.which(wbin) and model and shutil.which("ffmpeg")):
        raise RuntimeError(
            "This browser has no speech recognition, and whisper.cpp is not configured. "
            "Use Chrome for live voice, or set WHISPER_BIN and WHISPER_MODEL (ffmpeg too).")
    with tempfile.TemporaryDirectory() as d:
        src, wav = f"{d}/in.bin", f"{d}/in.wav"
        with open(src, "wb") as f:
            f.write(raw)
        subprocess.run(["ffmpeg", "-y", "-i", src, "-ar", "16000", "-ac", "1", wav],
                       capture_output=True, timeout=30, check=True)
        r = subprocess.run([wbin, "-m", model, "-f", wav, "-nt", "-np"],
                           capture_output=True, text=True, timeout=120)
    return r.stdout.strip()


def listen(seconds=8):
    """Capture one utterance and return text ('' if nothing heard)."""
    if config.SETTINGS["stt_engine"] == "whisper":
        return _listen_whisper(seconds)
    if not shutil.which("termux-speech-to-text"):
        raise RuntimeError("termux-speech-to-text not found (install termux-api + Termux:API app)")
    r = subprocess.run(["termux-speech-to-text"], capture_output=True, text=True, timeout=45)
    text = (r.stdout or "").strip()
    # Silence/noise comes back as "ERROR: ERROR_NO_MATCH" on stdout. That is not a user message.
    if r.returncode != 0 or text.upper().startswith("ERROR"):
        return ""
    return text


def _listen_whisper(seconds):
    wbin, model = config.env("WHISPER_BIN", "whisper-cli"), config.env("WHISPER_MODEL")
    if not (shutil.which(wbin) and model and shutil.which("ffmpeg")):
        raise RuntimeError("whisper.cpp needs WHISPER_BIN, WHISPER_MODEL and ffmpeg")
    with tempfile.TemporaryDirectory() as d:
        raw, wav = f"{d}/in.m4a", f"{d}/in.wav"
        subprocess.run(["termux-microphone-record", "-f", raw, "-l", str(seconds)], timeout=10,
                       capture_output=True)
        time.sleep(seconds + 1)
        subprocess.run(["termux-microphone-record", "-q"], capture_output=True, timeout=10)
        subprocess.run(["ffmpeg", "-y", "-i", raw, "-ar", "16000", "-ac", "1", wav],
                       capture_output=True, timeout=30)
        r = subprocess.run([wbin, "-m", model, "-f", wav, "-nt", "-np"], capture_output=True,
                           text=True, timeout=120)
        return r.stdout.strip()
