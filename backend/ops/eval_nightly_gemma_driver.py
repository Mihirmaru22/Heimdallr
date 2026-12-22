#!/usr/bin/env python3
"""OpenRouter-only eval orchestrator (1 job per OpenRouter UTC day, 7-slot rotation)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import traceback
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path("/home/mihir/Heimdallr-eval")
BACKEND = ROOT / "backend"
PY = BACKEND / ".venv/bin/python"
KB_SCRIPTS = Path("/home/mihir/Heimdallr-kb/scripts")
WORKER_LOG = BACKEND / "var/logs/worker.log"

STATE_PATH = Path("/home/mihir/eval_nightly_state.json")
REPORT_PATH = Path("/home/mihir/eval_nightly_report.txt")
EVAL_FLAG = Path("/home/mihir/.eval_running.flag")

TAIL = ", with company name, website and the link proving they use it"
QUESTIONS = {
    "q1": "List companies in the United States that use PTC Windchill" + TAIL,
    "q2": "List companies in the United Kingdom that use Oracle NetSuite" + TAIL,
    "q4": "List pharmaceutical companies in India that use Veeva Vault" + TAIL,
    "q3": "List companies in Germany that use Workday HCM" + TAIL,
    "q5": "List insurance companies in the United States that use Guidewire" + TAIL,
}
BASELINES = {
    "q1": "8/12 (main), 9/12 (#41)",
    "q2": "8/17 (main), 8/17 (#41)",
    "q4": "2/10 (main), 3/10 (#41)",
    "q3": "Set 2",
    "q5": "Set 2",
}
KEY_SPEC = {
    "q1": ("local", "eval/keys/windchill-us.json"),
    "q2": ("local", "eval/keys/netsuite-uk.json"),
    "q4": ("local", "eval/keys/veeva-india.json"),
    "q3": ("git", "origin/feat/answer-keys-set2:backend/eval/keys/workday-germany.json"),
    "q5": ("git", "origin/feat/answer-keys-set2:backend/eval/keys/guidewire-us.json"),
}

OR_ROTATION_QUEUE = [
    {"slot": "q2-main", "key": "q2", "refs": ["origin/main"]},
    {"slot": "q2-41", "key": "q2", "refs": ["origin/main", "origin/feat/read-speed"]},
    {"slot": "q1-main", "key": "q1", "refs": ["origin/main"]},
    {"slot": "q1-41", "key": "q1", "refs": ["origin/main", "origin/feat/read-speed"]},
    {"slot": "q4-main", "key": "q4", "refs": ["origin/main"]},
    {"slot": "s2-workday-main", "key": "q3", "refs": ["origin/main"]},
    {"slot": "s2-guidewire-main", "key": "q5", "refs": ["origin/main"]},
]
WEEKLY_PROFILE_STAMP = Path("/home/mihir/weekly_kb_profile_done.txt")
HIRING_BACKEND = Path("/home/mihir/wt-hiring-ats/backend")
KB_PY = Path("/home/mihir/Heimdallr-kb/backend/.venv/bin/python")


def ts_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S %Z")


def log(msg: str) -> None:
    print(f"[{ts_ist()}] {msg}", flush=True)


def load_state() -> dict:
    if STATE_PATH.exists():
        st = json.loads(STATE_PATH.read_text())
    else:
        st = {"completed": [], "invalid": [], "blocked": [], "attempts": {}}
    st.setdefault("or_rotation_idx", 0)
    st.setdefault("or_cycle", 1)
    st.setdefault("or_last_utc_day", None)
    st.setdefault("or_main_baselines", {})
    st.setdefault("night_kb_counts", {})
    return st


def save_state(st: dict) -> None:
    STATE_PATH.write_text(json.dumps(st, indent=2) + "\n")


def append_report(text: str) -> None:
    if not REPORT_PATH.exists():
        REPORT_PATH.write_text(
            "HEIMDALLR EVAL REPORT (OPENROUTER ONLY, NO READING LIMIT read_budget_minutes=600)\n"
            + "=" * 88
            + "\n"
        )
    with REPORT_PATH.open("a") as f:
        f.write(text.rstrip() + "\n")


def _sub_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = "."
    env["WEBDATA_BRAHMAN_EVAL"] = "true"
    env["WEBDATA_GOOGLE_AI_API_KEY"] = ""
    env["WEBDATA_GOOGLE_MODELS"] = "[]"
    env.pop("WEBDATA_GOOGLE_ALLOW_GEMINI", None)
    env["PATH"] = f"/home/mihir/.local/bin:/home/mihir/.webdata/services/bin:{env.get('PATH', '')}"
    return env


def run_cmd(cmd: list[str], cwd: Path = ROOT, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), env=_sub_env(), capture_output=True, text=True, check=check)


def run_backend_py(code: str, extra_args: list[str] | None = None, stdin_text: str | None = None) -> str:
    if stdin_text is not None:
        cmd = [str(PY), "-c", code, *(extra_args or [])]
        inp = stdin_text
    else:
        cmd = [str(PY), "-", *(extra_args or [])]
        inp = code
    res = subprocess.run(cmd, input=inp, cwd=str(BACKEND), env=_sub_env(), capture_output=True, text=True, check=True)
    return res.stdout.strip()


EVAL_PID_FILE = Path("/home/mihir/.brahman_eval.pid")
CRAWL_PID_FILE = Path("/home/mihir/.brahman_crawl.pid")
PROFILE_PID_FILE = Path("/home/mihir/.brahman_profile_build.pid")


def _pid_alive(pf: Path) -> bool:
    try:
        pid = int(pf.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def crawl_active() -> list[str]:
    return [f"crawl_pid_file={CRAWL_PID_FILE}"] if _pid_alive(CRAWL_PID_FILE) else []


def in_nightly_window(now: datetime | None = None) -> bool:
    # Start new jobs only in 19:00-08:30 IST so a ~3.2h run finishes before 12:00 IST.
    now = now or datetime.now(IST)
    return now.hour >= 19 or now.hour < 8 or (now.hour == 8 and now.minute <= 30)


def window_label(now: datetime | None = None) -> str:
    now = now or datetime.now(IST)
    start_date = now.date() if now.hour >= 19 else (now - timedelta(days=1)).date()
    return f"{start_date.isoformat()} 19:00 IST"


def kb_profile_count() -> int:
    out = run_backend_py(
        "from sqlalchemy import text\n"
        "from app.db import engine\n"
        "with engine.connect() as c:\n"
        "    print(c.execute(text('SELECT count(*) FROM kb.company_profile')).scalar())\n"
    )
    return int(out.splitlines()[-1])


def load_key_json(key_name: str) -> str:
    kind, spec = KEY_SPEC[key_name]
    if kind == "local":
        p = BACKEND / spec
        if p.exists():
            return p.read_text()
        return run_cmd(["git", "show", f"origin/main:backend/{spec}"]).stdout
    return run_cmd(["git", "show", spec]).stdout


def openrouter_quota() -> dict:
    out = run_backend_py(
        "import json\n"
        "from app.llm.openrouter import State\n"
        "st = State()\n"
        "limit = st.daily_limit() or 1000\n"
        "used = st.used_today()\n"
        "print(json.dumps({'used': used, 'limit': limit, 'left': limit - used, "
        "'exhausted': st.exhausted(), 'disabled': st.disabled()}))\n"
    )
    return json.loads(out.splitlines()[-1])


def merge_and_start(refs: list[str]) -> tuple[bool, dict, str]:
    """Detach checkout refs[0], merge optional refs[1:], cherry-pick keenable counter, migrate, start stack."""
    run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
    for _ in range(15):
        if not subprocess.run(["pgrep", "-f", r"celery.*eval|uvicorn app\.main:app --port 8100"], capture_output=True).stdout:
            break
        time.sleep(1)

    run_cmd(["git", "fetch", "origin"])
    main_sha = run_cmd(["git", "rev-parse", "--short", "origin/main"]).stdout.strip()
    base_shas = {r: run_cmd(["git", "rev-parse", "--short", r]).stdout.strip() for r in refs}
    run_cmd(["git", "checkout", "--detach", refs[0]])
    for r in refs[1:]:
        m = run_cmd(["git", "-c", "user.name=eval", "-c", "user.email=eval@local", "merge", "--no-edit", r], check=False)
        if m.returncode != 0:
            run_cmd(["git", "merge", "--abort"], check=False)
            return False, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": ""}, f"git merge {r} failed: {m.stdout} {m.stderr}"

    cp = run_cmd(
        ["git", "-c", "user.name=eval", "-c", "user.email=eval@local", "cherry-pick", "eval-keenable-usage"],
        check=False,
    )
    if cp.returncode != 0:
        run_cmd(["git", "cherry-pick", "--abort"], check=False)
        return False, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": ""}, f"git cherry-pick eval-keenable-usage failed: {cp.stdout} {cp.stderr}"
    merged_sha = run_cmd(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()
    alembic = run_cmd([str(PY.parent / "alembic"), "upgrade", "head"], cwd=BACKEND, check=False)
    if alembic.returncode != 0:
        err = (alembic.stdout + "\n" + alembic.stderr).strip()
        return False, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": merged_sha}, f"alembic upgrade head failed: {err}"

    env_text = (BACKEND / ".env").read_text()
    if "WEBDATA_BRAHMAN_EVAL=true" not in env_text:
        return False, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": merged_sha}, "WEBDATA_BRAHMAN_EVAL=true missing in .env"

    cfg = json.loads(run_backend_py(
        "import json\n"
        "from app.config import get_settings\n"
        "s = get_settings()\n"
        "assert s.brahman_eval is True, s.brahman_eval\n"
        "gkey = getattr(s, 'google_ai_api_key', None)\n"
        "gval = gkey.get_secret_value().strip() if gkey is not None else ''\n"
        "assert not gval, 'expected empty Google key for OpenRouter-only evals'\n"
        "print(json.dumps({'brahman_eval': s.brahman_eval, 'google_ai_api_key': repr(gval), 'mode': 'openrouter-only'}))\n"
    ).splitlines()[-1])

    run_cmd(["bash", str(KB_SCRIPTS / "searxng-native.sh"), "start"], check=False)
    run_cmd(["bash", "eval/eval-stack.sh", "start"])
    status = ""
    for _ in range(10):
        time.sleep(3)
        status = run_cmd(["bash", "eval/eval-stack.sh", "status"], check=False).stdout.strip()
        if "api health: 200" in status and "worker: running" in status:
            break
    if "api health: 200" not in status or "worker: running" not in status:
        return False, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": merged_sha}, f"eval-stack unhealthy:\n{status}"

    health = run_backend_py("from app.cli import search_health; print(search_health())")
    log(f"Merged {refs} (OpenRouter-only) -> {merged_sha} (main={main_sha}) | {health.splitlines()[-1]} | {cfg}")
    return True, {"base_shas": base_shas, "main_sha": main_sha, "merged_sha": merged_sha, "cfg": cfg}, "ok"


def submit_and_wait(label: str, attempt: int, qkey: str) -> dict:
    run_tag = label if attempt == 1 else f"{label}-try{attempt}"
    usage_file = BACKEND / "var/search_usage.json"
    s0 = json.loads(usage_file.read_text()) if usage_file.exists() else {}
    q0 = openrouter_quota()
    kb_count = kb_profile_count()
    start_ts = ts_ist()
    t0 = time.time()

    submit_code = """
