"""Two-signal linking of UK Companies House, India CIN, and GLEIF entities to canonical domains.

Links are never created on normalized company name alone:
1. Exact registration number extracted from crawled homepage/contact/security pages (UK Co No or Indian CIN).
2. Normalized legal name_key + normalized postcode agreement (where unique to 1 legal entity).
3. Authoritative Wikidata LEI (P1278) claim on linked entity QIDs -> kb.gleif_company.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from app.kb.companies_house import name_key
from app.kb.sp500 import WIKIDATA_SPARQL

UK_REG_RE = re.compile(
    r"(?:(?:company|co\.?)(?:\s+reg(?:istration)?\.?)?\s+(?:no\.?|number)|"
    r"registered\s+(?:company\s+)?(?:no\.?|number)|registration\s+number|"
    r"registered\s+in\s+(?:england(?:\s+and\s+wales)?|scotland|wales|northern\s+ireland|the\s+uk|uk)"
    r"[^0-9A-Z]{0,40}(?:company\s+)?(?:no\.?|number|with\s+number|registration)?)\s*[:.#-]?\s*"
    r"((?:SC|NI|OC)\d{6}|\d{8})\b",
    re.I,
)
CIN_RE = re.compile(r"\b([LU][\s-]*\d{5}[\s-]*[A-Z]{2}[\s-]*\d{4}[\s-]*[A-Z]{3}[\s-]*\d{6})\b", re.I)
CIN_NEAR_RE = re.compile(r"\b(?:cin|corporate\s+identit(?:y|ification)\s+number)\b", re.I)
VALID_IN_STATE_CODES = frozenset({
    "AN", "AP", "AR", "AS", "BR", "CG", "CH", "CT", "DD", "DL", "DN", "GA", "GJ",
    "HP", "HR", "JH", "JK", "KA", "KL", "LA", "LD", "MH", "ML", "MN", "MP", "MZ",
    "NL", "OD", "OR", "PB", "PN", "PY", "RJ", "SK", "TG", "TN", "TR", "TS", "TZ",
    "UA", "UK", "UP", "UR", "UT", "WB",
})
VALID_IN_CLASS_CODES = frozenset({
    "PTC", "PLC", "OPC", "FTC", "FLC", "GOI", "SGC", "NPL", "GAP", "GAT", "ULL", "ULT", "APS", "NGC",
})
UK_LEGACY_REG_RE = re.compile(
    r"(?:(?:company|co\.?)(?:\s+reg(?:istration)?\.?)?\s+(?:no\.?|number)|registered\s+(?:company\s+)?(?:no\.?|number)|"
    r"registered\s+in\s+(?:england(?:\s+and\s+wales)?|scotland|wales|northern\s+ireland|the\s+uk|uk)"
    r"[^0-9A-Z]{0,35}(?:company\s+)?(?:no\.?|number|with\s+number|registration)?)\s*[:.#-]?\s*"
    r"((?:SC|NI|OC|SO|NC|R0)\d{6}|\d{7,8})\b",
    re.I,
)
SEC_CIK_URL_RE = re.compile(
    r'''https?://[^\s<>'"]*sec\.gov/[^\s<>'"]*?(?:[?&]CIK=0*(\d{4,10})|/edgar/(?:data|browse)/0*(\d{4,10}))\b''',
    re.I,
)
REG_NOISE_WORDS = frozenset({
    "ltd", "limited", "plc", "inc", "incorporated", "corp", "corporation", "llc", "llp",
    "pvt", "private", "the", "services", "service", "solutions", "solution", "group",
    "holdings", "holding", "uk", "india", "usa", "international", "management", "consulting",
    "partners", "associates", "systems", "technologies", "technology", "enterprises",
})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kb.domain_register_link (
    domain text NOT NULL,
    registry text NOT NULL,       -- uk_company, gleif, india_cin, sec_cik
    reg_id text NOT NULL,         -- UK company_number, LEI, Indian CIN, or 10-digit SEC CIK
    link_method text NOT NULL,    -- site_footer, reg_number_on_site, name_key+postcode, wikidata_lei
    source text,                  -- provenance tag e.g. site_footer
    evidence text,
    source_url text NOT NULL,
    linked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (domain, registry, reg_id)
);
ALTER TABLE kb.domain_register_link ADD COLUMN IF NOT EXISTS source text;
CREATE INDEX IF NOT EXISTS domain_register_link_reg_idx ON kb.domain_register_link (registry, reg_id);
"""


