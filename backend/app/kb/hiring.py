"""ATS job-board fetchers and crawled careers/job page analyzer (kb.company_hiring).

Never writes job-ad tech rows as proof of use; stores open_jobs, hiring_status, departments, and raw job ads.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections import Counter
from collections.abc import Sequence
from urllib.parse import urlsplit

import httpx

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kb.company_hiring (
    domain text PRIMARY KEY,
    ats text NOT NULL,
    board_slug text NOT NULL,
    total_open_jobs integer NOT NULL,
    hiring_status text NOT NULL DEFAULT 'unknown',
    departments jsonb NOT NULL DEFAULT '{}'::jsonb,
    job_ads jsonb NOT NULL DEFAULT '[]'::jsonb,
    source_url text NOT NULL,
    fetched_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE kb.company_hiring ADD COLUMN IF NOT EXISTS hiring_status text NOT NULL DEFAULT 'unknown';
ALTER TABLE kb.company_hiring ADD COLUMN IF NOT EXISTS job_ads jsonb NOT NULL DEFAULT '[]'::jsonb;
CREATE INDEX IF NOT EXISTS company_hiring_jobs_idx ON kb.company_hiring (total_open_jobs DESC);
"""

_BAD_SLUGS = {"", "jobs", "apply", "internal", "embed", "v0", "v1", "careers", "en", "us"}
NO_OPENINGS_RE = re.compile(
    r"\b(?:no\s+(?:current|open|active)\s+(?:positions?|roles?|openings?|vacancies|jobs?)|"
    r"not\s+currently\s+hiring|no\s+vacancies\s+at\s+(?:this|the)\s+moment|"
    r"0\s+open\s+(?:positions?|roles?|jobs?)|currently\s+have\s+no\s+openings?)\b",
    re.I,
)
COUNT_OPEN_RE = re.compile(
    r"\b(\d{1,4})\s+(?:open\s+(?:positions?|roles?|jobs?)|current\s+openings?|vacancies)\b",
    re.I,
)
ROLE_LINE_RE = re.compile(
    r"^[A-Za-z0-9 /&(),.-]{4,80}\b(?:Engineer|Developer|Manager|Director|Analyst|Designer|"
    r"Specialist|Coordinator|Consultant|Architect|Executive|Lead|Officer|Representative|"
    r"Accountant|Technician|Administrator|Intern|Recruiter)\b[A-Za-z0-9 /&(),.-]{0,40}$",
    re.I,
)
ATS_URL_LIKE = (
    "%greenhouse.io%",
    "%jobs.lever.co%",
    "%jobs.ashbyhq.com%",
    "%apply.workable.com%",
    "%smartrecruiters.com%",
    "%bamboohr.com%",
    "%recruitee.com%",
    "%teamtailor.com%",
    "%personio.%",
    "%myworkdayjobs.com%",
)


