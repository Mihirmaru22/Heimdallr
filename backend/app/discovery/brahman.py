"""Read and write back to the Brahman knowledge base (kb schema) as database of record."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import psycopg
from sqlalchemy import select

from app.crawl.urlnorm import homepage, registered_domain
from app.discovery.providers import REGION_COUNTRIES, DiscoveryResult
from app.evidence.products import product_for
from app.extract.deterministic import NOT_CONTACT_RE
from app.kb.pdl import kb_dsn
from app.models import Evidence, ExtractedRecord, FetchedPage
from app.spec.models import ExtractionSpec

log = logging.getLogger("webdata.brahman")

BRAHMAN_CONTENT_TYPE = "application/x-brahman-kb"
PROVEN_SOURCES = {"heimdallr_proof", "dns_txt_verified"}
VERDICT_RANK = {"Confirmed": 2, "Likely": 1}
# Legacy write-back text: "Confirmed | case_study | quote (https://...)".
LEGACY_PROOF = re.compile(r"^(Confirmed|Likely) \| (.*?) \| (.*) \((\S*)\)$", re.S)
STOPWORDS = {"a", "an", "and", "the", "of", "for", "in", "on", "to", "with", "by", "company", "companies",
             "firm", "firms", "business", "businesses", "organization", "organizations", "organisation",
             "organisations", "sector", "industry", "provider", "providers", "maker", "makers",
             # How a question says "uses the product": never a word a company's own profile or industry holds.
             "use", "uses", "using", "used", "user", "users", "run", "runs", "running", "deploy", "deploys",
             "deployed", "customer", "customers"}
INDUSTRY_SYNONYMS: dict[str, tuple[str, ...]] = {
    "pharmaceutical": ("pharmaceutical", "pharma", "biopharma", "biotech", "life sciences"),
    "pharma": ("pharma", "pharmaceutical", "biopharma", "biotech"),
    "cybersecurity": ("cybersecurity", "cyber security", "information security", "infosec", "network security",
                      "endpoint security", "security software"),
    "defense": ("defense", "defence", "aerospace", "military"),
    "defence": ("defence", "defense", "aerospace", "military"),
    "automotive": ("automotive", "vehicle", "car maker", "oem"),
    "insurance": ("insurance", "insurer", "underwriting", "reinsurance"),
    "software": ("software", "saas", "enterprise software"),
    "manufacturing": ("manufacturing", "industrial", "machinery"),
    "banking": ("banking", "financial services", "fintech"),
    "healthcare": ("healthcare", "health care", "medical", "hospital"),
}
MAIN_MAILBOXES = ("info", "contact", "hello", "sales", "office", "enquiries", "inquiries", "support")


def _eval_mode() -> bool:
    """Scored benchmark runs: Brahman must not hand back earlier runs' proof, and runs must not write any."""
    from app.config import get_settings

    return bool(get_settings().brahman_eval)


def _proof_record(verdict: str, url: str, quote: str, date: str, kind: str) -> str:
    """What a heimdallr_proof row keeps: the verdict as judged and the live page that proved it."""
    return json.dumps({"verdict": verdict, "url": url, "quote": quote[:600], "date": date[:10], "type": kind})


def _parse_proof(text: str) -> dict[str, str]:
    """A heimdallr_proof row's evidence, JSON (current) or the legacy pipe text; {} when unreadable."""
    try:
        data = json.loads(text or "")
        if isinstance(data, dict):
            return {k: str(v or "") for k, v in data.items()}
    except ValueError:
        pass
    if m := LEGACY_PROOF.match((text or "").strip()):
        return {"verdict": m[1], "type": m[2], "quote": m[3], "url": m[4], "date": ""}
    return {}


def _safe_connect():
    return psycopg.connect(kb_dsn(), connect_timeout=3)


def _target_countries(spec: ExtractionSpec) -> list[str]:
    d = spec.discovery
    if d.countries:
        return [c.upper() for c in d.countries]
    if d.region and d.region in REGION_COUNTRIES:
        return list(REGION_COUNTRIES[d.region])
    return []


