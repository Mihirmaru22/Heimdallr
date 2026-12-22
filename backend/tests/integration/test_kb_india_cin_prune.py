"""India CIN pruning removes only invalid site_footer links, never links other methods wrote (e.g. LLPINs)."""

from __future__ import annotations

import pytest

from app.kb import homepages, pdl, register_link


@pytest.fixture
def conn(database):
    import psycopg

    with psycopg.connect(pdl.kb_dsn(), autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS kb CASCADE")
        c.execute(pdl.SCHEMA_SQL)
        c.execute(homepages.SCHEMA_SQL)
        c.execute(register_link.SCHEMA_SQL)
        yield c
        c.execute("DROP SCHEMA IF EXISTS kb CASCADE")


def _link(conn, domain, reg_id, method, source):
    conn.execute("INSERT INTO kb.domain_register_link (domain, registry, reg_id, link_method, source, source_url) "
                 "VALUES (%s, 'india_cin', %s, %s, %s, %s)", (domain, reg_id, method, source, f"https://{domain}/"))


def test_pruning_keeps_llpin_and_register_matched_links(conn):
    _link(conn, "bad-footer.in", "NOT-A-CIN", "site_footer", "site_footer")  # invalid, from the footer scan
    _link(conn, "partners.in", "AAB-1234", "mca_llpin", "mca")  # an LLPIN: fails the 21-char CIN check
    _link(conn, "matched.in", "AAB-5678", "mca_name_pin", "site_footer")  # other method, same source tag
    register_link.link_india_cin_from_pages(conn, sample_n=0)
    left = {r[0] for r in conn.execute("SELECT domain FROM kb.domain_register_link WHERE registry = 'india_cin'")}
    assert left == {"partners.in", "matched.in"}
