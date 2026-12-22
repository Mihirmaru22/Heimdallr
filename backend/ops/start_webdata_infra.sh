#!/usr/bin/env bash
set -uo pipefail
export PATH="/home/mihir/.webdata/services/bin:/home/mihir/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
WEBDATA_DIR="/home/mihir/.webdata"
LOCK_FILE="/home/mihir/.webdata_infra.lock"
SEARX_SH="/home/mihir/Heimdallr/scripts/searxng-native.sh"

exec 8>"$LOCK_FILE"
flock -w 90 8 || exit 1

if [[ -f "$WEBDATA_DIR/manual_stop" ]]; then
  exit 0
fi

# 1. PostgreSQL (:5432)
if ! pg_ctl -D "$WEBDATA_DIR/pgdata" status >/dev/null 2>&1; then
  echo "[$(TZ=Asia/Kolkata date "+%F %T IST")] INFRA starting PostgreSQL..."
  pg_ctl -D "$WEBDATA_DIR/pgdata" -l "$WEBDATA_DIR/pg.log" -t 120 start || true
fi
for _ in $(seq 1 30); do
  pg_isready -h 127.0.0.1 -p 5432 -q && break
  sleep 1
done

# 2. Redis (:6379)
if ! redis-cli ping >/dev/null 2>&1; then
  echo "[$(TZ=Asia/Kolkata date "+%F %T IST")] INFRA starting Redis..."
  redis-server --daemonize yes --dir "$WEBDATA_DIR" --logfile "$WEBDATA_DIR/redis.log" || true
  sleep 1
fi

# 3. SearXNG (:8888)
if [[ -x "$SEARX_SH" ]]; then
  if ! curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8888/healthz 2>/dev/null; then
    echo "[$(TZ=Asia/Kolkata date "+%F %T IST")] INFRA starting SearXNG..."
    "$SEARX_SH" start || true
  fi
fi

# 4. Userspace Tailscale daemon (no sudo)
if ! tmux has-session -t tailscaled 2>/dev/null; then
  echo "[$(TZ=Asia/Kolkata date "+%F %T IST")] INFRA starting userspace tailscaled..."
  tmux new-session -d -s tailscaled "bash /home/mihir/run_tailscaled.sh" || true
fi
