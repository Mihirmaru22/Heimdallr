#!/usr/bin/env python3
# ruff: noqa: E501
"""1) Write in_norm_pin (+3,472) and in_norm_city (+1,397) to kb.domain_register_link.
2) Filter state-only tiers (mca_name_state + in_norm_state) for independent city/STD proof.
   Save candidates to ~/india_mca_state_promoted.json and print 30 random rows for audit (no writes yet).
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # backend/
from app.kb.pdl import kb_dsn

# Where this script keeps its state, logs and JSON outputs (default: home folder).
OUT_DIR = Path(os.environ.get("WEBDATA_KB_SCRIPT_DIR") or Path.home())

CITY_CLEAN_RE = re.compile(r"[^a-z]+")
IN_STD_RE = re.compile(r"(?:\+91[\s-]?)?0?([1-9]\d{1,3})[\s-]?\d{6,8}")
STD_HINTS = {
    "11": "delhi", "22": "mumbai", "33": "kolkata", "44": "chennai", "40": "hyderabad",
    "80": "bangalore", "20": "pune", "79": "ahmedabad", "141": "jaipur", "172": "chandigarh",
    "120": "noida", "124": "gurgaon", "261": "surat", "265": "vadodara", "484": "kochi",
    "422": "coimbatore", "522": "lucknow", "731": "indore", "712": "nagpur", "755": "bhopal",
    "253": "nashik", "281": "rajkot", "471": "thiruvananthapuram", "612": "patna",
    "260": "vapi", "268": "nadiad", "278": "bhavnagar", "288": "jamnagar", "2692": "anand",
    "181": "jalandhar", "161": "ludhiana", "183": "amritsar", "135": "dehradun",
    "144": "alwar", "145": "ajmer", "291": "jodhpur", "294": "udaipur",
    "361": "guwahati", "651": "ranchi", "674": "bhubaneswar", "821": "mysore",
    "824": "mangalore", "836": "hubli", "891": "visakhapatnam", "866": "vijayawada",
    "452": "madurai", "431": "tiruchirappalli", "487": "thrissur", "495": "kozhikode",
    "231": "kolhapur", "240": "aurangabad", "250": "vasai", "251": "kalyan", "257": "jalgaon",
    "761": "jabalpur", "751": "gwalior", "771": "raipur", "512": "kanpur", "542": "varanasi",
    "562": "agra", "121": "meerut",
}
CITY_ALIASES = {
    "bangalore": ("bangalore", "bengaluru"),
    "bengaluru": ("bangalore", "bengaluru"),
    "mumbai": ("mumbai", "bombay", "thane", "navimumbai"),
    "kolkata": ("kolkata", "calcutta", "howrah"),
    "chennai": ("chennai", "madras"),
    "gurgaon": ("gurgaon", "gurugram", "manesar"),
    "gurugram": ("gurgaon", "gurugram", "manesar"),
    "delhi": ("delhi", "newdelhi"),
    "newdelhi": ("delhi", "newdelhi"),
    "kochi": ("kochi", "cochin", "ernakulam"),
    "pune": ("pune", "poona", "pimpri", "chinchwad"),
    "ahmedabad": ("ahmedabad", "gandhinagar"),
    "hyderabad": ("hyderabad", "secunderabad", "rangareddy"),
    "noida": ("noida", "greaternoida", "gautambuddhanagar"),
    "thiruvananthapuram": ("thiruvananthapuram", "trivandrum"),
    "mysore": ("mysore", "mysuru"),
    "mangalore": ("mangalore", "mangaluru"),
    "vadodara": ("vadodara", "baroda"),
    "aurangabad": ("aurangabad", "chhatrapatisambhajinagar"),
    "kozhikode": ("kozhikode", "calicut"),
    "visakhapatnam": ("visakhapatnam", "vizag"),
    "tiruchirappalli": ("tiruchirappalli", "trichy"),
}
MAJOR_CITIES = sorted(set(STD_HINTS.values()) | set(CITY_ALIASES.keys()), key=len, reverse=True)


def norm_alpha(s: str | None) -> str:
    return CITY_CLEAN_RE.sub("", (s or "").lower())


def match_city_in_text(city_n: str, text_n: str) -> bool:
    if len(city_n) < 4:
        return False
    for alt in CITY_ALIASES.get(city_n, (city_n,)):
        if alt in text_n:
            return True
    return False


def extract_cities_from_text(raw: str | None) -> set[str]:
    low = (raw or "").lower()
    out = set()
    for c in MAJOR_CITIES:
        if len(c) >= 4 and re.search(rf"\b{re.escape(c)}\b", low):
            out.add(norm_alpha(c))
    return out


def extract_std_cities(phones_text: str) -> set[str]:
    out = set()
    # Filter to Indian-looking numbers (+91 or leading 0) to avoid matching US/random digits
    for seg in re.findall(r"(?:\+91|0091|\b0)[\d\s\-()]{8,14}", phones_text or ""):
        digits = re.sub(r"\D", "", seg)
        if digits.startswith("0091"):
            digits = digits[4:]
        elif digits.startswith("91") and len(digits) >= 12:
            digits = digits[2:]
        elif digits.startswith("0"):
            digits = digits[1:]
        # Skip 10-digit mobiles (start with 6/7/8/9)
        if len(digits) == 10 and digits[0] in "6789":
            continue
        for length in (4, 3, 2):
            code = digits[:length]
            if code in STD_HINTS:
                out.add(STD_HINTS[code])
                break
    return out



GOV_EDU_RE = re.compile(r"(?:\.gov(?:\.[a-z]{2})?|\.ac\.uk|\.nhs\.uk)$", re.IGNORECASE)


def in_activity_contradicts(sector: str | None, activity: str | None) -> str | None:
    """Flag clear sector vs MCA activity mismatches (manual review recommended: MCA tags can be stale)."""
    if not sector or not activity:
        return None
    a = activity.lower().strip()
    rules = [
        ("finance", ("finance", "insurance"), {
            "Food and agriculture", "Hospitality and travel", "Healthcare and pharma",
            "Education", "Transport and logistics", "Automotive", "Manufacturing and industrial",
            "Mining and materials", "Aerospace and defense", "Media and entertainment",
            "Retail and consumer goods",
        }),
        ("agri", ("agriculture and allied",), {
            "Technology", "Financial services", "Healthcare and pharma", "Education",
            "Aerospace and defense", "Telecom", "Media and entertainment",
        }),
        ("construction", ("construction",), {
            "Healthcare and pharma", "Education", "Financial services",
            "Hospitality and travel", "Media and entertainment", "Food and agriculture",
        }),
        ("food_mfg", ("manufacturing (food stuffs)",), {
            "Technology", "Financial services", "Healthcare and pharma", "Education",
            "Automotive", "Aerospace and defense",
        }),
    ]
    for label, prefixes, bad_sectors in rules:
        if sector in bad_sectors and any(a.startswith(px) for px in prefixes):
            return f"{label}({activity[:28]}) vs {sector}"
    return None


def in_quality_flags(
    dom: str,
    founded: int | None,
    inc_year: int | None,
    sector: str | None,
    activity: str | None,
) -> list[str]:
    """Return rule flags for an India MCA link (newco_recent, gov_edu, activity_sector).
    Note: keep real Indian .gov.in SGC state corporations; do not delete on noisy MCA activity.
    """
    flags: list[str] = []
    if founded is not None and inc_year is not None and inc_year >= 2025 and inc_year - founded >= 3:
        flags.append("newco_recent")
    if GOV_EDU_RE.search(dom):
        flags.append("gov_edu")
    if in_activity_contradicts(sector, activity):
        flags.append("activity_sector")
    return flags


def main() -> None:
    dry1 = json.loads((OUT_DIR / "india_mca_dryrun.json").read_text())
    dry2 = json.loads((OUT_DIR / "india_mca_in_norm_dryrun.json").read_text())
    rng = random.Random(202612212)

    with (
        psycopg.connect(kb_dsn(), autocommit=False) as conn,
        conn.cursor() as cur,
    ):
            # --- 1. Write in_norm_pin + in_norm_city (+4,869) ---
            to_insert = []
            for tier, method in (("in_norm_pin", "in_norm+pin"), ("in_norm_city", "in_norm+city")):
                for r in dry2[tier]:
                    to_insert.append((
                        r["domain"],
                        "india_cin",
                        r["cin"],
                        method,
                        f"{r['name']} | {r['addr'][:80]} | Active",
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
            print(f"WROTE in_norm_pin + in_norm_city: attempted={len(to_insert):,}", flush=True)

            cur.execute("""
                SELECT count(DISTINCT c.domain)
                FROM kb.depth_cohort c
                JOIN kb.domain_register_link r ON r.domain = c.domain
                WHERE c.iso2 = 'IN' AND r.registry = 'india_cin'
            """)
            in_linked = cur.fetchone()[0]
            cur.execute("""
                SELECT coalesce(source, 'NONE'), count(*)
                FROM kb.domain_register_link WHERE registry = 'india_cin'
                GROUP BY 1 ORDER BY 2 DESC
            """)
            print(f"IN COHORT LINKED NOW: {in_linked:,} / 50,015 ({100.0*in_linked/50015:.2f}%)", flush=True)
            print("india_cin by source:", cur.fetchall(), flush=True)

            # --- 2. Gather both state-only tiers (dedup against already linked) ---
            cur.execute("SELECT DISTINCT domain FROM kb.domain_register_link WHERE registry = 'india_cin'")
            already = {r[0] for r in cur.fetchall()}

            cands = {}
            for r in dry1["mca_name_state"]:
                if r["domain"] not in already:
                    cands[r["domain"]] = {
                        "domain": r["domain"], "cin": r["cin"], "mca_name": r["mca_name"],
                        "site_name": r["site_name"], "sector": r["sector"],
                        "activity": r.get("activity") or "", "orig_tier": "mca_name_state",
                    }
            for r in dry2["in_norm_state"]:
                if r["domain"] not in already and r["domain"] not in cands:
                    cands[r["domain"]] = {
                        "domain": r["domain"], "cin": r["cin"], "mca_name": r["name"],
                        "site_name": r["name"], "sector": r["sector"],
                        "activity": r.get("activity") or "", "orig_tier": "in_norm_state",
                    }
            print(f"\nState-only candidates to check for branch city / STD proof: {len(cands):,}", flush=True)

            doms = list(cands.keys())
            cins = list({v["cin"] for v in cands.values()})

            cur.execute("SELECT cin, address, state FROM kb.in_company WHERE cin = ANY(%s)", (cins,))
            mca_addr = {c: (a or "", s or "") for c, a, s in cur.fetchall()}

            br_cities: dict[str, set[str]] = {}
            br_phones: dict[str, list[str]] = {}
            cur.execute("SELECT domain, city, full_address, phone FROM kb.company_branch WHERE domain = ANY(%s)", (doms,))
            for d, city, faddr, ph in cur.fetchall():
                cs = br_cities.setdefault(d, set())
                if city and len(norm_alpha(city)) >= 4:
                    cs.add(norm_alpha(city))
                if faddr:
                    cs |= extract_cities_from_text(faddr)
                if ph:
                    br_phones.setdefault(d, []).append(ph)

            hp_phones: dict[str, str] = {}
            cur.execute("SELECT domain, coalesce(addresses::text,''), coalesce(phones::text,'') FROM kb.homepage WHERE domain = ANY(%s)", (doms,))
            for d, ad, ph in cur.fetchall():
                if ad:
                    br_cities.setdefault(d, set()).update(extract_cities_from_text(ad))
                if ph:
                    hp_phones[d] = ph

            cp_phones: dict[str, list[str]] = {}
            cur.execute("SELECT domain, phones::text FROM kb.company_page WHERE domain = ANY(%s) AND phones IS NOT NULL", (doms,))
            for d, ph in cur.fetchall():
                cp_phones.setdefault(d, []).append(ph)

    # Check independent city OR STD proof against MCA Registered_Office_Address
    promoted = []
    held_no_proof = 0
    for d, info in sorted(cands.items()):
        addr, mca_st = mca_addr.get(info["cin"], ("", ""))
        addr_n = norm_alpha(addr)
        site_cities = br_cities.get(d, set())
        all_phones = " ".join(br_phones.get(d, [])) + " " + hp_phones.get(d, "") + " " + " ".join(cp_phones.get(d, []))
        std_cities = extract_std_cities(all_phones)

        city_hits = sorted(c for c in site_cities if match_city_in_text(c, addr_n))
        std_hits = sorted(c for c in std_cities if match_city_in_text(c, addr_n))

        if city_hits or std_hits:
            proof = []
            if city_hits:
                proof.append(f"branch_city={city_hits[0]}")
            if std_hits:
                proof.append(f"std_city={std_hits[0]}")
            promoted.append({
                **info,
                "mca_addr": addr,
                "mca_state": mca_st,
                "proof": "+".join(proof),
            })
        else:
            held_no_proof += 1

    print(f"PROMOTED (independent branch_city or STD match): {len(promoted):,} / {len(cands):,}", flush=True)
    print(f"  by orig_tier: mca_name_state={sum(1 for r in promoted if r['orig_tier']=='mca_name_state'):,}, in_norm_state={sum(1 for r in promoted if r['orig_tier']=='in_norm_state'):,}", flush=True)
    print(f"  by proof: branch_city_only={sum(1 for r in promoted if 'branch_city' in r['proof'] and 'std_city' not in r['proof']):,}, std_only={sum(1 for r in promoted if 'std_city' in r['proof'] and 'branch_city' not in r['proof']):,}, both={sum(1 for r in promoted if '+' in r['proof']):,}", flush=True)
    print(f"HELD (no independent city/STD proof): {held_no_proof:,}", flush=True)

    samp = rng.sample(promoted, min(30, len(promoted)))
    print("\n=== 30 RANDOM PROMOTED STATE-TIER ROWS (ZERO WRITES YET) ===")
    for i, r in enumerate(samp, 1):
        print(
            f"  {i:2d}. {r['domain']:26s} | {r['mca_name'][:28]:28s} | {r['proof']:28s} | "
            f"sec={r['sector'][:13]:13s} | act={r['activity'][:17]:17s} | mca={r['mca_addr'][:40]!r}"
        )
    (OUT_DIR / "india_mca_state_promoted.json").write_text(json.dumps(promoted, indent=2))
    (OUT_DIR / "india_mca_state_promoted_30.json").write_text(json.dumps(samp, indent=2))


if __name__ == "__main__":
    main()
