#!/usr/bin/env python3
# ruff: noqa: E501
"""Load UK Companies House officers for every linked uk_company domain with resume support."""
import os
import sys
import time
from pathlib import Path

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # backend/
from app.kb.pdl import kb_dsn
from app.kb.people import SCHEMA_SQL

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

KEY = os.environ.get("COMPANIES_HOUSE_API_KEY", "").strip()
if not KEY:
    raise SystemExit("COMPANIES_HOUSE_API_KEY is missing")

DONE_FILE = OUT_DIR / ".uk_officers_done.txt"
LOG_FILE = OUT_DIR / "uk_officers.log"


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> None:
    done: set[str] = set()
    if DONE_FILE.is_file():
        done = {ln.strip() for ln in DONE_FILE.read_text().splitlines() if ln.strip()}

    with psycopg.connect(kb_dsn(), autocommit=True) as conn:
        conn.execute(SCHEMA_SQL)
        rows = conn.execute(
            """SELECT DISTINCT ON (l.reg_id) l.reg_id, l.domain
               FROM kb.domain_register_link l
               WHERE l.registry = 'uk_company'
               ORDER BY l.reg_id"""
        ).fetchall()
        already_db = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT company_number FROM kb.company_person WHERE source = 'companies_house_officers' AND company_number IS NOT NULL"
            ).fetchall()
        }
    done |= already_db
    todo = [(num, dom) for num, dom in rows if num not in done]
    log(f"UK officers start: total_linked={len(rows):,}, already_done={len(done):,}, todo={len(todo):,}")
    if not todo:
        log("Nothing to do — all linked UK companies processed.")
        return

    ok_cos = 0
    err_cos = 0
    total_officers = 0
    active_officers = 0
    batch_records: list[dict] = []
    batch_done: list[str] = []

    def flush(conn) -> None:
        nonlocal total_officers
        if batch_records:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO kb.company_person (
                           domain, cik, company_number, full_name, raw_role,
                           person_qid, officer_id, start_date, end_date, source, source_url, suppressed
                       ) VALUES (
                           %(domain)s, %(cik)s, %(company_number)s, %(full_name)s, %(raw_role)s,
                           %(person_qid)s, %(officer_id)s, %(start_date)s, %(end_date)s, %(source)s, %(source_url)s, %(suppressed)s
                       )""",
                    batch_records,
                )
            total_officers += len(batch_records)
            batch_records.clear()
        if batch_done:
            with DONE_FILE.open("a", encoding="utf-8") as f:
                for n in batch_done:
                    f.write(n + "\n")
            batch_done.clear()

    with (
        psycopg.connect(kb_dsn(), autocommit=True) as conn,
        httpx.Client(timeout=15.0, auth=(KEY, ""), headers={"User-Agent": "HeimdallrKB/1.0"}) as client,
    ):
        for idx, (num, dom) in enumerate(todo, 1):
            time.sleep(0.55)  # ~545 req / 5 min (limit 600 / 5 min)
            url = f"https://api.company-information.service.gov.uk/company/{num}/officers?items_per_page=50"
            for attempt in range(3):
                try:
                    resp = client.get(url)
                    if resp.status_code == 429:
                        wait = 30 * (attempt + 1)
                        log(f"429 rate limit at {idx}/{len(todo)} ({num}); sleeping {wait}s")
                        time.sleep(wait)
                        continue
                    if resp.status_code == 404:
                        batch_done.append(num)
                        break
                    if resp.status_code != 200:
                        err_cos += 1
                        batch_done.append(num)
                        break
                    rem = resp.headers.get("X-Ratelimit-Remain")
                    if rem is not None and rem.isdigit() and int(rem) < 20:
                        log(f"Rate limit buffer low ({rem}); sleeping 60s")
                        time.sleep(60)
                    items = resp.json().get("items") or []
                    for item in items:
                        name = " ".join((item.get("name") or "").split()).strip()
                        role = " ".join((item.get("officer_role") or "").split()).strip()
                        if not name or not role:
                            continue
                        off_href = ((item.get("links") or {}).get("officer") or {}).get("appointments") or ""
                        off_id = off_href.strip("/").split("/")[1] if "/officers/" in off_href else None
                        if not item.get("resigned_on"):
                            active_officers += 1
                        batch_records.append(
                            {
                                "domain": dom,
                                "cik": None,
                                "company_number": num,
                                "full_name": name[:200],
                                "raw_role": role[:120],
                                "person_qid": None,
                                "officer_id": f"uk:{off_id}" if off_id else None,
                                "start_date": item.get("appointed_on"),
                                "end_date": item.get("resigned_on"),
                                "source": "companies_house_officers",
                                "source_url": url,
                                "suppressed": bool(item.get("resigned_on")),
                            }
                        )
                    ok_cos += 1
                    batch_done.append(num)
                    break
                except (httpx.HTTPError, ValueError) as exc:
                    if attempt == 2:
                        err_cos += 1
                        batch_done.append(num)
                        log(f"ERR {num}: {type(exc).__name__}: {exc}")
                    else:
                        time.sleep(5 * (attempt + 1))

            if idx % 100 == 0 or idx == len(todo):
                flush(conn)
                log(f"progress {idx}/{len(todo)} | ok_cos={ok_cos} err_cos={err_cos} officers_saved={total_officers} active={active_officers}")

    log(f"UK officers COMPLETE: ok_cos={ok_cos} err_cos={err_cos} officers_saved={total_officers} active={active_officers}")


if __name__ == "__main__":
    main()
