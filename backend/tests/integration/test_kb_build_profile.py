"""kb-build-profile (kb.company_profile) builds on a fresh database: every table it reads exists or is made."""

from __future__ import annotations

import pytest

from app.kb import (
    branches,
    companies_house,
    gleif,
    homepages,
    pages,
    pdl,
    profile,
    register_link,
    sec_bulk,
    sec_facts,
    sp500,
    uk_accounts,
    usaspending_bulk,
)


@pytest.fixture
def conn(database):
    """The bulk register tables as their loaders make them, all empty; no India MCA load has run."""
    import psycopg

    with psycopg.connect(pdl.kb_dsn(), autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS kb CASCADE")
        c.execute(pdl.SCHEMA_SQL)
        with c.cursor() as cur:
            pdl._create_load_table(cur, "pdl_company")
            cur.execute("ALTER TABLE kb.pdl_company ADD COLUMN domain_rows integer")
            companies_house._create(cur, "uk_company")
            sec_bulk._create(cur, "sec_company")
            gleif._create(cur, "gleif_company")
            cur.execute(sec_facts.LATEST_TABLE_SQL.format(name="sec_financial_latest"))
            cur.execute(usaspending_bulk.RECIPIENT_TABLE_SQL.format(name="usaspending_recipient"))
        for sql in (homepages.SCHEMA_SQL, sp500.SCHEMA_SQL, pages.SCHEMA_SQL, branches.SCHEMA_SQL,
                    uk_accounts.FINANCIALS_SCHEMA_SQL):
            c.execute(sql)
        yield c
        c.execute("DROP SCHEMA IF EXISTS kb CASCADE")


def test_profile_builds_without_an_india_mca_load(conn):
    assert conn.execute("SELECT to_regclass('kb.in_company')").fetchone()[0] is None
    stats = profile.refresh_company_profile(conn)
    assert stats["total"] == 0
    assert conn.execute("SELECT to_regclass('kb.in_company')").fetchone()[0] is not None


def test_profile_joins_an_india_cin_link_to_the_mca_record(conn):
    homepages.save(conn, homepages.Homepage(domain="acme.in", found=True, crawl="own", url="https://acme.in/",
                                            title="Acme", text="Acme Private Limited"))
    profile.refresh_company_profile(conn)  # creates kb.in_company and kb.domain_register_link
    cin = "U74999MH2010PTC123456"
    conn.execute("INSERT INTO kb.in_company (cin, name, status, listing_status, state) "
                 "VALUES (%s, 'ACME PRIVATE LIMITED', 'Active', 'Unlisted', 'MH')", (cin,))
    conn.execute(register_link.SCHEMA_SQL)
    conn.execute("INSERT INTO kb.domain_register_link (domain, registry, reg_id, link_method, source, source_url) "
                 "VALUES ('acme.in', 'india_cin', %s, 'site_footer', 'site_footer', 'https://acme.in/')", (cin,))
    stats = profile.refresh_company_profile(conn)
    assert stats["total"] == 1
    assert stats["india_cin_linked"] == 1 and stats["india_mca_joined"] == 1
    row = conn.execute("SELECT india_cin, in_status, in_listing_status FROM kb.company_profile "
                       "WHERE domain = 'acme.in'").fetchone()
    assert row == (cin, "Active", "Unlisted")


def test_an_older_in_company_table_gets_the_missing_columns(conn):
    conn.execute("CREATE TABLE kb.in_company (cin text PRIMARY KEY, name text NOT NULL, status text, "
                 "company_class text, registered_at date, paidup_capital double precision, nic_code text, "
                 "activity text, state text)")
    profile.refresh_company_profile(conn)
    cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns "
                                       "WHERE table_schema = 'kb' AND table_name = 'in_company'")}
    assert {"listing_status", "indian_or_foreign", "email_domain"} <= cols
