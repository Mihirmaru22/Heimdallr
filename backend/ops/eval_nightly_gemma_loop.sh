#!/usr/bin/env bash
set -euo pipefail
export PATH="/home/mihir/.local/bin:/home/mihir/.webdata/services/bin:$PATH"

ts() { date "+%Y-%m-%d %H:%M:%S %Z"; }

sleep_until_next_1900() {
  local now target rem step
  now=$(date -u +%s)
  target=$(date -u -d "today 13:30:00 UTC" +%s)
  if [ "$target" -le "$now" ]; then
    target=$(date -u -d "tomorrow 13:30:00 UTC" +%s)
  fi
  echo "=== [$(ts)] Sleeping $((target - now))s until next 19:00 IST ==="
  while [ "$(date -u +%s)" -lt "$target" ]; do
    rem=$(( target - $(date -u +%s) ))
    step=$(( rem > 1800 ? 1800 : rem ))
    sleep "$step"
  done
}

FIRST_START=$(date -u -d "2026-12-09 13:30:00 UTC" +%s)
if [ "$(date -u +%s)" -lt "$FIRST_START" ]; then
  sleep_until_next_1900
fi

while ! /usr/bin/env python3 /home/mihir/eval_nightly_gemma_driver.py --mode all-done; do
  NOW_IST_H=$((10#$(TZ=Asia/Kolkata date +%H)))
  if [ "$NOW_IST_H" -ge 12 ] && [ "$NOW_IST_H" -lt 19 ]; then
    sleep_until_next_1900
  fi

  while PYTHONPATH=/home/mihir /usr/bin/env python3 -c "import sys; from eval_nightly_gemma_driver import crawl_active; sys.exit(0 if crawl_active() else 1)"; do
    echo "=== [$(ts)] Waiting 30s for midmarket crawl to finish before nightly eval ==="
    sleep 30
  done

  echo "=== [$(ts)] Entering nightly Gemma eval window ==="
  set +e
  /usr/bin/env python3 /home/mihir/eval_nightly_gemma_driver.py --mode run-window
  RC=$?
  set -e

  if /usr/bin/env python3 /home/mihir/eval_nightly_gemma_driver.py --mode all-done; then
    break
  fi
  if [ "$RC" -eq 4 ]; then
    now_u=$(date -u +%s)
    tgt_0530=$(date -u -d "tomorrow 00:00:00 UTC" +%s)
    if [ "$(date -u +%H%M)" -lt 0000 ]; then tgt_0530=$(date -u -d "today 00:00:00 UTC" +%s); fi
    # Since 05:30 IST == 00:00 UTC, when invoked between 19:00 IST (13:30 UTC) and 05:29 IST (23:59 UTC), tomorrow 00:00 UTC is exact!
    rem=$(( tgt_0530 - now_u + 15 ))
    if [ "$rem" -gt 0 ] && [ "$rem" -le 37000 ]; then
      echo "=== [$(ts)] Waiting ${rem}s until 05:30 IST OpenRouter reset for PR run ==="
      while [ "$(date -u +%s)" -lt "$((tgt_0530 + 15))" ]; do
        left=$(( tgt_0530 + 15 - $(date -u +%s) ))
        step=$(( left > 1800 ? 1800 : left ))
        [ "$step" -gt 0 ] && sleep "$step"
      done
    else
      sleep 60
    fi
  elif [ "$RC" -eq 2 ]; then
    echo "=== [$(ts)] Nightly runner stopped on queue error (rc=2); waiting until next 19:00 IST ==="
    sleep_until_next_1900
  elif [ "$RC" -eq 3 ]; then
    sleep_until_next_1900
  else
    echo "=== [$(ts)] run-window exited rc=$RC; retrying in 60s ==="
    sleep 60
  fi
done

echo "=== [$(ts)] ALL NIGHTLY GEMMA ROUNDS (1-8 + R2 1-6) COMPLETE ==="