import json, sys, time
import httpx
from sqlalchemy import select
import os
from app.db import session_scope
from app.models import User
from app.security import create_session, SESSION_COOKIE, CSRF_HEADER

ORG = os.environ["WEBDATA_EVAL_ORG_ID"]
question, label = sys.argv[1], sys.argv[2]
with session_scope(bypass=True) as db:
    u = db.execute(select(User).where(User.email == os.environ["WEBDATA_EVAL_USER_EMAIL"])).scalar_one()
    token, csrf = create_session(db, u, "127.0.0.1")
    db.commit()
c = httpx.Client(base_url=f"http://127.0.0.1:8100/api/v1/orgs/{ORG}", cookies={SESSION_COOKIE: token},
                 headers={CSRF_HEADER: csrf}, timeout=None)
p = c.post("/projects", json={"name": f"openrouter eval {label}", "description": question}); p.raise_for_status()
pid = p.json()["id"]
t = time.time()
s = c.post(f"/projects/{pid}/schemas/generate", json={"request": question}); s.raise_for_status()
sj = s.json()
spec = sj["spec"]
spec.setdefault("discovery", {})["read_budget_minutes"] = 600
u = c.put(f"/schemas/{sj['id']}", json={"spec": spec}); u.raise_for_status()
uj = u.json()
assert uj["spec"]["discovery"]["read_budget_minutes"] == 600, uj["spec"]["discovery"]
j = c.post("/jobs", json={"schema_id": uj["id"]}); j.raise_for_status()
print(json.dumps({
    "job_id": j.json()["id"],
    "schema_id": uj["id"],
    "plan_s": round(time.time() - t, 1),
    "interpreter": sj.get("interpreter"),
    "read_budget_minutes": uj["spec"]["discovery"]["read_budget_minutes"],
}))
"""
    sub_info = json.loads(run_backend_py(submit_code, extra_args=[QUESTIONS[qkey], run_tag]).splitlines()[-1])
    job_id = sub_info["job_id"]
    log(f"Submitted {label} ({qkey}) -> job={job_id} | read_budget_minutes=600 | kb={kb_count}")

    poll_code = """