def parse_ats_board(url: str) -> tuple[str, str, str] | None:
    """Return `(ats, slug, api_url)` for supported public ATS boards."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    segs = [s for s in parts.path.split("/") if s]

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
        if segs and segs[0].lower() not in _BAD_SLUGS:
            slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
            return ("greenhouse", slug, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false")
        return None
    if host in ("boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"):
        if segs and segs[0].lower() not in _BAD_SLUGS:
            slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
            return ("greenhouse", slug, f"https://boards-api.eu.greenhouse.io/v1/boards/{slug}/jobs?content=false")
        return None
    if host == "jobs.lever.co" and segs and segs[0].lower() not in _BAD_SLUGS:
        slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
        return ("lever", slug, f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if host == "jobs.ashbyhq.com" and segs and segs[0].lower() not in _BAD_SLUGS:
        slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
        return ("ashby", slug, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if host == "apply.workable.com" and segs and segs[0].lower() not in _BAD_SLUGS:
        slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
        return ("workable", slug, f"https://apply.workable.com/api/v3/accounts/{slug}/jobs")
    if host == "jobs.smartrecruiters.com" and segs and segs[0].lower() not in _BAD_SLUGS:
        slug = re.sub(r"[^A-Za-z0-9_.-]", "", segs[0])
        return ("smartrecruiters", slug, f"https://api.smartrecruiters.com/v1/companies/{slug}/postings")
    if host.endswith(".bamboohr.com"):
        sub = host.removesuffix(".bamboohr.com").split(".")[-1]
        if sub and sub not in _BAD_SLUGS:
            return ("bamboohr", sub, f"https://{sub}.bamboohr.com/careers/list")
    if host.endswith(".recruitee.com"):
        sub = host.removesuffix(".recruitee.com").split(".")[-1]
        if sub and sub not in _BAD_SLUGS:
            return ("recruitee", sub, f"https://{sub}.recruitee.com/api/offers")
    if host.endswith(".teamtailor.com"):
        sub = host.removesuffix(".teamtailor.com").split(".")[-1]
        if sub and sub not in _BAD_SLUGS:
            return ("teamtailor", sub, f"https://{sub}.teamtailor.com/jobs.rss")
    if host.endswith(".jobs.personio.de") or host.endswith(".jobs.personio.com"):
        sub = host.split(".jobs.personio.", 1)[0].split(".")[-1]
        tld = host.rsplit(".", 1)[-1]
        if sub and sub not in _BAD_SLUGS:
            return ("personio", sub, f"https://{sub}.jobs.personio.{tld}/xml")
    if host.endswith(".myworkdayjobs.com"):
        tenant = host.split(".")[0]
        site = next((s for s in segs if s.lower() not in {"en-us", "en-gb", "job", "jobs", "details"}), "External")
        if tenant and site:
            return ("workday", f"{tenant}/{site}", f"https://{host}/wday/cxs/{tenant}/{site}/jobs")
    return None


def _ad_item(title: str, dept: str = "", url: str = "", text: str = "") -> dict[str, str]:
    item = {"title": " ".join(title.split())[:160]}
    if dept:
        item["department"] = " ".join(dept.split())[:80]
    if url:
        item["url"] = url[:400]
    if text:
        item["text"] = " ".join(text.split())[:400]
    return item


def extract_jobs_and_departments(
    ats: str, payload: object, raw_text: str = ""
) -> tuple[int, dict[str, int], list[dict[str, str]]]:
    """Extract `(open_count, departments, job_ads)` from JSON or RSS/XML ATS responses."""
    depts: Counter[str] = Counter()
    ads: list[dict[str, str]] = []
    total = 0

    if ats == "greenhouse" and isinstance(payload, dict):
        jobs = payload.get("jobs") or []
        total = len(jobs)
        for job in jobs:
            title = str(job.get("title") or "")
            dept = ""
            for d in job.get("departments") or ():
                name = str(d.get("name") or "").strip()
                if name:
                    dept = name
                    break
            depts[dept or "Unspecified"] += 1
            if title and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("absolute_url") or "")))
    elif ats == "lever" and isinstance(payload, list):
        total = len(payload)
        for job in payload:
            cats = job.get("categories") or {}
            dept = str(cats.get("department") or cats.get("team") or "").strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("text") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("hostedUrl") or "")))
    elif ats == "ashby" and isinstance(payload, dict):
        jobs = payload.get("jobs") or []
        total = len(jobs)
        for job in jobs:
            dept = str(job.get("department") or job.get("team") or "").strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("title") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("jobUrl") or "")))
    elif ats == "workable" and isinstance(payload, dict):
        jobs = payload.get("results") or []
        total = int(payload.get("total") or len(jobs))
        for job in jobs:
            dept = ", ".join(job.get("department") or ()) if isinstance(job.get("department"), list) else str(
                job.get("department") or ""
            )
            dept = dept.strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("title") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("url") or "")))
    elif ats == "smartrecruiters" and isinstance(payload, dict):
        jobs = payload.get("content") or []
        total = int(payload.get("totalFound") or len(jobs))
        for job in jobs:
            dept = str((job.get("department") or {}).get("label") or "").strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("name") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("ref") or "")))
    elif ats == "bamboohr" and isinstance(payload, dict):
        jobs = payload.get("result") or []
        total = len(jobs)
        for job in jobs:
            dept = str(job.get("departmentLabel") or "").strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("jobOpeningName") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept))
    elif ats == "recruitee" and isinstance(payload, dict):
        jobs = payload.get("offers") or []
        total = len(jobs)
        for job in jobs:
            dept = str(job.get("department") or "").strip() or "Unspecified"
            depts[dept] += 1
            if (title := str(job.get("title") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, dept, str(job.get("careers_url") or "")))
    elif ats == "workday" and isinstance(payload, dict):
        jobs = payload.get("jobPostings") or []
        total = int(payload.get("total") or len(jobs))
        for job in jobs:
            depts["Unspecified"] += 1
            if (title := str(job.get("title") or "")) and len(ads) < 40:
                ads.append(_ad_item(title, "", str(job.get("externalPath") or "")))
    elif ats in ("teamtailor", "personio") and raw_text.strip().startswith("<"):
        tag = "position" if ats == "personio" else "item"
        blocks = re.findall(rf"<{tag}[^>]*>(.*?)</{tag}>", raw_text, re.I | re.S)
        total = len(blocks)

        def xml_field(blk: str, name: str) -> str:
            m = re.search(rf"<{name}[^>]*>(?:<!\[CDATA\[(.*?)\]\]>|([^<]*))</{name}>", blk, re.I | re.S)
            val = (m.group(1) if m.group(1) is not None else m.group(2)) if m else ""
            return html.unescape(re.sub(r"<[^>]+>", " ", val)).strip()

        for blk in blocks:
            title = xml_field(blk, "name" if ats == "personio" else "title")
            dept = xml_field(blk, "department") if ats == "personio" else "Unspecified"
            link = "" if ats == "personio" else xml_field(blk, "link")
            depts[dept or "Unspecified"] += 1
            if title and len(ads) < 40:
                ads.append(_ad_item(title, dept or "Unspecified", link))
    return total, dict(depts.most_common()), ads


def extract_department_counts(ats: str, payload: object) -> tuple[int, dict[str, int]]:
    """Backwards-compatible wrapper returning `(open_count, departments)`."""
    total, depts, _ads = extract_jobs_and_departments(ats, payload)
    return total, depts


async def fetch_ats_hiring(boards: list[tuple[str, str, str, str]], concurrency: int = 16,
                           user_agent: str = "HeimdallrKB/1.0") -> list[tuple]:
    """Fetch official ATS job counts, departments, and raw job ads."""
    slots = asyncio.Semaphore(concurrency)
    results: list[tuple] = []

    async def worker(client: httpx.AsyncClient, domain: str, ats: str, slug: str, api_url: str) -> None:
        async with slots:
            try:
                if ats == "workable":
                    resp = await client.post(
                        api_url,
                        json={"query": "", "location": [], "department": [], "worktype": [], "remote": []},
                    )
                elif ats == "workday":
                    resp = await client.post(api_url, json={"appliedFacets": {}, "limit": 20, "offset": 0})
                else:
                    resp = await client.get(api_url)
                if resp.status_code != 200:
                    return
                if ats in ("teamtailor", "personio"):
                    total, depts, ads = extract_jobs_and_departments(ats, None, resp.text)
                else:
                    total, depts, ads = extract_jobs_and_departments(ats, resp.json())
            except (httpx.HTTPError, ValueError):
                return
        status = "open_roles" if total > 0 else "no_open_roles"
        results.append((domain, ats, slug, total, status, json.dumps(depts), json.dumps(ads), api_url))

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=6.0),
        headers={"User-Agent": user_agent},
        follow_redirects=True,
    ) as client:
        await asyncio.gather(*(worker(client, d, a, s, u) for d, a, s, u in boards))
    return results


def load_from_company_pages(conn, user_agent: str = "HeimdallrKB/1.0") -> tuple[int, int]:
    """Discover supported ATS boards from kb.company_page and populate kb.company_hiring."""
    conn.execute(SCHEMA_SQL)
    clauses = " OR ".join(["url ILIKE %s"] * len(ATS_URL_LIKE))
    rows = conn.execute(
        f"SELECT DISTINCT domain, url FROM kb.company_page WHERE {clauses}",  # noqa: S608
        ATS_URL_LIKE,
    ).fetchall()
    by_dom: dict[str, tuple[str, str, str, str]] = {}
    for dom, url in rows:
        parsed = parse_ats_board(url)
        if parsed and dom not in by_dom:
            ats, slug, api_url = parsed
            by_dom[dom] = (dom, ats, slug, api_url)
    boards = sorted(by_dom.values())
    if not boards:
        return 0, 0
    out = asyncio.run(fetch_ats_hiring(boards, user_agent=user_agent))
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO kb.company_hiring (
                   domain, ats, board_slug, total_open_jobs, hiring_status, departments, job_ads, source_url, fetched_at
               )
               VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, now())
               ON CONFLICT (domain) DO UPDATE SET
                   ats = EXCLUDED.ats, board_slug = EXCLUDED.board_slug,
                   total_open_jobs = EXCLUDED.total_open_jobs, hiring_status = EXCLUDED.hiring_status,
                   departments = EXCLUDED.departments, job_ads = EXCLUDED.job_ads,
                   source_url = EXCLUDED.source_url, fetched_at = now()""",
            out,
        )
    return len(boards), len(out)


