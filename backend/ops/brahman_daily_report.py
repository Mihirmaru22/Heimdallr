#!/usr/bin/env python3
"""Generate daily autonomous Brahman + Eval markdown report (~/reports/brahman_YYYY-MM-DD.md + LATEST.md)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, "/home/mihir/wt-depth-report/backend")
sys.path.insert(0, str(Path.home()))

import psycopg
import supervisor_check

from app.kb import depth_report, loop_resilience
from app.kb.pdl import kb_dsn

IST = ZoneInfo("Asia/Kolkata")
HOME = Path.home()
REPORTS_DIR = HOME / "reports"
SUP_LOG = HOME / "supervisor.log"
SUP_STATE = HOME / "supervisor_restarts.json"
PG_FLAG = HOME / "supervisor_pg_down.flag"
USAGE_FILE = HOME / "Heimdallr-eval/backend/var/search_usage.json"
EVAL_REPORT = HOME / "eval_nightly_report.txt"
EVAL_STATE = HOME / "eval_nightly_state.json"

DISK_WARN_GB = 25.0


def pct(n: int, d: int) -> str:
    return f"{(100.0 * n / d):.2f}%" if d else "0.00%"


def tmux_sessions() -> set[str]:
    res = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], text=True, capture_output=True, check=False)
    return {s.strip() for s in res.stdout.splitlines() if s.strip()} if res.returncode == 0 else set()


def parse_supervisor_24h(now_ist: datetime) -> tuple[list[str], dict]:
    cutoff = now_ist - timedelta(hours=24)
    events: list[str] = []
    if SUP_LOG.is_file():
        for ln in SUP_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) IST\]\s*(.*)$", ln)
            if not m:
                continue
            try:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            except ValueError:
                continue
            if dt >= cutoff:
                events.append(ln)
    try:
        st = json.loads(SUP_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {"restarts": {}, "flagged": {}}
    return events, st


def tail_log_errors_24h() -> dict[str, int]:
    """Scan loop logs for FAIL / ERROR / Exception counts (rough 24h window via tail slices)."""
    files = {
        "midmarket_15k": HOME / "midmarket_15k_daily.log",
        "gemma_218k": HOME / "gemma_218k.log",
        "linkedin_daily": HOME / "linkedin_daily.log",
        "eval_nightly_gemma": HOME / "eval_nightly_gemma_loop.log",
        "kb_train": HOME / "kb_train_run2.log",
    }
    counts: dict[str, int] = {}
    for lp, path in files.items():
        if not path.is_file():
            counts[lp] = 0
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-5000:]
        counts[lp] = sum(
            1 for ln in lines
            if re.search(r"\b(?:FAIL domain=|Traceback|RuntimeError|ERROR \[|skip [a-z0-9.-]+:)\b", ln)
        )
    return counts


def parse_last_night_evals() -> dict:
    """Extract the most recent NIGHTLY WINDOW runs + same-night main comparison."""
    out: dict = {"window": None, "kb_count": None, "runs": [], "notes": []}
    if not EVAL_REPORT.is_file():
        return out
    text = EVAL_REPORT.read_text(encoding="utf-8", errors="replace")
    win_matches = list(re.finditer(r"NIGHTLY WINDOW ([^|\n]+).*?kb\.company_profile count:\s*(\d+)", text))
    if not win_matches:
        return out
    last_m = win_matches[-1]
    out["window"] = last_m.group(1).strip()
    out["kb_count"] = int(last_m.group(2))
    chunk = text[last_m.start() :]

    for blk in re.split(r"\n(?=\[)", chunk):
        hdr = re.match(r"\[([^\]]+)\]\s+(\S+)\s+\|\s+question=", blk.strip())
        if hdr:
            refs_m = re.search(r"refs / shas\s*:\s*([^|\n]+)", blk)
            status_m = re.search(r"status\s*:\s*([^\n]+)", blk)
            score_m = re.search(r"must-have score\s*:\s*([^\n]+)", blk)
            wrong_m = re.search(r"wrong rows\s*:\s*([^\n]+)", blk)
            g_m = re.search(r"provider Google calls\s*:\s*total=(\d+)\s*\|\s*(\{[^\n]+\})", blk)
            or_m = re.search(
                r"provider OpenRouter calls:\s*total=(\d+)\s*\|\s*(\{[^\n]+\})\s*\|\s*or_delta=(\d+)\s*\|\s*left=(\S+)",
                blk,
            )
            wall_m = re.search(r"run window\s*:\s*([^\n]+)", blk)
            g_dict = json.loads(g_m.group(2)) if g_m else {}
            g_ok = sum(int(v.get("ok", 0)) if isinstance(v, dict) else int(v) for v in g_dict.values())
            or_dict = json.loads(or_m.group(2)) if or_m else {}
            or_ok = sum(int(v.get("ok", 0)) if isinstance(v, dict) else int(v) for v in or_dict.values())
            out["runs"].append({
                "ts": hdr.group(1),
                "label": hdr.group(1),
                "key": hdr.group(2),
                "refs": refs_m.group(1).strip() if refs_m else "-",
                "status": status_m.group(1).strip() if status_m else "-",
                "score": score_m.group(1).strip() if score_m else "-",
                "wrong": wrong_m.group(1).strip() if wrong_m else "-",
                "google_ok": g_ok,
                "google_total": int(g_m.group(1)) if g_m else 0,
                "google_by_model": g_dict,
                "or_ok": or_ok,
                "or_total": int(or_m.group(1)) if or_m else 0,
                "or_delta": int(or_m.group(3)) if or_m else 0,
                "or_left": or_m.group(4) if or_m else "-",
                "wall": wall_m.group(1).strip() if wall_m else "-",
            })
        elif any(tag in blk for tag in ("[WINDOW PAUSED", "[WAITING 05:30 IST", "[BLOCKED", "[NIGHTLY QUEUE STOPPED", "[EVAL ERROR")):
            for ln in blk.strip().splitlines():
                s = ln.strip()
                if s.startswith(("[WINDOW PAUSED", "[WAITING 05:30 IST", "[BLOCKED", "[NIGHTLY QUEUE STOPPED", "[EVAL ERROR")):
                    out["notes"].append(s)

    # Cross-night baseline map (valid ONLY when kb.company_profile count matches + OpenRouter-only/valid)
    cross_main: dict[str, tuple[int, int, str]] = {}
    ev_state_p = HOME / "eval_nightly_state.json"
    if ev_state_p.is_file():
        try:
            ev_st = json.loads(ev_state_p.read_text())
            for qk, mrec in (ev_st.get("or_main_baselines") or {}).items():
                sm = re.match(r"(\d+)/(\d+)", str(mrec.get("score") or ""))
                if sm and mrec.get("kb_count") is not None:
                    cross_main[qk] = (int(sm.group(1)), int(mrec["kb_count"]), str(mrec.get("label") or "main"))
        except (OSError, ValueError):
            pass

    same_night_main: dict[str, int] = {}
    for r in out["runs"]:
        if "origin/main" in r["refs"] and r["refs"].count("origin/") == 1:
            sm = re.match(r"(\d+)/(\d+)", r["score"])
            if sm:
                same_night_main[r["key"]] = int(sm.group(1))
    for r in out["runs"]:
        sm = re.match(r"(\d+)/(\d+)", r["score"])
        if "origin/main" in r["refs"] and r["refs"].count("origin/") == 1:
            r["vs_main"] = f"baseline (kb={out['kb_count']:,})"
        elif r["key"] in same_night_main and sm:
            diff = int(sm.group(1)) - same_night_main[r["key"]]
            r["vs_main"] = f"{diff:+d} vs main ({same_night_main[r['key']]}/{sm.group(2)})"
        elif r["key"] in cross_main and sm:
            base_n, base_kb, base_lbl = cross_main[r["key"]]
            if out["kb_count"] == base_kb:
                diff = int(sm.group(1)) - base_n
                r["vs_main"] = f"{diff:+d} vs {base_lbl} (kb={base_kb:,})"
            else:
                r["vs_main"] = f"INVALID kb changed ({base_kb:,} -> {out['kb_count']:,})"
        else:
            r["vs_main"] = "awaiting main baseline"
    return out


def parse_score_num(score_str: str) -> int | None:
    m = re.match(r"(\d+)/(\d+)", score_str or "")
    return int(m.group(1)) if m else None


def active_hours_from_epochs(epochs: list[float], max_gap_sec: float = 180.0) -> float:
    """Measure active runtime hours from row timestamps, excluding pause/restart gaps > 3 min."""
    if not epochs:
        return 0.0
    if len(epochs) == 1:
        return 10.0 / 3600.0
    active_s = 10.0
    for prev, cur in zip(epochs, epochs[1:]):
        gap = cur - prev
        if 0 < gap <= max_gap_sec:
            active_s += gap
        elif gap > max_gap_sec:
            active_s += 10.0
    return active_s / 3600.0


def main() -> int:
    now_ist = datetime.now(IST)
    today = now_ist.strftime("%Y-%m-%d")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    disk = shutil.disk_usage("/")
    free_gb = disk.free / (1024**3)
    low_disk = free_gb < DISK_WARN_GB

    sessions = tmux_sessions()
    sup_events, sup_state = parse_supervisor_24h(now_ist)
    flagged = sup_state.get("flagged") or {}
    log_errs = tail_log_errors_24h()
    evals = parse_last_night_evals()
    usage = depth_report.read_search_usage(USAGE_FILE)

    pg_ok = True
    pg_err = ""
    cohort_stats: dict = {}
    growth: dict = {}
    fail_summary: dict = {"by_loop": {}, "top_errors": []}
    gemma_models_24h: list[tuple[str, int]] = []
    cov_extra: dict = {}

    try:
        with psycopg.connect(kb_dsn(), connect_timeout=10) as conn:
            conn.execute("SELECT 1")
            dm = depth_report.compute_depth_metrics(conn, usage_path=USAGE_FILE)
            cohort_stats = {
                "total": dm.cohort_total,
                "uk": dm.cohort_uk,
                "in": dm.cohort_in,
                "leadership": dm.leadership,
                "uk_linked": dm.uk_linked,
                "in_linked": dm.in_linked,
                "uk_net_assets": dm.uk_net_assets,
                "hiring_open": dm.hiring_open,
                "hiring_no_open": dm.hiring_no_open,
                "hiring_known": dm.hiring_known,
                "gemma_done": dm.gemma_done,
                "total_profiles": dm.total_profiles,
            }
            # Existing-cohort coverage for full profile, phone, email, offices
            row_cov = conn.execute(
                """WITH hp_has AS (
                       SELECT domain,
                              (coalesce(jsonb_array_length(phones), 0) > 0) AS hp_ph,
                              (coalesce(jsonb_array_length(emails), 0) > 0) AS hp_em
                       FROM kb.homepage
                   ),
                   cp_has AS (
                       SELECT domain,
                              bool_or(coalesce(jsonb_array_length(phones), 0) > 0) AS cp_ph,
                              bool_or(coalesce(jsonb_array_length(emails), 0) > 0) AS cp_em
                       FROM kb.company_page GROUP BY domain
                   ),
                   br_has AS (
                       SELECT domain,
                              true AS has_br,
                              bool_or(phone IS NOT NULL) AS br_ph,
                              bool_or(email IS NOT NULL) AS br_em
                       FROM kb.company_branch GROUP BY domain
                   ),
                   gp_ok AS (
                       SELECT domain,
                              (sector IS NOT NULL AND description IS NOT NULL AND offers IS NOT NULL) AS full_gp
                       FROM kb.gemma_profile WHERE error IS NULL
                   )
                   SELECT count(*) FILTER (WHERE gp.full_gp),
                          count(*) FILTER (WHERE coalesce(hp.hp_ph, false) OR coalesce(cp.cp_ph, false) OR coalesce(br.br_ph, false)),
                          count(*) FILTER (WHERE coalesce(hp.hp_em, false) OR coalesce(cp.cp_em, false) OR coalesce(br.br_em, false)),
                          count(*) FILTER (WHERE coalesce(br.has_br, false))
                   FROM kb.depth_cohort c
                   LEFT JOIN gp_ok gp ON gp.domain = c.domain
                   LEFT JOIN hp_has hp ON hp.domain = c.domain
                   LEFT JOIN cp_has cp ON cp.domain = c.domain
                   LEFT JOIN br_has br ON br.domain = c.domain"""
            ).fetchone()
            cov_extra = {
                "full_profile_gemma": int(row_cov[0]),
                "phone": int(row_cov[1]),
                "email": int(row_cov[2]),
                "offices": int(row_cov[3]),
            }

            # 24h growth metrics
            real_tot, real_24h = conn.execute(
                "SELECT count(*) FILTER (WHERE real_page IS TRUE), "
                "count(*) FILTER (WHERE real_page IS TRUE AND labelled_at >= now() - interval '24 hours') "
                "FROM kb.company_label"
            ).fetchone()
            gp_done, gp_24h = conn.execute(
                "SELECT count(*) FILTER (WHERE error IS NULL), "
                "count(*) FILTER (WHERE error IS NULL AND labelled_at >= now() - interval '24 hours') "
                "FROM kb.gemma_profile"
            ).fetchone()
            gp_3h_rows = conn.execute(
                "SELECT model, extract(epoch FROM labelled_at)::float8 "
                "FROM kb.gemma_profile "
                "WHERE error IS NULL AND labelled_at >= now() - interval '3 hours' "
                "ORDER BY labelled_at"
            ).fetchall()
            all_3h_epochs = [float(ts_e) for _m, ts_e in gp_3h_rows]
            per_model_epochs: dict[str, list[float]] = {}
            for m_name, ts_e in gp_3h_rows:
                per_model_epochs.setdefault(str(m_name), []).append(float(ts_e))

            gemma_models_24h = conn.execute(
                "SELECT model, count(*)::int FROM kb.gemma_profile "
                "WHERE labelled_at >= now() - interval '24 hours' GROUP BY 1 ORDER BY 2 DESC"
            ).fetchall()
            gemma_rates_3h: list[tuple[str, int, float, float]] = []
            model_hr_map: dict[str, float] = {}
            for m_name, eps in sorted(per_model_epochs.items()):
                ah = max(active_hours_from_epochs(eps), 1.0 / 60.0)
                r_hr = len(eps) / ah
                model_hr_map[m_name] = r_hr
                gemma_rates_3h.append((m_name, len(eps), ah * 60.0, r_hr))

            comb_ah = active_hours_from_epochs(all_3h_epochs)
            comb_rate_hr = (len(all_3h_epochs) / comb_ah) if comb_ah > 0 else 0.0
            r26 = sum(v for k, v in model_hr_map.items() if "26b" in k)
            r31 = sum(v for k, v in model_hr_map.items() if "31b" in k)
            if r26 > 0 and r31 > 0:
                daily_proj = 6.75 * (r26 + r31) + 17.25 * r26
            elif r26 > 0:
                daily_proj = 24.0 * r26
            else:
                daily_proj = 24.0 * comb_rate_hr

            li_runs_tot, li_runs_24h = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE checked_at >= now() - interval '24 hours') "
                "FROM kb.linkedin_search_run"
            ).fetchone()
            li_ppl_tot, li_ppl_24h = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE seen_at >= now() - interval '24 hours') "
                "FROM kb.company_person WHERE source = 'linkedin_search'"
            ).fetchone()
            reg_tot, reg_24h = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE linked_at >= now() - interval '24 hours') "
                "FROM kb.domain_register_link"
            ).fetchone()
            reg_by_type = dict(
                conn.execute(
                    "SELECT registry, count(*)::int FROM kb.domain_register_link GROUP BY 1 ORDER BY 2 DESC"
                ).fetchall()
            )
            hir_tot = conn.execute(
                "SELECT count(*) FILTER (WHERE hiring_status = 'open_roles'), "
                "count(*) FILTER (WHERE hiring_status = 'no_open_roles') "
                "FROM kb.company_hiring"
            ).fetchone() if conn.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='kb' AND table_name='company_hiring' AND column_name='hiring_status'"
            ).fetchone() else conn.execute(
                "SELECT count(*) FILTER (WHERE total_open_jobs > 0), count(*) FILTER (WHERE total_open_jobs = 0) FROM kb.company_hiring"
            ).fetchone()
            gp_backlog = max(0, int(real_tot) - int(gp_done))
            eta_days = f"{gp_backlog / daily_proj:.1f} days" if daily_proj > 0 else "paused/unknown"

            growth = {
                "real_total": int(real_tot),
                "real_24h": int(real_24h),
                "gemma_done": int(gp_done),
                "gemma_24h": int(gp_24h),
                "gemma_3h_rows": len(all_3h_epochs),
                "gemma_3h_active_min": round(comb_ah * 60.0, 1),
                "gemma_active_hr": round(comb_rate_hr, 1),
                "gemma_daily_proj": int(round(daily_proj)),
                "gemma_rates_3h": gemma_rates_3h,
                "gemma_backlog": gp_backlog,
                "gemma_eta": eta_days,
                "li_searched_total": int(li_runs_tot),
                "li_searched_24h": int(li_runs_24h),
                "li_leaders_total": int(li_ppl_tot),
                "li_leaders_24h": int(li_ppl_24h),
                "reg_total": int(reg_tot),
                "reg_24h": int(reg_24h),
                "reg_by_type": reg_by_type,
                "hiring_open": int(hir_tot[0]),
                "hiring_no_open": int(hir_tot[1]),
            }
            fail_summary = loop_resilience.failed_queue_summary(conn, hours=24)
    except Exception as exc:
        pg_ok = False
        pg_err = f"{type(exc).__name__}: {exc}"

    # Determine top-level summary status line
    alerts: list[str] = []
    if not pg_ok or PG_FLAG.exists():
        alerts.append("Postgres down/unreachable")
    if low_disk:
        alerts.append(f"LOW DISK {free_gb:.1f} GB free (< {DISK_WARN_GB:.0f} GB)")
    if flagged:
        alerts.append("Crash-loop halted: " + ", ".join(sorted(flagged)))
    done_map = {sp["name"]: sp["done"]() for sp in supervisor_check.loop_specs({})}
    for lp in ("midmarket_15k", "gemma_218k", "linkedin_daily", "eval_nightly_gemma"):
        if lp not in sessions and lp not in flagged and not done_map.get(lp, False):
            alerts.append(f"{lp} tmux missing")
    status_line = "**OK**" if not alerts else f"**NEEDS ATTENTION**: {'; '.join(alerts)}"

    lines: list[str] = [
        f"# Brahman Daily Report — {today} ({now_ist.strftime('%H:%M IST')})",
        "",
        f"Summary: {status_line}",
    ]
    if low_disk:
        lines += [
            "",
            "> [!WARNING]",
            f"> Free root disk space is **{free_gb:.1f} GB** (below the 25 GB warning threshold; crawl pauses at 10 GB).",
        ]
    if flagged:
        lines += [
            "",
            "> [!CAUTION]",
            "> Crash-loop guard halted restarts for: "
            + ", ".join(f"`{k}` ({v.get('reason')})" for k, v in sorted(flagged.items())),
        ]

    used_gb = disk.used / (1024**3)
    disk_delta_str = ""
    try:
        prev_reports = sorted(
            p for p in Path("/home/mihir/reports").glob("brahman_*.md") if today not in p.name
        )
        if prev_reports:
            m = re.search(r"\(([0-9.]+) GB used /", prev_reports[-1].read_text(errors="replace"))
            if m:
                delta = used_gb - float(m.group(1))
                disk_delta_str = f", `{delta:+.1f} GB/day` vs {prev_reports[-1].stem.replace('brahman_', '')}"
    except Exception:
        pass
    lines += ["", "## 1. Health & Failed Queues", ""]
    lines.append(f"- **Postgres**: {'OK' if pg_ok else f'DOWN ({pg_err})'}")
    lines.append(
        f"- **Disk Free (`/`)**: `{free_gb:.1f} GB` ({used_gb:.1f} GB used / {disk.total / (1024**3):.1f} GB total{disk_delta_str})"
    )
    lines.append(f"- **Supervisor events (24h)**: `{len(sup_events)}` entries")
    for ev in sup_events[-10:]:
        lines.append(f"  - `{ev}`")
    lines += [
        "",
        "| Loop | tmux State | Errors (24h DB) | Log Errors (tail) | Retry Queue | Exhausted Queue |",
        "|---|---|---:|---:|---:|---:|",
    ]
    by_loop = fail_summary.get("by_loop") or {}
    for lp in ("midmarket_15k", "gemma_218k", "linkedin_daily", "eval_nightly_gemma", "kb_train"):
        st_lbl = "CRASH-LOOP HALTED" if lp in flagged else ("RUNNING" if lp in sessions else "STOPPED")
        fb = by_loop.get(lp, {})
        lines.append(
            f"| `{lp}` | {st_lbl} | {fb.get('errors_24h', 0):,} | {log_errs.get(lp, 0):,} | "
            f"{fb.get('retrying', 0):,} | {fb.get('exhausted', 0):,} |"
        )

    top_errs = fail_summary.get("top_errors") or []
    lines += ["", "### Top 10 Error Types (Last 24h)"]
    if top_errs:
        lines += ["", "| Loop | Error Type | Count |", "|---|---|---:|"]
        for row in top_errs:
            lines.append(f"| `{row['loop']}` | `{row['error_type']}` | {row['count']:,} |")
    else:
        lines.append("- None recorded in `kb.loop_failure` over the last 24h.")

    lines += ["", "## 2. Growth (Last 24h & Totals)", ""]
    if growth:
        lines += [
            "| Metric | Total | +24h / Rate | Details |",
            "|---|---:|---:|---|",
            f"| Real companies (`kb.company_label`) | {growth['real_total']:,} | +{growth['real_24h']:,} | Backlog for Gemma: {growth['gemma_backlog']:,} |",
            f"| Gemma profiles done | {growth['gemma_done']:,} | +{growth['gemma_24h']:,} | "
            f"3h active: **{growth['gemma_active_hr']:.0f}/active hr** ({growth['gemma_3h_rows']:,} in {growth['gemma_3h_active_min']:.0f}m; ~{growth['gemma_daily_proj']:,}/day) -> ETA **{growth['gemma_eta']}** |",
            f"| LinkedIn companies searched | {growth['li_searched_total']:,} | +{growth['li_searched_24h']:,} | Leaders added: {growth['li_leaders_total']:,} (+{growth['li_leaders_24h']:,} in 24h) |",
            f"| Legal register links | {growth['reg_total']:,} | +{growth['reg_24h']:,} | {json.dumps(growth['reg_by_type'])} |",
            f"| Hiring status rows (`company_hiring`) | {growth['hiring_open'] + growth['hiring_no_open']:,} | — | `open_roles`={growth['hiring_open']:,}, `no_open_roles`={growth['hiring_no_open']:,} |",
        ]

    lines += ["", "## 3. Coverage % on EXISTING Real Companies (Un-diluted Frozen Cohort)", ""]
    if cohort_stats:
        ct = cohort_stats["total"]
        cuk = cohort_stats["uk"]
        cin = cohort_stats["in"]
        lines += [
            f"Denominator: **{ct:,}** frozen real sites (`{cuk:,}` UK, `{cin:,}` IN).",
            "",
            "| Field | Covered | Denominator | Coverage % | Target |",
            "|---|---:|---:|---:|---|",
            f"| Full profile (Gemma) | {cov_extra['full_profile_gemma']:,} | {ct:,} | **{pct(cov_extra['full_profile_gemma'], ct)}** | 50%+ |",
            f"| Leadership known | {cohort_stats['leadership']:,} | {ct:,} | **{pct(cohort_stats['leadership'], ct)}** | 50%+ |",
            f"| UK register link | {cohort_stats['uk_linked']:,} | {cuk:,} (UK) | **{pct(cohort_stats['uk_linked'], cuk)}** | 50%+ |",
            f"| India CIN | {cohort_stats['in_linked']:,} | {cin:,} (IN) | **{pct(cohort_stats['in_linked'], cin)}** | 50%+ |",
            f"| UK net assets (iXBRL) | {cohort_stats['uk_net_assets']:,} | {cuk:,} (UK) | **{pct(cohort_stats['uk_net_assets'], cuk)}** ({pct(cohort_stats['uk_net_assets'], cohort_stats['uk_linked'])} of linked) | 50%+ |",
            f"| Hiring status known | {cohort_stats['hiring_known']:,} | {ct:,} | **{pct(cohort_stats['hiring_known'], ct)}** (`open`={cohort_stats['hiring_open']:,}, `none`={cohort_stats['hiring_no_open']:,}) | 50%+ |",
            f"| Phone | {cov_extra['phone']:,} | {ct:,} | **{pct(cov_extra['phone'], ct)}** | 50%+ |",
            f"| Email | {cov_extra['email']:,} | {ct:,} | **{pct(cov_extra['email'], ct)}** | 50%+ |",
            f"| Offices / branches | {cov_extra['offices']:,} | {ct:,} | **{pct(cov_extra['offices'], ct)}** | 50%+ |",
        ]

    lines += ["", "## 4. Quotas & Model Calls", ""]
    try:
        import urllib.request
        hist_p = Path("/home/mihir/keenable_billing_history.json")
        hist = json.loads(hist_p.read_text()) if hist_p.is_file() else {}
        today_entry = dict(hist.get(today) or {})
        key_specs = [
            ("eval_key1", Path("/home/mihir/Heimdallr-eval/backend/.env"), "Keenable Key 1 (evals + 2k->2.5k LI)"),
            ("linkedin_key2", Path("/home/mihir/.keenable_linkedin.env"), "Keenable Key 2 (LinkedIn 3k/d)"),
            ("linkedin_key3", Path("/home/mihir/.keenable_key3.env"), "Keenable Key 3 (LinkedIn 3k/d + buffer)"),
        ]
        for slot_name, env_p, label in key_specs:
            if not env_p.is_file():
                continue
            kb_key = None
            for ln in env_p.read_text(errors="replace").splitlines():
                if ln.startswith("WEBDATA_KEENABLE_API_KEY="):
                    kb_key = ln.split("=", 1)[1].strip().strip('"').strip("'")
                    break
            if not kb_key:
                continue
            req = urllib.request.Request("https://api.keenable.ai/v1/billing", headers={"X-API-Key": kb_key})
            with urllib.request.urlopen(req, timeout=10) as resp:
                bdata = json.loads(resp.read().decode())
            bal_usd = float(bdata["account"]["balance"]["available"]["amount"])
            reqs_left = int(round(bal_usd / 0.004))
            prev_keys = sorted(k for k in hist if k != today and isinstance(hist.get(k), dict))
            prev_bal = None
            prev_day = None
            for pk in reversed(prev_keys):
                pv = hist[pk]
                if slot_name in pv:
                    prev_bal = float(pv[slot_name]["balance_usd"])
                    prev_day = pk
                    break
                if slot_name == "eval_key1" and "balance_usd" in pv:
                    prev_bal = float(pv["balance_usd"])
                    prev_day = pk
                    break
            note = ""
            if prev_bal is not None:
                diff = bal_usd - prev_bal
                note = f" ({diff:+.2f} USD vs {prev_day})"
                if diff > 10:
                    note += " **RESET DETECTED**"
            today_entry[slot_name] = {
                "balance_usd": bal_usd,
                "reqs_left_est": reqs_left,
                "as_of": bdata["account"].get("as_of"),
            }
            lines.append(
                f"- **{label} (`GET /v1/billing`)**: `${bal_usd:.2f}` available (~`{reqs_left:,}` reqs @ `$0.004`){note}"
            )
        hist[today] = today_entry
        hist_p.write_text(json.dumps(hist, indent=2) + "\n")
    except Exception as exc:
        lines.append(f"- **Keenable live billing**: unavailable ({type(exc).__name__})")
    lines.append(
        "- **Search APIs this month (`search_usage.json`)**: "
        + (", ".join(f"`{k}={v:,}`" for k, v in sorted(usage.items())) or "(none)")
    )
    if gemma_models_24h:
        lines.append(
            "- **Gemma profile calls (last 24h)**: "
            + ", ".join(f"`{m}={c:,}`" for m, c in gemma_models_24h)
        )
    if growth.get("gemma_rates_3h"):
        lines.append(
            "- **Gemma throughput (last 3h active)**: "
            + ", ".join(
                f"`{m}`: **{r_hr:.0f}/hr** ({r_hr / 60.0:.1f}/min, {n:,} in {mins:.0f}m)"
                for m, n, mins, r_hr in growth["gemma_rates_3h"]
            )
        )
    if evals["runs"]:
        ev_g: Counter = Counter()
        ev_or = 0
        last_or_left = "-"
        for r in evals["runs"]:
            for m, c in r["google_by_model"].items():
                ev_g[m] += int(c.get("ok", 0)) if isinstance(c, dict) else int(c)
            ev_or += r["or_delta"]
            last_or_left = r["or_left"]
        lines.append(
            "- **Last night eval Google calls**: "
            + (", ".join(f"`{m}={c:,}`" for m, c in ev_g.most_common()) or "0")
        )
        lines.append(f"- **Last night eval OpenRouter calls**: `{ev_or:,}` used (`left={last_or_left}`)")

    lines += ["", "## 5. Nightly Evals (OpenRouter-Only, Validated by KB Count)", ""]
    if evals["window"]:
        lines.append(f"- **Nightly window**: `{evals['window']}` | `kb.company_profile count` at start: **{evals['kb_count']:,}**")
        if evals["runs"]:
            lines += [
                "",
                "| Run | Key | Status | Score | Wrong | Google ok vs OR | vs Main Baseline |",
                "|---|---|---|---|---|---:|---|",
            ]
            for r in evals["runs"]:
                calls_s = f"{r['google_ok']}G ok ({r['google_total']} tot) vs {r['or_total']}OR"
                lines.append(
                    f"| `{r['label']}` | `{r['key']}` | `{r['status']}` | `{r['score']}` | "
                    f"`{r['wrong']}` | {calls_s} | {r['vs_main']} |"
                )
        for note in evals["notes"]:
            lines.append(f"- Note: `{note}`")
    else:
        lines.append("- No completed eval runs yet in `eval_nightly_report.txt`.")

    out_md = "\n".join(lines) + "\n"
    daily_path = REPORTS_DIR / f"brahman_{today}.md"
    daily_path.write_text(out_md, encoding="utf-8")
    latest_path = REPORTS_DIR / "LATEST.md"
    shutil.copy2(daily_path, latest_path)
    print(f"Wrote {daily_path} and {latest_path} ({len(lines)} lines)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())