import json, sys, uuid
from sqlalchemy import text
from app.db import session_scope
jid = uuid.UUID(sys.argv[1])
with session_scope(bypass=True) as db:
    r = db.execute(text("SELECT state, error, counters, settings FROM crawl_jobs WHERE id=:j"), {"j": str(jid)}).one()
    print(json.dumps({"state": r.state, "error": r.error, "counters": r.counters, "settings": r.settings}))
"""
    info = {}
    while True:
        time.sleep(20)
        info = json.loads(run_backend_py(poll_code, extra_args=[job_id]).splitlines()[-1])
        if info["state"] in ("completed", "partially_completed", "failed"):
            break

    wall = int(time.time() - t0)
    end_ts = ts_ist()
    q1 = openrouter_quota()
    s1 = json.loads(usage_file.read_text()) if usage_file.exists() else {}
    m0 = next(iter(s0.values()), {})
    m1 = next(iter(s1.values()), {})
    search_delta = {k: m1.get(k, 0) - m0.get(k, 0) for k in set(m0) | set(m1)}
    or_delta = q1["used"] - q0["used"] if q1["used"] >= q0["used"] else "n/a (UTC reset)"

    return {
        "job_id": job_id,
        "run_tag": run_tag,
        "start_ist": start_ts,
        "end_ist": end_ts,
        "wall": wall,
        "state": info["state"],
        "error": info["error"],
        "counters": info["counters"],
        "code_version": info["settings"].get("code_version"),
        "kb_count": kb_count,
        "read_budget_minutes": sub_info["read_budget_minutes"],
        "or_delta": or_delta,
        "q_after": q1,
        "search_delta": search_delta,
    }


def parse_worker_model_calls(job_id: str) -> dict:
    pat = re.compile(r"model call (\S+): (.+?) after .*?\bjob=([0-9a-f-]+)")
    google_counts: dict[str, Counter] = {}
    or_counts: dict[str, Counter] = {}
    if not WORKER_LOG.exists():
        return {"google": {}, "openrouter": {}}
    with WORKER_LOG.open(errors="replace") as f:
        for line in f:
            if job_id not in line or "model call " not in line:
                continue
            m = pat.search(line)
            if not m:
                continue
            model, outcome, jid = m.group(1), m.group(2).strip(), m.group(3)
            if jid != job_id:
                continue
            bucket = "ok" if outcome == "ok" else "failed"
            target = google_counts if (model.startswith("google/") and not model.endswith(":free")) else or_counts
            target.setdefault(model, Counter())[bucket] += 1
    return {
        "google": {m: dict(c) for m, c in sorted(google_counts.items())},
        "openrouter": {m: dict(c) for m, c in sorted(or_counts.items())},
    }


def score_and_inspect(meta: dict, key_json_str: str) -> dict:
    payload = json.dumps({
        "job_id": meta["job_id"],
        "key": json.loads(key_json_str),
        "state": meta["state"],
        "error": meta["error"],
    })
    code = """
