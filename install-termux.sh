#!/data/data/com.termux/files/usr/bin/bash
# Lumi Local installer. Run inside Termux (from F-Droid/GitHub build) with the Termux:API app installed.
set -e
cd "$(dirname "$0")"
MODEL_SIZE="${LUMI_MODEL:-3b}"

termux-setup-storage || true
pkg update -y
pkg install -y python curl git termux-api ffmpeg python-pillow libxml2 libxslt

# Local inference engine: llama.cpp from Termux repo, fall back to Ollama
pkg install -y llama-cpp || pkg install -y ollama || echo "!! Install llama.cpp/ollama manually"

# Python deps (pydantic-core may need Rust on some Termux builds)
if ! pip install fastapi uvicorn requests reportlab; then
  pkg install -y rust binutils
  pip install fastapi uvicorn requests reportlab
fi
pip install readability-lxml || echo "readability-lxml skipped (optional; built-in extractor will be used)"
pip install edge-tts || echo "edge-tts skipped (optional neural voice; the browser voice is used instead)"
# Optional Tuya LAN control. Binary-only so a missing wheel fails fast instead of compiling.
pip install --only-binary=:all: tinytuya >/dev/null 2>&1 || echo "tinytuya skipped (optional). For local Tuya lights later: pip install tinytuya"

[ -f .env ] || cp .env.example .env
mkdir -p models logs memory
case "$MODEL_SIZE" in
  7b) F=Qwen2.5-7B-Instruct-Q4_K_M.gguf; U=https://huggingface.co/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/$F ;;
  *)  F=Llama-3.2-3B-Instruct-Q4_K_M.gguf; U=https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/$F ;;
esac
if [ ! -s "models/$F" ]; then curl -L -C - --fail -o "models/$F" "$U"; fi
grep -q '^MODEL_FILE=' .env || echo "MODEL_FILE=models/$F" >> .env
chmod +x start-lumi.sh start-termux.sh install-termux.sh discover-smarthome.py setup-phone-access.sh
echo
echo "Installed. Edit .env to add a cloud API key (optional), then run: ./start-lumi.sh"
