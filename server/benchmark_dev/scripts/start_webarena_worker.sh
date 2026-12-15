#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
RUNTIME="$ROOT/benchmark_dev/runtime"
mkdir -p "$RUNTIME/logs"
export CUDA_HOME="$RUNTIME/cuda-13.0"
export PATH="$CUDA_HOME/bin:$RUNTIME/bin:$PATH"
export UV_CACHE_DIR="$RUNTIME/uv-cache"
export UV_PYTHON_INSTALL_DIR="$RUNTIME/python"
export PLAYWRIGHT_BROWSERS_PATH="$RUNTIME/playwright-browsers"
export NLTK_DATA="$RUNTIME/nltk_data"
export SGLANG_DEEPGEMM_PDL=false
export ATE_ACCOUNT=custom-user-1000057343

PROXY_PID="$RUNTIME/ate-site-proxy.pid"
if [[ -f "$PROXY_PID" ]] && kill -0 "$(cat "$PROXY_PID")" 2>/dev/null; then
  if ! curl -fsS --max-time 2 http://127.0.0.1:8002/__ate_health >/dev/null \
    || ! curl -fsS --max-time 2 http://127.0.0.1:8006/__ate_health >/dev/null \
    || ! curl -fsS --max-time 2 http://127.0.0.1:8080/__ate_health >/dev/null \
    || ! curl -fsS --max-time 2 http://127.0.0.1:9001/__ate_health >/dev/null; then
    echo "ATE site proxy pid exists but health check failed; refusing to start a duplicate." >&2
    exit 1
  fi
else
  rm -f "$PROXY_PID"
  nohup "$RUNTIME/sglang-venv/bin/python" -u benchmark_dev/webarena_ate_site_proxy.py \
    >> "$RUNTIME/logs/ate-site-proxy.log" 2>&1 </dev/null &
  echo $! > "$PROXY_PID"
  for _ in $(seq 1 20); do
    if curl -fsS --max-time 2 http://127.0.0.1:8002/__ate_health >/dev/null \
      && curl -fsS --max-time 2 http://127.0.0.1:8006/__ate_health >/dev/null \
      && curl -fsS --max-time 2 http://127.0.0.1:8080/__ate_health >/dev/null \
      && curl -fsS --max-time 2 http://127.0.0.1:9001/__ate_health >/dev/null; then
      echo "ATE site proxies ready on ports 8002, 8006, 8080, 9001"
      break
    fi
    sleep 1
  done
  if ! curl -fsS --max-time 2 http://127.0.0.1:9001/__ate_health >/dev/null; then
    echo "ATE site proxy failed to start; last log lines:" >&2
    tail -60 "$RUNTIME/logs/ate-site-proxy.log" >&2
    exit 1
  fi
fi

if [[ -f "$RUNTIME/worker.pid" ]] && kill -0 "$(cat "$RUNTIME/worker.pid")" 2>/dev/null; then
  echo "WebArena worker already running (pid $(cat "$RUNTIME/worker.pid")); health:"
  curl -fsS http://127.0.0.1:18765/health
  exit 0
fi
rm -f "$RUNTIME/worker.pid"
nohup "$RUNTIME/sglang-venv/bin/python" -u benchmark_dev/webarena_remote_worker.py \
  >> "$RUNTIME/logs/worker.log" 2>&1 </dev/null &
echo $! > "$RUNTIME/worker.pid"
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:18765/health; then echo; exit 0; fi
  sleep 1
done
echo "Worker failed to start; last log lines:" >&2
tail -80 "$RUNTIME/logs/worker.log" >&2
exit 1