import json, sys, uuid
from sqlalchemy import select, text
from app.db import session_scope
from app.models import CrawlJob, CrawlJobEvent, ExtractionSchema, FetchedPage
from app.services.scorecard import score_job
p = json.loads(sys.stdin.read())
jid = uuid.UUID(p["job_id"])
key = p["key"]
with session_scope(bypass=True) as db:
    job = db.get(CrawlJob, jid)
    spec = db.get(ExtractionSchema, job.schema_id).spec or {}
    asked = set((spec.get("discovery") or {}).get("countries") or [])
    card = score_job(db, jid, key)
    jrows = db.execute(text("SELECT name, status, coalesce(country,'') c FROM job_companies WHERE job_id=:j"), {"j": str(jid)}).all()
    wrong_country = sorted({r.name for r in jrows if r.status == "delivered" and asked and r.c and r.c not in asked})
    delivered_n = len({r.name for r in jrows if r.status == "delivered"})
    evs = [m for (m,) in db.execute(select(CrawlJobEvent.message).where(CrawlJobEvent.job_id == jid).order_by(CrawlJobEvent.created_at)).all()]
    pages_n = db.execute(select(FetchedPage.id).where(FetchedPage.job_id == jid)).all()
    cs_notes = [m for m in evs if "company_search:" in m]
    eval_notes = [m for m in evs if "brahman: eval mode" in m or "write-back skipped" in m]
    source_read_notes = [m for m in evs if "candidate page(s)" in m or "page(s) read" in m or "sites per source:" in m or "could not confirm it is based in" in m]
    no_model_hits = []
    if p["state"] == "failed":
        no_model_hits.append(f"job state=failed ({p['error']})")
    blob = ((p["error"] or "") + "\\n" + "\\n".join(evs)).lower()
    for needle in ("no free model answered", "no free model is available right now", "today's free model allowance is used up", "model use is switched off", "model use switched off", "paidmodelerror", "refused the request (402"):
        if needle in blob:
            no_model_hits.append(needle)
    lost_lines = {k: v for k, v in card.items() if k.startswith("key: lost at:")}
    print(json.dumps({
        "card": card, "wrong_country": wrong_country, "delivered_n": delivered_n,
        "fetched_pages_n": len(pages_n), "cs_notes": cs_notes, "eval_notes_n": len(eval_notes),
        "source_read_notes": source_read_notes, "lost_lines": lost_lines, "no_model_hits": no_model_hits,
    }))
