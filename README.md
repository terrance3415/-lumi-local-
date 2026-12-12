# Lumi Local

Private voice-first phone assistant for Termux (Android, ARM64). Offline-first with a local GGUF model, persistent memory, phone tools, and an optional smart router to a cloud model using **your own** API key. No subscription needed.

For the standalone Android video-upscaling benchmark, see [bench/npu-upscale](bench/npu-upscale/README.md).


## Device lock and fingerprint authentication

Lumi can protect its local API with a device passkey and a hashed PIN fallback.

1. Install Python dependencies with `pip install -r requirements.txt`. On Termux, if the WebAuthn/cryptography dependency needs a source build, first run `pkg install rust clang openssl libffi`.
2. Start Lumi and open **http://localhost:8765** in Chrome on the phone. Use `localhost` (not the numeric 127.0.0.1 address) for WebAuthn's secure local relying-party origin.
3. In the Security bar, choose a numeric PIN of at least six digits and select **Set PIN & enable lock**. The PIN is stored only as a PBKDF2-HMAC-SHA256 derived value with a random salt.
4. Select **Enroll fingerprint / passkey** and follow Android's system prompt. Chrome uses the platform authenticator with user verification required; Android may ask for the device screen-lock credential if fingerprint is unavailable.
5. Lumi protects its `/api/*` routes while the lock is enabled. `/health` remains available for local health checks. Sessions use HttpOnly, SameSite cookies and lock after 30 minutes of inactivity by default.

Set `LUMI_AUTH_TIMEOUT_SECONDS` in `.env` to change the inactivity timeout. Authentication can be used with the PIN alone if WebAuthn is unavailable. The Android library module at `android/auth` exposes the native AndroidX BiometricPrompt flow for a future native host; the Termux/Chrome app uses WebAuthn directly.

### Owner Scheduled Authorization

After enrolling a platform fingerprint/passkey, unlock Lumi with that passkey and choose a scheduled duration (1, 4, 8, or 12 hours) in the Security bar. This creates a fixed-expiry owner session; activity does not extend its deadline. You can end the schedule early with **End schedule** or **Lock now**.

Scheduled authorization is intentionally limited to background processing and status/history checks. Interactive chat, task creation, payments, vault operations, and other actions require the owner to unlock again. Already queued background jobs continue running on the local server. At the selected expiry, Lumi automatically locks. A server restart invalidates the in-memory session and requires a fresh unlock.

### Fingerprint authority (timed override and sensitive actions)

Your enrolled fingerprint (WebAuthn passkey with required user verification) is the owner authority over Lumi. Lumi, scheduled sessions, automated tools and PIN-only sign-ins cannot supersede, disable or remove it.

- **Timed override ("Pause auth")**: after a fresh fingerprint check you can pause normal authentication for 15 minutes to 12 hours. While it runs, normal use (chat, status, history, voice) needs no re-login and has no inactivity lock. The override belongs to the browser session that started it and has a fixed end: when it expires, or you tap **End override**, Lumi locks and you unlock again. The PIN, a scheduled session or Lumi cannot start or extend one.
- **Sensitive actions always need a fresh fingerprint** (the server answers `423 biometric_required` and the page prompts for your fingerprint, valid for `LUMI_STEPUP_SECONDS`, 60 s by default, max 300). A timed override, scheduled session or PIN cannot satisfy this. Protected: everything under `/api/vault/*` and `/api/payments/*`, `/api/clear` (deletes chat memory), `/api/smarthome/devices` and `/api/smarthome/discover`, `/api/settings` when it changes `mode` or `local_model` (routing), and the authentication rules themselves: `/api/auth/override/start`, `/api/auth/schedule`, `/api/auth/takeover`, `/api/auth/passkey/remove`, and enrolling any passkey after the first. Rule changes use up the fingerprint proof (single use).
- **Passkeys can't be locked away**: removing a passkey needs a fingerprint, and the last enrolled passkey can never be removed. No route disables the lock or rewrites the PIN.
- **Fingerprint always wins**: passkey sign-in is never throttled (only PIN attempts are), it replaces any scheduled session the browser held, and **Take back control** (fingerprint) immediately ends every other session, scheduled or override, and clears PIN lockouts.
- Lumi's own file and shell tools refuse to read or change the auth file (`data/auth.json`). The shell block is a string check, not an OS sandbox; keep the file at mode 600 (it is created that way).
- The sensitive gate is part of the device lock: it is active once you set a PIN. Enroll your fingerprint right after setting the PIN, because until then sensitive actions refuse to open at all.

