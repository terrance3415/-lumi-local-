"""Owner authentication for Lumi Local.

Passkeys use WebAuthn with required user verification. PIN fallback is PBKDF2-HMAC-SHA256;
only the salt and derived key are persisted. Sessions are opaque, in-memory, HttpOnly cookies.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

import config

STORE = Path(config.env("LUMI_AUTH_FILE", str(config.ROOT / "data" / "auth.json")))
COOKIE = "lumi_session"
SESSION_SECONDS = max(60, int(config.env("LUMI_AUTH_TIMEOUT_SECONDS", "900")))
PIN_ITERATIONS = 600_000
_sessions = {}
_challenges = {}
_failures = {}
_RP_NAME = "Lumi Local"


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _read():
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(STORE)


def enabled():
    return bool(_read().get("enabled"))


def status(token=None):
    data = _read()
    return {"enabled": bool(data.get("enabled")), "configured": bool(data.get("pin")),
            "passkey_enrolled": bool(data.get("credentials")),
            "authenticated": is_authenticated(token), "timeout_seconds": SESSION_SECONDS}


def _derive(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PIN_ITERATIONS, dklen=32)


def setup_pin(pin):
    data = _read()
    if data.get("enabled") or data.get("pin"):
        return {"ok": False, "error": "Authentication is already configured."}
    if not isinstance(pin, str) or not (6 <= len(pin) <= 128) or not pin.isdigit():
        return {"ok": False, "error": "Choose a numeric PIN of 6 to 128 digits."}
    salt = secrets.token_bytes(16)
    data.update({"enabled": True, "pin": {"salt": _b64(salt), "hash": _b64(_derive(pin, salt)),
                                         "iterations": PIN_ITERATIONS}, "credentials": []})
    _write(data)
    return {"ok": True}


def _rate_limited(key):
    now = time.time()
    attempts = [t for t in _failures.get(key, []) if now - t < 300]
    _failures[key] = attempts
    return len(attempts) >= 8


def _bad_attempt(key):
    _failures.setdefault(key, []).append(time.time())


def login_pin(pin, client_key="local"):
    data = _read()
    if not data.get("enabled") or not data.get("pin"):
        return {"ok": False, "error": "Authentication is not configured."}
    if _rate_limited(client_key):
        return {"ok": False, "error": "Too many attempts. Wait five minutes."}
    record = data["pin"]
    try:
        actual = _derive(str(pin), _unb64(record["salt"]))
        valid = hmac.compare_digest(actual, _unb64(record["hash"]))
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        _bad_attempt(client_key)
        return {"ok": False, "error": "Incorrect PIN."}
    _failures.pop(client_key, None)
    return {"ok": True, "token": create_session()}


def create_session():
    token = secrets.token_urlsafe(32)
    _sessions[hashlib.sha256(token.encode()).hexdigest()] = time.time() + SESSION_SECONDS
    return token


def is_authenticated(token):
    if not token:
        return False
    key = hashlib.sha256(token.encode()).hexdigest()
    expiry = _sessions.get(key, 0)
    if expiry <= time.time():
        _sessions.pop(key, None)
        return False
    _sessions[key] = time.time() + SESSION_SECONDS
    return True


def clear_session(token):
    if token:
        _sessions.pop(hashlib.sha256(token.encode()).hexdigest(), None)


def _webauthn():
    try:
        from webauthn import (generate_registration_options, generate_authentication_options,
                              verify_registration_response, verify_authentication_response,
                              options_to_json)
        from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, AuthenticatorAttachment,
                                               ResidentKeyRequirement, UserVerificationRequirement,
                                               PublicKeyCredentialDescriptor)
        return locals()
    except ImportError as exc:
        raise RuntimeError("Install the optional 'webauthn' package to use passkeys; PIN remains available.") from exc


def _origin(request):
    host = request.headers.get("host", "")
    if host not in {f"localhost:{config.PORT}", f"127.0.0.1:{config.PORT}"}:
        raise ValueError("Use http://localhost:%d for passkey enrollment and sign-in." % config.PORT)
    # WebAuthn's RP ID must be a domain, not an IP literal. localhost is the local-only RP.
    if host.startswith("127.0.0.1:"):
        raise ValueError("Open Lumi at http://localhost:%d to use device fingerprint/passkeys." % config.PORT)
    return f"http://localhost:{config.PORT}", "localhost"


def registration_options(request, user_name="owner"):
    w = _webauthn()
    origin, rp_id = _origin(request)
    challenge = secrets.token_bytes(32)
    _challenges["register"] = (challenge, time.time() + 180, origin, rp_id)
    options = w["generate_registration_options"](
        rp_id=rp_id, rp_name=_RP_NAME, user_name=user_name,
        user_id=secrets.token_bytes(16),
        authenticator_selection=w["AuthenticatorSelectionCriteria"](
            authenticator_attachment=w["AuthenticatorAttachment"].PLATFORM,
            resident_key=w["ResidentKeyRequirement"].PREFERRED,
            user_verification=w["UserVerificationRequirement"].REQUIRED),
    )
    # Keep the library-generated challenge so its exact bytes are verified.
    _challenges["register"] = (options.challenge, time.time() + 180, origin, rp_id)
    return json.loads(w["options_to_json"](options))


def verify_registration(request, credential):
    w = _webauthn()
    pending = _challenges.pop("register", None)
    if not pending or pending[1] < time.time():
        raise ValueError("Enrollment expired. Try again.")
    challenge, _, origin, rp_id = pending
    verification = w["verify_registration_response"](
        credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
        expected_origin=origin, require_user_verification=True)
    data = _read()
    credentials = data.setdefault("credentials", [])
    credential_id = _b64(verification.credential_id)
    if any(c.get("id") == credential_id for c in credentials):
        raise ValueError("That passkey is already enrolled.")
    credentials.append({"id": credential_id, "public_key": _b64(verification.credential_public_key),
                        "sign_count": verification.sign_count})
    data["enabled"] = True
    _write(data)
    return {"ok": True, "passkey_enrolled": True}


def authentication_options(request):
    w = _webauthn()
    origin, rp_id = _origin(request)
    data = _read()
    credentials = data.get("credentials", [])
    if not credentials:
        raise ValueError("No passkey enrolled. Sign in with your PIN.")
    allow = [w["PublicKeyCredentialDescriptor"](id=_unb64(c["id"])) for c in credentials]
    options = w["generate_authentication_options"](
        rp_id=rp_id, allow_credentials=allow,
        user_verification=w["UserVerificationRequirement"].REQUIRED)
    _challenges["authenticate"] = (options.challenge, time.time() + 180, origin, rp_id)
    return json.loads(w["options_to_json"](options))


def verify_authentication(request, credential):
    w = _webauthn()
    pending = _challenges.pop("authenticate", None)
    if not pending or pending[1] < time.time():
        raise ValueError("Sign-in expired. Try again.")
    challenge, _, origin, rp_id = pending
    data = _read()
    credential_id = credential.get("id")
    record = next((c for c in data.get("credentials", []) if c.get("id") == credential_id), None)
    if not record:
        raise ValueError("Unknown passkey.")
    result = w["verify_authentication_response"](
        credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
        expected_origin=origin, credential_public_key=_unb64(record["public_key"]),
        credential_current_sign_count=int(record.get("sign_count", 0)),
        require_user_verification=True)
    record["sign_count"] = result.new_sign_count
    _write(data)
    return {"ok": True, "token": create_session()}
