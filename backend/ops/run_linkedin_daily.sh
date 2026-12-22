#!/usr/bin/env bash
set -uo pipefail
cd /home/mihir/wt-linkedin-people/backend || exit 1
export WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var
export PYTHONPATH=.
PY=/home/mihir/Heimdallr-kb/backend/.venv/bin/python

DONE_FILE="$HOME/linkedin_daily_done_date.txt"
LOG="$HOME/linkedin_daily.log"
DEPTH_LOG="$HOME/depth_daily_coverage.log"

KEY1_ENV="/home/mihir/Heimdallr-eval/backend/.env"   # old key (shared with evals)
KEY2_ENV="/home/mihir/.keenable_linkedin.env"        # new key 2 (dedicated to LinkedIn)
KEY3_ENV="/home/mihir/.keenable_key3.env"            # new key 3 (dedicated to LinkedIn + backup buffer)
KEY1_STATE="/home/mihir/.keenable_key1_state.json"

# Sustainable monthly split across 3 x $400 (100k req/mo) keys:
#   Key 1: 2,000/d now -> 2,500/d post-renew (reserves $100 = 25k reqs exclusively for evals/fetch.live)
#   Key 2: 3,000/d (90k/mo, stops at $20 = 5k buffer)
#   Key 3: 3,000/d (90k/mo, stops at $40 = 10k backup buffer)
# Total: 8,000/d now -> 8,500/d sustained every month with zero dry spells.
KEY2_DAILY="${LINKEDIN_KEY2_DAILY:-3000}"
KEY2_MIN_BAL="${LINKEDIN_KEY2_MIN_BAL:-20}"
KEY3_DAILY="${LINKEDIN_KEY3_DAILY:-3000}"
KEY3_MIN_BAL="${LINKEDIN_KEY3_MIN_BAL:-40}"
KEY1_DAILY_PRE="${LINKEDIN_KEY1_DAILY_PRE:-2000}"
KEY1_DAILY_POST="${LINKEDIN_KEY1_DAILY_POST:-2500}"
KEY1_MIN_BAL="${LINKEDIN_KEY1_MIN_BAL:-100}"

echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Starting 3-KEY LinkedIn scheduler (Key2=${KEY2_DAILY}/d, Key3=${KEY3_DAILY}/d, Key1=${KEY1_DAILY_PRE}->${KEY1_DAILY_POST}/d reserving \$${KEY1_MIN_BAL} for evals) ===" >> "$LOG"

read_key_from_env() {
  python3 - "$1" << 'PYEOF'
import sys
from pathlib import Path
p = Path(sys.argv[1])
if not p.is_file():
    raise SystemExit(0)
for ln in p.read_text(errors="replace").splitlines():
    if ln.startswith("WEBDATA_KEENABLE_API_KEY="):
        print(ln.split("=", 1)[1].strip().strip('"').strip("'"))
        break
PYEOF
}

keenable_balance_usd() {
  python3 - "$1" << 'PYEOF'
import json, sys, urllib.request
key = sys.argv[1].strip()
if not key:
    print("-1"); raise SystemExit
try:
    req = urllib.request.Request("https://api.keenable.ai/v1/billing", headers={"X-API-Key": key})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode())
    print(int(float(d["account"]["balance"]["available"]["amount"])))
except Exception:
    print("-1")
PYEOF
}

check_key1_renewal() {
  python3 - "$1" "$KEY1_STATE" "$KEY1_DAILY_PRE" "$KEY1_DAILY_POST" << 'PYEOF'
import json, sys
from pathlib import Path

bal = int(sys.argv[1])
st_p = Path(sys.argv[2])
pre, post = int(sys.argv[3]), int(sys.argv[4])

st = json.loads(st_p.read_text()) if st_p.is_file() else {"last_bal": bal, "renewed": False}
if bal >= 0:
    last = int(st.get("last_bal", bal))
    if not st.get("renewed") and (bal - last) > 20:
        st["renewed"] = True
        st["renewed_bal"] = bal
    st["last_bal"] = bal
    st_p.write_text(json.dumps(st, indent=2) + "\n")

target = post if st.get("renewed") else pre
print(f"{'1' if st.get('renewed') else '0'}:{target}:{bal}")
PYEOF
}

