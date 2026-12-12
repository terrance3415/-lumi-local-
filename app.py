"""Lumi Local - FastAPI server (127.0.0.1 only)."""
import contextlib
import secrets
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

import agent
import config
import jobs
import llm
import memory
import smarthome
import tools
import upscale_queue
import vault
import voice
import auth
from styles import STYLES
from connectors.adapters import StripeCheckoutAdapter, StripeError
from connectors import PaymentApproval


@contextlib.asynccontextmanager
async def lifespan(app):
    memory.init()
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    jobs.start()
    try:
        yield
    finally:
        jobs.stop()


app = FastAPI(title="Lumi Local", lifespan=lifespan)
ORIGINS = {f"http://127.0.0.1:{config.PORT}", f"http://localhost:{config.PORT}"}

# Sensitive data/actions ALWAYS need a fresh fingerprint (WebAuthn user verification), enforced here on the
# server. A timed override, scheduled session, PIN-only session, or Lumi's own tools cannot satisfy or disable it.
SENSITIVE_EXACT = {
    "/api/clear",                    # deletes private chat memory
    "/api/smarthome/devices",        # home device inventory
    "/api/smarthome/discover",       # LAN scan
    "/api/auth/schedule",            # grants unattended access
    "/api/auth/override/start",      # pauses normal authentication
    "/api/auth/takeover",            # ends every other session
    "/api/auth/passkey/remove",      # passkey management
}
SENSITIVE_PREFIXES = ("/api/vault/", "/api/payments/")   # passwords/secrets and money
SENSITIVE_SETTING_KEYS = ("mode", "local_model")          # routing / model configuration


def _is_sensitive(path):
    return path in SENSITIVE_EXACT or path.startswith(SENSITIVE_PREFIXES)


