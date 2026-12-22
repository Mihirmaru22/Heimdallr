#!/usr/bin/env bash
set -uo pipefail

cd /home/mihir/wt-sector-meta/backend || exit 1
export WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var
export PYTHONPATH=.
PY=/home/mihir/Heimdallr-kb/backend/.venv/bin/python

LOG="$HOME/midmarket_15k_daily.log"
DEPTH_LOG="$HOME/depth_daily_coverage.log"
MIN_AVAIL_KB=10485760

CRAWL_PID_FILE="$HOME/.brahman_crawl.pid"
EVAL_PID_FILE="$HOME/.brahman_eval.pid"
PROFILE_PID_FILE="$HOME/.brahman_profile_build.pid"
STEP4_STAMP="$HOME/.brahman_midmarket_4_last_ts"

ts() { TZ=Asia/Kolkata date "+%Y-%m-%d %H:%M:%S IST"; }

pid_alive() {
  local pf="$1"
  [[ -f "$pf" ]] || return 1
  local pid
  pid=$(tr -d '[:space:]' < "$pf" 2>/dev/null || true)
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null
}

pick_next_queue() {
  # Returns "TAG|COUNTRIES|SIZES|UNCRAWLED" for the first non-empty queue.
  "$PY" - << 'PY'
import psycopg
from app.kb.pdl import kb_dsn

QUEUES = [
    ("EU201", "DE,FR,SE,NO,DK,FI", "201-500"),
    ("NXT201", "NL,BE,CH,AT,IE,CA,AU", "201-500"),
    ("NXT501", "NL,BE,CH,AT,IE,CA,AU", "501-1000"),
    ("EU501", "DE,FR,SE,NO,DK,FI", "501-1000"),
]
with psycopg.connect(kb_dsn(), options="-c default_transaction_read_only=on") as conn:
    for tag, countries, sizes in QUEUES:
        iso_list = countries.split(",")
        cnt = conn.execute("""
            SELECT count(DISTINCT p.domain)
            FROM kb.pdl_company p
            LEFT JOIN kb.homepage h ON h.domain = p.domain
            WHERE p.iso2 = ANY(%s)
              AND p.size = %s
              AND p.domain IS NOT NULL
              AND p.domain_rows <= 20
              AND h.domain IS NULL
        """, (iso_list, sizes)).fetchone()[0]
        if cnt > 0:
            print(f"{tag}|{countries}|{sizes}|{cnt}")
            break
    else:
        print("EMPTY|||0")
PY
}

echo "=== [$(ts)] Starting 24h midmarket crawl loop (auto market rollover + incremental 4/6 + PID lock) ===" >> "$LOG"

