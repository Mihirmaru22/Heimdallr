"""Which registered organisation a name stands for: matched by rules, settled only when the registries agree."""

import httpx

from app.discovery.entities import Candidate, EntityResolver, name_match, resolution_facts, settle
from app.evidence.thirdparty import countries_named


def test_names_match_once_legal_forms_are_set_aside_and_one_word_names_only_exactly():
    assert name_match("Kemwell BioPharma", "KEMWELL BIOPHARMA PRIVATE LIMITED") == "exact"
    assert name_match("Nationwide Insurance", "Nationwide Mutual Insurance Company") == "words"
    assert name_match("Lick", "Lick Ltd") == "exact"
    assert name_match("Lick", "Lick Sweets Ltd") == ""  # a one-word name is never a part of another
    assert name_match("Emerald Technology", "Emerald Technology Holdings Group Plc") == "exact"
    assert name_match("Siemens", "Siemens Healthineers AG") == ""


def test_the_company_s_own_website_beats_any_name():
    cands = [Candidate("wikidata", "Q1", "EnerSys", "US", website="https://www.enersys.com/"),
             Candidate("gleif", "L1", "ENERSYS SP Z O O", "PL")]
    res = settle("EnerSys", "https://www.enersys.com/en/", cands)
    assert res.country == "US" and res.by == "registry: wikidata" and "matched by website" in res.detail


def test_registries_that_disagree_settle_nothing_and_say_who_disagreed():
    cands = [Candidate("gleif", "L1", "Emerald Technology Ltd", "GB"),
             Candidate("gleif", "L2", "Emerald Technology Inc", "US")]
    res = settle("Emerald Technology", "", cands)
    assert res.country == "" and "disagree" in res.detail and "GB" in res.detail and "US" in res.detail


def test_entities_that_agree_settle_the_country_and_give_the_official_website():
    cands = [Candidate("wikidata", "Q2", "Bharat Serums and Vaccines", "IN", website="https://bsvgroup.com/"),
             Candidate("gleif", "L3", "BHARAT SERUMS AND VACCINES LIMITED", "IN", place="Mumbai")]
    res = settle("Bharat Serums and Vaccines Limited (BSV)", "", cands)
    # "(BSV)" adds a word, so these are word matches; both agree on India.
    assert res.country == "IN" and res.website == "https://bsvgroup.com/"
    (country, website) = resolution_facts("Bharat Serums", "", res)
    assert country["kind"] == "country" and country["value"] == "IN" and website["value"] == "https://bsvgroup.com/"


def test_no_match_settles_nothing():
    res = settle("Lick", "https://lick.com/", [Candidate("gleif", "L4", "LICKING VALLEY FARMS LLC", "US")])
    assert res.country == "" and "no registry entity matches" in res.detail


async def test_the_resolver_asks_wikidata_and_gleif_and_keeps_one_answer_per_name():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if "wikidata" in request.url.host:
            if request.url.params.get("action") == "wbsearchentities":
                return httpx.Response(200, json={"search": [{"id": "Q42"}]})
            return httpx.Response(200, json={"entities": {"Q42": {
                "labels": {"en": {"value": "Conmed Corporation"}},
                "claims": {"P17": [{"mainsnak": {"datavalue": {"value": {"id": "Q30"}}}}],
                           "P452": [{"mainsnak": {"datavalue": {"value": {"id": "Q11190"}}}}],
                           "P856": [{"mainsnak": {"datavalue": {"value": "https://www.conmed.com/"}}}]}}}})
        return httpx.Response(200, json={"data": []})

    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(handler)), gleif_gap=0)
    import app.discovery.entities as entities

    entities.WIKIDATA_RETRY_WAIT = 0

    async def no_sec(_company):
        return []

    resolver._sec = no_sec
    res = await resolver.resolve("CONMED Corporation", "https://www.conmed.com/en/")
    assert res.country == "US" and res.by == "registry: wikidata"
    n = len(calls)
    await resolver.resolve("CONMED Corporation", "https://www.conmed.com/en/")
    assert len(calls) == n  # asked once per job


def test_countries_a_sentence_names_and_states():
    from app.evidence.thirdparty import countries_stated

    assert countries_stated("Ringers Western ... Roadshow heads to New Zealand") == set()
    assert countries_stated("Lick, the UK-headquartered home decor brand") == {"GB"}
    assert countries_stated("Acme, a company based in Germany, chose it") == {"DE"}
    assert countries_named("Lick, the UK-headquartered home décor brand, has turned to NetSuite") == {"GB"}
    assert countries_named("Kemwell BioPharma, India's largest biologics CDMO") == {"IN"}
    assert countries_named("it helps us grow") == set()  # "us" the word is not the US
    assert countries_named("offices in the US and Germany") == {"US", "DE"}


