"""Voice: speech-to-text and text-to-speech (always 1x speed; code is never spoken)."""
import re
import shutil
import subprocess
import tempfile
import time

import config

_proc = None
RATE = "1.0"


def clean_for_speech(text):
    """Strip code/commands/markdown/URLs. Returns (speakable_text, had_code)."""
    had_code = bool(re.search(r"```", text))
    t = re.sub(r"```.*?(```|$)", " ", text, flags=re.S)
    if re.search(r"`[^`]+`", t):
        had_code = True
    t = re.sub(r"`[^`]*`", " ", t)
    t = re.sub(r"https?://\S+", " link ", t)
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


def speak(text):
    """Speak via termux-tts-speak at 1x (non-blocking). No-op for piper/browser engines."""
    global _proc
    spoken, _ = clean_for_speech(text)
    if not spoken or config.SETTINGS["tts_engine"] != "termux" or not shutil.which("termux-tts-speak"):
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


def listen(seconds=8):
    """Capture one utterance and return text ('' if nothing heard)."""
    if config.SETTINGS["stt_engine"] == "whisper":
        return _listen_whisper(seconds)
    if not shutil.which("termux-speech-to-text"):
        raise RuntimeError("termux-speech-to-text not found (install termux-api + Termux:API app)")
    r = subprocess.run(["termux-speech-to-text"], capture_output=True, text=True, timeout=45)
    return r.stdout.strip()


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