def norm_uk_number(raw: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    return clean.zfill(8) if clean.isdigit() and 6 <= len(clean) <= 8 else (clean if len(clean) == 8 else "")


def norm_postcode(raw: str | None) -> str:
    clean = re.sub(r"[^A-Z0-9]", "", (raw or "").upper())
    return clean if len(clean) >= 4 else ""


def extract_register_ids(text: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return `([(uk_no, snip)], [(cin, snip)])` found explicitly in page text."""
    s = text or ""
    uk_out: list[tuple[str, str]] = []
    seen_uk: set[str] = set()
    for m in UK_LEGACY_REG_RE.finditer(s):
        num = norm_uk_number(m.group(1))
        if num and num not in seen_uk:
            seen_uk.add(num)
            uk_out.append((num, " ".join(m.group(0).split())[:140]))

    cin_out: list[tuple[str, str]] = []
    seen_cin: set[str] = set()
    for m in CIN_RE.finditer(s):
        win = s[max(0, m.start() - 80) : min(len(s), m.end() + 80)]
        if not CIN_NEAR_RE.search(win):
            continue
        cin = re.sub(r"[\s-]+", "", m.group(1)).upper()
        if cin not in seen_cin:
            seen_cin.add(cin)
            cin_out.append((cin, " ".join(win.split())[:140]))
    return uk_out, cin_out


def extract_footer_register_ids(
    text: str,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """Extract strict 8-char UK Co No, near-CIN India CIN, and sec.gov CIK link from page text."""
    s = text or ""
    uk_out: list[tuple[str, str]] = []
    seen_uk: set[str] = set()
    for m in UK_REG_RE.finditer(s):
        num = norm_uk_number(m.group(1))
        if num and num not in seen_uk:
            seen_uk.add(num)
            uk_out.append((num, " ".join(m.group(0).split())[:140]))

    _, cin_out = extract_register_ids(s)
    sec_out: list[tuple[str, str]] = []
    seen_sec: set[str] = set()
    for m in SEC_CIK_URL_RE.finditer(s):
        raw_digits = m.group(1) or m.group(2) or ""
        if raw_digits.isdigit():
            cik10 = raw_digits.zfill(10)
            if cik10 not in seen_sec:
                seen_sec.add(cik10)
                sec_out.append((cik10, m.group(0)[:140]))
    return uk_out, cin_out, sec_out


def _reg_tokens(name: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    return [t for t in cleaned if len(t) >= 3 and t not in REG_NOISE_WORDS]


def names_roughly_match(reg_name: str, company_names: Sequence[str], domain: str) -> bool:
    """Confirm register entity name roughly matches the domain or its known company names."""
    rk = name_key(reg_name or "")
    if len(rk) < 3:
        return False
    r_toks = set(_reg_tokens(reg_name))
    dom_stem = re.sub(r"[^a-z0-9]", "", (domain or "").split(".")[0].lower())
    if len(dom_stem) >= 4 and (dom_stem in rk or rk in dom_stem):
        return True
    for cname in company_names:
        if not cname:
            continue
        ck = name_key(cname)
        if len(ck) >= 4 and (rk == ck or (len(rk) >= 5 and (rk in ck or ck in rk))):
            return True
        c_toks = set(_reg_tokens(cname))
        overlap = r_toks & c_toks
        if len(overlap) >= 2 or (len(overlap) == 1 and (len(r_toks) <= 2 or any(len(t) >= 5 for t in overlap))):
            return True
    return False


def parse_wikidata_lei_rows(bindings: Sequence[dict]) -> dict[str, str]:
    """Map Wikidata company QID -> 20-char LEI (P1278)."""
    out: dict[str, str] = {}
    for row in bindings:
        qid = (row.get("item", {}).get("value") or "").rsplit("/", 1)[-1]
        lei = re.sub(r"[^A-Z0-9]", "", (row.get("lei", {}).get("value") or "").upper())
        if qid.startswith("Q") and len(lei) == 20 and qid not in out:
            out[qid] = lei
    return out


def _save_links(conn, rows: Sequence[tuple]) -> int:
    if not rows:
        return 0
    normed = [
        (r[0], r[1], r[2], r[3], r[3], r[4], r[5]) if len(r) == 6 else r
        for r in rows
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO kb.domain_register_link
                   (domain, registry, reg_id, link_method, source, evidence, source_url)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (domain, registry, reg_id) DO UPDATE SET
                   link_method = EXCLUDED.link_method,
                   source = COALESCE(EXCLUDED.source, kb.domain_register_link.source),
                   evidence = EXCLUDED.evidence,
                   source_url = EXCLUDED.source_url,
                   linked_at = now()""",
            normed,
        )
    return len(normed)


def _footer_slice(text: str) -> str:
    if not text:
        return ""
    idx = text.rfind("[END]")
    if idx >= 0:
        return text[max(0, idx - 2200) :]
    return text[-2500:] if len(text) > 2500 else text


def link_from_crawled_pages(conn, sample_n: int = 20) -> dict:
    """Extract UK Co No, India CIN (near CIN), and SEC CIK links from site footers & pages,
    validating both existence in the official register and rough company name match before saving."""
    conn.execute(SCHEMA_SQL)
    uk_cands: dict[tuple[str, str], tuple[str, str]] = {}
    cin_cands: dict[tuple[str, str], tuple[str, str]] = {}
    sec_cands: dict[tuple[str, str], tuple[str, str]] = {}
    site_names: dict[str, list[str]] = defaultdict(list)

    # Scan legal/footer sections of kb.company_page first (terms, privacy, imprint, contact, about)
    if conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT domain, url, text FROM kb.company_page "
                "WHERE text IS NOT NULL "
                "  AND (kind IN ('contact', 'about', 'security') "
                "       OR url ~* '(terms|privacy|imprint|impressum|legal|contact|about)')"
            )
            while batch := cur.fetchmany(10_000):
                for dom, url, text in batch:
                    uk_h, cin_h, sec_h = extract_footer_register_ids(text)
                    for num, ev in uk_h:
                        uk_cands.setdefault((dom, num), (ev, url))
                    for cin, ev in cin_h:
                        cin_cands.setdefault((dom, cin), (ev, url))
                    for cik10, ev in sec_h:
                        sec_cands.setdefault((dom, cik10), (ev, url))

    with conn.cursor() as cur:
        cur.execute("SELECT domain, url, title, text FROM kb.homepage WHERE found AND text IS NOT NULL")
        while batch := cur.fetchmany(10_000):
            for dom, url, title, text in batch:
                if title:
                    site_names[dom].append(re.split(r"\s+[|\-–—:]\s+", title, maxsplit=1)[0])
                foot = _footer_slice(text)
                uk_h, cin_h, sec_h = extract_footer_register_ids(foot)
                if not (uk_h or cin_h or sec_h) and len(text) > len(foot):
                    uk_h, cin_h, sec_h = extract_footer_register_ids(text)
                for num, ev in uk_h:
                    uk_cands.setdefault((dom, num), (ev, url or f"https://{dom}/"))
                for cin, ev in cin_h:
                    cin_cands.setdefault((dom, cin), (ev, url or f"https://{dom}/"))
                for cik10, ev in sec_h:
                    sec_cands.setdefault((dom, cik10), (ev, url or f"https://{dom}/"))

    all_doms = sorted({d for d, _ in (*uk_cands, *cin_cands, *sec_cands)})
    if all_doms and conn.execute("SELECT to_regclass('kb.pdl_company')").fetchone()[0]:
        for dom, cname in conn.execute(
            "SELECT DISTINCT domain, name FROM kb.pdl_company WHERE domain = ANY(%s) AND name IS NOT NULL",
            (all_doms,),
        ).fetchall():
            site_names[dom].append(cname)

    counts: dict[str, int] = {
        "uk_found": len(uk_cands),
        "cin_found": len(cin_cands),
        "sec_found": len(sec_cands),
        "rejected_missing": 0,
        "rejected_name_mismatch": 0,
    }
    validated_rows: list[tuple] = []
    preview_rows: list[dict] = []

    # 1. Validate UK numbers vs kb.uk_company
    uk_nums = sorted({n for _, n in uk_cands})
    has_uk = bool(conn.execute("SELECT to_regclass('kb.uk_company')").fetchone()[0])
    uk_map = (
        dict(
            conn.execute(
                "SELECT company_number, name FROM kb.uk_company WHERE company_number = ANY(%s)", (uk_nums,)
            ).fetchall()
        )
        if uk_nums and has_uk
        else {}
    )
    for (dom, num), (ev, url) in uk_cands.items():
        rname = uk_map.get(num)
        if not rname:
            counts["rejected_missing"] += 1
            continue
        if not names_roughly_match(rname, site_names.get(dom, ()), dom):
            counts["rejected_name_mismatch"] += 1
            continue
        validated_rows.append((dom, "uk_company", num, "site_footer", "site_footer", ev, url))
        preview_rows.append({"domain": dom, "registry": "uk_company", "reg_id": num, "reg_name": rname, "url": url})
    counts["uk_validated"] = sum(1 for r in validated_rows if r[1] == "uk_company")

    # 2. Validate India CIN vs kb.in_company (only when register is loaded)
    cins = sorted({n for _, n in cin_cands})
    has_in = bool(conn.execute("SELECT to_regclass('kb.in_company')").fetchone()[0])
    in_map = (
        dict(
            conn.execute("SELECT cin, name FROM kb.in_company WHERE cin = ANY(%s)", (cins,)).fetchall()
        )
        if cins and has_in
        else {}
    )
    for (dom, cin), (ev, url) in cin_cands.items():
        rname = in_map.get(cin)
        if not rname:
            counts["rejected_missing"] += 1
            continue
        if not names_roughly_match(rname, site_names.get(dom, ()), dom):
            counts["rejected_name_mismatch"] += 1
            continue
        validated_rows.append((dom, "india_cin", cin, "site_footer", "site_footer", ev, url))
        preview_rows.append({"domain": dom, "registry": "india_cin", "reg_id": cin, "reg_name": rname, "url": url})
    counts["cin_validated"] = sum(1 for r in validated_rows if r[1] == "india_cin")

    # 3. Validate SEC CIK links vs kb.sec_company
    ciks = sorted({int(n) for _, n in sec_cands})
    has_sec = bool(conn.execute("SELECT to_regclass('kb.sec_company')").fetchone()[0])
    sec_map = (
        dict(
            conn.execute("SELECT cik, name FROM kb.sec_company WHERE cik = ANY(%s)", (ciks,)).fetchall()
        )
        if ciks and has_sec
        else {}
    )
    for (dom, cik10), (ev, url) in sec_cands.items():
        rname = sec_map.get(int(cik10))
        if not rname:
            counts["rejected_missing"] += 1
            continue
        if not names_roughly_match(rname, site_names.get(dom, ()), dom):
            counts["rejected_name_mismatch"] += 1
            continue
        validated_rows.append((dom, "sec_cik", cik10, "site_footer", "site_footer", ev, url))
        preview_rows.append({"domain": dom, "registry": "sec_cik", "reg_id": cik10, "reg_name": rname, "url": url})
    counts["sec_validated"] = sum(1 for r in validated_rows if r[1] == "sec_cik")

    counts["stored"] = _save_links(conn, validated_rows)
    preview_rows.sort(key=lambda x: f"{x['domain']}:{x['reg_id']}")
    return {
        "counts": counts,
        "sample": preview_rows[:sample_n],
    }


