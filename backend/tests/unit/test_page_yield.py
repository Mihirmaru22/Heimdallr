"""Pages are read in order of how often their kind gives proof, a rate that is data, measured and updated."""

import json

from app.discovery.page_yield import Yields, page_kind


def test_a_page_s_kind_comes_from_general_words_in_its_address_and_title():
    assert page_kind("https://vendor.example/en/case-studies/acme") == "story"
    assert page_kind("https://db.example/customers-database/customers/view/acme") == "story"
    assert page_kind("https://news.example/2021/04/27/acme-goes-live") == "news"
    assert page_kind("https://jobs.example/job/atlanta/plm-lead") == "jobs"
    assert page_kind("https://partner.example/blog/ten-tips") == "article"
    assert page_kind("https://partner.example/netsuite/", "NetSuite Implementation Partner UK") == "offer"
    assert page_kind("https://acme.example/about") == "other"


def test_yields_start_from_the_measured_seed_and_learn_from_every_run(tmp_path):
    y = Yields(tmp_path / "page_yield.json")
    assert y.rate("story") > y.rate("news") > y.rate("article") > y.rate("offer")  # the seed's measured order
    before = y.rate("offer")
    for _ in range(50):
        y.record("offer", True)  # a run where service pages kept giving proof
    y.save()
    again = Yields(tmp_path / "page_yield.json")
    assert again.rate("offer") > before and json.loads((tmp_path / "page_yield.json").read_text())["offer"]["read"] > 50
    assert again.rate("never-seen") == 0.5  # a kind no run has seen starts at one half


def test_learning_and_docs_subdomains_or_paths_with_story_never_count_as_customer_stories():
    assert page_kind("https://mylearn.oracle.com/ou/story/netsuite-overview") != "story"
    assert page_kind("https://docs.oracle.com/en/cloud/saas/netsuite/story/help") != "story"
    assert page_kind("https://www.ptc.com/en/training/course/windchill-customer-story") != "story"
    assert page_kind("https://www.netsuite.co.uk/portal/uk/products/crm.shtml",
                     "Customer Relationship Management") == "offer"
    assert page_kind("https://www.netsuite.co.uk/portal/uk/products/suitesuccess/starter-edition.shtml") == "offer"
    assert page_kind("https://www.ptc.com/en/case-studies/hp-minimizes-complexity") == "story"


def test_yields_are_isolated_per_provider(tmp_path, monkeypatch):
    monkeypatch.setattr("app.discovery.page_yield.get_settings", lambda: type("S", (), {"data_dir": str(tmp_path)})())
    va = Yields(provider="vendor_archive")
    cs = Yields(provider="case_studies")
    for _ in range(50):
        va.record("news", True)
    va.save()
    cs_after = Yields(provider="case_studies")
    va_after = Yields(provider="vendor_archive")
    assert va_after.path.name == "page_yield_vendor_archive.json"
    assert cs_after.path.name == "page_yield_case_studies.json"
    assert va_after.rate("news") > cs.rate("news")
    assert cs_after.rate("news") == cs.rate("news")
