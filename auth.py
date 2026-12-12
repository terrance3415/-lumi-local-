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
SESSION_SECONDS = max(60, int(config.env("LUMI_AUTH_TIMEOUT_SECONDS", "1800")))
SCHEDULE_MIN_SECONDS = 3600
SCHEDULE_MAX_SECONDS = 12 * 60 * 60
OVERRIDE_MIN_SECONDS = 15 * 60
OVERRIDE_MAX_SECONDS = 12 * 60 * 60
# Fresh-fingerprint window for sensitive actions (bounded so it can't be configured into a standing bypass).
STEPUP_SECONDS = min(300, max(15, int(config.env("LUMI_STEPUP_SECONDS", "60"))))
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
    authenticated = is_authenticated(token)
    session = _sessions.get(hashlib.sha256(token.encode()).hexdigest(), {}) if token else {}
    scheduled_until = session.get("scheduled_until")
    override_until = session.get("override_until")
    return {"enabled": bool(data.get("enabled")), "configured": bool(data.get("pin")),
            "passkey_enrolled": bool(data.get("credentials")),
            "passkey_count": len(data.get("credentials") or []),
            "override_until": override_until if authenticated else None,
            "override_active": bool(authenticated and override_until and override_until > time.time()),
            "override_min_seconds": OVERRIDE_MIN_SECONDS, "override_max_seconds": OVERRIDE_MAX_SECONDS,
            "biometric_fresh": has_biometric(token), "stepup_seconds": STEPUP_SECONDS,
            "authenticated": authenticated, "timeout_seconds": SESSION_SECONDS,
            "schedule_min_seconds": SCHEDULE_MIN_SECONDS,
            "schedule_max_seconds": SCHEDULE_MAX_SECONDS,
            "scheduled_until": scheduled_until if authenticated else None,
            "scheduled_active": bool(authenticated and scheduled_until and scheduled_until > time.time())}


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
    return {"ok": True, "token": create_session("pin")}


def create_session(auth_method="pin"):
    token = secrets.token_urlsafe(32)
    _sessions[hashlib.sha256(token.encode()).hexdigest()] = {
        "expires_at": time.time() + SESSION_SECONDS,
        "scheduled_until": None,
        "override_until": None,
        "biometric_until": 0,
        "auth_method": auth_method,
    }
    return token


def is_authenticated(token):
    if not token:
        return False
    key = hashlib.sha256(token.encode()).hexdigest()
    session = _sessions.get(key)
    if not isinstance(session, dict):
        _sessions.pop(key, None)
        return False
    now = time.time()
    fixed_until = session.get("scheduled_until") or session.get("override_until")
    if fixed_until is not None:
        if fixed_until <= now:
            # Expiry locks Lumi; the owner must verify again.
            _sessions.pop(key, None)
            return False
        # Scheduled and override sessions have absolute deadlines; activity never extends them.
        session["expires_at"] = fixed_until
        return True
    if session.get("expires_at", 0) <= now:
        _sessions.pop(key, None)
        return False
    session["expires_at"] = now + SESSION_SECONDS
    return True


def schedule_session(token, duration_seconds):
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int):
        return {"ok": False, "error": "Choose a valid scheduled duration."}
    if not SCHEDULE_MIN_SECONDS <= duration_seconds <= SCHEDULE_MAX_SECONDS:
        return {"ok": False, "error": "Scheduled authorization must be between 1 and 12 hours."}
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi before scheduling authorization."}
    key = hashlib.sha256(token.encode()).hexdigest()
    session = _sessions[key]
    if session.get("override_until"):
        return {"ok": False, "error": "End the timed override before scheduling."}
    if not consume_biometric(token):
        return _biometric_required("Verify with your enrolled fingerprint/passkey before scheduling unattended access.")
    until = time.time() + duration_seconds
    session["scheduled_until"] = until
    session["expires_at"] = until
    return {"ok": True, "scheduled_until": until, "duration_seconds": duration_seconds}


def cancel_schedule(token):
    """End scheduled authorization by locking Lumi; the owner must verify again to resume."""
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi first."}
    clear_session(token)
    return {"ok": True, "scheduled_active": False, "locked": True}


def scheduled_session(token):
    if not is_authenticated(token):
        return False
    key = hashlib.sha256(token.encode()).hexdigest()
    return bool(_sessions[key].get("scheduled_until"))


def _tid(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _biometric_required(message="This needs a fresh fingerprint check."):
    return {"ok": False, "error": "biometric_required", "message": message}


def grant_biometric(token):
    """Record a fresh biometric proof on a session. Only verified WebAuthn user verification calls this."""
    session = _sessions.get(_tid(token)) if token else None
    if not isinstance(session, dict) or session.get("scheduled_until"):
        return False  # scheduled (Lumi-driven) sessions can never hold a biometric proof
    session["biometric_until"] = time.time() + STEPUP_SECONDS
    return True


def has_biometric(token):
    if not token or not is_authenticated(token):
        return False
    session = _sessions.get(_tid(token), {})
    return (not session.get("scheduled_until")) and session.get("biometric_until", 0) > time.time()


def consume_biometric(token):
    """Single-use check for changes to authentication rules."""
    if not has_biometric(token):
        return False
    _sessions[_tid(token)]["biometric_until"] = 0
    return True


def sensitive_ok(token):
    """Server gate for sensitive data/actions: fresh biometric only. No override, schedule or PIN can satisfy it."""
    return has_biometric(token)


def start_override(token, duration_seconds):
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) \
            or not OVERRIDE_MIN_SECONDS <= duration_seconds <= OVERRIDE_MAX_SECONDS:
        return {"ok": False, "error": "Override must be between 15 minutes and 12 hours."}
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi first."}
    session = _sessions[_tid(token)]
    if session.get("scheduled_until"):
        return _biometric_required("A scheduled session cannot start an override. Verify with your fingerprint.")
    if not consume_biometric(token):
        return _biometric_required("Verify with your enrolled fingerprint/passkey to start a timed override.")
    until = time.time() + duration_seconds
    session["override_until"] = until
    session["expires_at"] = until
    return {"ok": True, "override_until": until, "duration_seconds": duration_seconds}