def _biometric_required():
    enrolled = bool(auth.status().get("passkey_enrolled"))
    message = ("This needs a fresh fingerprint check." if enrolled else
               "Enroll your fingerprint/passkey first; sensitive actions can't be done with a PIN alone.")
    return JSONResponse({"error": "biometric_required", "message": message}, status_code=423,
                        headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def guard(request: Request, call_next):
    # Blocks DNS-rebinding and cross-site requests from other pages/apps hitting the local port.
    if request.headers.get("host", "") not in {o.split("//")[1] for o in ORIGINS}:
        return JSONResponse({"error": "bad host"}, status_code=403)
    if request.method != "GET":
        origin = request.headers.get("origin")
        if (origin and origin not in ORIGINS) or "application/json" not in request.headers.get("content-type", ""):
            return JSONResponse({"error": "forbidden"}, status_code=403)
    public_paths = {"/", "/health", "/api/auth/status", "/api/auth/setup", "/api/auth/login",
                    "/api/auth/passkey/login-options", "/api/auth/passkey/verify"}
    if auth.enabled() and request.url.path.startswith("/api/") and request.url.path not in public_paths:
        token = request.cookies.get(auth.COOKIE)
        if not auth.is_authenticated(token):
            return JSONResponse({"error": "authentication_required"}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        if auth.scheduled_session(token):
            scheduled_reads = {"/api/status", "/api/history", "/api/tasks",
                               "/api/voice/status", "/api/screen", "/api/upscale/jobs"}
            schedule_controls = {"/api/auth/logout", "/api/auth/schedule/cancel"}
            if not ((request.method == "GET" and request.url.path in scheduled_reads)
                    or request.url.path in schedule_controls):
                return JSONResponse(
                    {"error": "owner_reauthentication_required",
                     "message": "Scheduled authorization is for background processing and status checks. Unlock again for interactive commands or sensitive actions."},
                    status_code=423, headers={"Cache-Control": "no-store"})
        sensitive = _is_sensitive(request.url.path)
        if request.url.path == "/api/settings" and request.method == "POST":
            try:
                settings_body = await request.json()
            except ValueError:
                settings_body = {}
            sensitive = isinstance(settings_body, dict) and any(k in settings_body for k in SENSITIVE_SETTING_KEYS)
        if sensitive and not auth.sensitive_ok(token):
            return _biometric_required()
        response = await call_next(request)
        # Normal sessions slide with activity; scheduled and override sessions have fixed absolute expiries.
        if request.url.path not in {"/api/auth/logout", "/api/auth/schedule/cancel", "/api/auth/override/cancel"}:
            response.set_cookie(auth.COOKIE, token, max_age=auth.session_cookie_max_age(token), httponly=True,
                                secure=False, samesite="strict", path="/")
        response.headers["Cache-Control"] = "no-store"
        return response
    return await call_next(request)



def _auth_failure_code(result, default=400):
    return 423 if result.get("error") == "biometric_required" else default


def _auth_cookie(response, token):
    response.set_cookie(auth.COOKIE, token, max_age=auth.session_cookie_max_age(token), httponly=True,
                        secure=False, samesite="strict", path="/")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/auth/status")
def auth_status(request: Request):
    return _nostore(auth.status(request.cookies.get(auth.COOKIE)))


@app.post("/api/auth/setup")
def auth_setup(body: dict):
    result = auth.setup_pin(body.get("pin"))
    if not result.get("ok"):
        return _nostore(result, 400)
    return _auth_cookie(_nostore({"ok": True, "authenticated": True}), auth.create_session())


@app.post("/api/auth/login")
def auth_login(body: dict, request: Request):
    result = auth.login_pin(body.get("pin"), request.client.host if request.client else "local")
    if not result.get("ok"):
        return _nostore(result, 401)
    token = result.pop("token")
    return _auth_cookie(_nostore(result), token)


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    auth.clear_session(request.cookies.get(auth.COOKIE))
    response = _nostore({"ok": True})
    response.delete_cookie(auth.COOKIE, path="/", samesite="strict")
    return response


@app.post("/api/auth/schedule")
def auth_schedule(body: dict, request: Request):
    token = request.cookies.get(auth.COOKIE)
    result = auth.schedule_session(token, body.get("duration_seconds"))
    if not result.get("ok"):
        return _nostore(result, _auth_failure_code(result))
    return _auth_cookie(_nostore(result), token)


@app.post("/api/auth/schedule/cancel")
def auth_schedule_cancel(request: Request):
    token = request.cookies.get(auth.COOKIE)
    result = auth.cancel_schedule(token)
    if not result.get("ok"):
        return _nostore(result, 401)
    response = _nostore(result)
    response.delete_cookie(auth.COOKIE, path="/", samesite="strict")
    return response


@app.post("/api/auth/passkey/options")
def auth_passkey_options(request: Request):
    token = request.cookies.get(auth.COOKIE)
    if not auth.is_authenticated(token):
        return _nostore({"error": "Unlock with your PIN before enrolling a passkey."}, 401)
    if auth.status(token)["passkey_enrolled"] and not auth.has_biometric(token):
        return _biometric_required()  # adding more passkeys is owner-only
    try:
        return _nostore(auth.registration_options(request))
    except (ValueError, RuntimeError) as exc:
        return _nostore({"error": str(exc)}, 400)



@app.post("/api/auth/passkey/login-options")
def auth_passkey_login_options(request: Request):
    try:
        return _nostore(auth.authentication_options(request))
    except (ValueError, RuntimeError) as exc:
        return _nostore({"error": str(exc)}, 400)


@app.post("/api/auth/passkey/verify")
def auth_passkey_verify(body: dict, request: Request):
    try:
        if body.get("action") == "register":
            if not auth.is_authenticated(request.cookies.get(auth.COOKIE)):
                return _nostore({"error": "Unlock with your PIN before enrolling a passkey."}, 401)
            return _nostore(auth.verify_registration(request, body.get("credential") or {},
                                                     request.cookies.get(auth.COOKIE)))
        if body.get("action") == "login":
            result = auth.verify_authentication(request, body.get("credential") or {})
            token = result.pop("token")
            # A fingerprint sign-in replaces whatever (e.g. scheduled) session this browser was holding.
            auth.clear_session(request.cookies.get(auth.COOKIE))
            return _auth_cookie(_nostore(result), token)
        return _nostore({"error": "Invalid passkey action."}, 400)
    except PermissionError:
        return _biometric_required()
    except Exception as exc:
        return _nostore({"error": str(exc) or "Passkey verification failed."}, 400)


@app.post("/api/auth/stepup/options")
def auth_stepup_options(request: Request):
    try:
        return _nostore(auth.stepup_options(request, request.cookies.get(auth.COOKIE)))
    except PermissionError as exc:
        return _nostore({"error": "owner_reauthentication_required", "message": str(exc)}, 423)
    except (ValueError, RuntimeError) as exc:
        return _nostore({"error": str(exc)}, 400)


@app.post("/api/auth/stepup/verify")
def auth_stepup_verify(body: dict, request: Request):
    try:
        return _nostore(auth.verify_stepup(request, request.cookies.get(auth.COOKIE), body.get("credential") or {}))
    except PermissionError as exc:
        return _nostore({"error": "owner_reauthentication_required", "message": str(exc)}, 423)
    except Exception as exc:
        return _nostore({"error": str(exc) or "Fingerprint verification failed."}, 400)


@app.post("/api/auth/override/start")
def auth_override_start(body: dict, request: Request):
    token = request.cookies.get(auth.COOKIE)
    result = auth.start_override(token, body.get("duration_seconds"))
    if not result.get("ok"):
        return _nostore(result, _auth_failure_code(result))
    return _auth_cookie(_nostore(result), token)


@app.post("/api/auth/override/cancel")
def auth_override_cancel(request: Request):
    result = auth.cancel_override(request.cookies.get(auth.COOKIE))
    if not result.get("ok"):
        return _nostore(result, 400)
    response = _nostore(result)
    response.delete_cookie(auth.COOKIE, path="/", samesite="strict")
    return response


@app.post("/api/auth/takeover")
def auth_takeover(request: Request):
    token = request.cookies.get(auth.COOKIE)
    result = auth.takeover(token)
    if not result.get("ok"):
        return _nostore(result, _auth_failure_code(result))
    return _auth_cookie(_nostore(result), token)


@app.post("/api/auth/passkey/remove")
def auth_passkey_remove(body: dict, request: Request):
    result = auth.remove_passkey(request.cookies.get(auth.COOKIE), body.get("id") or "")
    if not result.get("ok"):
        return _nostore(result, _auth_failure_code(result, 400))
    return _nostore(result)


@app.get("/")
def index():
    return FileResponse(config.ROOT / "ui" / "index.html")


def _nostore(data, code=200):
    return JSONResponse(data, status_code=code, headers={"Cache-Control": "no-store"})


@app.get("/api/payments/config")
def payment_config():
    key = config.env("STRIPE_SECRET_KEY")
    return _nostore({
        "provider": "stripe",
        "configured": bool(key and key.startswith("sk_test_")),
        "test_mode_only": True,
        "success_url_configured": bool(config.env("LUMI_STRIPE_SUCCESS_URL")),
        "cancel_url_configured": bool(config.env("LUMI_STRIPE_CANCEL_URL")),
        "webhook_configured": bool(config.env("STRIPE_WEBHOOK_SECRET")),
    })


@app.post("/api/payments/checkout")
def create_payment_checkout(body: dict):
    # The explicit confirm flag represents the user's approval of these exact details.
    if body.get("confirm") is not True:
        return _nostore({"error": "Explicit confirmation of this exact payment is required."}, 400)
    amount = body.get("amount_minor")
    currency = body.get("currency")
    description = body.get("description")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return _nostore({"error": "amount_minor must be a positive integer in cents/minor units."}, 400)
    if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
        return _nostore({"error": "currency must be a three-letter code."}, 400)
    if not isinstance(description, str) or not description.strip() or len(description) > 500:
        return _nostore({"error": "description must contain 1-500 characters."}, 400)
    key = config.env("STRIPE_SECRET_KEY")
    if not key or not key.startswith("sk_test_"):
        return _nostore({"error": "Stripe test-mode key (sk_test_...) is not configured."}, 503)
    success_url = config.env("LUMI_STRIPE_SUCCESS_URL")
    cancel_url = config.env("LUMI_STRIPE_CANCEL_URL")
    if not success_url or not cancel_url:
        return _nostore({"error": "Configure HTTPS LUMI_STRIPE_SUCCESS_URL and LUMI_STRIPE_CANCEL_URL first."}, 503)
    now = time.time()
    approval = PaymentApproval(
        approval_id=secrets.token_urlsafe(24),
        amount_minor=amount,
        currency=currency.lower(),
        description=description.strip(),
        approved_at=now,
        expires_at=now + 300,
    )
    try:
        result = StripeCheckoutAdapter().create_checkout_session(
            amount_minor=amount,
            currency=currency.lower(),
            description=description.strip(),
            success_url=success_url,
            cancel_url=cancel_url,
            approval=approval,
        )
        return _nostore({"checkout": result, "approval_expires_in_seconds": 300}, 201)
    except (StripeError, PermissionError, ValueError) as exc:
        return _nostore({"error": str(exc)}, 400)



@app.post("/api/payments/links")
def create_payment_link(body: dict):
    # The link is single-completion; early resends reuse the returned URL.
    if body.get("confirm") is not True:
        return _nostore({"error": "Explicit confirmation of this exact payment is required."}, 400)
    amount = body.get("amount_minor")
    currency = body.get("currency")
    description = body.get("description")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return _nostore({"error": "amount_minor must be a positive integer in cents/minor units."}, 400)
    if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
        return _nostore({"error": "currency must be a three-letter code."}, 400)
    if not isinstance(description, str) or not description.strip() or len(description) > 500:
        return _nostore({"error": "description must contain 1-500 characters."}, 400)
    key = config.env("STRIPE_SECRET_KEY")
    if not key or not key.startswith("sk_test_"):
        return _nostore({"error": "Stripe test-mode key (sk_test_...) is not configured."}, 503)
    success_url = config.env("LUMI_STRIPE_SUCCESS_URL")
    if not success_url:
        return _nostore({"error": "Configure HTTPS LUMI_STRIPE_SUCCESS_URL first."}, 503)
    now = time.time()
    approval = PaymentApproval(
        approval_id=secrets.token_urlsafe(24), amount_minor=amount,
        currency=currency.lower(), description=description.strip(),
        approved_at=now, expires_at=now + 300,
    )
    try:
        result = StripeCheckoutAdapter().create_payment_link(
            amount_minor=amount, currency=currency.lower(),
            description=description.strip(), success_url=success_url,
            approval=approval,
        )
        return _nostore({"payment_link": result, "resend_policy": "reuse_same_url"}, 201)
    except (StripeError, PermissionError, ValueError) as exc:
        return _nostore({"error": str(exc)}, 400)


@app.get("/api/payments/links/{link_id}")
def payment_link_status(link_id: str):
    key = config.env("STRIPE_SECRET_KEY")
    if not key or not key.startswith("sk_test_"):
        return _nostore({"error": "Stripe test-mode key (sk_test_...) is not configured."}, 503)
    try:
        return _nostore(StripeCheckoutAdapter().get_payment_link_status(link_id))
    except (StripeError, PermissionError, ValueError) as exc:
        return _nostore({"error": str(exc)}, 400)


@app.get("/api/payments/status/{session_id}")
def payment_status(session_id: str):
    key = config.env("STRIPE_SECRET_KEY")
    if not key or not key.startswith("sk_test_"):
        return _nostore({"error": "Stripe test-mode key (sk_test_...) is not configured."}, 503)
    try:
        return _nostore(StripeCheckoutAdapter().get_payment_status(session_id))
    except (StripeError, PermissionError, ValueError) as exc:
        return _nostore({"error": str(exc)}, 400)


@app.post("/api/chat")
def chat(body: dict):
    text = (body.get("message") or "").strip()
    image = (body.get("image") or "").strip()
    if not text and not image:
        return {"error": "empty message"}
    if not text:
        text = "What do you see here?"
    if image:
        try:
            image = llm.normalize_image(image)
        except ValueError as e:
            return {"error": str(e)}
    res = agent.run_turn(text, mode=config.SETTINGS["mode"], image=image or None)
    res["spoken"] = voice.clean_for_speech(res.get("reply") or "")[0]
    res["tts_engine"] = config.SETTINGS["tts_engine"]
    res["style"] = config.SETTINGS["style"]
    # Edge and browser audio play in the page. The server speaker is only for an explicit termux engine.
    if body.get("speak", True) and not res.get("pending") and config.SETTINGS["tts_engine"] == "termux":
        voice.speak(res.get("reply") or "")
    return res


@app.post("/api/confirm")
def confirm(body: dict):
    r = tools.run_confirmed(body.get("id", ""), bool(body.get("approve")))
    if "output" in r:
        memory.add_message("assistant", f"(ran `{r['command']}`)")
    return r


@app.post("/api/stt")
def stt(body: dict):
    try:
        return {"text": voice.listen()}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/tts")
def tts(body: dict):
    engine = body.get("engine") or config.SETTINGS["tts_engine"]
    text = body.get("text") or ""
    if engine == "piper":
        wav = voice.synth_piper(text)
        if wav is None:
            return JSONResponse({"error": "piper not configured"}, status_code=404)
        return Response(wav, media_type="audio/wav")
    mp3 = voice.synth_edge(text, body.get("voice"))
    if not mp3:
        return JSONResponse({"error": "edge-tts unavailable"}, status_code=404)
    return Response(mp3, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/stop")
def stop(body: dict):
    voice.stop()
    return {"ok": True}


@app.get("/api/voice/status")
def voice_status():
    return {"speaking": voice.speaking(), "tts_engine": config.SETTINGS["tts_engine"],
            "tts_voice": voice.resolve_voice(), "voices": list(voice.VOICES),
            "stt_engine": config.SETTINGS["stt_engine"]}


@app.post("/api/tts/speak")
def tts_speak(body: dict):
    # Live mode falls back here when the browser has no speech synthesis. Code and paths are stripped.
    voice.speak(body.get("text") or "", force=True)
    return {"ok": True, "speaking": voice.speaking()}


@app.post("/api/stt/audio")
def stt_audio(body: dict):
    if not (body.get("audio") or "").strip():
        return JSONResponse({"error": "empty audio"}, status_code=400)
    try:
        return {"text": voice.transcribe_audio(body.get("audio") or "", body.get("mime") or "audio/webm")}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/screen")
def screen_info():
    backend, note = llm.vision_backend()
    return {"vision": bool(backend), "backend": backend, "note": note}


@app.post("/api/screen")
def screen(body: dict):
    if not (body.get("image") or "").strip():
        return {"error": "no image"}
    body = dict(body)
    if not (body.get("message") or "").strip():
        body["message"] = "What do you see on my screen?"
    return chat(body)


@app.get("/api/status")
def status():
    cloud = config.cloud_config()
    return {"local_up": llm.local_up(), "online": llm.is_online(),
            "cloud": cloud["name"] + ":" + cloud["model"] if cloud else None,
            "settings": config.SETTINGS, "local_models": llm.local_models(), "local_model": config.LOCAL_MODEL}


@app.post("/api/settings")
def settings(body: dict):
    allowed = {"mode": {"auto", "local", "private_server", "cloud"},
               "tts_engine": {"edge", "browser", "piper", "termux"},
               "tts_voice": set(voice.VOICES),
               "stt_engine": {"termux", "whisper"}, "style": set(STYLES)}
    for k, ok in allowed.items():
        if body.get(k) in ok:
            config.SETTINGS[k] = config.normalize_mode(body[k]) if k == "mode" else body[k]
    if body.get("local_model"):
        config.LOCAL_MODEL = str(body["local_model"])
    return status()


@app.get("/api/history")
def history():
    return memory.history(40)


@app.post("/api/clear")
def clear(body: dict):
    memory.clear_history()
    return {"ok": True}


@app.get("/api/tasks")
def tasks():
    return jobs.list_tasks()


@app.post("/api/tasks")
def new_task(body: dict):
    goal = (body.get("goal") or "").strip()
    return {"id": jobs.enqueue(goal)} if goal else {"error": "empty goal"}


@app.get("/api/upscale/jobs")
def upscale_jobs():
    return _nostore(upscale_queue.list_jobs())


@app.post("/api/upscale/jobs")
def new_upscale_job(body: dict):
    paths = body.get("paths")
    blend = body.get("blend", False)
    if not isinstance(blend, bool):
        return _nostore({"error": "blend must be a boolean"}, 400)
    if not (isinstance(paths, str) and paths.strip()) and not (
        isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() for p in paths)
    ):
        return _nostore({"error": "paths must be a folder or a non-empty list of paths"}, 400)
    try:
        return _nostore(upscale_queue.create_job(paths, blend=blend), 201)
    except ValueError as e:
        return _nostore({"error": str(e)}, 400)


@app.get("/api/upscale/jobs/{job_id}")
def upscale_job(job_id: str):
    job = upscale_queue.get_job(job_id)
    return _nostore(job) if job is not None else _nostore({"error": "job not found"}, 404)


@app.post("/api/upscale/jobs/{job_id}/{action}")
def control_upscale_job(job_id: str, action: str):
    if action not in {"pause", "resume", "cancel", "retry"}:
        return _nostore({"error": "invalid action"}, 400)
    try:
        return _nostore(upscale_queue.control_job(job_id, action))
    except KeyError:
        return _nostore({"error": "job not found"}, 404)
    except ValueError as e:
        return _nostore({"error": str(e)}, 409)


@app.get("/api/smarthome/devices")
def smarthome_devices():
    return {"devices": smarthome.public_devices()}


@app.post("/api/smarthome/discover")
def smarthome_discover(body: dict):
    return smarthome.discover(include_secrets=False)


@app.get("/api/vault/status")
def vault_status():
    return _nostore(vault.status())


@app.post("/api/vault/unlock")
def vault_unlock(body: dict):
    return _nostore(vault.unlock(body.get("password") or ""))


@app.post("/api/vault/lock")
def vault_lock(body: dict):
    return _nostore(vault.lock())


@app.post("/api/vault/entries")
def vault_entries(body: dict):
    return _nostore(vault.list_entries(body.get("q") or ""))


@app.post("/api/vault/save")
def vault_save(body: dict):
    return _nostore(vault.save_entry(body))


@app.post("/api/vault/delete")
def vault_delete(body: dict):
    return _nostore(vault.delete_entry(body.get("id") or ""))


@app.post("/api/vault/generate")
def vault_generate(body: dict):
    return _nostore({"password": vault.generate(body.get("length") or 20)})


if __name__ == "__main__":
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")
