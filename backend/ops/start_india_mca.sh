#!/usr/bin/env bash
set -euo pipefail
set -a; source /home/mihir/.registers_keys.env; set +a
exec /home/mihir/Heimdallr-kb/backend/.venv/bin/python /home/mihir/run_india_mca_load.py
