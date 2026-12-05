"""Per-company search over Brahman's companies: "<company>" "<product>", read like case studies."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.discovery import company_search
from app.discovery.company_search import CompanySearchProvider
from app.discovery.providers import DiscoveryError, DiscoveryResult
from app.spec.models import ExtractionSpec


def _spec(**discovery):
    return ExtractionSpec.model_validate({
        "entity": "company",
        "fields": [{"name": "company_name", "type": "string", "semantic": "company_name", "required": True},
                   {"name": "website_url", "type": "url", "semantic": "website_url", "required": True}],
        "discovery": {"providers": ["company_search"], "countries": ["IN"], "technology": "Veeva Vault",
                      "industry": "pharma", **discovery},
    })


def _entry(name, site):
    return DiscoveryResult(f"https://{site}/", "brahman",
                           {"company_name": name, "website_url": f"https://{site}/", "country": "IN",
                            "_source": f"brahman://kb.company_profile/{site}"},
                           referrer=f"brahman://kb.company_profile/{site}")


class FakeHub:
    def __init__(self, answers):
        self.answers, self.queries, self.problems = answers, [], {}

    async def search(self, query, *, page=1, kind="general"):
        self.queries.append((query, kind))
        return [SimpleNamespace(url=u, title=t, snippet=s) for u, t, s in self.answers.get(query, [])]


def _provider(monkeypatch, entries, answers, found):
    monkeypatch.setattr(company_search, "brahman_candidates", lambda spec, limit: entries)
    monkeypatch.setattr(company_search, "search_configured", lambda _url: True)
    hub = FakeHub(answers)
    p = CompanySearchProvider(searxng_url="http://searx")
    p.hub = hub
    p.fetch_page = lambda url: None

    async def read_loop(client, product, d, pending, users):
        p.pending_seen = list(pending)
        for row in found:
            users[row["company"].casefold()] = row
        return "every candidate page was read"

    monkeypatch.setattr(p, "_read_loop", read_loop)
    return p, hub


def _row(company, url):
    return {"company": company, "verdict": "Confirmed", "strength": 0.9, "quote": f"{company} uses Veeva Vault.",
            "url": url, "evidence_date": "2025-01-01", "source_type": "Vendor case study"}


async def test_each_known_company_is_searched_with_the_product_and_delivered_with_brahman_s_website(monkeypatch):
    entries = [_entry("Sun Pharmaceutical Industries", "sunpharma.com"), _entry("Cipla", "cipla.com")]
    answers = {
        '"Sun Pharmaceutical Industries" "Veeva Vault"': [
            ("https://veeva.com/sun", "Sun Pharmaceutical Industries goes live on Veeva Vault", ""),
            ("https://jobs.example.com/x", "Sun Pharmaceutical Industries careers", "no product here"),
        ],
        '"Cipla" "Veeva Vault"': [("https://news.example.com/other", "Lupin picks Veeva Vault", "")],
    }
    p, hub = _provider(monkeypatch, entries, answers,
                       [_row("Sun Pharma Industries", "https://veeva.com/sun"),
                        _row("Unasked Labs", "https://veeva.com/sun")])
    results = await p.discover(_spec())
    assert [q for q, _k in hub.queries] == list(answers)
    assert all(k == "lookup" for _q, k in hub.queries)  # free uncapped engines only
    assert p.pending_seen == ["https://veeva.com/sun"]  # only pages naming both the company and the product
    assert len(results) == 1
    hit = results[0]
    assert hit.url == "https://sunpharma.com/" and hit.method == "company_search"
    assert hit.hint["evidence_url"] == "https://veeva.com/sun" and hit.hint["country"] == "IN"
    assert any(f["kind"] == "country" and f["by"] == "registry: brahman" for f in p.facts)


async def test_no_industry_and_no_country_means_no_per_company_search(monkeypatch):
    p, _hub = _provider(monkeypatch, [], {}, [])
    with pytest.raises(DiscoveryError, match="industry or a country"):
        await p.discover(_spec(industry=None, countries=[]))


async def test_no_industry_learns_industries_and_size_from_companies_already_proven(monkeypatch):
    seen = {}

    def learned_profile(proven, countries):
        seen["proven"], seen["countries"] = proven, countries
        return ["apparel & fashion", "retail"], ["51-200", "201-500"]

    def learned_candidates(spec, industries, sizes, limit, skip):
        seen["industries"], seen["sizes"], seen["skip"] = industries, sizes, skip
        return [_entry("Orlebar Brown", "orlebarbrown.com")]

    monkeypatch.setattr(company_search, "learned_profile", learned_profile)
    monkeypatch.setattr(company_search, "learned_candidates", learned_candidates)
    p, hub = _provider(monkeypatch, [], {}, [])
    p.proven = lambda: [("Manolo Blahnik", "https://www.manoloblahnik.com/"), ("Lick", "")]
    with pytest.raises(DiscoveryError, match="none of the 1 known"):
        await p.discover(_spec(industry=None, countries=["GB"], technology="NetSuite"))
    assert seen["countries"] == ["GB"] and seen["skip"] == {"manoloblahnik.com"}
    assert seen["industries"] == ["apparel & fashion", "retail"]
    assert [q for q, _k in hub.queries] == ['"Orlebar Brown" "NetSuite"']
    assert any("learned from 2 proven" in n for n in p.notes)


async def test_no_industry_with_too_few_proven_companies_says_so(monkeypatch):
    monkeypatch.setattr(company_search, "learned_profile", lambda proven, countries: ([], []))
    p, _hub = _provider(monkeypatch, [], {}, [])
    p.proven = lambda: [("Lick", "")]
    with pytest.raises(DiscoveryError, match="too few"):
        await p.discover(_spec(industry=None))


def test_proven_users_size_comes_first_then_neighbouring_bands_biggest_first():
    key = company_search.size_order(["51-200"])
    rows = [("10001+", 10001), ("201-500", 201), ("51-200", 51), ("1-10", 1), ("51-200", 120)]
    assert sorted(rows, key=lambda r: key(*r)) == [("51-200", 120), ("51-200", 51), ("201-500", 201),
                                                    ("1-10", 1), ("10001+", 10001)]


def test_learned_profile_counts_each_proven_company_once_and_keeps_shared_industries(monkeypatch):
    from app.discovery import brahman

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def close(self):
            pass

        def execute(self, sql, params):
            return SimpleNamespace(fetchall=lambda: [
                ("manoloblahnik.com", "manolo blahnik", "apparel & fashion", "201-500"),
                ("orlebarbrown.com", "orlebar brown", "apparel & fashion", "51-200"),
                ("lick.co.uk", "lick", "retail", "51-200")])

    monkeypatch.setattr(brahman, "_safe_connect", lambda: Conn())
    proven = [("Manolo Blahnik", "https://manoloblahnik.com/"), ("Manolo Blahnik Ltd", "https://manoloblahnik.com/"),
              ("Orlebar Brown", ""), ("Lick", "https://lick.co.uk/")]
    industries, sizes = company_search.learned_profile(proven, ["GB"])
    assert industries == ["apparel & fashion"]  # retail has one proven company: not enough to ask a whole industry
    assert sizes == ["51-200", "201-500"]
    assert company_search.learned_profile(proven[:1], ["GB"]) == ([], [])  # one company teaches nothing


async def test_a_company_pdl_lists_twice_is_searched_once(monkeypatch):
    entries = [_entry("Lupin", "lupin.com"), _entry("Lupin Ltd", "lupinworld.com")]
    p, hub = _provider(monkeypatch, entries, {}, [])
    with pytest.raises(DiscoveryError):
        await p.discover(_spec())
    assert len(hub.queries) == 1


def test_candidates_come_from_pdl_industry_and_size_topped_up_from_brahman(monkeypatch):
    from app.discovery import brahman

    seen = {}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def close(self):
            pass

        def execute(self, sql, params):
            seen["sql"], seen["params"] = sql, params
            return SimpleNamespace(fetchall=lambda: [("sunpharma.com", "sun pharma", "IN", None)])

    def fake_query(spec):
        seen["tech"], seen["limit"] = spec.discovery.technology, spec.discovery.max_results
        return [_entry("Sun Pharma", "sunpharma.com"), _entry("Cipla", "cipla.com")], []

    monkeypatch.setattr(brahman, "_safe_connect", lambda: Conn())
    monkeypatch.setattr(brahman, "_query_brahman_sync", fake_query)
    got = company_search.brahman_candidates(_spec(), 2)
    assert [r.url for r in got] == ["https://sunpharma.com/", "https://cipla.com/"]  # no duplicate Sun
    assert "pc.industry ILIKE" in seen["sql"] and "staff_floor DESC" in seen["sql"]
    assert seen["params"][0] == ["IN"] and "%pharma%" in seen["params"]
    assert seen["tech"] is None and seen["limit"] == 2  # Brahman's labels asked without the technology


def test_planner_asks_known_companies_first_with_an_industry_last_without():
    from types import SimpleNamespace as NS

    from app.spec.planner import choose_providers

    with_industry = NS(industry="pharma", countries=["IN"], region=None, keywords=[])
    without = NS(industry=None, countries=["IN"], region=None, keywords=[])
    assert choose_providers(with_industry, True)[:2] == ["brahman", "company_search"]
    # No industry: asked about after the other sources, from the industries of the companies they proved.
    assert choose_providers(without, True)[-1] == "company_search"
    assert "company_search" not in choose_providers(NS(industry=None, countries=[], region=None, keywords=[]), True)


def test_product_words_in_keywords_do_not_filter_companies():
    # The planner wrote keywords ["uses Veeva Vault"]; ANDed against PDL's industry they matched no company.
    from app.discovery.brahman import _keyword_groups

    spec = _spec(industry="pharmaceutical", keywords=["uses Veeva Vault"], technology="Veeva Vault")
    assert _keyword_groups(spec) == [["pharmaceutical", "pharma", "biopharma", "biotech", "life sciences"]]
    spec = _spec(industry="pharmaceutical", keywords=["generic drugs"], technology="Veeva Vault")
    assert _keyword_groups(spec, industry_only=True) == [
        ["pharmaceutical", "pharma", "biopharma", "biotech", "life sciences"]]
    assert ["generic"] in _keyword_groups(spec)