"""
    res = json.loads(run_backend_py(code, stdin_text=payload).splitlines()[-1])
    res["model_calls"] = parse_worker_model_calls(meta["job_id"])
    g_tot = sum(sum(v.values()) for v in res["model_calls"]["google"].values())
    if g_tot > 0:
        res["no_model_hits"].append(f"google/gemma calls={g_tot} (expected 0)")
    return res


def format_block(item: dict, git_info: dict, meta: dict, scored: dict, baseline_main: dict | None = None) -> str:
    card = scored["card"]
    valid = len(scored["no_model_hits"]) == 0 and meta["state"] != "failed"
    status_str = "VALID" if valid else f"INVALID ({'; '.join(scored['no_model_hits'])})"
    refs_str = ", ".join(f"{r}={s}" for r, s in git_info["base_shas"].items())
    g_calls = scored["model_calls"]["google"]
    or_calls = scored["model_calls"]["openrouter"]
    g_tot = sum(sum(v.values()) for v in g_calls.values())
    or_tot = sum(sum(v.values()) for v in or_calls.values())
    if item["refs"] == ["origin/main"]:
        main_cmp = "(this run IS OpenRouter-only main baseline)"
    elif baseline_main:
        kb_match = "match" if baseline_main.get("kb_count") == meta["kb_count"] else f"MISMATCH ({baseline_main.get('kb_count')} vs {meta['kb_count']})"
        main_cmp = f"{baseline_main.get('score')} (label={baseline_main.get('label')}, job={baseline_main.get('job_id')}, kb={baseline_main.get('kb_count')} [{kb_match}])"
    else:
        main_cmp = "none yet for this kb_count"

    lines = [
        "",
        f"[{item['label']}] {item['key']} | question={QUESTIONS[item['key']]}",
        f"  refs / shas              : {refs_str} | main_sha={git_info.get('main_sha', '-')} | merged_sha={git_info['merged_sha']} (job code_version={meta['code_version']})",
        f"  run window               : {meta['start_ist']} -> {meta['end_ist']} (wall={meta['wall']}s) | job={meta['job_id']} | state={meta['state']}",
        f"  read_budget_minutes      : {meta['read_budget_minutes']} | kb.company_profile count: {meta['kb_count']}",
        f"  status                   : {status_str}",
        f"  historical baseline      : {BASELINES[item['key']]}",
        f"  cross-night main baseline: {main_cmp}",
        f"  must-have score          : {card.get('key: must-have companies found', '-')}",
        f"  split Brahman            : {card.get('key: must-have from Brahman', '-')}",
        f"  split live-only          : {card.get('key: must-have live-only', '-')}",
        f"  records source split     : {card.get('records: source breakdown', '-')} (delivered={scored['delivered_n']})",
        f"  wrong rows               : {card.get('key: rows that must not be there', '-')}",
        f"  wrong-country rows       : {len(scored['wrong_country'])} ({', '.join(scored['wrong_country']) if scored['wrong_country'] else '-'})",
        f"  answer row sources       : {card.get('key: answer row sources', '-')}",
        f"  missing                  : {card.get('key: missing', '-')}",
        f"  pages read (scorecard)   : {card.get('pages read', '-')} (fetched_pages={scored['fetched_pages_n']}, sites_read={card.get('sites read (1+ page)', '-')})",
        f"  provider Google calls    : total={g_tot} | {json.dumps(g_calls)}",
        f"  provider OpenRouter calls: total={or_tot} | {json.dumps(or_calls)} | or_delta={meta['or_delta']} | left={meta['q_after']['left']}/{meta['q_after']['limit']}",
        f"  model calls (job counter): {card.get('model calls', '-')}",
        f"  search_calls delta       : {json.dumps(meta['search_delta'])}",
        f"  eval_mode_verified       : {scored['eval_notes_n'] >= 2} ({scored['eval_notes_n']} events)",
        "  pages read / unread per source:",
    ]
    for n in scored["source_read_notes"] or ["(none)"]:
        lines.append(f"    - {n}")
    lines.append("  missed row reasons:")
    for k, v in (scored["lost_lines"].items() if scored["lost_lines"] else [("-", "(none)")]):
        lines.append(f"    - {k}: {v}")
    lines.append("  company_search notes:")
    for n in scored["cs_notes"] or ["(none)"]:
        lines.append(f"    - {n}")
    return "\n".join(lines)


def _select_next_job(st: dict, current_kb: int) -> tuple[dict, bool]:
    idx = int(st.get("or_rotation_idx", 0)) % len(OR_ROTATION_QUEUE)
    cycle = int(st.get("or_cycle", 1))
    slot_item = OR_ROTATION_QUEUE[idx]
    baselines = st.get("or_main_baselines", {})
    key = slot_item["key"]
    if slot_item["refs"] != ["origin/main"]:
        prev_main = baselines.get(key)
        if prev_main is None or int(prev_main.get("kb_count", -1)) != current_kb:
            reason = "missing OpenRouter-only main" if prev_main is None else f"kb changed ({prev_main.get('kb_count')} -> {current_kb})"
            log(f"Re-running {key}-main before {slot_item['slot']} ({reason}).")
            return {
                "slot": f"{key}-main",
                "label": f"{key}-main-kb{current_kb}-c{cycle}",
                "key": key,
                "refs": ["origin/main"],
                "_advances_rotation": False,
            }, True
    return {
        "slot": slot_item["slot"],
        "label": f"{slot_item['slot']}-c{cycle}",
        "key": key,
        "refs": list(slot_item["refs"]),
        "_advances_rotation": True,
    }, False


def maybe_weekly_kb_build_profile(now_ist: datetime) -> None:
    """Run kb-build-profile once a week just before Monday's q2-main re-baseline."""
    if now_ist.weekday() != 0:
        return
    iso_yr, iso_wk, _ = now_ist.isocalendar()
    week_key = f"{iso_yr}-W{iso_wk:02d}"
    if WEEKLY_PROFILE_STAMP.exists() and WEEKLY_PROFILE_STAMP.read_text().strip() == week_key:
        return
    log(f"Weekly refresh ({week_key}): running kb-build-profile before Monday q2-main baseline...")
    PROFILE_PID_FILE.write_text(f"{os.getpid()}\n")
    env = _sub_env()
    env["WEBDATA_DATA_DIR"] = "/home/mihir/Heimdallr-eval/backend/var"
    try:
        res = subprocess.run(
            [str(KB_PY), "-m", "app.cli", "kb-build-profile"],
            cwd=str(HIRING_BACKEND),
            env=env,
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
        )
    finally:
        PROFILE_PID_FILE.unlink(missing_ok=True)
    if res.returncode == 0:
        WEEKLY_PROFILE_STAMP.write_text(week_key + "\n")
        log(f"Weekly kb-build-profile finished cleanly ({week_key}).")
    else:
        log(f"WARN weekly kb-build-profile rc={res.returncode}: {(res.stderr or res.stdout)[-400:]}")


