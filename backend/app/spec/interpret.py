"""Rule-based request interpretation: turns a plain-English request into a draft spec, no LLM.

It recognises common field names ("email", "headquarters", "pricing"...), URLs and domains,
a target count ("up to 500"), an industry phrase and countries or regions. Anything it cannot
map becomes a plain string field the user can configure. The person always reviews the result.
"""

from __future__ import annotations

import re

from app.spec.models import (
    CrawlSettings,
    DiscoverySettings,
    ExtractionSpec,
    FieldSpec,
    FieldType,
    Semantic,
)

CONTACT = ("contact info", "contact details", "contact information")  # = an email and a phone number
# phrase -> (field name, type, semantic)
FIELD_CATALOG: list[tuple[tuple[str, ...], str, FieldType, Semantic]] = [
    (("company name", "organization name", "organisation name", "business name", "name of the company"),
     "company_name", FieldType.string, Semantic.company_name),
    (("website", "official site", "homepage", "web site", "website url"), "website_url", FieldType.url,
     Semantic.website_url),
    (("contact email", "email", "e-mail", *CONTACT), "contact_email", FieldType.email, Semantic.contact_email),
    (("phone", "telephone", "phone number", *CONTACT), "phone", FieldType.phone, Semantic.phone),
    (("headquarters", "hq", "head office", "headquartered"), "headquarters", FieldType.string, Semantic.headquarters),
    (("address", "postal address", "location"), "address", FieldType.string, Semantic.address),
    (("country",), "country", FieldType.string, Semantic.country),
    (("description", "summary", "about"), "description", FieldType.text, Semantic.description),
    (("pricing", "price", "prices", "plans"), "pricing", FieldType.string, Semantic.pricing),
    (("product categories", "products", "product category", "services", "offerings"),
     "product_categories", FieldType.list, Semantic.product_categories),
    (("industry", "sector"), "industry", FieldType.string, Semantic.industry),
    (("founded", "year founded", "founding year"), "founded_year", FieldType.integer, Semantic.founded_year),
    (("social", "linkedin", "twitter", "social media"), "social_links", FieldType.list, Semantic.social_links),
    (("title", "page title"), "page_title", FieldType.string, Semantic.page_title),
    (("source url", "source urls", "sources", "source"), "source_url", FieldType.url, Semantic.source_url),
]

ENTITY_WORDS = {
    "compan": "company", "business": "company", "startup": "company", "vendor": "company",
    "firm": "company", "organi": "company", "product": "product", "store": "store", "shop": "store",
    "school": "school", "universit": "university", "hospital": "hospital", "restaurant": "restaurant",
}

REGIONS = {
    "europe": "europe", "european": "europe", "eu": "europe", "north america": "north_america",
    "asia": "asia", "africa": "africa", "south america": "south_america", "latin america": "south_america",
    "oceania": "oceania",
}

COUNTRIES = {
    "united kingdom": "GB", "uk": "GB", "britain": "GB", "germany": "DE", "france": "FR", "spain": "ES",
    "italy": "IT", "netherlands": "NL", "belgium": "BE", "sweden": "SE", "norway": "NO", "denmark": "DK",
    "finland": "FI", "poland": "PL", "ireland": "IE", "switzerland": "CH", "austria": "AT", "portugal": "PT",
    "estonia": "EE", "israel": "IL", "united states": "US", "usa": "US", "canada": "CA", "india": "IN",
    "japan": "JP", "australia": "AU", "singapore": "SG", "brazil": "BR",
}

US_RE = re.compile(r"\b(?:in|from|across|based in|headquartered in)\s+(?:the\s+)?(?:us|u\.s\.?(?:a\.?)?)(?![a-z])")
URL_RE = re.compile(r"https?://[^\s,;'\")<>]+", re.I)
DOMAIN_RE = re.compile(r"(?<![@\w.-])((?:[a-z0-9-]+\.)+[a-z]{2,24})(?![\w-])", re.I)
COUNT_RE = re.compile(r"\b(?:up to|at most|max(?:imum)?|top|find|list)\s+(\d{1,5})\b", re.I)
INDUSTRY_RE = re.compile(r"\b(?:find|list|collect|get)\s+(?:up to\s+\d+\s+|\d+\s+)?([a-z][a-z \-]{1,40}?)\s+"
                         r"(?:companies|company|firms|vendors|startups|businesses)", re.I)
# "pharmaceutical companies in India that use ...": the same phrase when the question opens with it.
LEADING_INDUSTRY_RE = re.compile(r"^\s*(?:the\s+|all\s+)?([a-z][a-z \-]{1,40}?)\s+"
                                 r"(?:companies|firms|vendors|startups|businesses)\b", re.I)
# What the rows must use, read from the question's grammar ("companies that use X", "firms using X",
# "customers of X"), never from a list of products. It ends where the question moves on: a comma, "with",
# "in <place>", "and their...".
TECHNOLOGY_RE = re.compile(
    r"\b(?:(?:that|which|who)\s+(?:are\s+|is\s+)?(?:currently\s+)?"
    r"(?:use|uses|using|run|runs|running|rely on|relies on|deploy|deploys|deployed|implemented|adopted|"
    r"have implemented|have adopted)|using|running on|users of|customers of)\s+"
    r"(?:the\s+)?(?P<tech>[A-Za-z0-9][\w./&+'’-]*(?:\s+[\w./&+'’-]+){0,5}?)"
    r"(?=\s*(?:[,;:()]|\bwith\b|\bin\b|\bacross\b|\bfrom\b|\bbased\b|\band\s+(?:their|its|the)\b|\bfor\b|$))",
    re.I)
