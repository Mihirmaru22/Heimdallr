"""Unit tests for BrahmanProvider, crawl-missing optimization, KB write-back, and Brahman/live scorecard tags."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

from app.crawl.runner import CrawlRunner
from app.discovery import brahman
from app.services.scorecard import _against_key, _record_origins
from app.spec.models import ExtractionSpec


class FakePsycopgConn:
    def __init__(self, handler):
        self.handler = handler
        self.queries: list[tuple[str, tuple]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def close(self):
        pass

    def execute(self, sql, params=()):
        self.queries.append((sql, tuple(params) if isinstance(params, (list, tuple)) else (params,)))
        rows = self.handler(sql, params)
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None, rowcount=len(rows))


def _spec(**discovery):
    return ExtractionSpec.model_validate({
        "entity": "company",
        "fields": [
            {"name": "company_name", "type": "string", "semantic": "company_name", "required": True},
            {"name": "website_url", "type": "url", "semantic": "website_url", "required": True},
            {"name": "contact_email", "type": "email", "semantic": "contact_email"},
            *([{"name": "uses_technology", "type": "string"},
               {"name": "evidence", "type": "text"},
               {"name": "evidence_url", "type": "url"}] if discovery.get("technology") else []),
        ],
        "discovery": {"providers": ["brahman", "wikidata"], "countries": ["GB"], **discovery},
    })


async def test_brahman_provider_fails_open_when_kb_missing(monkeypatch):
    def boom():
        raise RuntimeError("no postgres")

    monkeypatch.setattr(brahman, "_safe_connect", boom)
    provider = brahman.BrahmanProvider()
    res = await provider.discover(_spec(industry="cybersecurity"))
    assert res == []
    assert any("unavailable" in n for n in provider.notes)


async def test_brahman_provider_queries_profile_tech_and_contacts(monkeypatch):
    cols = [("domain",), ("company_name",), ("iso2",), ("country",), ("city",), ("state",),
            ("founded",), ("homepage_url",), ("micro_sector",), ("offering",), ("clean_email_count",),
            ("company_phone_count",), ("branch_phone_count",), ("annual_revenue",),
            ("usaspending_obligated",), ("open_jobs",), ("real_page",), ("sector",),
            ("niche",), ("offers",), ("description",), ("audience",), ("pricing",),
            ("parent_name",), ("ultimate_parent_name",)]
    profile_row = (
        "darktrace.com", "Darktrace", "GB", "United Kingdom", "Cambridge", "Cambridgeshire",
        2013, "https://www.darktrace.com/", "Cybersecurity", "AI cyber defense", 2,
        1, 0, None, None, 12, True, "Security", "Autonomous Defense", "Enterprise AI",
        "AI cybersecurity platform", "B2B", None, None, None,
        "NetSuite", "heimdallr_proof", "Confirmed | vendor | Uses NetSuite ERP (https://darktrace.com/news)",
        "2026-10-01", 0,
    )

    def handler(sql, _params):
        if "information_schema.columns" in sql:
            return cols
        if "FROM kb.company_profile cp" in sql:
            return [profile_row]
        if "FROM kb.company_page" in sql:
            return [("darktrace.com", "contact",
                     [{"email": "privacy@darktrace.com", "method": "mailto"},
                      {"email": "info@darktrace.com", "method": "cfemail"}],
                     [{"phone": "+44 1223 394100", "method": "tel_link"}],
                     [{"address": "Maurice Wilkes Building, Cambridge", "method": "jsonld"}])]
        return []

    monkeypatch.setattr(brahman, "_safe_connect", lambda: FakePsycopgConn(handler))
    provider = brahman.BrahmanProvider()
    res = await provider.discover(_spec(technology="Oracle NetSuite"))
    assert len(res) == 1
    hit = res[0]
    assert hit.method == "brahman"
    assert hit.url == "https://www.darktrace.com/"
    assert hit.hint["company_name"] == "Darktrace"
    assert hit.hint["contact_email"] == "info@darktrace.com"
    assert hit.hint["uses_technology"] == "Confirmed"
    assert hit.hint["_brahman_proof"] is True
    assert hit.hint["evidence_url"] == "https://darktrace.com/news"  # the live page, not brahman://


def test_runner_serves_complete_brahman_record_without_live_fetch(monkeypatch):
    spec = _spec(industry="cybersecurity")
    runner = CrawlRunner(uuid.uuid4(), uuid.uuid4(), spec)
    saved: list[tuple] = []
    monkeypatch.setattr(runner, "_save_page", lambda *a, **kw: saved.append((a, kw)))
    monkeypatch.setattr(runner, "_site_complete", lambda site, _c: runner.done_sites.add(site) or True)
    monkeypatch.setattr(runner, "save_facts", lambda *_a: None)

    complete_row = SimpleNamespace(
        id=uuid.uuid4(), url="https://www.darktrace.com/", depth=0, method="brahman",
        hint={"company_name": "Darktrace", "website_url": "https://www.darktrace.com/",
              "country": "GB", "contact_email": "info@darktrace.com",
              "_source": "brahman://kb.company_profile/darktrace.com"},
    )
    assert runner._try_serve_brahman(complete_row, "darktrace.com") is True
    assert "darktrace.com" in runner.done_sites
    assert len(saved) == 1
    assert saved[0][0][2].content_type == "application/x-brahman-kb"

    # Missing contact_email -> falls back to live crawl to fetch missing contact page
    incomplete_row = SimpleNamespace(
        id=uuid.uuid4(), url="https://www.sophos.com/", depth=0, method="brahman",
        hint={"company_name": "Sophos", "website_url": "https://www.sophos.com/",
              "country": "GB", "_source": "brahman://kb.company_profile/sophos.com"},
    )
    assert runner._try_serve_brahman(incomplete_row, "sophos.com") is False


def test_write_back_tags_heimdallr_proof_and_live_pages(monkeypatch):
    conns: list[FakePsycopgConn] = []

    def fake_connect():
        def handler(sql, _params):
            if "to_regclass" in sql:
                return [("kb.company_tech",)]
            return [(1,)]

        c = FakePsycopgConn(handler)
        conns.append(c)
        return c

    monkeypatch.setattr(brahman, "_safe_connect", fake_connect)

    ev = SimpleNamespace(kept=True, verdict="Confirmed", website="https://acme.com/", product="NetSuite",
                         source_type="case_study", quote="Acme runs NetSuite ERP.", url="https://vendor.com/acme",
                         evidence_date="2026-05-01")
    live_page = SimpleNamespace(
        final_url="https://acme.com/contact", content_type="text/html", http_status=200,
        title="Contact Acme", text_excerpt="Email sales@acme.com",
        candidates={"contact_email": [{"value": "sales@acme.com", "method": "regex"}],
                    "phone": [{"value": "+1-555-0100", "method": "regex"}]},
    )
    brahman_page = SimpleNamespace(
        final_url="https://other.com/", content_type=brahman.BRAHMAN_CONTENT_TYPE, http_status=200,
        title="Other", text_excerpt="", candidates={"contact_email": [{"value": "hi@other.com", "method": "brahman"}]},
    )

    class FakeResult:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return SimpleNamespace(all=lambda: self._items)

    class FakeDB:
        def __init__(self):
            self._calls = 0

        def execute(self, _stmt):
            self._calls += 1
            if self._calls == 1:
                return FakeResult([ev])
            if self._calls == 2:
                return FakeResult([live_page])  # matches live_pages filter in query
            return FakeResult([])

    stats = brahman.write_back_job_findings(FakeDB(), uuid.uuid4(), _spec(technology="NetSuite"))
    assert stats["tech_written"] == 1
    assert stats["pages_written"] == 1
    assert brahman_page.content_type == brahman.BRAHMAN_CONTENT_TYPE
    tech_sqls = [q for q in conns[0].queries if "INSERT INTO kb.company_tech" in q[0]]
    assert len(tech_sqls) == 1
    assert tech_sqls[0][1][3] == "heimdallr_proof"
    saved = json.loads(tech_sqls[0][1][4])
    assert saved["verdict"] == "Confirmed" and saved["url"] == "https://vendor.com/acme"


def test_scorecard_tags_benchmark_answer_rows_as_brahman_or_live():
    r1 = SimpleNamespace(id=uuid.uuid4(), data={"company_name": "Darktrace", "website_url": "https://darktrace.com/"},
                         source_urls=["brahman://kb.company_profile/darktrace.com"], excluded=False)
    r2 = SimpleNamespace(id=uuid.uuid4(), data={"company_name": "Sophos", "website_url": "https://sophos.com/"},
                         source_urls=["brahman://kb.company_profile/sophos.com", "https://sophos.com/contact"],
                         excluded=False)
    r3 = SimpleNamespace(id=uuid.uuid4(), data={"company_name": "NCC Group", "website_url": "https://nccgroup.com/"},
                         source_urls=["https://nccgroup.com/"], excluded=False)
    urls = [
        SimpleNamespace(url="https://darktrace.com/", method="brahman", depth=0),
        SimpleNamespace(url="https://sophos.com/", method="brahman", depth=0),
        SimpleNamespace(url="https://nccgroup.com/", method="wikidata", depth=0),
    ]
    fv_rows = [
        (r1.id, "brahman"), (r2.id, "brahman"), (r2.id, "regex"), (r3.id, "jsonld"),
    ]
    page_rows = [
        SimpleNamespace(final_url="https://darktrace.com/", content_type="application/x-brahman-kb"),
        SimpleNamespace(final_url="https://sophos.com/contact", content_type="text/html"),
        SimpleNamespace(final_url="https://nccgroup.com/", content_type="text/html"),
    ]

    class FakeDB:
        def __init__(self):
            self.step = 0

        def execute(self, _stmt):
            self.step += 1
            if self.step == 1:
                return SimpleNamespace(all=lambda: fv_rows)
            return SimpleNamespace(all=lambda: page_rows)

    origins = _record_origins(FakeDB(), uuid.uuid4(), [r1, r2, r3], urls)
    assert origins == {r1.id: "Brahman", r2.id: "Brahman+live", r3.id: "live"}

    key = {"must_include": [
        {"company": "Darktrace", "website": "https://darktrace.com/"},
        {"company": "Sophos", "website": "https://sophos.com/"},
        {"company": "NCC Group", "website": "https://nccgroup.com/"},
    ]}
    card = _against_key([r1, r2, r3], key, origins)
    assert card["key: must-have companies found"] == "3/3 (100%)"
    assert card["key: must-have from Brahman"] == "2/3 (67%)"
    assert card["key: must-have live-only"] == "1/3 (33%)"
    assert card["key: answer row sources"] == "Darktrace [Brahman], Sophos [Brahman+live], NCC Group [live]"


def _tech_profile_handler(tech_source, evidence, captured=None):
    cols = [(c,) for c in ("domain", "company_name", "iso2", "real_page")]

    def handler(sql, params):
        if "information_schema.columns" in sql:
            return cols
        if "FROM kb.company_profile cp" in sql:
            if captured is not None:
                captured.append(sql)
            return [("acme.co.uk", "Acme", "GB", "United Kingdom", None, None, None, "https://acme.co.uk/",
                     None, None, 0, 0, 0, None, None, 0, True, None, None, None, None, None, None, None, None,
                     "NetSuite", tech_source, evidence, "2026-10-01", 0)]
        return []

    return handler


async def test_brahman_likely_proof_is_not_served_as_confirmed(monkeypatch):
    ev = json.dumps({"verdict": "Likely", "url": "https://vendor.com/acme", "quote": "q", "date": "", "type": "x"})
    monkeypatch.setattr(brahman, "_safe_connect", lambda: FakePsycopgConn(_tech_profile_handler("heimdallr_proof", ev)))
    res = await brahman.BrahmanProvider().discover(_spec(technology="Oracle NetSuite"))
    assert "uses_technology" not in res[0].hint
    assert "_brahman_proof" not in res[0].hint  # the run checks it live again


async def test_brahman_confirmed_proof_keeps_live_url_and_quote(monkeypatch):
    ev = json.dumps({"verdict": "Confirmed", "url": "https://vendor.com/acme", "quote": "Acme runs NetSuite.",
                     "date": "2026-05-01", "type": "case study"})
    monkeypatch.setattr(brahman, "_safe_connect", lambda: FakePsycopgConn(_tech_profile_handler("heimdallr_proof", ev)))
    hint = (await brahman.BrahmanProvider().discover(_spec(technology="Oracle NetSuite")))[0].hint
    assert hint["uses_technology"] == "Confirmed"
    assert hint["evidence_url"] == "https://vendor.com/acme"
    assert hint["evidence"] == "Acme runs NetSuite."
    assert hint["evidence_date"] == "2026-05-01"


async def test_brahman_eval_mode_leaves_out_earlier_runs_proof(monkeypatch):
    captured: list[str] = []
    monkeypatch.setattr(brahman, "_eval_mode", lambda: True)
    monkeypatch.setattr(brahman, "_safe_connect",
                        lambda: FakePsycopgConn(_tech_profile_handler("webappanalyzer", "", captured)))
    provider = brahman.BrahmanProvider()
    await provider.discover(_spec(technology="Oracle NetSuite", industry="software"))
    assert "ct.source <> 'heimdallr_proof'" in captured[0]
    assert "OR mt.tech_source = 'heimdallr_proof'" not in captured[0]
    assert any("eval mode" in n for n in provider.notes)


def test_write_back_keeps_strongest_verdict_and_skips_brahman_urls(monkeypatch):
    conns: list[FakePsycopgConn] = []

    def fake_connect():
        c = FakePsycopgConn(lambda sql, _p: [("kb.company_tech",)] if "to_regclass" in sql else [(1,)])
        conns.append(c)
        return c

    monkeypatch.setattr(brahman, "_safe_connect", fake_connect)
    mk = lambda verdict, url: SimpleNamespace(kept=True, verdict=verdict, website="https://acme.com/",  # noqa: E731
                                              product="NetSuite", source_type="news", quote="q", url=url,
                                              evidence_date="")
    evs = [mk("Confirmed", "https://vendor.com/a"), mk("Likely", "https://news.com/b"),
           mk("Confirmed", "brahman://kb.company_profile/acme.com")]

    class FakeDB:
        calls = 0

        def execute(self, _stmt):
            FakeDB.calls += 1
            items = evs if FakeDB.calls == 1 else []
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: items))

    stats = brahman.write_back_job_findings(FakeDB(), uuid.uuid4(), _spec(technology="NetSuite"))
    assert stats["tech_written"] == 1
    sql = next(q for q in conns[0].queries if "INSERT INTO kb.company_tech" in q[0])
    assert json.loads(sql[1][4])["url"] == "https://vendor.com/a"


def test_brahman_parse_proof_reads_legacy_text():
    got = brahman._parse_proof("Likely | case_study | Acme runs NetSuite (https://v.com/a)")
    assert got["verdict"] == "Likely" and got["url"] == "https://v.com/a"
    assert brahman._parse_proof("TXT: token") == {}