def analyze_careers_pages(
    careers_rows: Sequence[tuple[str, str, str]],
    job_rows: Sequence[tuple[str, str, str]],
) -> tuple[str, int, list[dict[str, str]], str]:
    """Classify a domain with crawled careers/job pages as `open_roles` or `no_open_roles`.

    careers_rows: [(url, title, text)]
    job_rows: [(url, title, text)]
    """
    ads: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    src_url = (job_rows[0][0] if job_rows else (careers_rows[0][0] if careers_rows else ""))

    for url, title, text in job_rows:
        t = (title or "").split("|", 1)[0].split(" - ", 1)[0].strip() or "Open role"
        if t.lower() not in seen_titles:
            seen_titles.add(t.lower())
            ads.append(_ad_item(t, url=url, text=text or ""))

    if ads:
        return "open_roles", len(ads), ads[:40], src_url

    joined = "\n".join(f"{t or ''}\n{tx or ''}" for _u, t, tx in careers_rows)
    if NO_OPENINGS_RE.search(joined):
        return "no_open_roles", 0, [], src_url

    explicit_count = 0
    for m in COUNT_OPEN_RE.finditer(joined):
        n = int(m.group(1))
        if 1 <= n <= 5000:
            explicit_count = max(explicit_count, n)

    for ln in joined.splitlines():
        clean = " ".join(ln.split()).strip(" -*•")
        if 6 <= len(clean) <= 95 and ROLE_LINE_RE.match(clean) and clean.lower() not in seen_titles:
            seen_titles.add(clean.lower())
            ads.append(_ad_item(clean, url=src_url))
            if len(ads) >= 40:
                break

    total = max(explicit_count, len(ads))
    if total > 0:
        return "open_roles", total, ads, src_url
    if len(joined.strip()) >= 80:
        return "no_open_roles", 0, [], src_url
    return "unknown", 0, [], src_url