should_pause() {
  if pid_alive "$EVAL_PID_FILE" || pid_alive "$PROFILE_PID_FILE"; then
    return 0
  fi
  local hm
  hm=$(TZ=Asia/Kolkata date +%H%M)
  # Yield around 18:45-19:15 IST (nightly baseline) and 05:15-05:45 IST (morning reset slot).
  if (( (10#$hm >= 1845 && 10#$hm < 1915) || (10#$hm >= 515 && 10#$hm < 545) )); then
    return 0
  fi
  return 1
}

batch_num=0
run_one_batch() {
  local tag="$1"
  local countries="$2"
  local sizes="$3"
  local uncrawled="$4"
  local budget_sec=10800
  local start_ep
  start_ep=$(date +%s)
  echo "$$" > "$CRAWL_PID_FILE"
  echo "=== [$(ts)] START $tag (max ${budget_sec}s; countries=$countries sizes=$sizes uncrawled=$uncrawled) ===" >> "$LOG"

  (
    while true; do
      sleep 300
      elapsed=$(( $(date +%s) - start_ep ))
      echo "[heartbeat $(ts)] $tag elapsed=${elapsed}s alive=1" >> "$LOG"
    done
  ) &
  local hb_pid=$!

  set +e
  # Use setsid + timeout so grandchildren (kb-link-uk etc.) never leak as orphans.
  timeout --foreground --signal=TERM --kill-after=60 "${budget_sec}s" bash -c "
    set -euo pipefail
    PY=/home/mihir/Heimdallr-kb/backend/.venv/bin/python
    export WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var
    export PYTHONPATH=.
    STEP4_STAMP='$STEP4_STAMP'
    ts() { TZ=Asia/Kolkata date \"+%Y-%m-%d %H:%M:%S IST\"; }

    cd /home/mihir/wt-sector-meta/backend
    echo \"=== [\$(ts)] 1/6: kb-homepages --limit 5000 ($countries $sizes) ===\"
    \"\$PY\" -m app.cli kb-homepages --own-fetch --biggest-first --country $countries --sizes $sizes --limit 5000 --concurrency 4
    echo \"=== [\$(ts)] 2/6: kb-pages --limit 3500 --lanes 64 ===\"
    \"\$PY\" -m app.cli kb-pages --limit 3500 --lanes 64
    echo \"=== [\$(ts)] 3/6: kb-branches ===\"
    \"\$PY\" -m app.cli kb-branches

    echo \"=== [\$(ts)] 4/6: incremental kb-tech (new/changed since last run + pending DNS) ===\"
    \"\$PY\" - << 'PYEOF'
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
import psycopg
from app.kb import tech
from app.kb.pdl import kb_dsn

stamp = Path('$STEP4_STAMP')
run_started = datetime.now(UTC)
if stamp.is_file():
    since = datetime.fromisoformat(stamp.read_text().strip())
else:
    since = run_started - timedelta(hours=24)

t0 = time.monotonic()
with psycopg.connect(kb_dsn(), autocommit=True) as conn:
    conn.execute(tech.SCHEMA_SQL)
    idx = tech.TechIndex.load()
    h_rows = conn.execute(
        'SELECT domain, title, description, text FROM kb.homepage WHERE found AND collected_at >= %s',
        (since,),
    ).fetchall()
    saved_c = 0
    for dom, title, desc, text in h_rows:
        m = tech.detect_compliance(' '.join(x for x in (title, desc, text) if x))
        if m:
            saved_c += tech.save_matches(conn, dom, m)
    p_saved = 0
    if conn.execute(\"SELECT to_regclass('kb.company_page')\").fetchone()[0]:
        p_rows = conn.execute(
            'SELECT domain, kind, title, text FROM kb.company_page WHERE fetched_at >= %s',
            (since,),
        ).fetchall()
        for dom, kind, title, text in p_rows:
            body = f\"{title or ''}\\n{text or ''}\"
            m = tech.detect_compliance(body)
            if kind in ('careers', 'job'):
                m.extend(idx.scan_job_text(body))
            if m:
                p_saved += tech.save_matches(conn, dom, m)
print(f'Incremental DB scan since {since.isoformat()} in {time.monotonic()-t0:.1f}s: '
      f'homepages={len(h_rows):,} (compliance+{saved_c:,}), pages={len(p_rows):,} (matches+{p_saved:,})', flush=True)
stamp.write_text(run_started.isoformat() + '\\n')
PYEOF
    \"\$PY\" -m app.cli kb-tech --dns --concurrency 256

    echo \"=== [\$(ts)] 5/6: kb-classify --teacher claude ===\"
    \"\$PY\" -m app.cli kb-classify --teacher claude

    echo \"=== [\$(ts)] 6/6: depth linkers & hiring ===\"
    cd /home/mihir/wt-uk-postcode/backend && \"\$PY\" -m app.cli kb-link-uk --sample 0
    cd /home/mihir/wt-india-cin/backend && \"\$PY\" -m app.cli kb-link-india-cin --sample 0
    cd /home/mihir/wt-gleif-reg/backend && \"\$PY\" -m app.cli kb-link-gleif-reg
    cd /home/mihir/wt-compliance/backend && \"\$PY\" -m app.cli kb-scan-compliance --sample 0
    cd /home/mihir/wt-hiring-ats/backend && \"\$PY\" -m app.cli kb-load-hiring
  " >> "$LOG" 2>&1
  local rc=$?
  set -e

  kill "$hb_pid" 2>/dev/null || true
  wait "$hb_pid" 2>/dev/null || true
  rm -f "$CRAWL_PID_FILE"

  if (( rc != 0 && rc != 124 && rc != 137 )); then
    echo "ERROR [$(ts)] $tag failed rc=$rc" >> "$LOG"
    return 1
  fi

  (cd /home/mihir/wt-depth-report/backend && WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var "$PY" -m app.cli kb-depth-report) | tee -a "$LOG" >> "$DEPTH_LOG"
  echo "=== [$(ts)] END $tag ===" >> "$LOG"
  return 0
}

trap 'rm -f "$CRAWL_PID_FILE"' EXIT

while true; do
  if should_pause; then
    sleep 180
    continue
  fi
  avail_kb=$(df --output=avail / | tail -n 1 | tr -d " ")
  if (( avail_kb < MIN_AVAIL_KB )); then
    echo "=== [$(ts)] PAUSED: root disk <10 GB free ===" >> "$LOG"
    sleep 3600
    continue
  fi
  qinfo=$(pick_next_queue || echo "EMPTY|||0")
  IFS='|' read -r qtag qcountries qsizes quncrawled <<< "$qinfo"
  if [[ "$qtag" == "EMPTY" || -z "$qcountries" ]]; then
    echo "=== [$(ts)] All configured queues empty; sleeping 3600s ===" >> "$LOG"
    sleep 3600
    continue
  fi
  batch_num=$(( batch_num + 1 ))
  today=$(TZ=Asia/Kolkata date +%F)
  if ! run_one_batch "$qtag-$today-#$batch_num" "$qcountries" "$qsizes" "$quncrawled"; then
    sleep 900
  else
    sleep 60
  fi
done