def run_window() -> int:
    EVAL_FLAG.unlink(missing_ok=True)
    st = load_state()
    wlbl = window_label()
    now = datetime.now(IST)
    today_utc = datetime.now(UTC).date().isoformat()

    if not in_nightly_window(now):
        log(f"Outside 19:00-08:30 IST eval start window ({ts_ist()}); pausing until next 19:00 IST.")
        run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
        return 3

    if st.get("or_last_utc_day") == today_utc:
        log(f"Already ran 1 OpenRouter eval job for UTC day {today_utc}; waiting until 05:30 IST reset.")
        run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
        return 4

    or_q = openrouter_quota()
    if or_q["disabled"] or or_q["exhausted"] or or_q["left"] < 550:
        log(f"Waiting for >=550 OpenRouter calls before starting next rotation job (left={or_q['left']}/{or_q['limit']}).")
        run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
        return 4

    if crawl_active():
        log("Active midmarket crawl detected (PID lock); pausing eval until crawl finishes.")
        return 1

    EVAL_PID_FILE.write_text(f"{os.getpid()}\n")
    try:
        maybe_weekly_kb_build_profile(now)
        current_kb = kb_profile_count()
        st.setdefault("night_kb_counts", {})[wlbl] = current_kb
        save_state(st)

        item, is_kb_rerun = _select_next_job(st, current_kb)
        append_report(f"\n{'#' * 88}\nNIGHTLY WINDOW {wlbl} (started {ts_ist()}) | kb.company_profile count: {current_kb} | mode=openrouter-only\n{'#' * 88}")

        ok_git, git_info, err = merge_and_start(item["refs"])
        if not ok_git:
            log(f"QUEUE STOPPED on merge/alembic/start before {item['label']}: {err}")
            append_report(f"\n[NIGHTLY QUEUE STOPPED {ts_ist()}] Before {item['label']} ({item['refs']}):\n{err}\n")
            st["blocked"].append({"window": wlbl, "label": item["label"], "refs": item["refs"], "error": err})
            save_state(st)
            run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
            return 2

        attempt = st["attempts"].get(item["label"], 0) + 1
        st["attempts"][item["label"]] = attempt
        save_state(st)

        try:
            meta = submit_and_wait(item["label"], attempt, item["key"])
        except Exception as exc:
            tb = traceback.format_exc()
            log(f"FAIL eval item={item['label']}: {type(exc).__name__}: {exc}\n{tb}")
            append_report(f"\n[EVAL ERROR {ts_ist()}] {item['label']} ({item['refs']}): {type(exc).__name__}: {exc}\n")
            st["invalid"].append({
                "window": wlbl, "label": item["label"], "key": item["key"],
                "refs": item["refs"], "valid": False, "error": f"{type(exc).__name__}: {exc}",
            })
            st["or_last_utc_day"] = today_utc
            save_state(st)
            run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
            return 4
    finally:
        EVAL_PID_FILE.unlink(missing_ok=True)

    st["last_wall_seconds"] = meta["wall"]
    key_str = load_key_json(item["key"])
    scored = score_and_inspect(meta, key_str)
    baseline_main = None if item["refs"] == ["origin/main"] else st.get("or_main_baselines", {}).get(item["key"])
    block = format_block(item, git_info, meta, scored, baseline_main=baseline_main)
    append_report(block)
    print(block, flush=True)

    valid = len(scored["no_model_hits"]) == 0 and meta["state"] != "failed"
    rec = {
        "window": wlbl,
        "label": item["label"],
        "key": item["key"],
        "refs": item["refs"],
        "main_sha": git_info.get("main_sha"),
        "merged_sha": git_info["merged_sha"],
        "job_id": meta["job_id"],
        "valid": valid,
        "wall": meta["wall"],
        "score": scored["card"].get("key: must-have companies found"),
        "kb_count": meta["kb_count"],
        "mode": "openrouter-only",
    }
    st["or_last_utc_day"] = today_utc
    if valid:
        st["completed"].append(rec)
        if item["refs"] == ["origin/main"]:
            st["or_main_baselines"][item["key"]] = rec
        if item.get("_advances_rotation") and not is_kb_rerun:
            next_idx = (int(st.get("or_rotation_idx", 0)) + 1) % len(OR_ROTATION_QUEUE)
            st["or_rotation_idx"] = next_idx
            if next_idx == 0:
                st["or_cycle"] = int(st.get("or_cycle", 1)) + 1
    else:
        st["invalid"].append(rec)
        append_report(f"\n[WAITING 05:30 IST {ts_ist()}] {item['label']} invalid; retrying next OpenRouter day.\n")
    save_state(st)
    run_cmd(["bash", "eval/eval-stack.sh", "stop"], check=False)
    return 4


