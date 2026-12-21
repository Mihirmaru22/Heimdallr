#!/usr/bin/env python3
# ruff: noqa: E501
"""Read-only India MCA match dry-run against frozen IN cohort (ZERO DB writes).

Tiers (Active ONLY, exact name_key, UNIQUE match within tier, never overwrites site_footer):
  a) mca_name_pin   : exact name_key + exact 6-digit PIN from site address/pages/branches
  b) mca_name_city  : exact name_key + city (from Registered_Office_Address vs pdl.city)
  c) mca_name_state : exact name_key + state (from CompanyStateCode vs pdl.state)
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # backend/
from app.kb.companies_house import name_key
from app.kb.pdl import kb_dsn

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

PIN_RE = re.compile(r"\b([1-8]\d{5})\b")
STATE_MAP = {
    "andhra pradesh": "ap", "arunachal pradesh": "ar", "assam": "as", "bihar": "br",
    "chhattisgarh": "ct", "chattisgarh": "ct", "goa": "ga", "gujarat": "gj",
    "haryana": "hr", "himachal pradesh": "hp", "jharkhand": "jh", "karnataka": "ka",
    "kerala": "kl", "madhya pradesh": "mp", "maharashtra": "mh", "manipur": "mn",
    "meghalaya": "ml", "mizoram": "mz", "nagaland": "nl", "odisha": "or", "orissa": "or",
    "punjab": "pb", "rajasthan": "rj", "sikkim": "sk", "tamil nadu": "tn",
    "telangana": "tg", "tripura": "tr", "uttar pradesh": "up", "uttarakhand": "uk",
    "uttaranchal": "uk", "west bengal": "wb", "delhi": "dl", "new delhi": "dl",
    "nct of delhi": "dl", "chandigarh": "ch", "puducherry": "py", "pondicherry": "py",
    "jammu and kashmir": "jk", "jammu & kashmir": "jk", "ladakh": "la",
    "dadra and nagar haveli": "dn", "daman and diu": "dd",
    "andaman and nicobar islands": "an", "lakshadweep": "ld",
}
CITY_CLEAN_RE = re.compile(r"[^a-z]+")


def norm_city(s: str | None) -> str:
    return CITY_CLEAN_RE.sub("", (s or "").lower())


def norm_state(s: str | None) -> str:
    raw = (s or "").strip().lower()
    if raw in STATE_MAP:
        return STATE_MAP[raw]
    if len(raw) == 2 and raw.isalpha():
        return raw
    # data.gov.in uses e.g. "maharashtra", "delhi", "tamil nadu"
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", raw)).strip()
    return STATE_MAP.get(cleaned, cleaned)


def extract_pin(text: str | None) -> str | None:
    if not text:
        return None
    hits = PIN_RE.findall(text)
    return hits[-1] if hits else None


def main() -> None:
    rng = random.Random(20261221)
    with (
        psycopg.connect(kb_dsn(), options="-c default_transaction_read_only=on") as conn,
        conn.cursor() as cur,
    ):
            # 1. Load IN cohort domains (unique) + PDL name/city/state + sector
            cur.execute("""
                WITH coh AS (
                    SELECT DISTINCT c.domain
                    FROM kb.depth_cohort c
                    WHERE c.iso2 = 'IN'
                )
                SELECT coh.domain, p.name, p.city, p.state, l.sector
                FROM coh
                LEFT JOIN LATERAL (
                    SELECT name, city, state FROM kb.pdl_company pc
                    WHERE pc.domain = coh.domain ORDER BY pc.sector IS NULL LIMIT 1
                ) p ON true
                LEFT JOIN kb.company_label l ON l.domain = coh.domain
            """)
            cohort = {}
            for dom, name, city, state, sector in cur.fetchall():
                nk = name_key(name or "")
                cohort[dom] = {
                    "domain": dom,
                    "name": name or "",
                    "name_key": nk,
                    "city": norm_city(city),
                    "city_raw": city or "",
                    "state": norm_state(state),
                    "state_raw": state or "",
                    "sector": sector or "",
                    "pins": set(),
                }
            print(f"IN cohort loaded: {len(cohort):,} domains", flush=True)

            # 2. Existing india_cin links (do not overwrite)
            cur.execute("""
                SELECT domain, reg_id, coalesce(source, 'NONE')
                FROM kb.domain_register_link
                WHERE registry = 'india_cin'
            """)
            existing_cin = {d: (cin, src) for d, cin, src in cur.fetchall()}
            print(f"Existing india_cin links in DB: {len(existing_cin):,}", flush=True)

            # 3. Collect PIN codes from company_branch for IN cohort
            in_doms = list(cohort.keys())
            cur.execute("""
                SELECT domain, postal_code, full_address
                FROM kb.company_branch
                WHERE domain = ANY(%s)
                  AND (postal_code IS NOT NULL OR full_address IS NOT NULL)
            """, (in_doms,))
            for dom, pc, addr in cur.fetchall():
                pin = extract_pin(pc) or extract_pin(addr)
                if pin and dom in cohort:
                    cohort[dom]["pins"].add(pin)
            with_pin = sum(1 for v in cohort.values() if v["pins"])
            print(f"IN cohort domains with >=1 PIN from company_branch: {with_pin:,}", flush=True)

            # 4. Also grab PIN codes from homepage addresses jsonb where missing
            cur.execute("""
                SELECT domain, addresses::text
                FROM kb.homepage
                WHERE domain = ANY(%s) AND addresses IS NOT NULL AND jsonb_array_length(addresses) > 0
            """, (in_doms,))
            for dom, addr_txt in cur.fetchall():
                pin = extract_pin(addr_txt)
                if pin and dom in cohort:
                    cohort[dom]["pins"].add(pin)
            with_pin2 = sum(1 for v in cohort.values() if v["pins"])
            print(f"IN cohort domains with >=1 PIN (branch + homepage): {with_pin2:,}", flush=True)

            # 5. Load matching Active MCA rows ONLY for cohort name_keys
            wanted_nks = sorted({v["name_key"] for v in cohort.values() if v["name_key"]})
            print(f"Querying Active kb.in_company for {len(wanted_nks):,} distinct cohort name_keys...", flush=True)
            cur.execute("""
                SELECT cin, name, name_key, company_class, listing_status,
                       registered_at, paidup_capital, nic_code, activity, state, address
                FROM kb.in_company
                WHERE lower(status) = 'active'
                  AND name_key = ANY(%s)
            """, (wanted_nks,))
            mca_by_nk: dict[str, list[dict]] = defaultdict(list)
            cnt_mca = 0
            for cin, name, nk, ccls, lst, reg_dt, cap, nic, act, st, addr in cur.fetchall():
                cnt_mca += 1
                mca_by_nk[nk].append({
                    "cin": cin,
                    "name": name,
                    "company_class": ccls,
                    "listing_status": lst,
                    "registered_at": str(reg_dt) if reg_dt else None,
                    "paidup_capital": cap,
                    "nic_code": nic,
                    "activity": act,
                    "state": norm_state(st),
                    "state_raw": st or "",
                    "address": addr or "",
                    "pin": extract_pin(addr),
                    "addr_norm": norm_city(addr),
                })
            print(f"Active MCA candidate rows matched on name_key: {cnt_mca:,}", flush=True)

    # 6. Tiered exact unique matching (no overwriting existing_cin)
    matches = {"mca_name_pin": [], "mca_name_city": [], "mca_name_state": []}
    already_matched_doms = set()

    for dom, info in sorted(cohort.items()):
        if dom in existing_cin:
            continue
        nk = info["name_key"]
        if not nk or nk not in mca_by_nk:
            continue
        cands = mca_by_nk[nk]

        # Tier A: exact name_key + exact 6-digit PIN (unique Active match)
        if info["pins"]:
            pin_hits = [c for c in cands if c["pin"] and c["pin"] in info["pins"]]
            if len(pin_hits) == 1:
                c = pin_hits[0]
                matches["mca_name_pin"].append({
                    "domain": dom, "site_name": info["name"], "sector": info["sector"],
                    "site_loc": f"PIN={sorted(info['pins'])[0]}",
                    "cin": c["cin"], "mca_name": c["name"], "mca_state": c["state_raw"],
                    "mca_pin": c["pin"], "nic": c["nic_code"], "activity": c["activity"],
                    "paidup_capital": c["paidup_capital"], "registered_at": c["registered_at"],
                    "listing_status": c["listing_status"],
                })
                already_matched_doms.add(dom)
                continue

        # Tier B: exact name_key + city in Registered_Office_Address (unique Active match, city len >= 4)
        if len(info["city"]) >= 4:
            city_hits = [c for c in cands if info["city"] in c["addr_norm"]]
            if len(city_hits) == 1:
                c = city_hits[0]
                matches["mca_name_city"].append({
                    "domain": dom, "site_name": info["name"], "sector": info["sector"],
                    "site_loc": info["city_raw"],
                    "cin": c["cin"], "mca_name": c["name"], "mca_state": c["state_raw"],
                    "mca_pin": c["pin"], "nic": c["nic_code"], "activity": c["activity"],
                    "paidup_capital": c["paidup_capital"], "registered_at": c["registered_at"],
                    "listing_status": c["listing_status"],
                })
                already_matched_doms.add(dom)
                continue

        # Tier C: exact name_key + state (unique Active match in that state; skip 1-word names <= 5 chars)
        if info["state"] and len(nk) >= 6:
            st_hits = [c for c in cands if c["state"] and c["state"] == info["state"]]
            if len(st_hits) == 1:
                c = st_hits[0]
                matches["mca_name_state"].append({
                    "domain": dom, "site_name": info["name"], "sector": info["sector"],
                    "site_loc": info["state_raw"],
                    "cin": c["cin"], "mca_name": c["name"], "mca_state": c["state_raw"],
                    "mca_pin": c["pin"], "nic": c["nic_code"], "activity": c["activity"],
                    "paidup_capital": c["paidup_capital"], "registered_at": c["registered_at"],
                    "listing_status": c["listing_status"],
                })
                already_matched_doms.add(dom)

    # 7. Save full dry-run JSON + 30 random rows per tier
    out = {
        "in_cohort_total": len(cohort),
        "existing_cin_in_cohort": sum(1 for d in cohort if d in existing_cin),
        "counts": {k: len(v) for k, v in matches.items()},
        "new_total": sum(len(v) for v in matches.values()),
        "samples_30": {},
    }
    print("\n=== INDIA MCA DRY-RUN SUMMARY (ZERO DB WRITES) ===")
    in_ex = out["existing_cin_in_cohort"]
    print(f"Existing IN cohort CINs: {in_ex:,} / {len(cohort):,} ({100.0*in_ex/len(cohort):.2f}%)")
    for tier, rows in matches.items():
        print(f"  {tier:16s}: +{len(rows):,} NEW unique Active matches")
        samp = rng.sample(rows, min(30, len(rows)))
        out["samples_30"][tier] = samp
    proj = in_ex + out["new_total"]
    print(f"PROJECTED TOTAL (if all 3 pass >=28/30): {proj:,} / {len(cohort):,} ({100.0*proj/len(cohort):.2f}%)")

    (OUT_DIR / "india_mca_dryrun.json").write_text(json.dumps(matches, indent=2))
    (OUT_DIR / "india_mca_samples30.json").write_text(json.dumps(out, indent=2))
    print(f"WROTE {OUT_DIR}/india_mca_dryrun.json and {OUT_DIR}/india_mca_samples30.json")


if __name__ == "__main__":
    main()
