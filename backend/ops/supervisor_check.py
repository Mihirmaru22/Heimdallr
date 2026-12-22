#!/usr/bin/env python3
"""User-level idempotent supervisor logic for Heimdallr/Brahman autonomous tmux loops.

Stall detection requires BOTH the log mtime AND a real DB + tmux-pane progress signal
to remain frozen for >= 60 minutes inside the loop's active working window.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
HOME = Path.home()
SUP_LOG = HOME / "supervisor.log"
STATE_FILE = HOME / "supervisor_restarts.json"
PG_FLAG = HOME / "supervisor_pg_down.flag"

LOG_MAX_BYTES = 200 * 1024 * 1024  # 200 MB
STALL_SECONDS = 3600  # 60 minutes
CRASH_WINDOW_SECONDS = 3600  # 1 hour
MAX_RESTARTS_PER_HOUR = 3  # >3 deaths in 1h => flag & halt auto-restart
MIN_DISK_FREE_BYTES = 10 * 1024**3


def ts() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def log_line(msg: str) -> None:
    line = f"[{ts()}] {msg}\n"
    with open(SUP_LOG, "a", encoding="utf-8") as f:
        f.write(line)


def run(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)


def rotate_large_logs() -> None:
    """Copy-truncate + gzip any log >200 MB cleanly without sudo or killing processes."""
    candidates = list(HOME.glob("*.log"))
    eval_runs = HOME / "Heimdallr-eval" / "eval" / "runs"
    if eval_runs.is_dir():
        candidates.extend(eval_runs.glob("*worker*.log"))
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
            size = path.stat().st_size
            if size <= LOG_MAX_BYTES:
                continue
            rot = path.with_name(f"{path.name}.{stamp}")
            shutil.copy2(path, rot)
            with open(path, "r+", encoding="utf-8", errors="replace") as fh:
                fh.truncate(0)
            gz = rot.with_name(f"{rot.name}.gz")
            with open(rot, "rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            rot.unlink(missing_ok=True)
            log_line(f"LOGROTATE {path} ({size / (1024 * 1024):.1f} MB) -> {gz.name}")
        except OSError as exc:
            log_line(f"LOGROTATE WARN {path}: {exc}")


def query_db_progress() -> tuple[bool, str, dict[str, str]]:
    """Verify Postgres answers SELECT 1 and capture real DB progress markers per loop."""
    py = HOME / "Heimdallr-kb/backend/.venv/bin/python"
    env = dict(os.environ)
    env["PYTHONPATH"] = "/home/mihir/Heimdallr-kb-work/backend"
    ping_code = """import psycopg
from app.kb.pdl import kb_dsn
with psycopg.connect(kb_dsn(), connect_timeout=5) as c:
    assert c.execute('SELECT 1').fetchone()[0] == 1"""
    try:
        ping = subprocess.run(
            [str(py), "-c", ping_code],
            cwd=HOME / "Heimdallr-kb-work/backend",
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return False, f"SELECT 1 timeout: {exc}", {}
    if ping.returncode != 0:
        return False, (ping.stderr or ping.stdout or f"rc={ping.returncode}").strip()[:300], {}

    code = """
import json, psycopg
from app.kb.pdl import kb_dsn
out = {}
with psycopg.connect(kb_dsn(), connect_timeout=5) as c:
    out["kb_train"] = "|".join(str(x) for x in c.execute(
        "SELECT count(*), count(*) FILTER (WHERE sector IS NOT NULL), coalesce(max(labelled_at)::text, '') FROM kb.company_label"
    ).fetchone())
    out["gemma_218k"] = "|".join(str(x) for x in c.execute(
        "SELECT count(*), coalesce(max(labelled_at)::text, '') FROM kb.gemma_profile"
    ).fetchone())
    out["linkedin_daily"] = "|".join(str(x) for x in c.execute(
        "SELECT count(*), coalesce(max(checked_at)::text, '') FROM kb.linkedin_search_run"
    ).fetchone())
    out["midmarket_15k"] = "|".join(str(x) for x in c.execute(
        "SELECT coalesce((SELECT n_live_tup FROM pg_stat_user_tables WHERE schemaname='kb' AND relname='homepage'), 0), "
        "coalesce((SELECT n_live_tup FROM pg_stat_user_tables WHERE schemaname='kb' AND relname='company_page'), 0), "
        "coalesce((SELECT max(collected_at)::text FROM kb.homepage), '')"
    ).fetchone())
