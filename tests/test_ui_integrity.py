"""ui/index.html must be one document whose inline script parses."""
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "ui" / "index.html"

_STRUCTURAL_TAGS = ("html", "head", "body", "script")
_REQUIRED_MARKERS = (
    'id="live"',
    'id="mic"',
    'id="send"',
    'id="vault"',
    'id="vaultbtn"',
    'id="jobsbtn"',
    'id="paybtn"',
    'id="payments"',
    'id="payamount"',
    'id="payconfirm"',
    'id="paycreate"',
    'id="paycheckstatus"',
    'id="menu"',
    "getDisplayMedia",
    "webkitSpeechRecognition",
    "speechSynthesis",
    "Do not speak this greeting",
    "$('send').onclick",
    "$('mic').onclick",
    "$('live').onclick",
    "$('vaultbtn').onclick=toggleVault",
    "$('jobsbtn').onclick",
    "$('paybtn').onclick",
    "$('paycreate').onclick",
    "$('paycheckstatus').onclick",
    "$('menu').onclick",
    "function closePayments()",
    "function toggleVault()",
    "/api/payments/config",
    "/api/payments/links",
    r"/^\d+(?:\.\d{1,2})?$/",
    "plink_",
    "closePayments();",
)


def _html():
    return HTML_PATH.read_text(encoding="utf-8")


def _tag_count(html, tag):
    return len(re.findall(rf"<{tag}\b", html, flags=re.I))


def _end_count(html, tag):
    return len(re.findall(rf"</{tag}>", html, flags=re.I))


def test_single_html_document():
    html = _html()
    assert html.lstrip().lower().startswith("<!doctype html>")
    for tag in _STRUCTURAL_TAGS:
        assert _tag_count(html, tag) == 1, tag
        assert _end_count(html, tag) == 1, tag
    lower = html.lower()
    positions = [
        lower.find("<!doctype"),
        lower.find("<html"),
        lower.find("<head"),
        lower.find("</head>"),
        lower.find("<body"),
        lower.find("<script"),
        lower.find("</script>"),
        lower.find("</body>"),
        lower.find("</html>"),
    ]
    assert positions == sorted(positions)
    assert all(pos >= 0 for pos in positions)
    assert html.strip().endswith("</html>")
    assert not html[html.lower().rfind("</html>") + len("</html>"):].strip()


def test_ui_controls_stay_wired():
    html = _html()
    for marker in _REQUIRED_MARKERS:
        assert marker in html, marker
    # Vault, jobs, the settings menu, and the payments toggle all dismiss payments.
    assert html.count("closePayments();") >= 4


def test_startup_loads_after_unlock_and_tts_uses_lock_screen():
    html = _html()
    assert "async function initApp()" in html
    assert "appStarted||appStarting" in html  # no double-loading
    refresh = html[html.index("async function refreshAuth()"):html.index("async function setAuthPin()")]
    assert "initApp();" in refresh  # unlock -> refreshAuth -> initial load
    tts = html[html.index("async function fetchAudio"):html.index("function pickBrowserVoice")]
    assert "showAuthLock(true)" in tts and "423" in tts


def test_biometric_override_and_stepup_wiring():
    html = _html()
    for marker in ('id="authoverride"', 'id="authoverridecancel"', 'id="authtakeover"', 'id="overridebanner"',
                   "/api/auth/override/start", "/api/auth/override/cancel", "/api/auth/takeover",
                   "/api/auth/stepup/options", "/api/auth/stepup/verify", "biometric_required",
                   "function stepUpBiometric()"):
        assert marker in html, marker
    api = html[html.index("async function api(path,body,retried)"):html.index("let authInfo=")]
    assert "stepUpBiometric()" in api and "retried" in api  # prompt once, then retry once


def test_inline_script_parses():
    html = _html()
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.I | re.S)
    assert len(scripts) == 1
    script = scripts[0]
    assert script.strip()
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as handle:
        handle.write(script)
        path = handle.name
    try:
        result = subprocess.run(
            ["node", "--check", path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(path).unlink(missing_ok=True)
    assert result.returncode == 0, result.stderr