def _keyword_groups(spec: ExtractionSpec, industry_only: bool = False) -> list[list[str]]:
    """Expand industry & keyword phrases into disjunctive token groups (every group must match).

    The planner often copies the question's product into keywords ("uses Veeva Vault"); a company's profile or
    industry never names its software, so those words ANDed in matched no company at all (2026-12-05: 0 of
    kb.pdl_company's Indian pharma companies). Words of the technology and its aliases are left out."""
    d = spec.discovery
    raw_terms = []
    if d.industry:
        raw_terms.append(d.industry)
    if not (industry_only and d.industry):
        raw_terms.extend(d.keywords or [])
    tech_words = {t for name in [d.technology or "", *(d.technology_aliases or [])]
                  for t in re.findall(r"[a-z0-9]+", name.lower())}
    groups: list[list[str]] = []
    for phrase in raw_terms:
        low = re.sub(r"\s+", " ", (phrase or "").strip().lower())
        if not low:
            continue
        if low in INDUSTRY_SYNONYMS:
            groups.append(list(INDUSTRY_SYNONYMS[low]))
            continue
        tokens = [t for t in re.findall(r"[a-z0-9]+", low)
                  if len(t) >= 3 and t not in STOPWORDS and t not in tech_words]
        for tok in tokens:
            syns = INDUSTRY_SYNONYMS.get(tok)
            groups.append(list(syns) if syns else [tok])
    return groups


def _tech_patterns(technology: str, aliases: list[str]) -> list[str]:
    """Build exact and root terms for matching kb.company_tech.tech."""
    seen: list[str] = []

    def add(v: str) -> None:
        s = v.strip().lower()
        if s and s not in seen:
            seen.append(s)

    for raw in [technology, *aliases]:
        if not raw:
            continue
        add(raw)
        parts = [p for p in raw.strip().split() if p]
        if len(parts) >= 2 and parts[0].lower() in {"sap", "oracle", "siemens", "ptc", "veeva", "microsoft",
                                                   "salesforce", "adobe", "ibm", "workday", "servicenow"}:
            add(" ".join(parts[1:]))
            add(parts[0])
    return seen


def _extract_values(values: Any, *keys: str) -> list[str]:
    """Extract clean scalar strings from mixed JSONB string or {'email'/'phone'/'address': ..., 'method': ...} rows."""
    out: list[str] = []
    items = values if isinstance(values, list) else ([values] if isinstance(values, (str, dict)) else [])
    for item in items:
        if isinstance(item, str):
            if val := item.strip():
                out.append(val)
        elif isinstance(item, dict):
            for k in (*keys, "value", "text"):
                val = item.get(k)
                if isinstance(val, str) and val.strip():
                    out.append(val.strip())
                    break
    return out


def _pick_email(candidates: list[str]) -> str | None:
    clean = [e.strip() for e in candidates if isinstance(e, str) and "@" in e]
    good = [e for e in clean if not NOT_CONTACT_RE.search(e.split("@", 1)[0].lower())]
    pool = good or clean
    if not pool:
        return None

    def rank(e: str) -> tuple[int, int]:
        local = e.split("@", 1)[0].lower()
        idx = next((i for i, p in enumerate(MAIN_MAILBOXES) if local == p), len(MAIN_MAILBOXES))
        return (idx, len(e))

    return sorted(pool, key=rank)[0]


def _pick_first(values: Any, *keys: str) -> str | None:
    vals = _extract_values(values, *keys)
    return vals[0] if vals else None


def _build_text_filter(groups: list[list[str]], text_expr: str) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for syns in groups:
        sub = " OR ".join(f"{text_expr} ILIKE %s" for _ in syns)
        clauses.append(f"({sub})")
        params.extend(f"%{s}%" for s in syns)
    if not clauses:
        return "", []
    return "(" + " AND ".join(clauses) + ")", params


def _proof_rank_sql() -> str:
    return (
        "CASE ct.source "
        "WHEN 'heimdallr_proof' THEN 0 "
        "WHEN 'dns_txt_verified' THEN 1 "
        "WHEN 'job_ad' THEN 2 "
        "WHEN 'job_posting' THEN 2 "
        "WHEN 'webappanalyzer' THEN 3 "
        "WHEN 'website_fingerprint' THEN 3 "
        "ELSE 4 END"
    )


