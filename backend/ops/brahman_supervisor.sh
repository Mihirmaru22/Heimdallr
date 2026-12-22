#!/usr/bin/env bash
set -uo pipefail
export PYTHONUNBUFFERED=1
export PATH="/home/mihir/.local/bin:/home/mihir/.webdata/services/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
LOCK_FILE="/home/mihir/.brahman_supervisor.lock"
exec 9>"$LOCK_FILE"
flock -n 9 || exit 0
if [[ ! -f /home/mihir/.webdata/manual_stop ]]; then
  if ! pg_isready -h 127.0.0.1 -p 5432 -q || ! redis-cli ping >/dev/null 2>&1 || ! curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:8888/healthz 2>/dev/null; then
    /home/mihir/start_webdata_infra.sh >> /home/mihir/supervisor.log 2>&1 || true
  fi
fi
if ! tmux has-session -t tailscaled 2>/dev/null; then
  tmux new-session -d -s tailscaled "bash /home/mihir/run_tailscaled.sh" || true
fi
exec /home/mihir/Heimdallr-kb/backend/.venv/bin/python /home/mihir/supervisor_check.py >> /home/mihir/supervisor.log 2>&1
