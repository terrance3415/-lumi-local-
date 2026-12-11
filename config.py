"""Config: tiny .env loader + runtime settings + provider table."""
import os
import pathlib

ROOT = pathlib.Path(__file__).parent.resolve()
HOME = pathlib.Path.home().resolve()


def _parse_env_value(raw):
    """Unquote a value and drop unquoted inline comments. `KEY= # note` is empty."""
    v = raw.strip()
    if not v or v[0] == "#":
        return ""
    if v[0] in "\"'":
        end = v.find(v[0], 1)
        if end != -1:
            return v[1:end]
    if "#" in v:
        v = v.split("#", 1)[0].rstrip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _parse_env_text(text):
    """Later assignments win. Returns only keys defined in this text."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k:
            out[k] = _parse_env_value(v)
    return out


def _load_env(path=None):
    """Fill os.environ from a .env file. Real process env wins; later file lines override earlier ones."""
    f = pathlib.Path(path) if path else ROOT / ".env"
    if not f.exists():
        return
    preexisting = set(os.environ)
    for k, v in _parse_env_text(f.read_text()).items():
        if k not in preexisting:
            os.environ[k] = v


_load_env()


def env(key, default=""):
    return os.environ.get(key, default)


HOST = "127.0.0.1"
PORT = int(env("LUMI_PORT", "8765"))

# Local backend: llama.cpp `llama-server` (8080) or Ollama (11434) - both speak /v1.
LOCAL_URL = env("LOCAL_URL", "http://127.0.0.1:8080/v1")
LOCAL_MODEL = env("LOCAL_MODEL", "local")

PRIVATE_SERVER_URL = env("PRIVATE_SERVER_URL", "").rstrip("/")
PRIVATE_SERVER_KEY = env("PRIVATE_SERVER_KEY", "")
ALLOW_THIRD_PARTY_CLOUD = env("LUMI_ALLOW_THIRD_PARTY_CLOUD", "false").strip().lower() in {"1", "true", "yes", "on"}

def normalize_mode(value):
    value = (value or "auto").strip().lower()
    value = {"cloud": "private_server"}.get(value, value)
    return value if value in {"local", "private_server", "auto"} else "auto"


# provider: (base_url, key env var, default model, api style)
PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "anthropic/claude-sonnet-4.5", "openai"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-2.5-flash", "openai"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "llama-3.3-70b-versatile", "openai"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o", "openai"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "claude-sonnet-4-5", "anthropic"),
    "custom": (env("CLOUD_BASE_URL"), "CLOUD_API_KEY", "", "openai"),
}


def cloud_config():
    """Return dict for the configured cloud provider, or None."""
    name = env("CLOUD_PROVIDER").lower()
    names = [name] if name in PROVIDERS else list(PROVIDERS)
    for n in names:
        base, keyvar, model, style = PROVIDERS[n]
        key = env(keyvar) or (env("CLOUD_API_KEY") if name == n else "")
        if key and base:
            return {"name": n, "base": base, "key": key, "style": style,
                    "model": env("CLOUD_MODEL") or model}
    return None


# Mutable runtime settings (changed from the UI).
SETTINGS = {
    "mode": normalize_mode(env("LUMI_MODE", "auto")),  # auto | local | private_server
    "tts_engine": env("TTS_ENGINE", "edge"),    # edge | browser | piper | termux
    "tts_voice": env("TTS_VOICE", "en-US-AvaNeural"),
    "stt_engine": env("STT_ENGINE", "termux"),  # termux | whisper
    "style": "default",                         # default | coding | brainstorm | brief
}
MAX_STEPS_COMPLEX = 15
MAX_STEPS_SIMPLE = 6
OUTPUT_DIR = pathlib.Path(env("LUMI_OUTPUT_DIR", str(HOME / "lumi-output")))


def _int(key, default):
    try:
        return int(env(key, str(default)))
    except ValueError:
        return default


def _float(key, default):
    try:
        return float(env(key, str(default)))
    except ValueError:
        return default


WORKER_NICE = _int("LUMI_WORKER_NICE", 10)
WORKER_OOM_SCORE = _int("LUMI_WORKER_OOM_SCORE", 500)
MAIN_OOM_SCORE = _int("LUMI_MAIN_OOM_SCORE", 0)
WORKER_MIN_FREE_MB = _int("LUMI_WORKER_MIN_FREE_MB", 400)
WORKER_MAX_RSS_MB = _int("LUMI_WORKER_MAX_RSS_MB", 700)
WORKER_MAX_ATTEMPTS = _int("LUMI_WORKER_MAX_ATTEMPTS", 3)
WORKER_POLL_SEC = _float("LUMI_WORKER_POLL_SEC", 2)
WORKER_HANG_SEC = _int("LUMI_WORKER_HANG_SEC", 180)
