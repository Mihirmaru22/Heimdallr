#!/usr/bin/env bash
set -uo pipefail
cd ~/wt-gemma-hiring/backend || exit 1
set -a; source "$HOME/.google_ai_k2.env"; set +a
echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Starting 24h Gemma profile loop (shard 1/3, Key 2, no Groq) ===" >> ~/gemma_k2.log
while true; do
  models="gemma-4-26b-a4b-it,gemma-4-31b-it"
  echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Running chunk limit=500 shard=1/3 models=$models ===" >> ~/gemma_k2.log
  out=$(~/.local/bin/uv run python -m app.cli kb-gemma-profiles --limit 500 --models "$models" --groq-models "" --shard 1/3 2>&1) || true
  echo "$out" >> ~/gemma_k2.log
  if echo "$out" | grep -q "'selected': 0"; then
    sleep 300; continue
  fi
  if echo "$out" | grep -q "'quota_exhausted': True"; then
    echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] PAUSED: Key 2 quota exhausted; waiting 1h ===" >> ~/gemma_k2.log
    sleep 3600; continue
  fi
  sleep 5
done