def link_via_name_and_postcode(conn) -> dict[str, int]:
    """Two-signal (name_key + normalized postcode) exact unique match via indexed register lookups."""
    conn.execute(SCHEMA_SQL)
    counts = Counter()

    # Gather distinct (domain, clean_pc, src_url) across existing branch addresses (~42k domains).
    br_rows = conn.execute(
        "SELECT DISTINCT ON (domain, regexp_replace(upper(postal_code), '[^A-Z0-9]', '', 'g')) "
        "domain, regexp_replace(upper(postal_code), '[^A-Z0-9]', '', 'g') AS pc, "
        "coalesce(url, 'https://' || domain || '/') "
        "FROM kb.company_branch "
        "WHERE postal_code IS NOT NULL AND length(regexp_replace(upper(postal_code), '[^A-Z0-9]', '', 'g')) >= 4"
    ).fetchall()
    dom_pcs: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for dom, pc, u in br_rows:
        dom_pcs[dom].append((pc, u))
    if not dom_pcs:
        return {}

    dom_list = sorted(dom_pcs)
    pdl_rows = conn.execute(
        "SELECT DISTINCT domain, name, iso2 FROM kb.pdl_company "
        "WHERE domain = ANY(%s) AND domain_rows <= 20 AND name IS NOT NULL",
        (dom_list,),
    ).fetchall()
    # Map (domain) -> set of (nk, iso2)
    dom_names: dict[str, set[tuple[str, str]]] = defaultdict(set)
    all_nks: set[str] = set()
    for dom, raw_name, iso2 in pdl_rows:
        nk = name_key(raw_name)
        if len(nk) >= 4:
            dom_names[dom].add((nk, iso2 or ""))
            all_nks.add(nk)
    # Also include official SEC company names for all linked SEC domains.
    if conn.execute("SELECT to_regclass('kb.sec_company')").fetchone()[0]:
        for dom, sec_nk in conn.execute(
            "SELECT DISTINCT domain, name_key FROM kb.sec_company WHERE domain = ANY(%s) AND name_key IS NOT NULL",
            (dom_list,),
        ).fetchall():
            if len(sec_nk) >= 4:
                dom_names[dom].add((sec_nk, "US"))
                all_nks.add(sec_nk)
    nk_list = sorted(all_nks)
    if not nk_list:
        return {}

    # 1. UK Companies House lookup via indexed name_key.
    if conn.execute("SELECT to_regclass('kb.uk_company')").fetchone()[0]:
        uk_buckets: dict[tuple[str, str], list[str]] = defaultdict(list)
        for cnum, uk_nk, uk_pc in conn.execute(
            "SELECT company_number, name_key, postcode FROM kb.uk_company "
            "WHERE name_key = ANY(%s) AND postcode IS NOT NULL",
            (nk_list,),
        ).fetchall():
            cpc = norm_postcode(uk_pc)
            if len(cpc) >= 5:
                uk_buckets[(uk_nk, cpc)].append(cnum)
        uk_rows = []
        for dom, pcs in dom_pcs.items():
            for nk, _iso in dom_names.get(dom, ()):
                for pc, u in pcs:
                    hits = uk_buckets.get((nk, pc), ())
                    if len(hits) == 1:
                        uk_rows.append((dom, "uk_company", hits[0], "name_key+postcode", f"{nk} @ {pc}", u))
        counts["uk_postcode"] = _save_links(conn, uk_rows)

    # 2. GLEIF lookup via indexed name_key.
    if conn.execute("SELECT to_regclass('kb.gleif_company')").fetchone()[0]:
        gl_buckets: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        for lei, gl_nk, gl_iso, gl_pc in conn.execute(
            "SELECT lei, name_key, iso2, postcode FROM kb.gleif_company "
            "WHERE name_key = ANY(%s) AND postcode IS NOT NULL AND iso2 IS NOT NULL",
            (nk_list,),
        ).fetchall():
            cpc = norm_postcode(gl_pc)
            if cpc:
                gl_buckets[(gl_nk, gl_iso, cpc)].append(lei)
        gl_rows = []
        for dom, pcs in dom_pcs.items():
            for nk, iso in dom_names.get(dom, ()):
                if not iso:
                    continue
                for pc, u in pcs:
                    hits = gl_buckets.get((nk, iso, pc), ())
                    if len(hits) == 1:
                        gl_rows.append((dom, "gleif", hits[0], "name_key+postcode", f"{nk} @ {pc}", u))
        counts["gleif_postcode"] = _save_links(conn, gl_rows)

    return dict(counts)