def _query_brahman_sync(spec: ExtractionSpec) -> tuple[list[DiscoveryResult], list[str]]:
    notes: list[str] = []
    d = spec.discovery
    countries = _target_countries(spec)
    groups = _keyword_groups(spec)
    tech = (d.technology or "").strip()
    parent = (d.parent_company or "").strip()

    if not any([countries, groups, tech, parent]):
        return [], notes

    try:
        conn = _safe_connect()
    except Exception as exc:
        log.info("brahman KB unavailable during discovery: %s", exc)
        return [], [f"brahman: knowledge base unavailable ({type(exc).__name__})"]

    try:
        with conn:
            cols = {
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'kb' AND table_name = 'company_profile'"
                ).fetchall()
            }
            if not cols:
                return [], ["brahman: kb.company_profile is not built yet"]

            text_parts = [
                f"coalesce(cp.{c}, '')"
                for c in ("company_name", "micro_sector", "sector", "niche", "offering",
                          "description", "offers", "serves", "sic_description")
                if c in cols
            ]
            text_expr = f"concat_ws(' ', {', '.join(text_parts)})" if text_parts else "coalesce(cp.company_name, '')"

            select_cols = [
                "cp.domain",
                "cp.company_name",
                "cp.iso2",
                "cp.country",
                "cp.city",
                "cp.state",
                "cp.founded",
                "cp.homepage_url",
                "cp.micro_sector",
                "cp.offering",
                "cp.clean_email_count",
                "cp.company_phone_count",
                "cp.branch_phone_count",
                "cp.annual_revenue",
                "cp.usaspending_obligated",
                "cp.open_jobs",
                "cp.real_page",
            ]
            for opt in ("sector", "niche", "offers", "description", "audience", "pricing",
                        "parent_name", "ultimate_parent_name"):
                select_cols.append(f"cp.{opt}" if opt in cols else f"NULL::text AS {opt}")

            where = ["cp.homepage_found = true"]
            params: list[Any] = []

            if countries:
                where.append("cp.iso2 = ANY(%s)")
                params.append(countries)

            if parent:
                where.append(
                    "(coalesce(cp.parent_name, '') ILIKE %s OR coalesce(cp.ultimate_parent_name, '') ILIKE %s "
                    "OR coalesce(cp.company_name, '') ILIKE %s)"
                )
                params.extend([f"%{parent}%", f"%{parent}%", f"%{parent}%"])

            limit = min(max(d.max_results, 1), 1000)

            if tech:
                patterns = _tech_patterns(tech, d.technology_aliases or [])
                product = product_for(tech, d.technology_aliases or [])
                text_clause, text_params = _build_text_filter(groups, text_expr)
                order_industry = ""
                order_params: list[Any] = []
                eval_mode = _eval_mode()
                if eval_mode:
                    notes.append("brahman: eval mode, earlier runs' proof (heimdallr_proof) left out")
                if text_clause:
                    # Prefer industry-matched companies, while also surfacing verified proofs cleanly.
                    proof_or = "" if eval_mode else " OR mt.tech_source = 'heimdallr_proof'"
                    where.append(f"({text_clause}{proof_or})")
                    params.extend(text_params)
                    order_industry = f"({text_clause})::int DESC, "
                    order_params.extend(text_params)

                skip_proof = " AND ct.source <> 'heimdallr_proof'" if eval_mode else ""
                sql = f"""
                    WITH matched_tech AS (
                        SELECT DISTINCT ON (ct.domain)
                               ct.domain, ct.tech, ct.source AS tech_source, ct.evidence AS tech_evidence,
                               ct.detected_at::text AS detected_at,
                               {_proof_rank_sql()} AS proof_rank
                        FROM kb.company_tech ct
                        WHERE (lower(ct.tech) = ANY(%s) OR ct.tech ILIKE %s){skip_proof}
                        ORDER BY ct.domain, proof_rank ASC, ct.detected_at DESC NULLS LAST
                    )
                    SELECT {', '.join(select_cols)},
                           mt.tech, mt.tech_source, mt.tech_evidence, mt.detected_at, mt.proof_rank
                    FROM kb.company_profile cp
                    JOIN matched_tech mt ON mt.domain = cp.domain
                    WHERE {' AND '.join(where)}
                    ORDER BY {order_industry}mt.proof_rank ASC,
                             (cp.real_page IS TRUE) DESC,
                             (coalesce(cp.annual_revenue, 0) > 0 OR coalesce(cp.usaspending_obligated, 0) > 0) DESC,
                             ((cp.clean_email_count > 0)::int
                              + ((cp.company_phone_count + cp.branch_phone_count) > 0)::int) DESC,
                             coalesce(cp.usaspending_obligated, 0) DESC,
                             coalesce(cp.annual_revenue, 0) DESC,
                             cp.open_jobs DESC,
                             (cp.clean_email_count + cp.company_phone_count + cp.branch_phone_count) DESC
                    LIMIT %s
                """  # noqa: S608 - column whitelist & parameterized values
                full_params = [patterns, f"%{tech}%", *params, *order_params, limit]
                rows = conn.execute(sql, full_params).fetchall()
                col_names = [*[c.split(" AS ")[-1].split(".")[-1] for c in select_cols],
                             "tech", "tech_source", "tech_evidence", "detected_at", "proof_rank"]
            else:
                text_clause, text_params = _build_text_filter(groups, text_expr)
                if text_clause:
                    where.append(text_clause)
                    params.extend(text_params)
                product = None
                sql = f"""
                    SELECT {', '.join(select_cols)},
                           NULL::text AS tech, NULL::text AS tech_source, NULL::text AS tech_evidence,
                           NULL::text AS detected_at, 9::int AS proof_rank
                    FROM kb.company_profile cp
                    WHERE {' AND '.join(where)}
                    ORDER BY (cp.real_page IS TRUE) DESC,
                             (coalesce(cp.annual_revenue, 0) > 0 OR coalesce(cp.usaspending_obligated, 0) > 0) DESC,
                             ((cp.clean_email_count > 0)::int
                              + ((cp.company_phone_count + cp.branch_phone_count) > 0)::int) DESC,
                             coalesce(cp.usaspending_obligated, 0) DESC,
                             coalesce(cp.annual_revenue, 0) DESC,
                             cp.open_jobs DESC,
                             (cp.clean_email_count + cp.company_phone_count + cp.branch_phone_count) DESC
                    LIMIT %s
                """  # noqa: S608 - column whitelist & parameterized values
                rows = conn.execute(sql, [*params, limit]).fetchall()
                col_names = [*[c.split(" AS ")[-1].split(".")[-1] for c in select_cols],
                             "tech", "tech_source", "tech_evidence", "detected_at", "proof_rank"]

            records = [dict(zip(col_names, r, strict=True)) for r in rows]
            if not records:
                return [], notes

            domains = [r["domain"] for r in records]
            contacts = _fetch_contacts_sync(conn, domains)
    except Exception as exc:
        log.warning("brahman KB query failed: %s", exc)
        return [], [f"brahman: query failed ({type(exc).__name__})"]
    finally:
        conn.close()

    results: list[DiscoveryResult] = []
    for rec in records:
        dom = rec["domain"]
        url = homepage(rec.get("homepage_url") or f"https://{dom}/") or f"https://{dom}/"
        c = contacts.get(dom, {})
        hint: dict[str, Any] = {
            "_source": f"brahman://kb.company_profile/{dom}",
        }
        if rec.get("company_name"):
            hint["company_name"] = rec["company_name"]
        hint["website_url"] = url
        if rec.get("iso2"):
            hint["country"] = rec["iso2"]
        elif rec.get("country"):
            hint["country"] = rec["country"]
        if rec.get("founded"):
            hint["founded_year"] = str(rec["founded"])
        industry_val = rec.get("micro_sector") or rec.get("sector") or rec.get("niche")
        if industry_val:
            hint["industry"] = industry_val
        desc_val = rec.get("description") or rec.get("offering") or rec.get("offers")
        if desc_val:
            hint["description"] = desc_val
        hq_parts = [p for p in (rec.get("city"), rec.get("state"), rec.get("country") or rec.get("iso2")) if p]
        if hq_parts:
            hint["headquarters"] = ", ".join(hq_parts)
        if c.get("address"):
            hint["address"] = c["address"]
        elif hq_parts:
            hint["address"] = ", ".join(hq_parts)
        if c.get("email"):
            hint["contact_email"] = c["email"]
        if c.get("phone"):
            hint["phone"] = c["phone"]
        if rec.get("pricing"):
            hint["pricing"] = rec["pricing"]

        if tech and rec.get("tech"):
            tsrc = rec.get("tech_source") or ""
            tev = rec.get("tech_evidence") or ""
            exact_product = product is not None and (product.mentioned_in(rec["tech"]) or product.mentioned_in(tev))
            proof = _parse_proof(tev) if tsrc == "heimdallr_proof" else {}
            if tsrc == "heimdallr_proof" and proof.get("verdict") == "Confirmed" and proof.get("url"):
                # Served exactly as an earlier run judged it, citing the live page that proved it.
                hint["uses_technology"] = "Confirmed"
                hint["evidence"] = proof.get("quote") or f"{rec['tech']} (earlier Heimdallr run)"
                hint["evidence_url"] = proof["url"]
                hint["evidence_date"] = proof.get("date") or (rec.get("detected_at") or "")[:10] or None
                hint["evidence_type"] = f"{proof.get('type') or 'proof'} (via Brahman)"
                hint["_strength"] = 0.88
                hint["_brahman_proof"] = True
            elif tsrc == "dns_txt_verified" and exact_product:
                hint["uses_technology"] = "Confirmed"
                hint["evidence"] = tev or f"Brahman KB ({tsrc}): {rec['tech']}"
                hint["evidence_url"] = f"brahman://kb.company_profile/{dom}"
                hint["evidence_date"] = (rec.get("detected_at") or "")[:10] or None
                hint["evidence_type"] = f"brahman ({tsrc})"
                hint["_strength"] = 0.85
                hint["_brahman_proof"] = True
            else:
                hint["_brahman_tech_hint"] = f"{tsrc}:{rec['tech']}"

        results.append(DiscoveryResult(url=url, method="brahman", hint=hint,
                                       referrer=f"brahman://kb.company_profile/{dom}"))

    notes.append(f"brahman: {len(results)} company match(es) from kb.company_profile")
    return results, notes