async def test_a_registry_that_times_out_is_asked_again_and_a_failure_is_not_kept_as_no_match():
    calls = {"gleif": 0}

    def handler(request):
        if "wikidata" in request.url.host:
            return httpx.Response(200, json={"search": []})
        calls["gleif"] += 1
        if calls["gleif"] == 1:
            raise httpx.ReadTimeout("busy")  # a busy moment, then an answer
        return httpx.Response(200, json={"data": [{"id": "L1", "attributes": {"lei": "L1", "entity": {
            "legalName": {"name": "GREENSILL CAPITAL (UK) LIMITED"}, "status": "ACTIVE",
            "legalAddress": {"country": "GB", "city": "Warrington"},
            "headquartersAddress": {"country": "GB", "city": "Warrington"}}}}]})

    async def no_sec(_company):
        return []

    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(handler)), gleif_gap=0,
                              retry_waits=(0.0, 0.0))
    resolver._sec = no_sec
    res = await resolver.resolve("Greensill Capital")
    assert res.country == "GB" and calls["gleif"] == 2

    def down(request):
        if "wikidata" in request.url.host:
            return httpx.Response(200, json={"search": []})
        return httpx.Response(503)

    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(down)), gleif_gap=0,
                              retry_waits=(0.0, 0.0))
    resolver._sec = no_sec
    res = await resolver.resolve("Greensill Capital")
    assert res.country == "" and res.detail.startswith("registry lookup failed (gleif)")
    assert not resolver.cache  # not kept: the next step that needs the name asks again


def test_each_source_reading_pages_gets_an_equal_share_of_the_budget_left():
    from app.crawl.runner import reading_share

    assert reading_share(0.0, 3600.0, 2) == 1800.0  # case studies, then news: half each
    assert reading_share(600.0, 3600.0, 1) == 3600.0  # the last source gets all that is left, early finish included
    assert reading_share(0.0, 3600.0, 2, cap=1 / 3) == 1200.0  # the maker's archive: never more than a third
    assert reading_share(4000.0, 3600.0, 1) == 4000.0  # past the deadline: no time


def test_sources_with_open_ended_candidates_read_last_and_take_the_time_left():
    from types import SimpleNamespace

    from app.crawl.runner import reading_order, reading_share

    cases = SimpleNamespace(name="case_studies", deadline=None, open_ended=True)
    news = SimpleNamespace(name="news", deadline=None, open_ended=False)
    filings = SimpleNamespace(name="sec_filings")
    assert [p.name for p in reading_order([filings, cases, news])] == ["sec_filings", "news", "case_studies"]
    # News is unreachable and ends at once: case studies, last, get the whole hour that is left, not half.
    assert reading_share(0.0, 3600.0, 2) == 1800.0
    assert reading_share(5.0, 3600.0, 1) == 3600.0


def test_a_name_needs_a_second_signal_that_does_not_contradict_it():
    army = Candidate("wikidata", "Q4810147", "AUSA", "US", website="https://www.ausa.org/")
    # The Spanish maker's own site is ausa.com: the association at ausa.org is another organisation.
    assert settle("AUSA", "https://ausa.com/", [army]).country == ""
    # A one-word name matched by name alone, with no website to compare, settles nothing.
    school = Candidate("wikidata", "Q1329269", "Wharton", "US", website="https://www.wharton.upenn.edu/")
    res = settle("Wharton", "", [school])
    assert res.country == "" and "one-word name" in res.detail
    # The same entity with the company's own website agreeing settles it, one word or not.
    dell = Candidate("wikidata", "Q30873", "Dell", "US", website="https://www.dell.com/")
    assert settle("Dell", "https://www.dell.com/en-us", [dell]).country == "US"
    # A name of several words matched exactly still settles without a website.
    hs = Candidate("wikidata", "Q8961925", "Folio Society", "GB")
    assert settle("The Folio Society", "", [hs]).country == "GB"


def test_a_registry_country_fact_links_the_official_record_that_settled_it():
    cands = [Candidate("wikidata", "Q1", "EnerSys", "US", website="https://www.enersys.com/")]
    res = settle("EnerSys", "https://www.enersys.com/", cands)
    (country, website) = resolution_facts("EnerSys", "enersys.com", res)
    assert country["source_url"] == "https://www.wikidata.org/wiki/Q1"
    assert website["source_url"] == "https://www.wikidata.org/wiki/Q1"

    lei = "529900ABCDEFGHIJ1234"
    res = settle("Kemwell BioPharma", "", [Candidate("gleif", lei, "KEMWELL BIOPHARMA PRIVATE LIMITED", "IN")])
    (country,) = resolution_facts("Kemwell BioPharma", "", res)
    assert country["source_url"] == f"https://api.gleif.org/api/v1/lei-records/{lei}"


