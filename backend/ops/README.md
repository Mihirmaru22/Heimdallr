# Server Ops Scripts (Code Freeze Snapshot)

Snapshots of the active `heimdallr` server-only launchers, supervisor, nightly eval driver,
register loaders, daily report, and `crontab -l` output (`crontab.txt`).

## Environment Variables Required (no secrets committed)
- `~/.registers_keys.env`: `COMPANIES_HOUSE_API_KEY`, `DATA_GOV_IN_API_KEY`
- `~/.google_ai_k2.env`, `~/.google_ai_k3.env`: Google AI keys for `gemma_218k_k2` / `gemma_218k_k3`
- `~/.keenable_linkedin.env`, `~/.keenable_key3.env`: Keenable keys for LinkedIn search shards
- `eval_nightly_gemma_driver.py`: `WEBDATA_EVAL_ORG_ID`, `WEBDATA_EVAL_USER_EMAIL`
- `~/Heimdallr-eval/backend/.env` / `~/Heimdallr/backend/.env`: `WEBDATA_DATABASE_URL`, `WEBDATA_KB_DATABASE_URL`, OpenRouter/search keys

## Clean Stop Order (Run ONLY on explicit go-ahead, before removing keys)

**Important:** disable cron **or** stop loops first, then disable cron so the 15-minute supervisor
cannot respawn stopped loops. Recommended order:

### 1. Stop worker/eval loops (inside tmux) and clear PID locks
```bash
tmux kill-session -t eval_nightly_gemma 2>/dev/null || true
tmux kill-session -t gemma_218k 2>/dev/null || true
tmux kill-session -t gemma_218k_k2 2>/dev/null || true
tmux kill-session -t gemma_218k_k3 2>/dev/null || true
tmux kill-session -t linkedin_daily 2>/dev/null || true
tmux kill-session -t midmarket_15k 2>/dev/null || true
# Reap any lingering child processes from midmarket/linkers/gemma
pkill -TERM -f "app\.cli (kb-homepages|kb-pages|kb-branches|kb-tech|kb-classify|kb-link-|kb-scan-compliance|kb-load-hiring)" 2>/dev/null || true
sleep 2
rm -f ~/.brahman_crawl.pid ~/.brahman_eval.pid ~/.brahman_profile_build.pid
```

### 2. Disable cron & `@reboot` entries (keep a backup first)
```bash
crontab -l > ~/crontab.backup.$(date +%F).txt
crontab -l | sed 's/^/# FROZEN: /' | crontab -
crontab -l
```

### 3. Stop supervisor (and verify nothing restarts)
```bash
pkill -TERM -f "brahman_supervisor\.sh|supervisor_check\.py" 2>/dev/null || true
tmux ls 2>/dev/null || echo "No tmux sessions running"
# Keep Postgres/Redis/SearXNG/tailscaled up unless shutting down infra too.
```

> Do **not** delete Postgres data, `~/weekly_kb_profile_done.txt`, or `~/.brahman_*` stamps.
> To unfreeze later, restore `crontab ~/crontab.backup.<date>.txt` and run `~/brahman_supervisor.sh`.