def _fetch_contacts_sync(conn, domains: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {d: {} for d in domains}

    try:
        pages = conn.execute(
            """
            SELECT domain, kind, emails, phones, addresses
            FROM kb.company_page
            WHERE domain = ANY(%s)
            ORDER BY (kind IN ('contact', 'about')) DESC, fetched_at DESC NULLS LAST
            """,
            (domains,),
        ).fetchall()
    except Exception:
        pages = []

    emails_by_dom: dict[str, list[str]] = {}
    for dom, _kind, emails, phones, addresses in pages:
        slot = out.setdefault(dom, {})
        emails_by_dom.setdefault(dom, []).extend(_extract_values(emails, "email"))
        if "phone" not in slot and (ph := _pick_first(phones, "phone", "number")):
            slot["phone"] = ph
        if "address" not in slot and (addr := _pick_first(addresses, "address", "full_address")):
            slot["address"] = addr

    try:
        homes = conn.execute(
            """
            SELECT domain, emails, phones, addresses
            FROM kb.homepage
            WHERE domain = ANY(%s) AND found = true
            """,
            (domains,),
        ).fetchall()
    except Exception:
        homes = []

    for dom, emails, phones, addresses in homes:
        slot = out.setdefault(dom, {})
        emails_by_dom.setdefault(dom, []).extend(_extract_values(emails, "email"))
        if "phone" not in slot and (ph := _pick_first(phones, "phone", "number")):
            slot["phone"] = ph
        if "address" not in slot and (addr := _pick_first(addresses, "address", "full_address")):
            slot["address"] = addr

    try:
        branches = conn.execute(
            """
            SELECT domain, full_address, phone, email
            FROM kb.company_branch
            WHERE domain = ANY(%s)
            ORDER BY (phone IS NOT NULL AND full_address IS NOT NULL) DESC, collected_at DESC NULLS LAST
            """,
            (domains,),
        ).fetchall()
    except Exception:
        branches = []

    for dom, full_addr, phone, email in branches:
        slot = out.setdefault(dom, {})
        if email:
            emails_by_dom.setdefault(dom, []).append(str(email))
        if "phone" not in slot and phone:
            slot["phone"] = str(phone).strip()
        if "address" not in slot and full_addr:
            slot["address"] = str(full_addr).strip()

    for dom, cands in emails_by_dom.items():
        if chosen := _pick_email(cands):
            out.setdefault(dom, {})["email"] = chosen
    return out


class BrahmanProvider:
    """First-stop company & tech lookup against Brahman (kb.company_profile + kb.company_tech)."""

    name = "brahman"
    open_ended = False

    def __init__(self) -> None:
        self.notes: list[str] = []
        self.evidence: list[dict[str, Any]] = []
        self.facts: list[dict[str, Any]] = []

    async def discover(self, spec: ExtractionSpec) -> list[DiscoveryResult]:
        results, notes = await asyncio.to_thread(_query_brahman_sync, spec)
        self.notes.extend(notes)
        return results


def write_back_job_findings(db, job_id, spec: ExtractionSpec) -> dict[str, int]:
    """Write newly verified tech proofs (source='heimdallr_proof') and live crawled pages back to Brahman KB.

    Fails open when KB tables are unavailable (e.g. unit test SQLite/partial schemas).
    """
    stats = {"tech_written": 0, "pages_written": 0, "homepages_written": 0}
    ev_rows = db.execute(
        select(Evidence).where(Evidence.job_id == job_id, Evidence.kept.is_(True))
    ).scalars().all()
    live_pages = db.execute(
        select(FetchedPage).where(
            FetchedPage.job_id == job_id,
            FetchedPage.content_type != BRAHMAN_CONTENT_TYPE,
            FetchedPage.http_status < 400,
        )
    ).scalars().all()
    records = db.execute(
        select(ExtractedRecord).where(ExtractedRecord.job_id == job_id, ExtractedRecord.excluded.is_(False))
    ).scalars().all()

    tech_items: list[tuple[str, str, str, str, str]] = []
    tech_name = (spec.discovery.technology or "").strip()
    for e in ev_rows:
        if e.verdict not in ("Confirmed", "Likely"):
            continue
        dom = registered_domain(e.website or "") if e.website else ""
        if not dom:
            continue
        t = (e.product or tech_name).strip()
        if not t:
            continue
        if not e.url or e.url.startswith("brahman://"):
            continue  # only proof read on a live page goes back
        tech_items.append((dom, t, "heimdallr_verified", e.verdict,
                           _proof_record(e.verdict, e.url, e.quote or "", e.evidence_date or "",
                                         e.source_type or "proof")))

    # Also capture kept proof records whose proof came from live pages when Evidence row lacked website
    if tech_name:
        for r in records:
            if r.data.get("uses_technology") not in ("Confirmed", "Likely"):
                continue
            dom = registered_domain(str(r.data.get("website_url") or "")) if r.data.get("website_url") else ""
            if not dom:
                continue
            ev_url = str(r.data.get("evidence_url") or "")
            if not ev_url or ev_url.startswith("brahman://"):
                continue
            verdict = str(r.data["uses_technology"])
            tech_items.append((dom, tech_name, "heimdallr_verified", verdict,
                               _proof_record(verdict, ev_url, str(r.data.get("evidence") or ""),
                                             str(r.data.get("evidence_date") or ""),
                                             str(r.data.get("evidence_type") or "live"))))

    # Live-crawled contact / info pages & homepages
    page_rows: list[tuple[str, str, str, str, str, str, str, str]] = []
    home_rows: list[tuple[str, str, str, str, str, str]] = []
    for p in live_pages:
        dom = registered_domain(p.final_url)
        if not dom:
            continue
        cands = p.candidates or {}
        emails = sorted({
            str(c["value"]).strip()
            for name, items in cands.items()
            if "email" in name
            for c in items
            if c.get("method") != "brahman" and c.get("value")
        })
        phones = sorted({
            str(c["value"]).strip()
            for name, items in cands.items()
            if "phone" in name
            for c in items
            if c.get("method") != "brahman" and c.get("value")
        })
        addresses = sorted({
            str(c["value"]).strip()
            for name, items in cands.items()
            if name in ("address", "headquarters")
            for c in items
            if c.get("method") != "brahman" and c.get("value")
        })
        if emails or phones or addresses:
            path = urlsplit(p.final_url).path.lower()
            kind = "contact" if "contact" in path else ("about" if "about" in path else "heimdallr_crawl")
            em_json = json.dumps([{"email": e, "method": "heimdallr_live"} for e in emails[:10]])
            addr_json = json.dumps([{"address": a, "method": "heimdallr_live"} for a in addresses[:5]])
            ph_json = json.dumps([{"phone": ph, "method": "heimdallr_live"} for ph in phones[:5]])
            page_rows.append((
                dom, kind, p.final_url, p.title or "", (p.text_excerpt or "")[:2000],
                em_json, addr_json, ph_json,
            ))
            if path in ("", "/"):
                home_rows.append((
                    dom, p.final_url, p.title or "", (p.text_excerpt or "")[:2000],
                    em_json, ph_json,
                ))

    if not tech_items and not page_rows and not home_rows:
        return stats

    try:
        conn = _safe_connect()
    except Exception as exc:
        log.info("brahman KB unavailable for write-back: %s", exc)
        return stats

    try:
        with conn:
            has_tech = conn.execute("SELECT to_regclass('kb.company_tech')").fetchone()[0]
            if tech_items and has_tech:
                # One row per company and product: the strongest verdict wins (Confirmed over Likely).
                deduped: dict[tuple[str, str, str], tuple[str, str]] = {}
                best: dict[tuple[str, str, str], int] = {}
                for dom, t, cat, verdict, ev in tech_items:
                    k = (dom, t, "heimdallr_proof")
                    if VERDICT_RANK.get(verdict, 0) > best.get(k, -1):
                        best[k], deduped[k] = VERDICT_RANK.get(verdict, 0), (cat, ev)
                for (dom, t, src), (cat, ev) in deduped.items():
                    conn.execute(
                        """
                        INSERT INTO kb.company_tech (domain, tech, category, source, evidence, detected_at)
                        VALUES (%s, %s, %s, %s, %s, now())
                        ON CONFLICT (domain, tech, source) DO UPDATE
                        SET evidence = EXCLUDED.evidence, detected_at = now()
                        """,
                        (dom, t, cat, src, ev),
                    )
                    stats["tech_written"] += 1

            has_page = conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]
            if page_rows and has_page:
                for dom, kind, url, title, text, emails_j, addrs_j, phones_j in page_rows:
                    res = conn.execute(
                        """
                        INSERT INTO kb.company_page
                            (domain, kind, url, title, text, emails, addresses, phones, fetched_at)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, now())
                        ON CONFLICT (domain, url) DO NOTHING
                        """,
                        (dom, kind, url, title, text, emails_j, addrs_j, phones_j),
                    )
                    stats["pages_written"] += res.rowcount or 0

            has_home = conn.execute("SELECT to_regclass('kb.homepage')").fetchone()[0]
            if home_rows and has_home:
                for dom, url, title, text, emails_j, phones_j in home_rows:
                    res = conn.execute(
                        """
                        INSERT INTO kb.homepage
                            (domain, found, crawl, url, fetched_at, title, text, emails, phones, collected_at)
                        VALUES (%s, true, 'heimdallr_live', %s, now()::text, %s, %s, %s::jsonb, %s::jsonb, now())
                        ON CONFLICT (domain) DO NOTHING
                        """,
                        (dom, url, title, text, emails_j, phones_j),
                    )
                    stats["homepages_written"] += res.rowcount or 0
    except Exception as exc:
        log.warning("brahman KB write-back failed: %s", exc)
    finally:
        conn.close()
    return stats
