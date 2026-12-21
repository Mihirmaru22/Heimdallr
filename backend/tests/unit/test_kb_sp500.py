"""Unit tests for S&P 500 domain selection and Wikidata SPARQL parsing."""

from __future__ import annotations

from app.kb.sp500 import (
    load_constituents,
    parse_sparql_cik_rows,
    parse_sparql_ticker_rows,
    pick_primary_website,
    ticker_candidate_matches,
)


def test_constituents_csv_has_all_503_symbols():
    items = load_constituents()
    assert len(items) == 503
    assert items[0]["symbol"] == "AAPL"
    assert items[-1]["symbol"] == "NWS"


def test_pick_primary_website_prefers_corporate_com_over_foreign_and_foundation():
    assert pick_primary_website(
        ["https://www.msd.no/", "https://www.merck.com"],
        "Merck & Co., Inc.",
    ) == ("https://www.merck.com/", "merck.com")

    assert pick_primary_website(
        ["https://thekrogercozerohungerzerowastefoundation.com/", "https://ir.kroger.com/", "https://www.kroger.com"],
        "KROGER CO",
    ) == ("https://www.kroger.com/", "kroger.com")

    assert pick_primary_website(
        ["https://tw.micron.com", "https://micron.cn", "https://www.micron.com.jp", "https://www.micron.com/"],
        "MICRON TECHNOLOGY INC",
    ) == ("https://www.micron.com/", "micron.com")

    assert pick_primary_website(
        ["https://apple.com/az/", "https://apple.com/au/"],
        "Apple Inc.",
    ) == ("https://apple.com/", "apple.com")

    assert pick_primary_website(
        ["https://www.nasdaq.com/"],
        "Nasdaq, Inc. Common Stock",
    ) == ("https://www.nasdaq.com/", "nasdaq.com")


def test_parse_sparql_cik_rows_aggregates_websites_and_facts():
    bindings = [
        {
            "cik": {"value": "0000320193"},
            "item": {"value": "http://www.wikidata.org/entity/Q312"},
            "itemLabel": {"value": "Apple Inc."},
            "desc": {"value": "American multinational technology company"},
            "website": {"value": "https://www.apple.com/"},
            "industryLabel": {"value": "consumer electronics"},
            "emp": {"value": "164000"},
        },
        {
            "cik": {"value": "0000320193"},
            "item": {"value": "http://www.wikidata.org/entity/Q312"},
            "itemLabel": {"value": "Apple Inc."},
            "website": {"value": "https://apple.com/"},
            "industryLabel": {"value": "software industry"},
        },
    ]
    parsed = parse_sparql_cik_rows(bindings)
    rec = parsed[320193]
    assert rec["qid"] == "Q312"
    assert rec["employees"] == 164000
    assert rec["websites"] == ["https://www.apple.com/", "https://apple.com/"]
    assert rec["industries"] == ["consumer electronics", "software industry"]


def test_parse_sparql_ticker_rows_groups_by_upper_symbol():
    rows = parse_sparql_ticker_rows([
        {"ticker": {"value": "xom"}, "item": {"value": "http://www.wikidata.org/entity/Q156238"},
         "website": {"value": "https://corporate.exxonmobil.com/"}},
    ])
    assert rows["XOM"][0]["website"] == "https://corporate.exxonmobil.com/"



def test_is_public_render_url_blocks_private_ips():
    import asyncio

    from app.kb import sp500

    assert not hasattr(sp500, "OVERRIDES")
    assert asyncio.run(sp500._is_public_render_url("http://127.0.0.1/admin")) is False
    assert asyncio.run(sp500._is_public_render_url("http://169.254.169.254/latest/meta-data/")) is False
    assert asyncio.run(sp500._is_public_render_url("file:///etc/passwd")) is False


def test_ticker_candidate_matches_blocks_recycled_tickers_acat_dave_mb_np():
    # Recycled tickers with Wikidata labels (must all be rejected)
    assert ticker_candidate_matches(
        "NP Life Sciences Health Industry Group Inc.",
        {"label": "Arctic Cat", "website": "http://www.arcticcat.com/"},
    ) is False
    assert ticker_candidate_matches(
        "Dave Inc./DE",
        {"label": "Famous Dave's", "website": "https://www.famousdaves.com/"},
    ) is False
    assert ticker_candidate_matches(
        "MASTERBEEF GROUP",
        {"label": "MINDBODY", "website": "https://mindbodyonline.com/"},
    ) is False
    assert ticker_candidate_matches(
        "Neptune Insurance Holdings Inc.",
        {"label": "Neenah, Inc.", "website": "https://www.neenah.com/"},
    ) is False

    # Same 4 recycled tickers without a cached Wikidata label (domain-stem fallback)
    assert ticker_candidate_matches(
        "NP Life Sciences Health Industry Group Inc.",
        {"website": "http://www.arcticcat.com/"},
    ) is False
    assert ticker_candidate_matches(
        "Dave Inc./DE",
        {"website": "https://www.famousdaves.com/"},
    ) is False
    assert ticker_candidate_matches(
        "MASTERBEEF GROUP",
        {"website": "https://mindbodyonline.com/"},
    ) is False
    assert ticker_candidate_matches(
        "Neptune Insurance Holdings Inc.",
        {"website": "https://www.neenah.com/"},
    ) is False

    # Legitimate ticker matches (must be accepted)
    assert ticker_candidate_matches(
        "Apple Inc.",
        {"label": "Apple", "website": "https://www.apple.com/"},
    ) is True
    assert ticker_candidate_matches(
        "Acme Corp",
        {"label": "Acme Corporation", "website": "https://www.acme.com/"},
    ) is True
    assert ticker_candidate_matches(
        "Exxon Mobil Corp",
        {"label": "ExxonMobil", "website": "https://corporate.exxonmobil.com/"},
    ) is True
    assert ticker_candidate_matches(
        "MICRON TECHNOLOGY INC",
        {"website": "https://www.micron.com/"},
    ) is True


def test_parse_sparql_ticker_rows_keeps_label():
    rows = parse_sparql_ticker_rows([
        {
            "ticker": {"value": "cat"},
            "item": {"value": "http://www.wikidata.org/entity/Q459965"},
            "itemLabel": {"value": "Caterpillar Inc."},
            "website": {"value": "https://www.caterpillar.com/"},
        },
    ])
    assert rows["CAT"][0]["label"] == "Caterpillar Inc."
