#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")"
[ -f .env ] && { set -a; . ./.env; set +a; }
mkdir -p logs
command -v termux-wake-lock >/dev/null && termux-wake-lock   # keep reminders/tasks alive

up() { curl -fs -m 2 "$1" >/dev/null 2>&1; }
# One slot, short context, no giant prompt cache. Phones time out when llama-server grabs 4x4096 and ~8GiB.
LLAMA_ARGS="-np 1 -c 2048 --cache-ram 0 -t 4 --jinja"
case "${LOCAL_BACKEND:-llama}" in
  llama)
    if [ "${LUMI_MODE:-}" = "cloud" ]; then
      echo "Cloud mode; skipping llama-server."
    elif ! up http://127.0.0.1:8080/health; then
      echo "Starting llama-server..."
      nohup llama-server -m "${MODEL_FILE:?MODEL_FILE not set in .env}" --host 127.0.0.1 --port 8080 \
        $LLAMA_ARGS >logs/llama.log 2>&1 &
      for i in $(seq 1 90); do up http://127.0.0.1:8080/health && break; sleep 2; done
    fi ;;
  ollama)
    up http://127.0.0.1:11434/api/tags || { nohup ollama serve >logs/ollama.log 2>&1 & sleep 5; } ;;
esac
# Do not speak on startup. The page greeting is text only; audio starts after a real reply.
(sleep 3; termux-open-url "http://127.0.0.1:${LUMI_PORT:-8765}" 2>/dev/null) &
exec python app.py
