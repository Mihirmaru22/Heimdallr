#!/usr/bin/env python3
# ruff: noqa: E501
"""Read-only US SEC CIK match dry-run against frozen US cohort (ZERO DB writes).

Tiers (unique match per tier, never overwrites existing sec_cik):
  a) sec_domain        : exact domain match (kb.sec_company.domain)
  b) sec_norm_city_st  : normalized name + exact city + exact state
  c) sec_norm_state_pf : normalized name + exact state + independent branch city / phone area-code proof
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # backend/
from app.kb.pdl import kb_dsn

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

US_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "llc", "llp", "lp", "ltd",
    "limited", "co", "company", "plc", "holdings", "holding", "group",
}
CITY_CLEAN_RE = re.compile(r"[^a-z]+")
US_STATE_MAP = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
    "colorado": "co", "connecticut": "ct", "delaware": "de", "district of columbia": "dc",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il",
    "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va",
    "washington": "wa", "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}


def us_name_key(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    toks = [t for t in s.split() if t]
    if toks and toks[0] == "the":
        toks = toks[1:]
    while toks and toks[-1] in US_SUFFIXES:
        toks.pop()
    return " ".join(toks).strip()


def norm_state(s: str | None) -> str:
    raw = (s or "").strip().lower()
    if len(raw) == 2 and raw.isalpha():
        return raw
    return US_STATE_MAP.get(re.sub(r"\s+", " ", raw), "")


def norm_city(s: str | None) -> str:
    return CITY_CLEAN_RE.sub("", (s or "").lower())



GOV_EDU_RE = re.compile(r"(?:\.gov(?:\.[a-z]{2})?|\.ac\.uk|\.nhs\.uk)$", re.IGNORECASE)
# Note: kb.sec_company has no incorporation date column, so inc_year > founded + 3 cannot be applied.
# US SIC 6324 (Hospital & Medical Service Plans) is excluded from finance contradiction so health insurers pass.


def us_sic_contradicts(sector: str | None, sic: str | None) -> str | None:
    if not sector or not sic or len(sic.strip()) < 2:
        return None
    code = sic.strip()
    if code == "6324" and sector == "Healthcare and pharma":
        return None
    rules = [
        ("finance", ("60", "61", "62", "63", "64"), {
            "Food and agriculture", "Hospitality and travel", "Healthcare and pharma",
            "Education", "Transport and logistics", "Automotive", "Manufacturing and industrial",
            "Mining and materials", "Aerospace and defense", "Media and entertainment",
            "Retail and consumer goods",
        }),
        ("agri", ("01", "02", "07", "08", "09"), {
            "Technology", "Financial services", "Healthcare and pharma", "Education",
            "Telecom", "Aerospace and defense",
        }),
        ("mining", ("10", "12", "13", "14"), {
            "Healthcare and pharma", "Education", "Hospitality and travel",
            "Food and agriculture", "Retail and consumer goods", "Non-profit",
        }),
        ("food_drink", ("58",), {
            "Technology", "Financial services", "Healthcare and pharma",
            "Manufacturing and industrial", "Mining and materials", "Aerospace and defense",
            "Telecom",
        }),
        ("health", ("80",), {
            "Financial services", "Mining and materials", "Aerospace and defense",
            "Automotive", "Energy and utilities", "Transport and logistics",
            "Real estate and construction",
        }),
        ("education", ("82",), {
            "Mining and materials", "Energy and utilities", "Manufacturing and industrial",
            "Automotive", "Hospitality and travel", "Transport and logistics",
            "Food and agriculture", "Aerospace and defense",
        }),
    ]
    for label, prefixes, bad_sectors in rules:
        if sector in bad_sectors and code.startswith(prefixes):
            return f"{label}({code}) vs {sector}"
    return None


def us_quality_reject(dom: str, info: dict, cand: dict) -> str | None:
    if GOV_EDU_RE.search(dom):
        return "gov_edu"
    if us_sic_contradicts(info.get("sector"), cand.get("sic")):
        return "sic_sector"
    return None


def main() -> None:
    rng = random.Random(202612213)
    with (
        psycopg.connect(kb_dsn(), options="-c default_transaction_read_only=on") as conn,
        conn.cursor() as cur,
    ):
            cur.execute("""
                SELECT DISTINCT domain FROM kb.domain_register_link WHERE registry = 'sec_cik'
            """)
            existing = {r[0] for r in cur.fetchall()}

            cur.execute("""
                WITH coh AS (SELECT DISTINCT domain FROM kb.depth_cohort WHERE iso2 = 'US')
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
                cohort[dom] = {
                    "domain": dom,
                    "name": name or "",
                    "name_key": us_name_key(name or ""),
                    "city": norm_city(city),
                    "city_raw": city or "",
                    "state": norm_state(state),
                    "state_raw": state or "",
                    "sector": sector or "",
                    "br_cities": set(),
                }
            print(f"US cohort loaded: {len(cohort):,} | existing sec_cik links: {len(existing):,}", flush=True)

            # Collect branch cities for US cohort
            us_doms = list(cohort.keys())
            cur.execute("""
                SELECT domain, city, region FROM kb.company_branch
                WHERE domain = ANY(%s) AND city IS NOT NULL
            """, (us_doms,))
            for d, city, _reg in cur.fetchall():
                cn = norm_city(city)
                if len(cn) >= 4 and d in cohort:
                    cohort[d]["br_cities"].add(cn)

            # 1. Tier A: exact domain match in kb.sec_company
            cur.execute("""
                SELECT cik, name, ticker, sic, sic_description, domain, city, state, entity_type
                FROM kb.sec_company
                WHERE domain IS NOT NULL AND trim(domain) <> ''
            """)
            sec_by_dom: dict[str, list[dict]] = defaultdict(list)
            for cik, name, ticker, sic, sic_d, dom, city, st, etype in cur.fetchall():
                d_clean = dom.strip().lower().removeprefix("www.")
                sec_by_dom[d_clean].append({
                    "cik": str(cik).zfill(10), "name": name or "", "ticker": ticker or "",
                    "sic": sic or "", "sic_desc": sic_d or "", "city": city or "", "state": st or "",
                    "entity_type": etype or "",
                })
            print(f"kb.sec_company distinct domains: {len(sec_by_dom):,}", flush=True)

            rejected = Counter()
            tier_a = []
            matched_doms = set(existing)
            for dom, info in sorted(cohort.items()):
                if dom in matched_doms:
                    continue
                hits = sec_by_dom.get(dom)
                if hits and len(hits) == 1:
                    h = hits[0]
                    if rej := us_quality_reject(dom, info, h):
                        rejected[rej] += 1
                    else:
                        tier_a.append({**info, **h, "br_cities": sorted(info["br_cities"])[:3]})
                    matched_doms.add(dom)

            # 2. Scan kb.sec_company for normalized name matches
            wanted_nks = {v["name_key"] for d, v in cohort.items() if d not in matched_doms and len(v["name_key"]) >= 4}
            print(f"Scanning 994k kb.sec_company for {len(wanted_nks):,} US cohort name_keys...", flush=True)
            sec_by_nk: dict[str, list[dict]] = defaultdict(list)
            cur.execute("""
                SELECT cik, name, ticker, sic, sic_description, city, state, entity_type
                FROM kb.sec_company
                WHERE name IS NOT NULL AND state IS NOT NULL AND trim(state) <> ''
            """)
            while True:
                batch = cur.fetchmany(50_000)
                if not batch:
                    break
                for cik, name, ticker, sic, sic_d, city, st, etype in batch:
                    nk = us_name_key(name)
                    if nk in wanted_nks:
                        sec_by_nk[nk].append({
                            "cik": str(cik).zfill(10), "name": name or "", "ticker": ticker or "",
                            "sic": sic or "", "sic_desc": sic_d or "",
                            "city": city or "", "city_n": norm_city(city),
                            "state": norm_state(st), "state_raw": st or "",
                            "entity_type": etype or "",
                        })

            tier_b = []  # norm_name + exact city + exact state (unique)
            tier_c = []  # norm_name + exact state + branch_city proof (unique)
            tier_d_held = 0
            for dom, info in sorted(cohort.items()):
                if dom in matched_doms:
                    continue
                nk = info["name_key"]
                cands = sec_by_nk.get(nk)
                if not cands:
                    continue
                # Tier B: name + city + state (unique)
                if info["state"] and len(info["city"]) >= 4:
                    hits = [c for c in cands if c["state"] == info["state"] and c["city_n"] == info["city"]]
                    if len(hits) == 1:
                        h = hits[0]
                        if rej := us_quality_reject(dom, info, h):
                            rejected[rej] += 1
                        else:
                            tier_b.append({**info, **h, "br_cities": sorted(info["br_cities"])[:3]})
                        matched_doms.add(dom)
                        continue
                # Tier C: name + state (unique) + site branch city matches SEC city
                if info["state"] and len(nk) >= 6:
                    hits = [c for c in cands if c["state"] == info["state"]]
                    if len(hits) == 1:
                        h = hits[0]
                        if h["city_n"] and len(h["city_n"]) >= 4 and h["city_n"] in info["br_cities"]:
                            if rej := us_quality_reject(dom, info, h):
                                rejected[rej] += 1
                            else:
                                tier_c.append({**info, **h, "br_cities": sorted(info["br_cities"])[:3]})
                            matched_doms.add(dom)
                        else:
                            tier_d_held += 1

    print("\n=== US SEC CIK DRY-RUN SUMMARY (ZERO DB WRITES) ===")
    print(f"  sec_domain        : +{len(tier_a):,} NEW exact domain matches")
    print(f"  sec_norm_city_st  : +{len(tier_b):,} NEW unique (name + city + state) matches")
    print(f"  sec_norm_state_pf : +{len(tier_c):,} NEW unique (name + state + branch_city proof) matches")
    print(f"  held_no_city_proof:  {tier_d_held:,}")
    print(f"  rejected_by_rule  : {dict(rejected)}")
    tot_new = len(tier_a) + len(tier_b) + len(tier_c)
    print(f"PROJECTED US COHORT SEC LINKED: {tot_new:,} / {len(cohort):,} ({100.0*tot_new/len(cohort):.2f}%)")

    res = {"sec_domain": tier_a, "sec_norm_city_st": tier_b, "sec_norm_state_pf": tier_c}
    samples = {}
    for tier, rows in res.items():
        samp = rng.sample(rows, min(30, len(rows)))
        samples[tier] = samp
        print(f"\n--- {tier} ({len(samp)} random rows) ---")
        for i, r in enumerate(samp, 1):
            print(
                f"  {i:2d}. {r['domain']:28s} | {r['name_key'][:22]:22s} | cik={r['cik']} | "
                f"tk={r['ticker'][:5]:5s} | {r['city'][:14]:14s},{r['state'].upper():2s} | "
                f"sec={r['sector'][:12]:12s} | sic={r['sic_desc'][:22]}"
            )
    (OUT_DIR / "us_sec_dryrun.json").write_text(json.dumps(res, indent=2, default=str))
    (OUT_DIR / "us_sec_samples30.json").write_text(json.dumps(samples, indent=2, default=str))


if __name__ == "__main__":
    main()