async def test_the_uk_register_settles_a_private_company_registries_lack(monkeypatch):
    # NetSuite UK, 2026-11-02: Emerald Technology and Charlotte Tilbury had proof but stayed "country unconfirmed":
    # GLEIF and Wikidata have few private UK companies. The Companies House copy in the company database has them.
    import app.discovery.entities as entities

    def nothing(request):
        if "wikidata" in request.url.host:
            return httpx.Response(200, json={"search": []})
        return httpx.Response(200, json={"data": []})

    asked = []

    def rows(key, first):
        asked.append((key, first))
        return [("01234567", "WIDGET WORKS LIMITED", "LEEDS"), ("07654321", "WIDGET WORKS GROUP LIMITED", "YORK")]

    async def no_sec(_company):
        return []

    monkeypatch.setattr(entities, "_uk_register_rows", rows)
    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(nothing)), gleif_gap=0)
    resolver._sec = no_sec
    res = await resolver.resolve("Widget Works Ltd")
    assert res.country == "GB" and res.by == "registry: companies_house" and "LEEDS" in res.detail
    assert asked == [("widget works", True)]
    facts = entities.resolution_facts("Widget Works Ltd", "widgetworks.co.uk", res)
    assert facts[0]["source_url"].endswith("/company/01234567")


async def test_no_uk_register_loaded_is_no_source_not_a_failure(monkeypatch):
    import app.discovery.entities as entities

    def missing(key, first):
        raise entities.UKRegisterMissing

    async def none(_company):
        return []

    monkeypatch.setattr(entities, "_uk_register_rows", missing)
    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                              gleif_gap=0)
    resolver._sec = resolver._wikidata = resolver._gleif = none
    res = await resolver.resolve("Widget Works Ltd")
    assert res.country == "" and "lookup failed" not in res.detail and resolver._uk_register is False


async def test_wikidata_matches_any_p856_site_and_searches_past_non_business_noise():
    seen_limits = []

    def handler(request):
        if "wikidata" in request.url.host:
            if request.url.params.get("action") == "wbsearchentities":
                seen_limits.append(int(request.url.params["limit"]))
                return httpx.Response(200, json={"search": [{"id": "Q22000919"}]})
            return httpx.Response(200, json={"entities": {"Q22000919": {
                "labels": {"en": {"value": "Deliveroo"}},
                "claims": {"P17": [{"mainsnak": {"datavalue": {"value": {"id": "Q145"}}}}],
                           "P452": [{"mainsnak": {"datavalue": {"value": {"id": "Q11190"}}}}],
                           "P856": [
                               {"mainsnak": {"datavalue": {"value": "https://deliveroo.it/it/"}}},
                               {"mainsnak": {"datavalue": {"value": "https://deliveroo.co.uk/"}}},
                           ]}}}})
        return httpx.Response(200, json={"data": []})

    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(handler)), gleif_gap=0)
    resolver._sec = resolver._companies_house = lambda _c: _empty()
    res = await resolver.resolve("Deliveroo", "https://deliveroo.co.uk/")
    assert res.country == "GB" and res.website == "https://deliveroo.co.uk/" and "matched by website" in res.detail
    assert seen_limits == [25]

    cands = [
        Candidate("sec", "931015", "Polaris Inc.", "US"),
        Candidate("companies_house", "15658392", "POLARIS CO. LTD", "GB"),
        Candidate("wikidata", "Q1850587", "Polaris", "US", websites=["https://www.polaris.com/"]),
    ]
    polaris = settle("Polaris", "https://polaris.com/en-us", cands)
    assert polaris.country == "US" and polaris.by == "registry: wikidata" and "matched by website" in polaris.detail


async def _empty():
    return []


async def test_brahman_puts_the_company_s_own_site_beside_a_same_name_registry_entry(monkeypatch):
    """Wikidata's "Lupin" is a UK entry; the database knows lupin.com in India. On the name alone they disagree
    (no country), and the company's website settles it for India."""
    import app.discovery.entities as entities

    def rows(name, first):
        return [("lupin.com", "lupin", "IN")]

    async def uk_lupin(_company):
        return [Candidate("wikidata", "Q1", "Lupin", "GB", website="https://lupin.co.uk/")]

    async def none(_company):
        return []

    monkeypatch.setattr(entities, "_brahman_rows", rows)
    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                              gleif_gap=0)
    resolver._wikidata = uk_lupin
    resolver._gleif = resolver._sec = resolver._companies_house = none
    by_name = await resolver.resolve("Lupin Limited")
    assert by_name.country == ""  # one-word name, registries disagree: nothing settled on the name alone
    by_site = await resolver.resolve("Lupin Limited", "https://www.lupin.com/")
    assert by_site.country == "IN" and by_site.by == "registry: brahman" and "matched by website" in by_site.detail
    assert entities.resolution_facts("Lupin", "lupin.com", by_site)[0]["source_url"] == "brahman://kb.pdl_company/lupin.com"


async def test_no_company_database_is_no_source_not_a_failure(monkeypatch):
    import app.discovery.entities as entities

    def missing(name, first):
        raise entities.UKRegisterMissing

    async def none(_company):
        return []

    monkeypatch.setattr(entities, "_brahman_rows", missing)
    resolver = EntityResolver(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                              gleif_gap=0)
    resolver._sec = resolver._wikidata = resolver._gleif = resolver._companies_house = none
    res = await resolver.resolve("Widget Works Ltd")
    assert res.country == "" and "lookup failed" not in res.detail and resolver._brahman_db is False