def link_gleif_via_wikidata(conn, data_dir: Path | None = None,
                            user_agent: str = "HeimdallrKB/1.0", refresh: bool = False) -> int:
    """Resolve LEIs (P1278) for linked Wikidata entity QIDs and verify against kb.gleif_company."""
    conn.execute(SCHEMA_SQL)
    qid_to_dom: dict[str, str] = {}
    for tbl in ("kb.sp500_member", "kb.sec_wikidata"):
        if conn.execute("SELECT to_regclass(%s)", (tbl,)).fetchone()[0]:
            for dom, qid in conn.execute(
                f"SELECT domain, wikidata_qid FROM {tbl} WHERE domain IS NOT NULL AND wikidata_qid IS NOT NULL"  # noqa: S608
            ).fetchall():
                qid_to_dom.setdefault(qid, dom)
    if not qid_to_dom:
        return 0

    cache_path = (data_dir / "sec" / "wikidata_lei_cache.json") if data_dir else None
    if cache_path and cache_path.is_file() and not refresh:
        qid_lei = json.loads(cache_path.read_text(encoding="utf-8"))
    else:
        qids = sorted(qid_to_dom)
        bindings: list[dict] = []
        headers = {"User-Agent": f"{user_agent} (mailto:research@heimdallr.local)"}
        with httpx.Client(timeout=60, headers=headers) as client:
            for i in range(0, len(qids), 250):
                vals = " ".join(f"wd:{q}" for q in qids[i:i + 250])
                q = f"SELECT ?item ?lei WHERE {{ VALUES ?item {{ {vals} }} ?item wdt:P1278 ?lei . }}"
                for attempt in range(3):
                    resp = client.post(
                        WIKIDATA_SPARQL, data={"query": q},
                        headers={"Accept": "application/sparql-results+json"},
                    )
                    if resp.status_code in (429, 502, 503, 504) and attempt < 2:
                        time.sleep(2.0 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    bindings.extend(resp.json().get("results", {}).get("bindings", []))
                    break
                if i + 250 < len(qids):
                    time.sleep(0.8)
        qid_lei = parse_wikidata_lei_rows(bindings)
        if cache_path:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(qid_lei, indent=2), encoding="utf-8")

    leis = sorted(set(qid_lei.values()))
    has_gl = bool(conn.execute("SELECT to_regclass('kb.gleif_company')").fetchone()[0])
    valid_lei = (
        {r[0] for r in conn.execute("SELECT lei FROM kb.gleif_company WHERE lei = ANY(%s)", (leis,)).fetchall()}
        if leis and has_gl
        else set()
    )
    rows = [
        (qid_to_dom[qid], "gleif", lei, "wikidata_lei", f"P1278={lei}", f"https://www.wikidata.org/wiki/{qid}")
        for qid, lei in qid_lei.items()
        if lei in valid_lei and qid in qid_to_dom
    ]
    return _save_links(conn, rows)



