#!/usr/bin/env bash
set -uo pipefail
export PATH="/home/mihir/.local/bin:/home/mihir/.webdata/services/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
cd /home/mihir/wt-depth-report/backend || exit 1
export WEBDATA_DATA_DIR=/home/mihir/Heimdallr-eval/backend/var
export PYTHONPATH=/home/mihir/wt-depth-report/backend:/home/mihir
/home/mihir/Heimdallr-kb/backend/.venv/bin/python /home/mihir/brahman_daily_report.py >> /home/mihir/daily_report_cron.log 2>&1