def cancel_override(token):
    """End the override by locking Lumi (same as ending a schedule)."""
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi first."}
    if not _sessions[_tid(token)].get("override_until"):
        return {"ok": False, "error": "No timed override is active."}
    clear_session(token)
    return {"ok": True, "override_active": False, "locked": True}


def takeover(token):
    """Fingerprint supersedes everything: end every other session (scheduled, override, PIN) and PIN lockouts."""
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi first."}
    session = _sessions[_tid(token)]
    if session.get("scheduled_until"):
        return _biometric_required("A scheduled session cannot take control. Verify with your fingerprint.")
    if not consume_biometric(token):
        return _biometric_required("Verify with your fingerprint to take back control.")
    mine = _tid(token)
    ended = [k for k in _sessions if k != mine]
    for k in ended:
        _sessions.pop(k, None)
    _failures.clear()
    _challenges.clear()
    session["scheduled_until"] = None
    session["override_until"] = None
    session["auth_method"] = "passkey"
    session["expires_at"] = time.time() + SESSION_SECONDS
    return {"ok": True, "sessions_ended": len(ended)}


def remove_passkey(token, credential_id):
    """Passkey management is owner-only: fresh fingerprint, and the last passkey can never be removed."""
    if not is_authenticated(token):
        return {"ok": False, "error": "Unlock Lumi first."}
    if _sessions[_tid(token)].get("scheduled_until"):
        return _biometric_required("A scheduled session cannot manage passkeys.")
    data = _read()
    credentials = data.get("credentials") or []
    if not any(c.get("id") == credential_id for c in credentials):
        return {"ok": False, "error": "Unknown passkey."}
    if len(credentials) <= 1:
        return {"ok": False, "error": "last_passkey", "message": "The last enrolled fingerprint/passkey cannot be removed."}
    if not consume_biometric(token):
        return _biometric_required("Verify with your fingerprint before removing a passkey.")
    data["credentials"] = [c for c in credentials if c.get("id") != credential_id]
    _write(data)
    return {"ok": True, "passkey_count": len(data["credentials"])}


def session_cookie_max_age(token):
    if not token:
        return SESSION_SECONDS
    key = hashlib.sha256(token.encode()).hexdigest()
    session = _sessions.get(key, {})
    until = (session.get("scheduled_until") or session.get("override_until")) if isinstance(session, dict) else None
    if until:
        return max(0, int(until - time.time()))
    return SESSION_SECONDS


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


def verify_registration(request, credential, token=None):
    w = _webauthn()
    if _read().get("credentials") and not consume_biometric(token):
        raise PermissionError("Adding another passkey needs a fresh fingerprint check.")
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
    _verify_assertion(w, pending, credential)
    # Passkey sign-in has no PIN throttle: the fingerprint always gets in.
    return {"ok": True, "token": create_session("passkey")}


def _verify_assertion(w, pending, credential):
    """Verify a WebAuthn assertion with user verification (fingerprint/screen lock) required."""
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


def stepup_options(request, token):
    if not is_authenticated(token):
        raise ValueError("Unlock Lumi first.")
    if _sessions[_tid(token)].get("scheduled_until"):
        raise PermissionError("Scheduled sessions cannot hold a fingerprint proof.")
    w = _webauthn()
    origin, rp_id = _origin(request)
    credentials = _read().get("credentials", [])
    if not credentials:
        raise ValueError("No fingerprint/passkey enrolled yet. Enroll one first.")
    allow = [w["PublicKeyCredentialDescriptor"](id=_unb64(c["id"])) for c in credentials]
    options = w["generate_authentication_options"](
        rp_id=rp_id, allow_credentials=allow,
        user_verification=w["UserVerificationRequirement"].REQUIRED)
    _challenges["stepup:" + _tid(token)] = (options.challenge, time.time() + 120, origin, rp_id)
    return json.loads(w["options_to_json"](options))


def verify_stepup(request, token, credential):
    if not is_authenticated(token):
        raise ValueError("Unlock Lumi first.")
    pending = _challenges.pop("stepup:" + _tid(token), None)
    if not pending or pending[1] < time.time():
        raise ValueError("Fingerprint check expired. Try again.")
    _verify_assertion(_webauthn(), pending, credential)
    if not grant_biometric(token):
        raise PermissionError("Scheduled sessions cannot hold a fingerprint proof.")
    return {"ok": True, "biometric_seconds": STEPUP_SECONDS}
