"""Ask about each company Brahman already knows, one search per company: "<company>" "<product>".

Product-name searches return the pages search engines rank highest, not the companies a question asks about, so
recall was set by which companies search happened to surface. Searching each known company by name with the product
found a page naming both for 22 of 22 expected users that product searches never surfaced (2026-10-30). Brahman
supplies the candidates (the question's countries and industry, biggest first, with their websites); searches go to
the free uncapped engines (LOOKUP); pages are read and judged exactly like case studies.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.config import get_settings
from app.crawl.urlnorm import homepage, normalize_url, registered_domain
from app.discovery.case_studies import CaseStudiesProvider
from app.discovery.providers import NOT_COMPANY_SITES, DiscoveryError, DiscoveryResult
from app.discovery.websites import name_words, names_company
from app.evidence.products import Product, product_for
from app.search import LOOKUP, SearchError, SearchHub, search_configured
from app.services.companies import name_key, public_body_suffix
from app.spec.models import ExtractionSpec

log = logging.getLogger("webdata.company_search")

# Companies asked about per job, biggest first. PDL's top band ("10001+") alone held 40+ Indian pharma companies,
# so 40 cut the band off alphabetically (Zydus was 40th, 2026-12-04). One free search each; only pages whose title
# or snippet names the company and the product are read, so most candidates cost no model call.
CANDIDATES = 80
HITS_PER_COMPANY = 2  # pages read per company at most: those whose title or snippet names it and the product


# PDL's size band ("1001-5000", "10001+") as its lower bound, for ranking the biggest companies first.
STAFF_FLOOR = "coalesce(nullif(regexp_replace(split_part(pc.size, '-', 1), '[^0-9]', '', 'g'), '')::int, 0)"


def pdl_candidates(spec: ExtractionSpec, limit: int) -> list[DiscoveryResult]:
    """The biggest companies of the question's countries whose PDL industry matches its industry.

    Brahman's own labels miss the biggest names: Sun Pharma, Cipla, Lupin and Zydus have no sector or micro-sector
    (their homepages refuse crawlers), and with no revenue for Indian companies the profile ranking fell back to
    near-alphabetical order, so the top 40 "pharma" companies were hospitals, colleges and small firms (2026-12-04).
    PDL's industry ("pharmaceuticals", "biotechnology") and staff band are filled for nearly every company."""
    from app.discovery.brahman import _keyword_groups, _safe_connect, _target_countries

    # PDL's industry field names only an industry, so the question's other keywords never match it.
    countries, groups = _target_countries(spec), _keyword_groups(spec, industry_only=True)
    if not countries or not groups:
        return []
    clause = " AND ".join("(" + " OR ".join("pc.industry ILIKE %s" for _ in g) + ")" for g in groups)
    params: list[Any] = [countries, *[f"%{w}%" for g in groups for w in g], limit]
    sql = f"""
        WITH p AS (
            SELECT DISTINCT ON (pc.domain) pc.domain, pc.name, pc.iso2, {STAFF_FLOOR} AS staff_floor
            FROM kb.pdl_company pc
            WHERE pc.iso2 = ANY(%s) AND pc.domain IS NOT NULL AND coalesce(pc.domain_rows, 1) <= 20 AND ({clause})
            ORDER BY pc.domain, staff_floor DESC
        )
        SELECT p.domain, coalesce(cp.company_name, p.name), p.iso2, cp.homepage_url
        FROM p LEFT JOIN kb.company_profile cp ON cp.domain = p.domain
        ORDER BY p.staff_floor DESC, p.domain
        LIMIT %s
    """  # noqa: S608 - only placeholders are interpolated
    try:
        conn = _safe_connect()
    except Exception as exc:  # noqa: BLE001 - no knowledge base: the live sources still run
        log.info("company_search: knowledge base unavailable (%s)", exc)
        return []
    try:
        with conn:
            rows = conn.execute(sql, params).fetchall()
    except Exception as exc:  # noqa: BLE001 - a table missing on this install
        log.warning("company_search: PDL candidate query failed (%s)", exc)
        return []
    finally:
        conn.close()
    out = []
    for domain, name, iso2, home in rows:
        if public_body_suffix(f"https://{domain}/"):
            continue  # a government body, not a company
        url = homepage(home or f"https://{domain}/") or f"https://{domain}/"
        ref = f"brahman://kb.pdl_company/{domain}"
        out.append(DiscoveryResult(url, "brahman", {"company_name": name, "website_url": url, "country": iso2,
                                                    "_source": ref}, referrer=ref))
    return out


def brahman_candidates(spec: ExtractionSpec, limit: int) -> list[DiscoveryResult]:
    """Companies to ask about: the biggest by PDL industry and size, topped up from Brahman's own labels."""
    from app.discovery.brahman import _query_brahman_sync

    out = pdl_candidates(spec, limit)
    if len(out) < limit:
        d = spec.discovery.model_copy(update={"technology": None, "technology_aliases": [], "max_results": limit})
        have = {registered_domain(r.url) for r in out}
        extra, _notes = _query_brahman_sync(spec.model_copy(update={"discovery": d}))
        out += [r for r in extra if registered_domain(r.url) not in have][:limit - len(out)]
    return out


def names_both(text: str, company: str, product: Product) -> bool:
    return names_company(text, company) and product.mentioned_in(text)