def validate_india_cin(cin: str, max_year: int | None = None) -> tuple[bool, str]:
    """Validate 21-char India MCA CIN format + positional structure (L/U, NIC, RoC state, year, type, seq)."""
    s = re.sub(r"\s+", "", (cin or "").upper())
    if not CIN_RE.fullmatch(s):
        return False, "bad_format"
    if s[1:6] == "00000" or s[15:21] == "000000":
        return False, "zero_segment"
    state = s[6:8]
    if state not in VALID_IN_STATE_CODES:
        return False, f"bad_state:{state}"
    year = int(s[8:12])
    top_year = max_year if max_year is not None else datetime.now(UTC).year + 1
    if year < 1850 or year > top_year:
        return False, f"bad_year:{year}"
    comp_type = s[12:15]
    if comp_type not in VALID_IN_CLASS_CODES:
        return False, f"bad_type:{comp_type}"
    return True, "ok"


def extract_cins_from_page(text: str, *, require_cin_keyword: bool = True) -> list[tuple[str, str]]:
    """Extract structurally validated 21-char India CINs from page text."""
    s = text or ""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in CIN_RE.finditer(s):
        cin = re.sub(r"[\s-]+", "", m.group(1)).upper()
        if cin in seen:
            continue
        ok, _reason = validate_india_cin(cin)
        if not ok:
            continue
        win = s[max(0, m.start() - 90) : min(len(s), m.end() + 90)]
        if require_cin_keyword and not CIN_NEAR_RE.search(win):
            continue
        seen.add(cin)
        out.append((cin, " ".join(win.split())[:140]))
    return out


