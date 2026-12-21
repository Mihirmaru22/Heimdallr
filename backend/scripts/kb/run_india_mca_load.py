#!/usr/bin/env python3
# ruff: noqa: E501
"""Resumable loader for India MCA RoC Company Master Data (3.74M rows) from data.gov.in API."""
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

import httpx
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # backend/
from app.kb.companies_house import name_key
from app.kb.pdl import SCHEMA_SQL, kb_dsn

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

API_KEY = os.environ.get("DATA_GOV_IN_API_KEY", "").strip()
if not API_KEY:
    raise SystemExit("DATA_GOV_IN_API_KEY is missing")

RESOURCE_ID = "4dbe5667-7b6b-41d7-82af-211562424d9a"
LIMIT = 1000
OFFSET_FILE = OUT_DIR / ".india_mca_offset.txt"
LOG_FILE = OUT_DIR / "india_mca_load.log"


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def parse_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:11], fmt).date()
        except ValueError:
            continue
    return None


def parse_float(raw: str | None) -> float | None:
    s = re.sub(r"[^0-9.-]", "", str(raw or ""))
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def create_table(conn) -> None:
    conn.execute(SCHEMA_SQL)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS kb.in_company (
               cin text PRIMARY KEY,
               name text NOT NULL,
               name_key text,
               status text,
               company_class text,
               listing_status text,
               category text,
               sub_category text,
               roc text,
               registered_at date,
               authorized_capital double precision,
               paidup_capital double precision,
               nic_code text,
               activity text,
               state text,
               address text,
               indian_or_foreign text
           )"""
    )


def norm_row(r: dict) -> tuple | None:
    cin = str(r.get("CIN") or "").strip().upper()[:25]
    name = str(r.get("CompanyName") or "").strip()[:300]
    if not cin or not name:
        return None
    return (
        cin,
        name,
        name_key(name),
        str(r.get("CompanyStatus") or "").strip()[:60] or None,
        str(r.get("CompanyClass") or "").strip()[:60] or None,
        str(r.get("Listingstatus") or "").strip()[:60] or None,
        str(r.get("CompanyCategory") or "").strip()[:80] or None,
        str(r.get("CompanySubCategory") or "").strip()[:80] or None,
        str(r.get("CompanyROCcode") or "").strip()[:80] or None,
        parse_date(r.get("CompanyRegistrationdate_date")),
        parse_float(r.get("AuthorizedCapital")),
        parse_float(r.get("PaidupCapital")),
        str(r.get("nic_code") or "").strip()[:40] or None,
        str(r.get("CompanyIndustrialClassification") or "").strip()[:240] or None,
        str(r.get("CompanyStateCode") or "").strip()[:80] or None,
        str(r.get("Registered_Office_Address") or "").strip()[:400] or None,
        str(r.get("CompanyIndian/Foreign Company") or "").strip()[:60] or None,
    )


def main() -> None:
    t0 = time.monotonic()
    offset = 0
    if OFFSET_FILE.is_file():
        txt = OFFSET_FILE.read_text().strip()
        if txt.isdigit():
            offset = int(txt)

    with psycopg.connect(kb_dsn(), autocommit=True) as conn:
        create_table(conn)
        existing = conn.execute("SELECT count(*) FROM kb.in_company").fetchone()[0]
    log(f"India MCA load start: offset={offset:,}, existing_rows={existing:,}, limit={LIMIT}")

    rate_limits = 0
    total_api = None
    inserted_calls = 0

    with (
        psycopg.connect(kb_dsn(), autocommit=False) as conn,
        httpx.Client(timeout=45.0, headers={"User-Agent": "Heimdallr/0.1"}) as client,
    ):
        while True:
            url = (
                f"https://api.data.gov.in/resource/{RESOURCE_ID}"
                f"?api-key={API_KEY}&format=json&limit={LIMIT}&offset={offset}"
            )
            data = None
            for attempt in range(5):
                try:
                    resp = client.get(url)
                    if resp.status_code == 429:
                        rate_limits += 1
                        wait = min(120, 10 * (2**attempt))
                        log(f"HTTP 429 at offset={offset:,}; sleeping {wait}s (hits={rate_limits})")
                        time.sleep(wait)
                        continue
                    if resp.status_code >= 500:
                        wait = min(60, 5 * (2**attempt))
                        log(f"HTTP {resp.status_code} at offset={offset:,}; sleeping {wait}s")
                        time.sleep(wait)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except (httpx.HTTPError, ValueError) as exc:
                    wait = min(60, 5 * (2**attempt))
                    log(f"ERR offset={offset:,} attempt={attempt+1}/5: {type(exc).__name__}: {exc}; sleeping {wait}s")
                    time.sleep(wait)

            if data is None:
                log(f"FATAL: failed 5 attempts at offset={offset:,}; stopping cleanly for resume")
                return

            if total_api is None and data.get("total"):
                total_api = int(data["total"])
                log(f"API reports total={total_api:,} rows")

            recs = data.get("records") or []
            if not recs:
                log(f"Reached end of API at offset={offset:,} (empty records).")
                break

            rows = [x for x in (norm_row(r) for r in recs) if x is not None]
            if rows:
                with conn.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO kb.in_company (
                               cin, name, name_key, status, company_class, listing_status,
                               category, sub_category, roc, registered_at, authorized_capital,
                               paidup_capital, nic_code, activity, state, address, indian_or_foreign
                           ) VALUES (
                               %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                           )
                           ON CONFLICT (cin) DO UPDATE SET
                               status = EXCLUDED.status,
                               listing_status = EXCLUDED.listing_status,
                               paidup_capital = EXCLUDED.paidup_capital,
                               address = EXCLUDED.address""",
                        rows,
                    )
                conn.commit()

            offset += len(recs)
            OFFSET_FILE.write_text(f"{offset}\n")
            inserted_calls += 1

            if inserted_calls % 25 == 0 or (total_api and offset >= total_api):
                elapsed = time.monotonic() - t0
                rate = (inserted_calls * LIMIT) / max(elapsed, 1)
                pct = f"{100.0 * offset / total_api:.1f}%" if total_api else "?"
                log(f"progress offset={offset:,}/{total_api or '?'} ({pct}) | {rate:.0f} rows/s | 429s={rate_limits} | elapsed={elapsed:.0f}s")

            if len(recs) < LIMIT:
                log(f"Short page ({len(recs)} < {LIMIT}) at offset={offset:,}; done.")
                break

    log("Building indexes on kb.in_company (name_key, state, status)...")
    with psycopg.connect(kb_dsn(), autocommit=True) as conn:
        conn.execute("CREATE INDEX IF NOT EXISTS in_company_name_key_idx ON kb.in_company (name_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS in_company_state_idx ON kb.in_company (state)")
        conn.execute("CREATE INDEX IF NOT EXISTS in_company_status_idx ON kb.in_company (status)")
        final_n = conn.execute("SELECT count(*) FROM kb.in_company").fetchone()[0]
        active_n = conn.execute("SELECT count(*) FROM kb.in_company WHERE lower(status) = 'active'").fetchone()[0]
    elapsed = time.monotonic() - t0
    log(f"India MCA LOAD COMPLETE: final_rows={final_n:,}, active={active_n:,}, 429s={rate_limits}, elapsed={elapsed:.0f}s")


if __name__ == "__main__":
    main()