class CompanySearchProvider(CaseStudiesProvider):
    name = "company_search"
    what = "searches naming each known company with the product"
    # Its candidates are fixed (Brahman's list), so it reads before the open-ended searches and takes its share.
    open_ended = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.asked: dict[str, DiscoveryResult] = {}  # name key -> the Brahman entry asked about
        self.page_for: dict[str, DiscoveryResult] = {}  # page -> the Brahman entry whose search found it

    def dried_up(self, read: int, finds: list[int]) -> bool:
        return False  # every page is about a company asked for: a run of misses says nothing about the rest

    def candidate_for(self, company: str, url: str = "") -> DiscoveryResult | None:
        key = name_key(company)
        if not key:
            return None
        if key in self.asked:
            return self.asked[key]
        for entry in self.asked.values():
            asked = str(entry.hint.get("company_name") or "")
            if names_company(company, asked) or names_company(asked, company):
                return entry
        # The page was found by searching for one company, and the page's name for it starts with the same word
        # ("Sun Pharma Industries" on a page found for "Sun Pharmaceutical Industries").
        entry = self.page_for.get(url)
        if entry is not None:
            mine, asked_words = name_words(company), name_words(str(entry.hint.get("company_name") or ""))
            if mine and asked_words and mine[0] == asked_words[0]:
                return entry
        return None

    async def discover(self, spec: ExtractionSpec) -> list[DiscoveryResult]:
        d = spec.discovery
        if not d.technology:
            raise DiscoveryError(f"{self.what} are made for a technology")
        if not (d.industry or d.keywords):
            raise DiscoveryError("needs an industry to choose which known companies to ask about")
        if not search_configured(self.searxng_url):
            raise DiscoveryError(f"{self.what} need web search; none is configured, skipped")
        if self.fetch_page is None:
            raise DiscoveryError(f"{self.what} are read by the crawler; skipped outside a crawl")
        product = product_for(d.technology, d.technology_aliases)
        self.countries = list(d.countries)
        candidates = await asyncio.to_thread(brahman_candidates, spec, CANDIDATES)
        if not candidates:
            raise DiscoveryError("Brahman has no companies for this industry and place")
        client = self.client or httpx.AsyncClient(timeout=30, headers={"User-Agent": get_settings().user_agent})
        users: dict[str, dict[str, Any]] = {}
        results: list[DiscoveryResult] = []
        try:
            hub = self.hub = self.hub or SearchHub.from_settings(client, self.searxng_url)
            label = ([n for n in product.names if len(n) > 4] or product.names)[0]
            pending: list[str] = []
            for entry in candidates:
                company = str(entry.hint.get("company_name") or "")
                if not company:
                    continue
                self.asked[name_key(company)] = entry
                if country := entry.hint.get("country"):
                    # Brahman's register-checked country: _could_deliver needs no registry lookup for it.
                    self.facts.append({"site": registered_domain(entry.url) or "", "company": company,
                                       "kind": "country", "value": country, "by": "registry: brahman",
                                       "detail": "Brahman says so", "source_url": entry.referrer or "",
                                       "quote": ""})
                try:
                    hits = await hub.search(f'"{company}" "{label}"', kind=LOOKUP)
                except SearchError:
                    continue
                taken = 0
                for hit in hits:
                    url = normalize_url(hit.url)
                    site = registered_domain(url) if url else ""
                    if not url or not site or site in NOT_COMPANY_SITES or url in pending:
                        continue
                    if not names_both(f"{hit.title or ''} {hit.snippet or ''} {url}", company, product):
                        continue
                    pending.append(url)
                    self.page_for[url] = entry
                    self.meta.setdefault(url, (hit.title or "", hit.snippet or ""))
                    self.order.setdefault(url, len(self.order))
                    taken += 1
                    if taken >= HITS_PER_COMPANY:
                        break
            self._say("search", f"Asked about {len(self.asked)} known compan(ies) by name with {product.name}: "
                                f"{len(pending)} page(s) name both")
            self.notes.append(f"{self.name}: {len(self.asked)} Brahman compan(ies) searched; {len(pending)} page(s) "
                              "named the company and the product")
            stop = await self._read_loop(client, product, d, pending, users)
            self.notes.append(f"{self.name}: {self.read} page(s) read; stopped: {stop}")
            seen: set[str] = set()
            for ev in sorted(users.values(), key=lambda e: -e["strength"]):
                entry = self.candidate_for(ev["company"], ev["url"])
                if entry is None or self._elsewhere(ev["company"]):
                    continue  # a company the page named that was not asked about: case studies may deliver it
                domain = registered_domain(entry.url) or ""
                if not domain or domain in seen:
                    continue
                seen.add(domain)
                ev["website"] = entry.url
                hint = {**{k: v for k, v in entry.hint.items() if not k.startswith("_")},
                        "company_name": ev["company"], "website_url": entry.url,
                        "uses_technology": ev["verdict"], "evidence": ev["quote"], "evidence_url": ev["url"],
                        "evidence_date": ev["evidence_date"], "evidence_type": ev["source_type"],
                        "_source": ev["url"], "_strength": ev["strength"]}
                results.append(DiscoveryResult(entry.url, self.name, {k: v for k, v in hint.items() if v},
                                               referrer=ev["url"]))
        finally:
            await self.judge.aclose()
            if self.client is None:
                await client.aclose()
        if not results:
            raise DiscoveryError(f"none of the {len(self.asked)} known companies asked about showed use of "
                                 f"{product.name}")
        return results