print(json.dumps(out))
"""
    try:
        res = subprocess.run(
            [str(py), "-c", code],
            cwd=HOME / "Heimdallr-kb-work/backend",
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return True, "ok (progress query slow)", {}
    if res.returncode != 0:
        return True, "ok", {}
    try:
        db_sigs = json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        db_sigs = {}
    return True, "ok", db_sigs


def tmux_sessions() -> set[str]:
    res = run(["tmux", "list-sessions", "-F", "#{session_name}"], timeout=10)
    if res.returncode != 0:
        return set()
    return {s.strip() for s in res.stdout.splitlines() if s.strip()}


def tmux_pane_hash(session: str) -> str:
    res = run(["tmux", "capture-pane", "-pt", session, "-S", "-40"], timeout=5)
    if res.returncode != 0:
        return ""
    return hashlib.sha256(res.stdout.encode("utf-8", errors="replace")).hexdigest()[:16]


def tail_text(path: Path, n_bytes: int = 4096) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > n_bytes:
                f.seek(-n_bytes, os.SEEK_END)
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def newest_mtime(paths: list[Path]) -> float | None:
    mtimes: list[float] = []
    for p in paths:
        try:
            if p.exists():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            continue
    return max(mtimes) if mtimes else None


def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("restarts", {})
            data.setdefault("flagged", {})
            data.setdefault("progress", {})
            return data
    except (OSError, ValueError):
        pass
    return {"restarts": {}, "flagged": {}, "progress": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def pgrep_active(pattern: str) -> bool:
    return run(["pgrep", "-f", pattern], timeout=5).returncode == 0


def disk_free_bytes() -> int:
    return shutil.disk_usage("/").free


def done_today(path: Path) -> bool:
    today = datetime.now(IST).strftime("%Y-%m-%d")
    try:
        return path.read_text(encoding="utf-8").strip() == today
    except OSError:
        return False


def eval_all_done() -> bool:
    res = run(["/usr/bin/env", "python3", str(HOME / "eval_nightly_gemma_driver.py"), "--mode", "all-done"], timeout=15)
    return res.returncode == 0


def kb_train_done() -> bool:
    t = tail_text(HOME / "kb_train_run2.log", 8192)
    return "SECTOR + META DESC PIPELINE COMPLETE" in t


def is_intentionally_paused_tail(path: Path) -> bool:
    tail = "\n".join(tail_text(path, 4096).splitlines()[-6:])
    markers = (
        "PAUSED:", "Sleeping ", "All pending real companies complete", "No more candidate companies remaining",
        "Waiting ", "all-done", "After 08:00 IST",
    )
    return any(m in tail for m in markers)


def eval_progress_sig() -> str:
    parts = [tmux_pane_hash("eval_nightly_gemma")]
    eval_runs = sorted(
        (HOME / "Heimdallr-eval/eval/runs").glob("*worker*.log"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:2]
    for p in [HOME / "eval_nightly_report.txt", HOME / "eval_nightly_state.json", *eval_runs]:
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_size}:{int(st.st_mtime)}")
        except OSError:
            continue
    return "|".join(parts)


def pid_lock_alive(pf: Path) -> bool:
    try:
        pid = int(pf.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def loop_specs(db_sigs: dict[str, str]) -> list[dict]:
    now = datetime.now(IST)
    hm = now.hour * 100 + now.minute
    eval_runs = sorted(
        (HOME / "Heimdallr-eval/eval/runs").glob("*worker*.log"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:3]

    return [
        {
            "name": "midmarket_15k",
            "cmd": "tmux new-session -d -s midmarket_15k \"bash /home/mihir/run_midmarket_15k_daily.sh\"",
            "logs": [HOME / "midmarket_15k_daily.log"],
            "progress_sig": lambda: f"{db_sigs.get('midmarket_15k', '')}|{tmux_pane_hash('midmarket_15k')}",
            "done": lambda: False,
            "in_window": disk_free_bytes() >= MIN_DISK_FREE_BYTES
            and not pid_lock_alive(HOME / ".brahman_eval.pid")
            and not pid_lock_alive(HOME / ".brahman_profile_build.pid"),
            "min_grace_sec": 900,
        },
        {
            "name": "gemma_218k",
            "cmd": "tmux new-session -d -s gemma_218k \"bash /home/mihir/run_gemma_218k.sh\"",
            "logs": [HOME / "gemma_218k.log"],
            "progress_sig": lambda: f"{db_sigs.get('gemma_218k', '')}|{tmux_pane_hash('gemma_218k')}",
            "done": lambda: "All pending real companies complete" in tail_text(HOME / "gemma_218k.log", 8192),
            "in_window": not is_intentionally_paused_tail(HOME / "gemma_218k.log"),
            "min_grace_sec": 600,
        },
        {
            "name": "gemma_218k_k2",
            "cmd": "tmux new-session -d -s gemma_218k_k2 \"bash /home/mihir/run_gemma_k2.sh\"",
            "logs": [HOME / "gemma_k2.log"],
            "progress_sig": lambda: f"{db_sigs.get('gemma_218k', '')}|{tmux_pane_hash('gemma_218k_k2')}",
            "done": lambda: "All pending real companies complete" in tail_text(HOME / "gemma_k2.log", 8192),
            "in_window": not is_intentionally_paused_tail(HOME / "gemma_k2.log"),
            "min_grace_sec": 600,
        },
        {
            "name": "gemma_218k_k3",
            "cmd": "tmux new-session -d -s gemma_218k_k3 \"bash /home/mihir/run_gemma_k3.sh\"",
            "logs": [HOME / "gemma_k3.log"],
            "progress_sig": lambda: f"{db_sigs.get('gemma_218k', '')}|{tmux_pane_hash('gemma_218k_k3')}",
            "done": lambda: "All pending real companies complete" in tail_text(HOME / "gemma_k3.log", 8192),
            "in_window": not is_intentionally_paused_tail(HOME / "gemma_k3.log"),
            "min_grace_sec": 600,
        },
        {
            "name": "linkedin_daily",
            "cmd": "tmux new-session -d -s linkedin_daily \"bash /home/mihir/run_linkedin_daily.sh\"",
            "logs": [HOME / "linkedin_daily.log"],
            "progress_sig": lambda: f"{db_sigs.get('linkedin_daily', '')}|{tmux_pane_hash('linkedin_daily')}",
            "done": lambda: "No more candidate companies remaining." in tail_text(HOME / "linkedin_daily.log", 8192),
            "in_window": (1330 <= hm < 1835) and not done_today(HOME / "linkedin_daily_done_date.txt")
            and not is_intentionally_paused_tail(HOME / "linkedin_daily.log")
            and not pid_lock_alive(HOME / ".brahman_eval.pid")
            and not pid_lock_alive(HOME / ".brahman_profile_build.pid"),
            "min_grace_sec": 900,
        },
        {
            "name": "eval_nightly_gemma",
            "cmd": (
                "tmux new-session -d -s eval_nightly_gemma "
                "\"bash -lc '/home/mihir/eval_nightly_gemma_loop.sh >> /home/mihir/eval_nightly_gemma_loop.log 2>&1; "
                "echo EXIT_CODE=\\$? >> /home/mihir/eval_nightly_gemma_loop.log'\""
            ),
            "logs": [HOME / "eval_nightly_gemma_loop.log", HOME / "eval_nightly_driver.log", *eval_runs],
            "progress_sig": eval_progress_sig,
            "done": eval_all_done,
            "in_window": (hm >= 1900 or hm < 800) and not is_intentionally_paused_tail(HOME / "eval_nightly_gemma_loop.log"),
            "min_grace_sec": 900,
        },
        {
            "name": "kb_train",
            "cmd": (
                "tmux new-session -d -s kb_train "
                "\"bash -lc 'bash /home/mihir/run_kb_sector_meta.sh >> /home/mihir/kb_train_run2.log 2>&1'\""
            ),
            "logs": [HOME / "kb_train_run2.log"],
            "progress_sig": lambda: f"{db_sigs.get('kb_train', '')}|{tmux_pane_hash('kb_train')}",
            "done": kb_train_done,
            "in_window": not kb_train_done(),
            "min_grace_sec": 900,
        },
    ]


def can_restart(state: dict, name: str, now_epoch: float) -> tuple[bool, int]:
    hist = [float(t) for t in state["restarts"].get(name, []) if now_epoch - float(t) <= CRASH_WINDOW_SECONDS]
    state["restarts"][name] = hist
    if len(hist) >= MAX_RESTARTS_PER_HOUR:
        return False, len(hist)
    return True, len(hist)


def record_restart(state: dict, name: str, reason: str, now_epoch: float) -> None:
    hist = [float(t) for t in state["restarts"].get(name, []) if now_epoch - float(t) <= CRASH_WINDOW_SECONDS]
    hist.append(now_epoch)
    state["restarts"][name] = hist
    state["flagged"].pop(name, None)
    log_line(f"RESTART {name}: {reason} (restarts_1h={len(hist)})")


def main() -> int:
    rotate_large_logs()

    ok, pg_msg, db_sigs = query_db_progress()
    if not ok:
        PG_FLAG.write_text(f"{ts()} | {pg_msg}\n", encoding="utf-8")
        log_line(f"CRITICAL postgres_down: {pg_msg}; skipping all loop checks/restarts")
        return 1
    PG_FLAG.unlink(missing_ok=True)

    sessions = tmux_sessions()
    state = load_state()
    now_epoch = time.time()

    for spec in loop_specs(db_sigs):
        name = spec["name"]
        if spec["done"]():
            continue

        is_up = name in sessions
        reason: str | None = None

        if not is_up:
            reason = "tmux session missing"
        elif spec["in_window"]:
            sig = spec["progress_sig"]()
            prev = state["progress"].get(name) or {}
            if prev.get("sig") != sig:
                state["progress"][name] = {"sig": sig, "changed_at": now_epoch}
            changed_at = float(state["progress"][name]["changed_at"])
            mt = newest_mtime(spec["logs"])
            recent_r = [float(t) for t in state["restarts"].get(name, []) if now_epoch - float(t) <= spec["min_grace_sec"]]
            log_frozen = mt is not None and (now_epoch - mt) >= STALL_SECONDS
            prog_frozen = (now_epoch - changed_at) >= STALL_SECONDS
            if not recent_r and log_frozen and prog_frozen:
                log_m = (now_epoch - mt) / 60.0
                prog_m = (now_epoch - changed_at) / 60.0
                reason = f"stall detected (log frozen {log_m:.0f}m AND DB/pane progress frozen {prog_m:.0f}m >= 60m)"
                run(["tmux", "kill-session", "-t", name], timeout=10)

        if reason is None:
            continue

        allowed, cnt_1h = can_restart(state, name, now_epoch)
        if not allowed:
            if name not in state["flagged"]:
                msg = f"CRASH-LOOP {name}: >= {MAX_RESTARTS_PER_HOUR} restarts in 1h ({reason}); halting auto-restart"
                state["flagged"][name] = {"at": ts(), "restarts_1h": cnt_1h, "reason": reason}
                log_line(msg)
            continue

        res = subprocess.run(["bash", "-c", spec["cmd"]], capture_output=True, text=True, timeout=15, check=False)
        if res.returncode == 0:
            try:
                spec["logs"][0].parent.mkdir(parents=True, exist_ok=True)
                spec["logs"][0].touch(exist_ok=True)
            except OSError:
                pass
            state["progress"][name] = {"sig": spec["progress_sig"](), "changed_at": now_epoch}
            record_restart(state, name, reason, now_epoch)
        else:
            log_line(f"ERROR launching {name}: rc={res.returncode} {res.stderr.strip()[:200]}")

    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