## Features
- **Local model**: llama.cpp `llama-server` (or Ollama) with Llama-3.2-3B / Qwen2.5-7B Q4_K_M, native tool calling (plus a JSON-in-text fallback for small models).
- **Smart router**: quick asks stay local; complex ones (research, coding, drafting, multi-step planning) go to the cloud model (OpenRouter / Gemini / Groq / OpenAI / Anthropic) with a **Plan -> Execute -> Verify** loop, up to 15 tool steps. Falls back to local if the cloud is offline or fails. Force a mode from the UI switcher.
- **Voice**: STT via `termux-speech-to-text` (or whisper.cpp). Spoken replies use optional `edge-tts` neural voices (Ava, Jenny, Aria, Guy) at 1x, played in the browser. Offline, the page picks the best natural Web Speech voice and skips the robotic Android default. `termux-tts-speak` is only a last resort. Lumi does not speak on startup. Code, commands, and paths are never spoken.
- **Memory**: SQLite + `memory/{profile,behavior,workstreams,journal}.md` injected into the prompt; `save_memory` / `recall_memory` tools.
- **Creative partner**: out-loud-thinker mode, proactive alternative angles, coding help, and an `ideas.md` scratchpad (`save_idea` / `read_ideas`).
- **Direct commands**: Lumi just does what you say ("run it", "write that script", "remember this", "save this idea", "summarize", "switch to coding mode"). It only asks yes/no before deleting/wiping, overwriting an existing file via shell, or sending data off the phone (SMS, calls, uploads, `ssh`/`scp`, POST requests). `write_file` overwrites are auto-backed-up (`*.bak`) so they run without asking.
- **Custom shortcuts**: say "whenever I say X, do Y" and it saves it to `commands.json` (also editable by hand; `list_commands`/`forget_command` tools). Modes: `default`, `coding`, `brainstorm`, `brief`, `therapist`.
- **Live voice**: a Live toggle for hands-free back-and-forth (Web Speech, mic recording + whisper.cpp if the browser has no speech API). Lumi speaks at 1x, then listens again until you tap Stop or say "stop" / "pause". Listening, thinking, and speaking are shown on screen. Tap Interrupt to cut the reply off. Code, scripts, and file paths stay on screen and are not read aloud.
- **Therapist mode**: say "switch to therapist mode" or "be my therapist", or pick Therapist in the UI. Warm, calm check-in. Not clinical care. Works with Live.
- **Screen share**: Screen uses `getDisplayMedia` when the browser allows it. On Android, pick a screenshot instead. The frame goes to a vision model if `.env` has one (`VISION_MODEL` optional). A text-only local model says so plainly.
- **Smart home**: Tuya lights on the LAN (optional `tinytuya`, optional Tuya Cloud fallback) and Nest / Home Assistant. "Turn on the lights", "dim bedroom lights to 30%", "set nest to 72", "check thermostat".
- **Password vault**: Vault tab. AES-256-GCM with a scrypt master password (`vault.enc`). Unlock, search, copy, generate. Passwords are never spoken and never sent to a model.
- **Phone access**: after `./setup-phone-access.sh`, Lumi can open an app, scroll, and read on-screen text over wireless ADB (no root). Example: "open my cash-out app and read the transfer history."
- **Tools**: `run_shell` (confirmation for destructive commands), `read_file`/`write_file`/`list_dir` (`~/` and `/sdcard/Download` only), `web_search`, `fetch_url` (readability text, form listing, optional Playwright rendering), `notify`, `reminder`, `clipboard`, `make_pdf` (ReportLab), `make_image` (Pillow), `start_background_task`.
- **Background worker**: long tasks go to a separate Python process (`worker.py`) that only uses the local model. Queued work survives a Termux restart. You get a notification when it finishes.
- **UI**: `http://127.0.0.1:8765` mobile-first chat, big mic, copy buttons on code blocks, model switcher.

## Install (Termux, from F-Droid/GitHub + the Termux:API app)
```bash
pkg update -y && pkg install -y git
git clone <your-repo-url> ~/lumi-local   # or copy this folder to ~/lumi-local
cd ~/lumi-local
bash install-termux.sh                   # LUMI_MODEL=7b bash install-termux.sh for Qwen2.5-7B
```
Grant microphone permission to Termux:API (Android settings -> Apps -> Termux:API).

## Update an existing Termux install
```bash
cd ~/lumi-local
git pull
bash install-termux.sh          # edge-tts and tinytuya are optional and non-fatal
# edit .env (TTS_ENGINE=edge, TTS_VOICE=en-US-AvaNeural) and smarthome_devices.json
./start-lumi.sh
```

## Run
```bash
cd ~/lumi-local && ./start-lumi.sh
```
Opens `http://127.0.0.1:8765`. Tap the mic and talk. `LUMI_MODE=cloud` skips `llama-server`. Local mode starts it with one slot and a 2048 context (`-np 1 -c 2048 --cache-ram 0`) so the phone does not allocate a huge prompt cache.

## Cloud boost (optional)
```bash
nano ~/lumi-local/.env      # set CLOUD_PROVIDER and the matching *_API_KEY
```

