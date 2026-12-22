#!/usr/bin/env bash
set -uo pipefail
cd ~/wt-gemma-hiring/backend || exit 1
echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Starting 24h Gemma+Groq profile loop (shard 0/3, Key 1) ===" >> ~/gemma_218k.log
while true; do
  models="gemma-4-26b-a4b-it,gemma-4-31b-it"
  echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Running chunk limit=500 shard=0/3 models=$models ===" >> ~/gemma_218k.log
  out=$(~/.local/bin/uv run python -m app.cli kb-gemma-profiles --limit 500 --models "$models" --shard 0/3 2>&1) || true
  echo "$out" >> ~/gemma_218k.log
  if echo "$out" | grep -q "'selected': 0"; then
    sleep 300; continue
  fi
  if echo "$out" | grep -q "'quota_exhausted': True"; then
    echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] PAUSED: Key 1 quota exhausted; waiting 1h ===" >> ~/gemma_218k.log
    sleep 3600; continue
  fi
  sleep 5
done