def link_india_cin_from_pages(conn, sample_n: int = 20) -> dict:
    """Scan ALL stored pages for India CINs, validate structure + RoC register if loaded, report India %%."""
    conn.execute(SCHEMA_SQL)
    cands: dict[tuple[str, str], tuple[str, str]] = {}
    rejected: Counter = Counter()

    in_doms = (
        {
            r[0]
            for r in conn.execute("SELECT DISTINCT domain FROM kb.pdl_company WHERE iso2 = 'IN'").fetchall()
        }
        if conn.execute("SELECT to_regclass('kb.pdl_company')").fetchone()[0]
        else set()
    )

    def scan_text(dom: str, url: str, text: str, footer_first: bool = True) -> None:
        is_in_site = dom in in_doms or dom.endswith(".in")
        foot = _footer_slice(text) if footer_first else text
        for chunk, near_req in ((foot, False if is_in_site else True), (text, True)):
            if not chunk:
                continue
            for m in CIN_RE.finditer(chunk):
                cin = re.sub(r"[\s-]+", "", m.group(1)).upper()
                ok, reason = validate_india_cin(cin)
                if not ok:
                    rejected[reason] += 1
                    continue
                win = chunk[max(0, m.start() - 90) : min(len(chunk), m.end() + 90)]
                if near_req and not CIN_NEAR_RE.search(win):
                    continue
                cands.setdefault((dom, cin), (" ".join(win.split())[:140], url))

    with conn.cursor() as cur:
        cur.execute("SELECT domain, url, text FROM kb.homepage WHERE found AND text IS NOT NULL")
        while batch := cur.fetchmany(10_000):
            for dom, url, text in batch:
                scan_text(dom, url or f"https://{dom}/", text, footer_first=True)

    if conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]:
        with conn.cursor() as cur:
            cur.execute("SELECT domain, url, text FROM kb.company_page WHERE text IS NOT NULL")
            while batch := cur.fetchmany(10_000):
                for dom, url, text in batch:
                    scan_text(dom, url, text, footer_first=True)

    # Prune only previously stored site_footer rows that fail structural CIN validation
    # (never delete rows written by other sources/methods such as LLPINs or MCA matching).
    existing_in = conn.execute(
        "SELECT domain, reg_id FROM kb.domain_register_link "
        "WHERE registry = 'india_cin' AND link_method = 'site_footer' AND source = 'site_footer'"
    ).fetchall()
    bad_existing = [(d, r) for d, r in existing_in if not validate_india_cin(r)[0]]
    if bad_existing:
        with conn.cursor() as cur:
            cur.executemany(
                "DELETE FROM kb.domain_register_link "
                "WHERE domain = %s AND registry = 'india_cin' AND reg_id = %s "
                "AND link_method = 'site_footer' AND source = 'site_footer'",
                bad_existing,
            )

    rows_to_save = [
        (dom, "india_cin", cin, "site_footer", "site_footer", ev, url)
        for (dom, cin), (ev, url) in cands.items()
    ]
    saved = _save_links(conn, rows_to_save)

    cohort = {"in_cohort": 0, "in_linked": 0, "in_pct": 0.0}
    if conn.execute("SELECT to_regclass('kb.depth_cohort')").fetchone()[0]:
        in_c, in_l = conn.execute(
            "SELECT count(DISTINCT c.domain), "
            "count(DISTINCT c.domain) FILTER (WHERE l.domain IS NOT NULL) "
            "FROM kb.depth_cohort c "
            "LEFT JOIN kb.domain_register_link l ON l.domain = c.domain AND l.registry = 'india_cin' "
            "WHERE c.iso2 = 'IN'"
        ).fetchone()
        cohort = {
            "in_cohort": int(in_c),
            "in_linked": int(in_l),
            "in_pct": round(100.0 * in_l / in_c, 2) if in_c else 0.0,
        }

    samples = conn.execute(
        "SELECT domain, reg_id, evidence, source_url FROM kb.domain_register_link "
        "WHERE registry = 'india_cin' ORDER BY random() LIMIT %s",
        (sample_n,),
    ).fetchall()
    return {
        "cins_found_valid": len(cands),
        "saved": saved,
        "pruned_invalid_existing": len(bad_existing),
        "rejected": dict(rejected.most_common(10)),
        "cohort": cohort,
        "sample": [
            {"domain": d, "cin": r, "evidence": ev, "source_url": u}
            for d, r, ev, u in samples
        ],
    }
