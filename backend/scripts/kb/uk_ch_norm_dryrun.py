#!/usr/bin/env python3
# ruff: noqa: E501
"""Read-only UK Companies House match dry-run against frozen GB cohort (ZERO DB writes).

Suffix-normalized name (LTD/LIMITED/PLC/LLP/INC/CO/GROUP/HOLDINGS; NEVER strip UK/BRITAIN):
  a) uk_norm_postcode   : suffix-normalized name + exact UK postcode (unique Active match)
  b) uk_norm_city_pf    : suffix-normalized name + exact town/city (unique Active match, city len >= 4)
  c) uk_norm_std_proof  : suffix-normalized name + unique Active match + UK phone area-code proof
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

UK_PC_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})\b", re.I)
UK_SUFFIXES = {
    "ltd", "limited", "plc", "llp", "lp", "inc", "incorporated", "co", "company",
    "corp", "corporation", "group", "holdings", "holding", "cic",
}
CITY_CLEAN_RE = re.compile(r"[^a-z]+")
UK_AREA_CODES = {
    "20": "london", "121": "birmingham", "161": "manchester", "113": "leeds",
    "141": "glasgow", "131": "edinburgh", "151": "liverpool", "117": "bristol",
    "114": "sheffield", "191": "newcastle", "115": "nottingham", "116": "leicester",
    "28": "belfast", "29": "cardiff", "1224": "aberdeen", "1223": "cambridge",
    "1865": "oxford", "118": "reading", "1273": "brighton", "1202": "bournemouth",
    "1603": "norwich", "1752": "plymouth", "1482": "hull", "1904": "york",
    "1244": "chester", "1392": "exeter", "1792": "swansea", "1382": "dundee",
    "1772": "preston", "1782": "stoke", "1902": "wolverhampton", "24": "coventry",
    "1332": "derby", "1225": "bath", "1604": "northampton", "1908": "miltonkeynes",
    "1483": "guildford", "1293": "crawley", "1702": "southend", "1582": "luton",
    "1245": "chelmsford", "1473": "ipswich", "1733": "peterborough",
}


def uk_name_key(name: str) -> str:
    s = (name or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    toks = [t for t in s.split() if t]
    if toks and toks[0] == "the":
        toks = toks[1:]
    while toks and toks[-1] in UK_SUFFIXES:
        toks.pop()
    return " ".join(toks).strip()


def norm_pc(pc: str | None) -> str:
    return re.sub(r"\s+", "", (pc or "").upper())


def norm_city(s: str | None) -> str:
    return CITY_CLEAN_RE.sub("", (s or "").lower())


def extract_pcs(raw: str | None) -> set[str]:
    return {norm_pc(m) for m in UK_PC_RE.findall(raw or "")}


def extract_uk_area_cities(phones_text: str) -> set[str]:
    out = set()
    for seg in re.findall(r"(?:\+44|0044|\b0)[\d\s\-()]{8,14}", phones_text or ""):
        digits = re.sub(r"\D", "", seg)
        if digits.startswith("0044"):
            digits = digits[4:]
        elif digits.startswith("44") and len(digits) >= 11:
            digits = digits[2:]
        elif digits.startswith("0"):
            digits = digits[1:]
        if digits.startswith("7"):  # UK mobile
            continue
        for length in (4, 3, 2):
            code = digits[:length]
            if code in UK_AREA_CODES:
                out.add(UK_AREA_CODES[code])
                break
    return out



GOV_EDU_RE = re.compile(r"(?:\.gov(?:\.[a-z]{2})?|\.ac\.uk|\.nhs\.uk)$", re.IGNORECASE)
MANUAL_EXCLUDES = {("autodesk.co.uk", "02311487")}  # acquired subsidiary, not site owner
UK_SIC_IGNORE_PREFIXES = ("6420", "7010", "7022", "9999", "7499", "8299")


def uk_sic_contradicts(sector: str | None, sic_codes: list[str] | None) -> str | None:
    """Return reason if all non-holding/non-dormant SIC codes clearly contradict sector."""
    if not sector or not sic_codes:
        return None
    active = [
        c.strip() for c in sic_codes
        if c and c.strip() and not c.strip().startswith(UK_SIC_IGNORE_PREFIXES)
    ]
    if not active:
        return None
    rules = [
        ("finance", lambda x: x.startswith(("641", "643", "649", "65", "66")), {
            "Food and agriculture", "Hospitality and travel", "Healthcare and pharma",
            "Education", "Transport and logistics", "Automotive", "Manufacturing and industrial",
            "Mining and materials", "Aerospace and defense", "Media and entertainment",
            "Retail and consumer goods",
        }),
        ("agri", lambda x: x.startswith(("01", "02", "03")), {
            "Technology", "Financial services", "Healthcare and pharma", "Education",
            "Aerospace and defense", "Telecom", "Media and entertainment",
        }),
        ("mining", lambda x: x.startswith(("05", "06", "07", "08", "09")), {
            "Healthcare and pharma", "Education", "Hospitality and travel",
            "Food and agriculture", "Non-profit", "Retail and consumer goods",
        }),
        ("construction", lambda x: x.startswith(("41", "42", "43")), {
            "Healthcare and pharma", "Education", "Financial services",
            "Hospitality and travel", "Media and entertainment", "Food and agriculture",
        }),
        ("hospitality", lambda x: x.startswith(("55", "56")), {
            "Technology", "Financial services", "Manufacturing and industrial",
            "Mining and materials", "Aerospace and defense", "Healthcare and pharma",
            "Telecom", "Automotive",
        }),
        ("health", lambda x: x.startswith(("86", "87", "88")), {
            "Financial services", "Manufacturing and industrial", "Mining and materials",
            "Aerospace and defense", "Automotive", "Energy and utilities",
            "Real estate and construction", "Transport and logistics",
        }),
        ("education", lambda x: x.startswith(("85",)), {
            "Mining and materials", "Energy and utilities", "Manufacturing and industrial",
            "Automotive", "Hospitality and travel", "Transport and logistics",
            "Food and agriculture", "Aerospace and defense",
        }),
        ("legal_acct", lambda x: x.startswith(("69",)), {
            "Food and agriculture", "Hospitality and travel", "Manufacturing and industrial",
            "Mining and materials", "Transport and logistics", "Automotive",
            "Healthcare and pharma", "Education",
        }),
        ("recruitment", lambda x: x.startswith(("78",)), {
            "Food and agriculture", "Mining and materials", "Manufacturing and industrial",
            "Hospitality and travel", "Energy and utilities",
        }),
    ]
    for label, fn, bad_sectors in rules:
        if sector in bad_sectors and all(fn(x) for x in active):
            return f"{label}({','.join(active[:2])}) vs {sector}"
    return None


def uk_quality_reject(dom: str, info: dict, cand: dict) -> str | None:
    if (dom, cand["company_number"]) in MANUAL_EXCLUDES:
        return "manual_exclude"
    if GOV_EDU_RE.search(dom):
        return "gov_edu"
    fnd, inc_yr = info.get("founded"), cand.get("inc_year")
    if fnd is not None and inc_yr is not None and inc_yr >= 2025 and inc_yr - fnd >= 3:
        return "newco_recent"
    if uk_sic_contradicts(info.get("sector"), cand.get("sic_codes")):
        return "sic_sector"
    return None


def main() -> None:
    rng = random.Random(202612214)
    with (
        psycopg.connect(kb_dsn(), options="-c default_transaction_read_only=on") as conn,
        conn.cursor() as cur,
    ):
            cur.execute("SELECT DISTINCT domain FROM kb.domain_register_link WHERE registry = 'uk_company'")
            already_linked = {r[0] for r in cur.fetchall()}

            cur.execute("""
                WITH coh AS (SELECT DISTINCT domain FROM kb.depth_cohort WHERE iso2 = 'GB')
                SELECT coh.domain, p.name, p.city, p.founded, l.sector
                FROM coh
                LEFT JOIN LATERAL (
                    SELECT name, city, founded FROM kb.pdl_company pc
                    WHERE pc.domain = coh.domain ORDER BY pc.sector IS NULL LIMIT 1
                ) p ON true
                LEFT JOIN kb.company_label l ON l.domain = coh.domain
            """)
            cohort = {}
            in_cohort_already = 0
            for dom, name, city, founded, sector in cur.fetchall():
                if dom in already_linked:
                    in_cohort_already += 1
                    continue
                nk = uk_name_key(name or "")
                if not nk:
                    continue
                cohort[dom] = {
                    "domain": dom, "name": name or "", "name_key": nk,
                    "city": norm_city(city), "city_raw": city or "",
                    "sector": sector or "", "founded": founded, "pcs": set(), "br_cities": set(), "phones": "",
                }
            tot_gb = in_cohort_already + len(cohort)
            print(f"GB cohort: {tot_gb:,} | already linked: {in_cohort_already:,} ({100.0*in_cohort_already/tot_gb:.2f}%) | unlinked: {len(cohort):,}", flush=True)

            unlinked_doms = list(cohort.keys())
            cur.execute("SELECT domain, postal_code, city, full_address, phone FROM kb.company_branch WHERE domain = ANY(%s)", (unlinked_doms,))
            for d, pc, city, faddr, ph in cur.fetchall():
                c = cohort.get(d)
                if not c:
                    continue
                c["pcs"] |= extract_pcs(pc) | extract_pcs(faddr)
                if city and len(norm_city(city)) >= 4:
                    c["br_cities"].add(norm_city(city))
                if ph:
                    c["phones"] += " " + ph

            cur.execute("SELECT domain, coalesce(addresses::text,''), coalesce(phones::text,'') FROM kb.homepage WHERE domain = ANY(%s)", (unlinked_doms,))
            for d, ad, ph in cur.fetchall():
                c = cohort.get(d)
                if not c:
                    continue
                c["pcs"] |= extract_pcs(ad)
                if ph:
                    c["phones"] += " " + ph

            # Also pull contact page phones/addresses for unlinked UK domains
            cur.execute("SELECT domain, coalesce(addresses::text,''), coalesce(phones::text,'') FROM kb.company_page WHERE domain = ANY(%s) AND (addresses IS NOT NULL OR phones IS NOT NULL)", (unlinked_doms,))
            for d, ad, ph in cur.fetchall():
                c = cohort.get(d)
                if not c:
                    continue
                c["pcs"] |= extract_pcs(ad)
                if ph:
                    c["phones"] += " " + ph

            with_pc = sum(1 for v in cohort.values() if v["pcs"])
            print(f"Unlinked GB domains with >=1 UK postcode: {with_pc:,}", flush=True)

            # Check guard: UK must NOT be stripped!
            assert uk_name_key("ACME UK LTD") != uk_name_key("ACME LTD")
            assert uk_name_key("Acme Tech Limited") == uk_name_key("Acme Tech Ltd")

            # Scan Active kb.uk_company
            wanted_nks = {v["name_key"] for v in cohort.values()}
            print(f"Scanning 5.7M kb.uk_company (Active) for {len(wanted_nks):,} normalized UK name_keys...", flush=True)
            uk_by_nk: dict[str, list[dict]] = defaultdict(list)
            cur.execute("""
                SELECT company_number, name, postcode, post_town, coalesce(sic_text[1], ''), sic_codes, EXTRACT(YEAR FROM incorporated)::int, status
                FROM kb.uk_company
                WHERE status = 'Active'
            """)
            while True:
                batch = cur.fetchmany(100_000)
                if not batch:
                    break
                for num, name, pc, town, sic, sic_codes, inc_year, _st in batch:
                    nk = uk_name_key(name)
                    if nk in wanted_nks:
                        uk_by_nk[nk].append({
                            "company_number": num, "uk_name": name or "",
                            "pc": norm_pc(pc), "pc_raw": pc or "",
                            "town": norm_city(town), "town_raw": town or "",
                            "sic": sic or "", "sic_codes": sic_codes or [], "inc_year": inc_year,
                        })

    tier_a = []  # norm_name + exact postcode (unique Active)
    tier_b = []  # norm_name + exact town/city (unique Active, city len >= 4, nk len >= 6)
    tier_c = []  # norm_name + unique Active + UK phone area-code proof (nk len >= 6)
    rejected = Counter()
    for _dom, info in sorted(cohort.items()):
        nk = info["name_key"]
        cands = uk_by_nk.get(nk)
        if not cands:
            continue
        # Tier A: postcode
        if info["pcs"]:
            hits = [c for c in cands if c["pc"] and c["pc"] in info["pcs"]]
            if len(hits) == 1:
                c = hits[0]
                if rej := uk_quality_reject(_dom, info, c):
                    rejected[rej] += 1
                else:
                    tier_a.append({**info, **c, "pcs": sorted(info["pcs"])[:2], "br_cities": sorted(info["br_cities"])[:2]})
                continue
        # Tier B: city/town (branch or PDL city)
        site_cities = set(info["br_cities"])
        if len(info["city"]) >= 4:
            site_cities.add(info["city"])
        if site_cities and len(nk) >= 6:
            hits = [c for c in cands if c["town"] and c["town"] in site_cities]
            if len(hits) == 1:
                c = hits[0]
                if rej := uk_quality_reject(_dom, info, c):
                    rejected[rej] += 1
                else:
                    tier_b.append({**info, **c, "pcs": sorted(info["pcs"])[:2], "br_cities": sorted(site_cities)[:2]})
                continue
        # Tier C: unique Active in whole UK + phone area-code matches registered town
        if len(cands) == 1 and len(nk) >= 6:
            c = cands[0]
            area_cities = extract_uk_area_cities(info["phones"])
            if c["town"] and any(ac in c["town"] for ac in area_cities):
                if rej := uk_quality_reject(_dom, info, c):
                    rejected[rej] += 1
                else:
                    tier_c.append({**info, **c, "pcs": sorted(info["pcs"])[:2], "br_cities": sorted(area_cities)[:2]})

    print("\n=== UK COMPANIES HOUSE SUFFIX-NORM DRY-RUN SUMMARY (ZERO DB WRITES) ===")
    print(f"Already linked GB cohort: {in_cohort_already:,} / {tot_gb:,} ({100.0*in_cohort_already/tot_gb:.2f}%)")
    print(f"  uk_norm_postcode  : +{len(tier_a):,} NEW unique Active matches")
    print(f"  uk_norm_city_pf   : +{len(tier_b):,} NEW unique Active matches")
    print(f"  uk_norm_std_proof : +{len(tier_c):,} NEW unique Active matches")
    print(f"  rejected_by_rule  : {dict(rejected)}")
    tot_new = len(tier_a) + len(tier_b) + len(tier_c)
    proj = in_cohort_already + tot_new
    print(f"PROJECTED GB COHORT LINKED: {proj:,} / {tot_gb:,} ({100.0*proj/tot_gb:.2f}%)")

    res = {"uk_norm_postcode": tier_a, "uk_norm_city_pf": tier_b, "uk_norm_std_proof": tier_c}
    samples = {}
    for tier, rows in res.items():
        samp = rng.sample(rows, min(30, len(rows)))
        samples[tier] = samp
        print(f"\n--- {tier} ({len(samp)} random rows) ---")
        for i, r in enumerate(samp, 1):
            print(
                f"  {i:2d}. {r['domain']:26s} | {r['name_key'][:20]:20s} | {r['company_number']} | "
                f"{r['pc_raw']:8s} | {r['town_raw'][:12]:12s} | sec={r['sector'][:12]:12s} | sic={r['sic'][:16]}"
            )
    (OUT_DIR / "uk_ch_norm_dryrun.json").write_text(json.dumps(res, indent=2, default=str))
    (OUT_DIR / "uk_ch_norm_samples30.json").write_text(json.dumps(samples, indent=2, default=str))


if __name__ == "__main__":
    main()