NOT_A_PRODUCT = {"it", "them", "this", "that", "these", "software", "technology", "technologies", "tools"}


FILLER = {"out", "the", "all", "of", "some", "me", "a", "an", "any", "list", "find", "get", "collect"}


def industry_phrase(raw: str) -> tuple[str | None, str | None]:
    """(industry, country) from the words before "companies": "list out the companies" names no industry, and
    "US companies" names a country, not an industry."""
    words = raw.strip().split()
    while words and words[0].lower() in FILLER:
        words = words[1:]
    phrase = " ".join(words)
    if not phrase:
        return None, None
    low = phrase.lower()
    if low in COUNTRIES:
        return None, COUNTRIES[low]
    if re.fullmatch(r"u\.?s\.?(?:a\.?)?", low):
        return None, "US"
    return phrase, None


def technology_in(request: str) -> str | None:
    """The product a question asks about ("companies in the US that use PTC Windchill" -> "PTC Windchill")."""
    m = TECHNOLOGY_RE.search(request)
    if not m:
        return None
    tech = m.group("tech").strip(" .'\"’")
    if not tech or tech.lower() in NOT_A_PRODUCT or len(tech) > 60:
        return None
    return tech


def is_tech_niche(industry: str | None) -> bool:
    from app.discovery.sec_edgar import TECH_NICHES

    words = re.findall(r"[a-z]+", (industry or "").lower())
    return (industry or "").lower().strip() in TECH_NICHES or any(w in TECH_NICHES for w in words)


def _has(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", text) is not None


def interpret(request: str, start_urls: list[str] | None = None) -> ExtractionSpec:
    text = request.lower()
    fields: list[FieldSpec] = []
    used: set[str] = set()
    for phrases, name, ftype, semantic in FIELD_CATALOG:
        if name in used:
            continue
        if any(_has(text, p) for p in phrases):
            fields.append(FieldSpec(name=name, type=ftype, semantic=semantic))
            used.add(name)

    entity = next((v for k, v in ENTITY_WORDS.items() if k in text), "record")
    if entity == "company" and "company_name" not in used:
        fields.insert(0, FieldSpec(name="company_name", type=FieldType.string, semantic=Semantic.company_name,
                                   required=True))
        used.add("company_name")
    if "website_url" not in used and entity in ("company", "store", "school", "university", "hospital"):
        fields.append(FieldSpec(name="website_url", type=FieldType.url, semantic=Semantic.website_url))
        used.add("website_url")
    if not fields:
        fields = [FieldSpec(name="page_title", type=FieldType.string, semantic=Semantic.page_title),
                  FieldSpec(name="description", type=FieldType.text, semantic=Semantic.description)]
    for f in fields:
        if f.name in ("company_name", "website_url"):
            f.required = True

    urls = list(dict.fromkeys((start_urls or []) + URL_RE.findall(request)))
    url_text = " ".join(urls)
    for d in DOMAIN_RE.findall(request):
        if d.lower() not in url_text.lower() and "@" not in d:
            urls.append(f"https://{d.lower()}/")

    count_match = COUNT_RE.search(request)
    max_results = int(count_match.group(1)) if count_match else 50
    region = next((v for k, v in REGIONS.items() if _has(text, k)), None)
    countries = {v for k, v in COUNTRIES.items() if _has(text, k)}
    if US_RE.search(text):  # "us" alone is too common a word ("contact us") to match anywhere
        countries.add("US")
    countries = sorted(countries)
    industry_match = INDUSTRY_RE.search(request) or LEADING_INDUSTRY_RE.search(request)
    industry, place = industry_phrase(industry_match.group(1)) if industry_match else (None, None)
    if place:
        countries = sorted({*countries, place})

    providers: list = ["seeds"] if urls else []
    if not urls and (industry or region or countries):
        # Brahman KB comes first as database of record; live sources fill what is missing.
        providers = ["brahman", "wikidata", "searxng"]
        if ("US" in countries or region == "north_america") and not is_tech_niche(industry):
            # SEC lists every US-listed company by industry code; a registry goes before web search.
            providers = ["brahman", "wikidata", "sec_edgar", "searxng"]
        if industry:
            # GLEIF (every country) finds companies whose legal name carries the industry word.
            providers.insert(-1, "gleif")
    dedupe = ["website_url"] if "website_url" in used else ([fields[0].name] if fields else [])
    record_scope = "site" if entity in ("company", "store", "school", "university", "hospital") else "page"
    title = request.strip().split("\n")[0][:120] or "Extraction"
    return ExtractionSpec(
        title=title,
        entity=entity,
        record_scope=record_scope,
        fields=fields,
        deduplication_keys=dedupe,
        crawl=CrawlSettings(start_urls=urls, max_pages=min(max(max_results * 8, 50), 2000)),
        discovery=DiscoverySettings(providers=providers or ["seeds"], industry=industry, countries=countries,
                                    region=region, max_results=max_results),
    )