## Smart home setup

Copy the example registry and edit it (this file holds local keys; it is gitignored):

```bash
cp smarthome_devices.example.json smarthome_devices.json
python discover-smarthome.py          # add --secrets to print Tuya local keys from the cloud API
```

Say a room or device name from that file. If nothing is configured, Lumi tells you what to set instead of pretending it worked.

### Tuya lights (LAN first)
1. Create a cloud project at [iot.tuya.com](https://iot.tuya.com) and link the devices in the Tuya Smart / Smart Life app (the devices must be on the same Wi-Fi as the phone).
2. Install the optional library when you want LAN control: `pip install tinytuya` (skipped by the installer if there is no wheel, so Termux setup stays fast).
3. Get each device id, IP, and local key. `python -m tinytuya wizard` does this, or `python discover-smarthome.py --secrets` after the cloud keys below are set.
4. Put them in `smarthome_devices.json` (`protocol` `tuya`, `version` usually `3.3`, `switch_dps` `1`, `bright_dps` `22`). Bulb cloud codes are often `switch_led` and `bright_value_v2`; plugs are often `switch_1`.
5. Optional cloud fallback if the LAN path fails: set `TUYA_CLOUD_ACCESS_ID`, `TUYA_CLOUD_ACCESS_SECRET`, and `TUYA_CLOUD_REGION` (`us`, `eu`, `cn`, or `in`) in `.env`.

### Google Nest (Smart Device Management)
1. In Google Cloud, create a project and enable the Smart Device Management API.
2. Configure the OAuth consent screen and create an OAuth client (Desktop is fine). Copy the client id and secret.
3. At [console.nest.google.com](https://console.nest.google.com), pay the one-time Device Access registration, create a project, and link the Cloud project. Copy the project id.
4. Authorize with scope `https://www.googleapis.com/auth/sdm.service` and collect a refresh token (OAuth Playground works: use your client id/secret, exchange the code, and keep the refresh token).
5. Set `GOOGLE_SDM_PROJECT_ID`, `GOOGLE_SDM_CLIENT_ID`, `GOOGLE_SDM_CLIENT_SECRET`, and `GOOGLE_SDM_REFRESH_TOKEN` in `.env`.
6. Run `python discover-smarthome.py` and copy the `enterprises/.../devices/...` name into `smarthome_devices.json` as `device_name` (`protocol` `google_sdm`, `type` `thermostat`). Or set `GOOGLE_SDM_DEVICE_NAME` alone for "check thermostat" / "set nest to 72".
7. Cameras can be listed. Lumi does not open a live video feed.

Temperatures above 45 with no unit are treated as Fahrenheit. Say "21 c" or "72 f" to be explicit.

### Home Assistant
1. In Home Assistant: Profile → Security → Long-lived access tokens. Create one.
2. Set `HA_URL` (for example `http://homeassistant.local:8123`) and `HA_TOKEN` in `.env`.
3. Map lights with `protocol` `homeassistant` and `entity_id` `light.living_room`. For the thermostat, `entity_id` `climate.nest` or `HA_THERMOSTAT`. `HA_TEMP_UNIT` is `c` or `f` (default `c`).
4. Optional webhook instead of REST: `HA_WEBHOOK_URL`, or `HA_WEBHOOK_ID` with `HA_URL`, and `"protocol": "webhook"` on the device.

With an empty registry and Home Assistant configured, "turn on the lights" matches `light.*` entities by friendly name.

## Password vault

Open Vault, set a master password (at least 4 characters), and add logins. The file `vault.enc` is AES-256-GCM; the key is scrypt(master password) and is kept only in memory while unlocked. Lock clears it. There is no recovery if you forget the master password. Lumi has no tool that can read the vault, and the speech path never receives those passwords.

## Screen share and live voice

Live prefers the browser speech recognizer. Replies play an edge-tts MP3 at 1x (`TTS_VOICE`, default `en-US-AvaNeural`). If that request fails, the page uses the best non-robotic English Web Speech voice. Listening still falls back to `/api/stt/audio` when the browser has no speech recognition (`WHISPER_BIN`, `WHISPER_MODEL`, and ffmpeg). Stop ends the loop. Interrupt cuts the current reply and listens again. Opening the app does not speak.

Screen share captures a frame when you send or speak. `/api/screen` reports whether a vision model is configured. Set `LOCAL_VISION=1` only when the local GGUF is multimodal.

## Phone access (wireless debugging, no root)

Lumi talks to this phone with `adb` from Termux (`pkg install android-tools`). Nothing here needs root. Do this once, and again whenever the wireless-debugging port changes (reboot or a different Wi-Fi):

1. Settings > About phone > Software information > tap **Build number** 7 times.
2. Settings > Developer options > turn **Wireless debugging** ON. The phone has to be on Wi-Fi.
3. Tap **Pair device with pairing code**. Leave the popup open.
4. Split the screen so Termux and that popup are both visible.
5. In Termux:

```bash
cd ~/lumi-local && ./setup-phone-access.sh
```

Type the **pairing port** and the 6-digit **code** from the popup (`adb pair localhost:<pairing port> <code>`). Then type the **connect port** shown on the main Wireless debugging page, not the popup (`adb connect localhost:<connect port>`). The script saves that connect port as `ADB_PORT` in `.env`.

Ask Lumi to open an app and read it, for example "open my cash-out app and read the transfer history." It opens the package, dumps the UI, scrolls a few times, and returns the text. If it says the phone is not connected, the port changed: re-run `./setup-phone-access.sh`.

Apps that set `FLAG_SECURE` can block screenshots (the image is black). The on-screen text from the UI dump usually still works.

## Background worker

Chat and reminders stay in `app.py`. A long task (`start_background_task`, or the tasks box in the menu) is a row in SQLite. `app.py` starts `worker.py` as a second process and restarts it if it dies. The worker has no chat history and calls only the local model server. It does not use the cloud API key.

```
start-lumi.sh
  llama-server (-np 1)     skipped when LUMI_MODE=cloud
  app.py                   chat, reminders, watches the worker
    worker.py              local tasks only, lower priority
         SQLite tasks (WAL) is the queue
```

If Termux is killed, queued rows are still there. A row left `running` is put back to `queued` and its attempt count goes up. After `LUMI_WORKER_MAX_ATTEMPTS` (default 3) it is marked failed.

The worker asks to be killed before the chat process (`oom_score_adj`, default 500 vs 0 for the app) and lowers its CPU priority (`nice`, default 10). On a phone without root, `oom_score_adj` often cannot be written; that error is ignored. New tasks wait when `MemAvailable` is under `LUMI_WORKER_MIN_FREE_MB` (default 400) or the worker RSS is over `LUMI_WORKER_MAX_RSS_MB` (default 700). llama-server stays one slot (`-np 1`), and local completions share a file lock so the worker and a chat reply don't run two at once.

If llama-server or Ollama is down, the task stays queued and is tried again later. It is never sent to the cloud.

One worker job is `draft_email`. Ask Lumi to draft in your voice (`draft_email_in_my_voice`). It writes the mail from `memory/terrance_voice_samples.md` (add your own notes under "My samples") and saves a Gmail draft, or a file in `drafts/` if `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` are not set. It does not send. A Gmail app password is under Google account, Security, 2-Step Verification, App passwords. You can also store that password in the vault under a Gmail entry.

## Notes
- Reminders fire from a scheduler inside Lumi (SQLite-backed) rather than `termux-job-scheduler`, which has a 15-minute minimum. `start-termux.sh` takes a wake lock so it keeps running; overdue reminders fire on next start.
- Local-only bind and Host/Origin checks stop other apps and websites from driving the shell tool.
- Playwright/Chromium isn't native on Termux; set `CHROMIUM_PATH` (e.g. from proot-distro) to use `rendered=true`, otherwise it falls back to plain fetch.
- Piper/whisper.cpp are optional; see `.env.example`.
- Android can't always cancel queued `termux-tts-speak` audio; the stop button kills what it can.
- Cloud calls send your prompts and tool results to the provider you configure. Local mode stays on-device.


## Stripe payments (test mode)

Lumi's local payment API is deliberately restricted to Stripe test secret keys
(`sk_test_...`). Store keys only in the ignored local `.env` file; never commit
or paste secret values into chat.

Set `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`,
`LUMI_STRIPE_SUCCESS_URL`, and `LUMI_STRIPE_CANCEL_URL` in `.env`.
Both redirect URLs must be HTTPS. `STRIPE_WEBHOOK_SECRET` is reserved for
webhook signature verification; do not expose it to the browser.

- `GET /api/payments/config` reports whether test-mode configuration is present.
- `POST /api/payments/checkout` creates a hosted Checkout session after the
  request includes `confirm: true` and the exact amount, currency, and description.
- `GET /api/payments/status/{session_id}` reads the Checkout session's current status.
- `POST /api/payments/links` creates a hosted Payment Link after the same
  explicit confirmation. Links are limited to one completed checkout to reduce
  accidental duplicate collection.
- `GET /api/payments/links/{link_id}` lists Checkout sessions and paid/unpaid
  status for that link. To resend early, send the same Payment Link URL again;
  do not create a new link. Stripe Payment Links do not provide a built-in
  invoice due-date shift, so resending does not move a due date.

These endpoints create hosted Stripe payment pages; Lumi does not collect or
store card numbers. The current implementation does not activate live-mode
payments, initiate payouts, or guarantee Instant Payout eligibility. ACH and
Instant Payouts are not enabled by these Checkout/Payment Link endpoints.
