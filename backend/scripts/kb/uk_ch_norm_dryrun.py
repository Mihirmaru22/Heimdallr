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
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

import psycopg

sys.path.insert(0, "/home/mihir/wt-india-cin/backend")
from app.kb.pdl import kb_dsn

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
                SELECT coh.domain, p.name, p.city, l.sector
                FROM coh
                LEFT JOIN LATERAL (
                    SELECT name, city FROM kb.pdl_company pc
                    WHERE pc.domain = coh.domain ORDER BY pc.sector IS NULL LIMIT 1
                ) p ON true
                LEFT JOIN kb.company_label l ON l.domain = coh.domain
            """)
            cohort = {}
            in_cohort_already = 0
            for dom, name, city, sector in cur.fetchall():
                if dom in already_linked:
                    in_cohort_already += 1
                    continue
                nk = uk_name_key(name or "")
                if not nk:
                    continue
                cohort[dom] = {
                    "domain": dom, "name": name or "", "name_key": nk,
                    "city": norm_city(city), "city_raw": city or "",
                    "sector": sector or "", "pcs": set(), "br_cities": set(), "phones": "",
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
                SELECT company_number, name, postcode, post_town, coalesce(sic_text[1], ''), status
                FROM kb.uk_company
                WHERE status = 'Active'
            """)
            while True:
                batch = cur.fetchmany(100_000)
                if not batch:
                    break
                for num, name, pc, town, sic, _st in batch:
                    nk = uk_name_key(name)
                    if nk in wanted_nks:
                        uk_by_nk[nk].append({
                            "company_number": num, "uk_name": name or "",
                            "pc": norm_pc(pc), "pc_raw": pc or "",
                            "town": norm_city(town), "town_raw": town or "",
                            "sic": sic or "",
                        })

    tier_a = []  # norm_name + exact postcode (unique Active)
    tier_b = []  # norm_name + exact town/city (unique Active, city len >= 4, nk len >= 6)
    tier_c = []  # norm_name + unique Active + UK phone area-code proof (nk len >= 6)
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
                tier_b.append({**info, **c, "pcs": sorted(info["pcs"])[:2], "br_cities": sorted(site_cities)[:2]})
                continue
        # Tier C: unique Active in whole UK + phone area-code matches registered town
        if len(cands) == 1 and len(nk) >= 6:
            c = cands[0]
            area_cities = extract_uk_area_cities(info["phones"])
            if c["town"] and any(ac in c["town"] for ac in area_cities):
                tier_c.append({**info, **c, "pcs": sorted(info["pcs"])[:2], "br_cities": sorted(area_cities)[:2]})

    print("\n=== UK COMPANIES HOUSE SUFFIX-NORM DRY-RUN SUMMARY (ZERO DB WRITES) ===")
    print(f"Already linked GB cohort: {in_cohort_already:,} / {tot_gb:,} ({100.0*in_cohort_already/tot_gb:.2f}%)")
    print(f"  uk_norm_postcode  : +{len(tier_a):,} NEW unique Active matches")
    print(f"  uk_norm_city_pf   : +{len(tier_b):,} NEW unique Active matches")
    print(f"  uk_norm_std_proof : +{len(tier_c):,} NEW unique Active matches")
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
    Path("/home/mihir/uk_ch_norm_dryrun.json").write_text(json.dumps(res, indent=2, default=str))
    Path("/home/mihir/uk_ch_norm_samples30.json").write_text(json.dumps(samples, indent=2, default=str))


if __name__ == "__main__":
    main()
