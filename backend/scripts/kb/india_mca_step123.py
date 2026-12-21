#!/usr/bin/env python3
# ruff: noqa: E501
"""1) Write verified Tiers A (mca_name_pin) + B (mca_name_city) to kb.domain_register_link.
2) Independent-evidence audit of 30 held Tier C (mca_name_state) rows (ZERO writes for Tier C).
3) Second dry-run with Indian suffix normalization (PRIVATE/PVT/LIMITED/LTD/LLP; NEVER strip INDIA).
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
from app.kb.pdl import kb_dsn

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

PIN_RE = re.compile(r"\b([1-8]\d{5})\b")
CITY_CLEAN_RE = re.compile(r"[^a-z]+")
IN_STD_RE = re.compile(r"(?:\+91[\s-]?)?0?([1-9]\d{1,3})[\s-]?\d{6,8}")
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
# Common Indian STD code -> city/area hint
STD_HINTS = {
    "11": "delhi", "22": "mumbai", "33": "kolkata", "44": "chennai", "40": "hyderabad",
    "80": "bangalore", "20": "pune", "79": "ahmedabad", "141": "jaipur", "172": "chandigarh",
    "120": "noida", "124": "gurgaon", "261": "surat", "265": "vadodara", "484": "kochi",
    "422": "coimbatore", "522": "lucknow", "731": "indore", "712": "nagpur", "755": "bhopal",
    "253": "nashik", "281": "rajkot", "471": "thiruvananthapuram", "612": "patna",
}
# Suffixes to strip (NEVER strip "india"!)
IN_SUFFIX_TOKENS = {"private", "pvt", "limited", "ltd", "llp", "co", "company", "inc", "incorporated", "corp", "corporation"}


def in_name_key(name: str) -> str:
    s = (name or "").lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    toks = [t for t in s.split() if t]
    if toks and toks[0] == "the":
        toks = toks[1:]
    # Strip trailing legal-form suffix tokens ONLY (never touch "india")
    while toks and toks[-1] in IN_SUFFIX_TOKENS:
        toks.pop()
    return " ".join(toks).strip()


def norm_city(s: str | None) -> str:
    return CITY_CLEAN_RE.sub("", (s or "").lower())


def norm_state(s: str | None) -> str:
    raw = (s or "").strip().lower()
    if raw in STATE_MAP:
        return STATE_MAP[raw]
    if len(raw) == 2 and raw.isalpha():
        return raw
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", raw)).strip()
    return STATE_MAP.get(cleaned, cleaned)


def extract_pins(text: str | None) -> set[str]:
    return set(PIN_RE.findall(text or ""))


def extract_std_cities(phones_text: str) -> set[str]:
    out = set()
    for m in IN_STD_RE.finditer(phones_text or ""):
        code = m.group(1)
        for length in (3, 2):
            c = code[:length]
            if c in STD_HINTS:
                out.add(STD_HINTS[c])
                break
    return out


def city_alias_match(site_cities: set[str], addr_norm: str) -> bool:
    aliases = {
        "bangalore": ["bangalore", "bengaluru"], "bengaluru": ["bangalore", "bengaluru"],
        "mumbai": ["mumbai", "bombay"], "kolkata": ["kolkata", "calcutta"],
        "chennai": ["chennai", "madras"], "gurgaon": ["gurgaon", "gurugram"],
        "gurugram": ["gurgaon", "gurugram"], "delhi": ["delhi", "newdelhi"],
        "newdelhi": ["delhi", "newdelhi"], "kochi": ["kochi", "cochin", "ernakulam"],
        "pune": ["pune", "poona"],
    }
    for c in site_cities:
        if len(c) < 4:
            continue
        for alt in aliases.get(c, [c]):
            if alt in addr_norm:
                return True
    return False


def main() -> None:
    dry = json.loads((OUT_DIR / "india_mca_dryrun.json").read_text())
    samples_prev = json.loads((OUT_DIR / "india_mca_samples30.json").read_text())
    rng = random.Random(20261221)

    with (
        psycopg.connect(kb_dsn(), autocommit=False) as conn,
        conn.cursor() as cur,
    ):
            # --- STEP 1: Write Tiers A + B ONLY (2,684 rows) ---
            to_insert = []
            for tier in ("mca_name_pin", "mca_name_city"):
                for r in dry[tier]:
                    to_insert.append((
                        r["domain"],
                        "india_cin",
                        r["cin"],
                        "name_key+pin" if tier == "mca_name_pin" else "name_key+city",
                        f"{r['mca_name']} | {r['site_loc']} | Active",
                        f"https://api.data.gov.in/resource/4dbe5667-7b6b-41d7-82af-211562424d9a?cin={r['cin']}",
                        tier,
                    ))
            cur.executemany(
                """INSERT INTO kb.domain_register_link
                       (domain, registry, reg_id, link_method, evidence, source_url, source)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (domain, registry, reg_id) DO NOTHING""",
                to_insert,
            )
            conn.commit()
            print(f"STEP 1 WROTE Tiers A+B: attempted={len(to_insert):,}", flush=True)

            cur.execute("""
                SELECT count(DISTINCT c.domain)
                FROM kb.depth_cohort c
                JOIN kb.domain_register_link r ON r.domain = c.domain
                WHERE c.iso2 = 'IN' AND r.registry = 'india_cin'
            """)
            new_in_linked = cur.fetchone()[0]
            cur.execute("""
                SELECT coalesce(source, 'NONE'), count(*)
                FROM kb.domain_register_link
                WHERE registry = 'india_cin'
                GROUP BY 1 ORDER BY 2 DESC
            """)
            print(f"NEW IN cohort linked: {new_in_linked:,} / 50,015 ({100.0*new_in_linked/50015:.2f}%)", flush=True)
            print("india_cin by source:", cur.fetchall(), flush=True)

            # --- STEP 2: Independent-evidence audit of 30 held Tier C rows ---
            tier_c_30 = samples_prev["samples_30"]["mca_name_state"]
            tc_doms = [r["domain"] for r in tier_c_30]
            tc_cins = [r["cin"] for r in tier_c_30]

            cur.execute("SELECT domain, title, coalesce(addresses::text,''), coalesce(phones::text,''), right(coalesce(text,''), 500) FROM kb.homepage WHERE domain = ANY(%s)", (tc_doms,))
            hp_map = {d: (t or "", a, ph, ft) for d, t, a, ph, ft in cur.fetchall()}

            cur.execute("SELECT domain, string_agg(coalesce(full_address,'') || ' ' || coalesce(postal_code,''), ' | '), string_agg(coalesce(phone,''), ' ') FROM kb.company_branch WHERE domain = ANY(%s) GROUP BY 1", (tc_doms,))
            br_map = {d: (ad or "", ph or "") for d, ad, ph in cur.fetchall()}

            cur.execute("SELECT cin, address, activity, nic_code FROM kb.in_company WHERE cin = ANY(%s)", (tc_cins,))
            mca_map = {c: (ad or "", act or "", nic or "") for c, ad, act, nic in cur.fetchall()}

            print("\n=== STEP 2: INDEPENDENT-EVIDENCE AUDIT OF 30 TIER C (mca_name_state) ROWS ===", flush=True)
            for i, r in enumerate(tier_c_30, 1):
                dom = r["domain"]
                title, hp_addr, hp_ph, hp_foot = hp_map.get(dom, ("", "", "", ""))
                br_addr, br_ph = br_map.get(dom, ("", ""))
                mca_addr, mca_act, mca_nic = mca_map.get(r["cin"], ("", "", ""))
                site_pins = extract_pins(hp_addr + " " + br_addr)
                mca_pin = r.get("mca_pin")
                pin_hit = bool(mca_pin and mca_pin in site_pins)
                cin_in_text = r["cin"] in (hp_foot + " " + hp_addr).upper()
                std_cities = extract_std_cities(hp_ph + " " + br_ph)
                mca_addr_n = norm_city(mca_addr)
                std_hit = any(c in mca_addr_n for c in std_cities)
                # Extract city word from branch/site text for direct inspection
                print(
                    f"  {i:2d}. {dom:26s} | sec={r['sector'][:13]:13s} | act={mca_act[:18]:18s} | "
                    f"PIN_HIT={int(pin_hit)} CIN_TXT={int(cin_in_text)} STD_HIT={int(std_hit)} | "
                    f"mca_addr={mca_addr[:42]!r} | site_pins={sorted(site_pins)[:2]} | std={sorted(std_cities)[:2]} | br={br_addr[:42]!r}"
                )

            # --- STEP 3: Second dry-run using Indian suffix normalization (NO INDIA stripping!) ---
            print("\n=== STEP 3: SECOND DRY-RUN (Indian suffix norm: PRIVATE/PVT/LIMITED/LTD/LLP; KEEP 'INDIA') ===", flush=True)
            # Verify guard
            assert in_name_key("AMCO INDIA LIMITED") != in_name_key("AMCO LIMITED"), "INDIA must NOT be stripped!"
            assert in_name_key("Acme Tech Private Limited") == in_name_key("Acme Tech Pvt Ltd")
            print(f"  Guard check: 'AMCO INDIA LIMITED' -> {in_name_key('AMCO INDIA LIMITED')!r} != 'AMCO LIMITED' -> {in_name_key('AMCO LIMITED')!r}", flush=True)

            cur.execute("SELECT DISTINCT domain FROM kb.domain_register_link WHERE registry = 'india_cin'")
            already_linked = {r[0] for r in cur.fetchall()}

            cur.execute("""
                WITH coh AS (SELECT DISTINCT domain FROM kb.depth_cohort WHERE iso2 = 'IN')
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
                if dom in already_linked:
                    continue
                nk = in_name_key(name or "")
                if not nk:
                    continue
                cohort[dom] = {
                    "domain": dom, "name": name or "", "name_key": nk,
                    "city": norm_city(city), "city_raw": city or "",
                    "state": norm_state(state), "state_raw": state or "",
                    "sector": sector or "", "pins": set(), "phones": "", "br_addr": "",
                }

            rem_doms = list(cohort.keys())
            cur.execute("SELECT domain, postal_code, full_address, phone FROM kb.company_branch WHERE domain = ANY(%s)", (rem_doms,))
            for dom, pc, addr, ph in cur.fetchall():
                c = cohort.get(dom)
                if not c:
                    continue
                c["pins"] |= extract_pins(pc) | extract_pins(addr)
                if ph:
                    c["phones"] += " " + ph
                if addr and len(c["br_addr"]) < 120:
                    c["br_addr"] += (" | " if c["br_addr"] else "") + addr[:60]

            cur.execute("SELECT domain, coalesce(addresses::text,''), coalesce(phones::text,'') FROM kb.homepage WHERE domain = ANY(%s)", (rem_doms,))
            for dom, ad, ph in cur.fetchall():
                c = cohort.get(dom)
                if not c:
                    continue
                c["pins"] |= extract_pins(ad)
                if ph:
                    c["phones"] += " " + ph

            # Load ALL Active MCA rows (single sequential pass is faster than 45k ANY list for transformed key)
            print("Scanning Active kb.in_company for suffix-normalized matches...", flush=True)
            wanted_nks = {v["name_key"] for v in cohort.values()}
            mca_by_nk: dict[str, list[dict]] = defaultdict(list)
            cur.execute("""
                SELECT cin, name, company_class, listing_status, registered_at, paidup_capital, nic_code, activity, state, address
                FROM kb.in_company
                WHERE lower(status) = 'active'
            """)
            while True:
                batch = cur.fetchmany(50_000)
                if not batch:
                    break
                for cin, name, _ccls, lst, reg_dt, cap, nic, act, st, addr in batch:
                    nk = in_name_key(name)
                    if nk in wanted_nks:
                        pins = extract_pins(addr)
                        mca_by_nk[nk].append({
                            "cin": cin, "name": name, "activity": act or "", "nic": nic or "",
                            "paidup_capital": cap, "registered_at": str(reg_dt) if reg_dt else None,
                            "listing_status": lst, "state": norm_state(st), "state_raw": st or "",
                            "addr": addr or "", "addr_norm": norm_city(addr), "pin": next(iter(pins), None),
                        })

            m2 = {"in_norm_pin": [], "in_norm_city": [], "in_norm_state": []}
            for _dom, info in sorted(cohort.items()):
                nk = info["name_key"]
                cands = mca_by_nk.get(nk)
                if not cands:
                    continue
                # Tier A2: PIN (unique)
                if info["pins"]:
                    hits = [c for c in cands if c["pin"] and c["pin"] in info["pins"]]
                    if len(hits) == 1:
                        c = hits[0]
                        m2["in_norm_pin"].append({**info, **c, "pins": sorted(info["pins"])[:2], "std_hit": any(sc in c["addr_norm"] for sc in extract_std_cities(info["phones"]))})
                        continue
                # Tier B2: city (unique, len >= 4)
                if len(info["city"]) >= 4:
                    hits = [c for c in cands if city_alias_match({info["city"]}, c["addr_norm"])]
                    if len(hits) == 1:
                        c = hits[0]
                        m2["in_norm_city"].append({**info, **c, "pins": sorted(info["pins"])[:2], "std_hit": any(sc in c["addr_norm"] for sc in extract_std_cities(info["phones"]))})
                        continue
                # Tier C2: state (unique, nk len >= 8)
                if info["state"] and len(nk) >= 8:
                    hits = [c for c in cands if c["state"] and c["state"] == info["state"]]
                    if len(hits) == 1:
                        c = hits[0]
                        m2["in_norm_state"].append({**info, **c, "pins": sorted(info["pins"])[:2], "std_hit": any(sc in c["addr_norm"] for sc in extract_std_cities(info["phones"]))})

            out2 = {"counts": {k: len(v) for k, v in m2.items()}, "samples_30": {}}
            for tier, rows in m2.items():
                print(f"  {tier:16s}: +{len(rows):,} NEW unique Active matches (beyond already-linked A+B)", flush=True)
                samp = rng.sample(rows, min(30, len(rows)))
                out2["samples_30"][tier] = samp
                print(f"  --- {tier} 30-row independent-evidence sample ---")
                for i, r in enumerate(samp, 1):
                    print(
                        f"    {i:2d}. {r['domain']:25s} | {r['name'][:22]:22s} -> {r['name_key'][:20]:20s} | "
                        f"MCA={r['addr'][:30]!r} | sec={r['sector'][:12]:12s} | act={r['activity'][:16]:16s} | "
                        f"std={int(r['std_hit'])} | pins={r['pins']}"
                    )
            (OUT_DIR / "india_mca_in_norm_dryrun.json").write_text(json.dumps(m2, indent=2, default=str))
            (OUT_DIR / "india_mca_in_norm_samples30.json").write_text(json.dumps(out2, indent=2, default=str))
            print(f"WROTE {OUT_DIR}/india_mca_in_norm_dryrun.json and {OUT_DIR}/india_mca_in_norm_samples30.json", flush=True)


if __name__ == "__main__":
    main()