def all_done() -> bool:
    return False


def dry_check() -> None:
    log("=== OPENROUTER-ONLY EVAL DRY CHECK ===")
    print("Rotation slots:", [i["slot"] for i in OR_ROTATION_QUEUE])
    print("openrouter:", openrouter_quota())
    print("kb.company_profile count:", kb_profile_count())
    orig_ref = run_cmd(["git", "rev-parse", "HEAD"]).stdout.strip()
    try:
        for refs in [["origin/main"], ["origin/feat/read-speed"]]:
            run_cmd(["git", "fetch", "origin"])
            run_cmd(["git", "checkout", "--detach", refs[0]])
            cp = run_cmd(["git", "-c", "user.name=eval", "-c", "user.email=eval@local", "cherry-pick", "eval-keenable-usage"], check=False)
            assert cp.returncode == 0, cp.stdout + cp.stderr
            merged = run_cmd(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()
            al = run_cmd([str(PY.parent / "alembic"), "upgrade", "head"], cwd=BACKEND, check=False)
            assert al.returncode == 0, al.stdout + al.stderr
            print(f"merge + keenable cherry-pick + alembic ok: {refs} -> {merged}")
        for k in ("q1", "q2", "q4", "q3", "q5"):
            kd = json.loads(load_key_json(k))
            print(f"Key {k}: {len(kd['must_include'])} must_include")
    finally:
        run_cmd(["git", "checkout", "--detach", orig_ref])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["run-window", "dry-check", "status", "all-done"], required=True)
    args = ap.parse_args()
    if args.mode == "dry-check":
        dry_check()
    elif args.mode == "status":
        print(json.dumps(load_state(), indent=2))
    elif args.mode == "all-done":
        sys.exit(0 if all_done() else 1)
    elif args.mode == "run-window":
        sys.exit(run_window())


if __name__ == "__main__":
    main()
