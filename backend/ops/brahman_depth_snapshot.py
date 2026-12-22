import psycopg

from app.kb.pdl import kb_dsn

with psycopg.connect(kb_dsn(), options="-c default_transaction_read_only=on") as conn:
    with conn.cursor() as cur:
        print("=== 1. TOTAL ROW COUNTS (ALL kb.* TABLES) ===")
        for tbl in [
            "pdl_company", "homepage", "company_page", "company_branch",
            "company_label", "company_profile", "gemma_profile",
            "company_person", "company_hiring", "company_tech",
            "domain_register_link", "uk_company", "uk_accounts",
            "gleif_company", "gleif_parent", "sec_company", "depth_cohort",
        ]:
            try:
                cur.execute(f"SELECT count(*) FROM kb.{tbl}")
                print(f"  kb.{tbl:22s}: {cur.fetchone()[0]:>12,}")
            except Exception as e:
                conn.rollback()
                print(f"  kb.{tbl:22s}: ERR {str(e).splitlines()[0]}")

        print("\n=== 2. GEMMA PROFILES BY MODEL ===")
        cur.execute("""
            SELECT coalesce(model, 'NONE'),
                   count(*) FILTER (WHERE error IS NULL) AS ok,
                   count(*) FILTER (WHERE error IS NOT NULL) AS err
            FROM kb.gemma_profile GROUP BY 1 ORDER BY 2 DESC
        """)
        for m, ok, err in cur.fetchall():
            print(f"  {m:30s}: ok={ok:>8,} | err={err:>6,}")

        print("\n=== 3. COMPANY_PERSON BY SOURCE (non-suppressed) ===")
        cur.execute("SELECT source, count(*), count(DISTINCT domain) FROM kb.company_person WHERE NOT suppressed GROUP BY 1 ORDER BY 2 DESC")
        for src, rows, doms in cur.fetchall():
            print(f"  {src:25s}: {rows:>8,} people across {doms:>7,} domains")

        print("\n=== 4. DOMAIN_REGISTER_LINK BY REGISTRY + SOURCE ===")
        cur.execute("SELECT registry, coalesce(source, 'NONE'), count(*) FROM kb.domain_register_link GROUP BY 1, 2 ORDER BY 1, 3 DESC")
        for reg, src, n in cur.fetchall():
            print(f"  {reg:15s} | {src:22s}: {n:>8,}")

        print("\n=== 5. COMPANY_TECH BY SOURCE ===")
        cur.execute("SELECT source, count(*) FROM kb.company_tech GROUP BY 1 ORDER BY 2 DESC")
        for src, n in cur.fetchall():
            print(f"  {src:22s}: {n:>10,}")

        print("\n=== 6. COMPANY_HIRING BY STATUS ===")
        cur.execute("SELECT status, count(*) FROM kb.company_hiring GROUP BY 1 ORDER BY 2 DESC")
        for st, n in cur.fetchall():
            print(f"  {str(st):20s}: {n:>8,}")

        print("\n=== 7. FROZEN COHORT COVERAGE (kb.depth_cohort) ===")
        cur.execute("SELECT count(*), count(*) FILTER (WHERE iso2='GB'), count(*) FILTER (WHERE iso2='IN'), count(*) FILTER (WHERE iso2='US') FROM kb.depth_cohort")
        tot, gb, ind, us = cur.fetchone()
        print(f"  denominator: total={tot:,} (US={us:,}, IN={ind:,}, GB={gb:,})")

        queries = [
            ("Full AI profile (gemma_profile OK)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.gemma_profile g ON g.domain=c.domain WHERE g.error IS NULL", tot),
            ("Sector classified", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_label l ON l.domain=c.domain WHERE l.sector IS NOT NULL AND l.sector <> ''", tot),
            ("Micro-sector classified", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_label l ON l.domain=c.domain WHERE l.micro_sector IS NOT NULL AND l.micro_sector <> ''", tot),
            ("Leadership known (company_person)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_person p ON p.domain=c.domain WHERE NOT p.suppressed", tot),
            ("Hiring status known (company_hiring)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_hiring h ON h.domain=c.domain WHERE h.status IN ('open_roles','no_open_roles')", tot),
            ("Hiring open_roles", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_hiring h ON h.domain=c.domain WHERE h.status = 'open_roles'", tot),
            ("UK register link (GB only)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.domain_register_link r ON r.domain=c.domain WHERE c.iso2='GB' AND r.registry='uk_company'", gb),
            ("UK net assets iXBRL (GB only)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.domain_register_link r ON r.domain=c.domain JOIN kb.uk_accounts a ON a.company_number=r.register_id WHERE c.iso2='GB' AND r.registry='uk_company' AND a.net_assets IS NOT NULL", gb),
            ("India CIN (IN only)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.domain_register_link r ON r.domain=c.domain WHERE c.iso2='IN' AND r.registry='india_cin'", ind),
            ("GLEIF LEI (all cohort)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.domain_register_link r ON r.domain=c.domain WHERE r.registry='gleif'", tot),
            ("SEC CIK (US only)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.domain_register_link r ON r.domain=c.domain WHERE c.iso2='US' AND r.registry='sec_cik'", us),
            ("Tech stack (non-compliance)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_tech t ON t.domain=c.domain WHERE t.source <> 'compliance'", tot),
            ("Verified tools (dns_txt_ver/mx/job_ad)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_tech t ON t.domain=c.domain WHERE t.source IN ('dns_txt_verified','dns_mx','job_ad')", tot),
            ("Compliance tags (SOC2/ISO/HIPAA/etc.)", "SELECT count(DISTINCT c.domain) FROM kb.depth_cohort c JOIN kb.company_tech t ON t.domain=c.domain WHERE t.source='compliance'", tot),
        ]
        for label, sql, denom in queries:
            try:
                cur.execute(sql)
                n = cur.fetchone()[0]
                print(f"  {label:40s}: {n:>8,}/{denom:>7,} ({100.0*n/denom:5.2f}%)")
            except Exception as e:
                conn.rollback()
                print(f"  {label:40s}: ERR {str(e).splitlines()[0]}")
