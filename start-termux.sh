#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")"
[ -f .env ] && { set -a; . ./.env; set +a; }
mkdir -p logs
command -v termux-wake-lock >/dev/null && termux-wake-lock   # keep reminders/tasks alive

up() { curl -fs -m 2 "$1" >/dev/null 2>&1; }
# One slot; 8K context accommodates Lumi system prompt and conversation history.
LLAMA_ARGS="-np 1 -c 8192 -t 4 --jinja"
case "${LOCAL_BACKEND:-llama}" in
  llama)
    if [ "${LUMI_MODE:-}" = "cloud" ] || [ "${LUMI_MODE:-}" = "private_server" ]; then
      echo "${LUMI_MODE} mode; skipping llama-server."
    elif ! up http://127.0.0.1:8080/health; then
      echo "Starting llama-server..."
      nohup llama-server -m "${MODEL_FILE:?MODEL_FILE not set in .env}" --host 127.0.0.1 --port 8080 \
        $LLAMA_ARGS >logs/llama.log 2>&1 &
      healthy=0
      for i in $(seq 1 90); do
        if up http://127.0.0.1:8080/health; then healthy=1; echo "llama-server is healthy on 127.0.0.1:8080"; break; fi
        if ! kill -0 "$!" 2>/dev/null; then echo "ERROR: llama-server exited during startup. Last log lines:"; tail -n 40 logs/llama.log; exit 1; fi
        sleep 2
      done
      if [ "$healthy" -ne 1 ]; then echo "ERROR: llama-server did not become healthy. Last log lines:"; tail -n 40 logs/llama.log; exit 1; fi
    fi ;;
  ollama)
    up http://127.0.0.1:11434/api/tags || { nohup ollama serve >logs/ollama.log 2>&1 & sleep 5; } ;;
esac
# Do not speak on startup. The page greeting is text only; audio starts after a real reply.
(sleep 3; termux-open-url "http://localhost:${LUMI_PORT:-8765}" 2>/dev/null) &
echo "Starting Lumi app on http://localhost:${LUMI_PORT:-8765}"
exec python app.py