run_key_batches() {
  local label="$1" api_key="$2" target="$3" min_bal="$4"
  local chunks=$(( (target + 499) / 500 ))
  local bal
  bal=$(keenable_balance_usd "$api_key")
  if (( bal >= 0 && bal <= min_bal )); then
    echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] SKIP ${label}: balance \$${bal} <= \$${min_bal} ===" >> "$LOG"
    return 0
  fi
  echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Running ${label}: ${target}/day ($chunks chunks; balance=\$${bal}, min=\$${min_bal}) ===" >> "$LOG"
  for (( c=1; c<=chunks; c++ )); do
    local hm_now
    hm_now=$(TZ=Asia/Kolkata date +%H%M)
    if (( 10#$hm_now >= 1835 )); then
      echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] Stopping ${label} at 18:35 IST cutoff ===" >> "$LOG"
      break
    fi
    bal=$(keenable_balance_usd "$api_key")
    if (( bal >= 0 && bal <= min_bal )); then
      echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] PAUSED ${label} mid-batch: balance \$${bal} <= \$${min_bal} ===" >> "$LOG"
      break
    fi
    out=$(WEBDATA_KEENABLE_API_KEY="$api_key" "$PY" -m app.cli kb-load-linkedin --limit 500 --concurrency 4 2>&1) || true
    echo "[${label} $c/$chunks] $out" >> "$LOG"
    if echo "$out" | grep -q "'companies': 0"; then
      echo "No more candidate companies remaining." >> "$LOG"
      break
    fi
    sleep 5
  done
}

while true; do
  today=$(TZ=Asia/Kolkata date +%F)
  hm=$(TZ=Asia/Kolkata date +%H%M)
  done_date=""
  [[ -f "$DONE_FILE" ]] && done_date=$(cat "$DONE_FILE" 2>/dev/null || true)

  if [[ "$done_date" == "$today" ]]; then
    sleep 600
    continue
  fi
  if (( 10#$hm < 1330 || 10#$hm >= 1835 )); then
    sleep 300
    continue
  fi
  # Lock-file guard (never pgrep -f text matching).
  pid_alive() {
    local pf="$1"
    [[ -f "$pf" ]] || return 1
    local pid
    pid=$(tr -d '[:space:]' < "$pf" 2>/dev/null || true)
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    kill -0 "$pid" 2>/dev/null
  }
  if pid_alive "$HOME/.brahman_eval.pid" || pid_alive "$HOME/.brahman_profile_build.pid"; then
    sleep 120
    continue
  fi

  key2=$(read_key_from_env "$KEY2_ENV")
  key3=$(read_key_from_env "$KEY3_ENV")
  key1=$(read_key_from_env "$KEY1_ENV")

  [[ -n "$key2" ]] && run_key_batches "KEY2-NEW" "$key2" "$KEY2_DAILY" "$KEY2_MIN_BAL"
  [[ -n "$key3" ]] && run_key_batches "KEY3-NEW" "$key3" "$KEY3_DAILY" "$KEY3_MIN_BAL"

  if [[ -n "$key1" ]]; then
    k1_bal=$(keenable_balance_usd "$key1")
    k1_info=$(check_key1_renewal "$k1_bal")
    renewed_flag="${k1_info%%:*}"
    rest="${k1_info#*:}"
    k1_target="${rest%%:*}"
    if [[ "$renewed_flag" == "1" ]]; then
      echo "=== [$(TZ=Asia/Kolkata date "+%F %T IST")] KEY1 RENEWED -> upgraded to ${k1_target}/day (total $((KEY2_DAILY + KEY3_DAILY + k1_target))/day) ===" >> "$LOG"
    fi
    run_key_batches "KEY1-OLD" "$key1" "$k1_target" "$KEY1_MIN_BAL"
  fi

  echo "$today" > "$DONE_FILE"
  (cd /home/mihir/wt-depth-report/backend && WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var "$PY" -m app.cli kb-depth-report) | tee -a "$LOG" >> "$DEPTH_LOG"
  sleep 600
done