def backfill_hiring_from_company_pages(conn) -> dict[str, int]:
    """Derive hiring_status and job_ads from all already-crawled careers & job pages in kb.company_page."""
    conn.execute(SCHEMA_SQL)
    if not conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]:
        return {"domains": 0, "open_roles": 0, "no_open_roles": 0}

    by_dom_c: dict[str, list[tuple[str, str, str]]] = {}
    by_dom_j: dict[str, list[tuple[str, str, str]]] = {}
    for dom, kind, url, title, text in conn.execute(
        "SELECT domain, kind, url, title, text FROM kb.company_page WHERE kind IN ('careers', 'job')"
    ).fetchall():
        entry = (url, title or "", text or "")
        if kind == "job":
            by_dom_j.setdefault(dom, []).append(entry)
        else:
            by_dom_c.setdefault(dom, []).append(entry)

    existing_ats = {
        r[0]
        for r in conn.execute(
            "SELECT domain FROM kb.company_hiring WHERE ats NOT IN ('careers_page', 'gemma')"
        ).fetchall()
    }
    all_doms = sorted((set(by_dom_c) | set(by_dom_j)) - existing_ats)
    rows: list[tuple] = []
    counts: Counter = Counter()
    for dom in all_doms:
        st, total, ads, src_url = analyze_careers_pages(by_dom_c.get(dom, ()), by_dom_j.get(dom, ()))
        if st == "unknown" or not src_url:
            continue
        counts[st] += 1
        rows.append((dom, "careers_page", "", total, st, "{}", json.dumps(ads), src_url))

    if rows:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO kb.company_hiring (
                       domain, ats, board_slug, total_open_jobs, hiring_status,
                       departments, job_ads, source_url, fetched_at
                   )
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, now())
                   ON CONFLICT (domain) DO UPDATE SET
                       ats = EXCLUDED.ats,
                       total_open_jobs = EXCLUDED.total_open_jobs,
                       hiring_status = EXCLUDED.hiring_status,
                       job_ads = EXCLUDED.job_ads,
                       source_url = EXCLUDED.source_url,
                       fetched_at = now()
                   WHERE kb.company_hiring.ats IN ('careers_page', 'gemma')""",
                rows,
            )
    return {
        "domains": len(rows),
        "open_roles": counts["open_roles"],
        "no_open_roles": counts["no_open_roles"],
    }
