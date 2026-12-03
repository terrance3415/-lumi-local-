# Lumi Local

Private voice-first phone assistant for Termux (Android, ARM64). Offline-first with a local GGUF model, persistent memory, phone tools, and an optional smart router to a cloud model using **your own** API key. No subscription needed.

## Features
- **Local model**: llama.cpp `llama-server` (or Ollama) with Llama-3.2-3B / Qwen2.5-7B Q4_K_M, native tool calling (plus a JSON-in-text fallback for small models).
- **Smart router**: quick asks stay local; complex ones (research, coding, drafting, multi-step planning) go to the cloud model (OpenRouter / Gemini / Groq / OpenAI / Anthropic) with a **Plan -> Execute -> Verify** loop, up to 15 tool steps. Falls back to local if the cloud is offline or fails. Force a mode from the UI switcher.
- **Voice**: STT via `termux-speech-to-text` (or whisper.cpp); TTS at 1x via `termux-tts-speak` (or Piper / browser). Code, commands and URLs are never spoken.
- **Memory**: SQLite + `memory/{profile,behavior,workstreams,journal}.md` injected into the prompt; `save_memory` / `recall_memory` tools.
- **Creative partner**: out-loud-thinker mode, proactive alternative angles, coding help, and an `ideas.md` scratchpad (`save_idea` / `read_ideas`).
- **Direct commands**: Lumi just does what you say ("run it", "write that script", "remember this", "save this idea", "summarize", "switch to coding mode"). It only asks yes/no before deleting/wiping, overwriting an existing file via shell, or sending data off the phone (SMS, calls, uploads, `ssh`/`scp`, POST requests). `write_file` overwrites are auto-backed-up (`*.bak`) so they run without asking.
- **Custom shortcuts**: say "whenever I say X, do Y" and it saves it to `commands.json` (also editable by hand; `list_commands`/`forget_command` tools). Modes: `coding`, `brainstorm`, `brief`, `default`.
- **Tools**: `run_shell` (confirmation for destructive commands), `read_file`/`write_file`/`list_dir` (`~/` and `/sdcard/Download` only), `web_search`, `fetch_url` (readability text, form listing, optional Playwright rendering), `notify`, `reminder`, `clipboard`, `make_pdf` (ReportLab), `make_image` (Pillow), `start_background_task`.
- **Background queue**: long tasks run on the cloud model; you get an Android notification when done.
- **UI**: `http://127.0.0.1:8765` mobile-first chat, big mic, copy buttons on code blocks, model switcher.

## Install (Termux, from F-Droid/GitHub + the Termux:API app)
```bash
pkg update -y && pkg install -y git
git clone <your-repo-url> ~/lumi-local   # or copy this folder to ~/lumi-local
cd ~/lumi-local
bash install-termux.sh                   # LUMI_MODEL=7b bash install-termux.sh for Qwen2.5-7B
```
Grant microphone permission to Termux:API (Android settings -> Apps -> Termux:API).

## Run
```bash
cd ~/lumi-local && ./start-lumi.sh
```
Opens `http://127.0.0.1:8765`. Tap the mic and talk.

## Cloud boost (optional)
```bash
nano ~/lumi-local/.env      # set CLOUD_PROVIDER and the matching *_API_KEY
```

## Notes
- Reminders fire from a scheduler inside Lumi (SQLite-backed) rather than `termux-job-scheduler`, which has a 15-minute minimum. `start-termux.sh` takes a wake lock so it keeps running; overdue reminders fire on next start.
- Local-only bind and Host/Origin checks stop other apps and websites from driving the shell tool.
- Playwright/Chromium isn't native on Termux; set `CHROMIUM_PATH` (e.g. from proot-distro) to use `rendered=true`, otherwise it falls back to plain fetch.
- Piper/whisper.cpp are optional; see `.env.example`.
- Android can't always cancel queued `termux-tts-speak` audio; the stop button kills what it can.
- Cloud calls send your prompts and tool results to the provider you configure. Local mode stays on-device.
