"""Company homepages from Common Crawl, for the fields PDL does not have.

For each company website in kb.pdl_company this finds the homepage in Common Crawl's URL index
and reads that one record from Common Crawl's archive (byte-range requests, so no traffic reaches
the company's site), then keeps what the page says about the company:

- title, meta description and the start of the visible text: input for the micro-sector and
  product-or-service labels;
- the company's general mailboxes (info@, sales@, contact@... on its own domain), never one
  person's address;
- postal addresses the site publishes as schema.org data or in an <address> element.

Every row keeps the page URL, the date Common Crawl fetched it and the crawl it came from.

The index is read from Common Crawl's own files, not its index server (index.commoncrawl.org,
which is often overloaded): the small cluster.idx file is downloaded once per crawl and searched
locally, and only the index block holding a domain is fetched, by byte range, from
data.commoncrawl.org. Domains are processed in index order, so neighbours share a block.

With --own-fetch every site is first fetched once directly (app.kb.sitefetch), which finds about
twice as many homepages; Common Crawl then fills in the live sites that fetch missed.

Domains shared by many PDL rows (business.site, instagram.com, linktr.ee...) are hosting
platforms or directories, not one company's site, so they are skipped: see SHARED_DOMAIN_LIMIT.
"""

from __future__ import annotations

import asyncio
import bisect
import gzip
import json
import random
import re
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.crawl.netguard import NoCookies
from app.extract.deterministic import (
    ROLE_WORD_RE,
    _addresses,
    _description,
    _emails,
    _phones,
    addresses_from_text,
    emails_from_text,
    parse_page,
    phones_from_text,
)

INDEX = "https://index.commoncrawl.org"
DATA = "https://data.commoncrawl.org"
# A domain listed by more PDL rows than this is a platform or directory, not a company's own site.
# The first load had 4,925 shared domains; the big ones (business.site 261,829, instagram.com
# 175,609, linktr.ee 50,337...) are all platforms, while company groups share a domain a few times.
SHARED_DOMAIN_LIMIT = 20
TEXT_CHARS = 5000
MAX_RECORD_BYTES = 5_000_000


@dataclass
class Homepage:
    domain: str
    found: bool
    crawl: str = ""
    url: str = ""
    fetched_at: str = ""  # when Common Crawl fetched the page (its WARC date)
    title: str = ""
    description: str = ""
    text: str = ""
    emails: list[dict] = field(default_factory=list)
    addresses: list[dict] = field(default_factory=list)
    phones: list[dict] = field(default_factory=list)
    error: str = ""
    miss: str = ""  # why no homepage was found: no_capture, redirect_unfollowed, error_status, not_html
    redirected_to: str = ""  # the homepage moved here (another path or another domain)


def parse_sizes(sizes: str | None) -> tuple[int, int] | None:
    """"51-500" -> (51, 500): companies whose PDL size band starts within that range (51-200 and
    201-500). "1001-" has no upper end. None or "" = any size."""
    if not sizes:
        return None
    lo, _, hi = sizes.partition("-")
    return int(lo or 0), int(hi) if hi.strip() else 10**9


def select_domains(conn, limit: int | None = None, iso2: str | None = None, sample: bool = False,
                   biggest_first: bool = False, sizes: str | None = None) -> list[str]:
    """Distinct company domains to read, without platforms and without the ones already read; a
    random sample for trials. iso2 may list several countries ("GB,IN,US"). biggest_first orders by
    PDL's company size (largest band first), so a partial run covers the companies that matter most.
    sizes ("51-500", parse_sizes) keeps only companies of that size."""
    countries = [c.strip().upper() for c in (iso2 or "").split(",") if c.strip()]
    sec_domains: list[str] = []
    if conn.execute("SELECT to_regclass('kb.sec_company')").fetchone()[0]:
        sec_domains = [r[0] for r in conn.execute(
            "SELECT DISTINCT domain FROM kb.sec_company WHERE domain IS NOT NULL AND ticker IS NOT NULL"
        ).fetchall()]
    size = "max(coalesce(nullif(regexp_replace(split_part(size, '-', 1), '[^0-9]', '', 'g'), '')::int, 0))"
    dom_filter = "(domain_rows <= %s OR domain = ANY(%s))" if sec_domains else "domain_rows <= %s"
    sql = (f"SELECT domain FROM (SELECT domain, {size} AS size FROM kb.pdl_company "  # noqa: S608 - fixed text, values are parameters
           f"WHERE domain IS NOT NULL AND {dom_filter}"
           + (" AND iso2 = ANY(%s)" if countries else "")
           + (" AND NOT EXISTS (SELECT 1 FROM kb.homepage h WHERE h.domain = kb.pdl_company.domain)"
              if biggest_first else "")
           + " GROUP BY domain) d")
    params: list = [SHARED_DOMAIN_LIMIT] + ([sec_domains] if sec_domains else []) + ([countries] if countries else [])
    band = parse_sizes(sizes)
    if band:
        sql += " WHERE size BETWEEN %s AND %s"
        params += list(band)
    if sample:
        sql += " ORDER BY random()"
    elif biggest_first:
        sql += " ORDER BY size DESC, domain"
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return [r[0] for r in conn.execute(sql, params).fetchall()]


async def latest_crawls(client: httpx.AsyncClient, count: int = 1) -> list[str]:
    """The newest `count` crawl ids, newest first, from the index server's list or, when that server
    is down, the crawl list on data.commoncrawl.org."""
    try:
        response = await _get(client, f"{INDEX}/collinfo.json", tries=2)
        response.raise_for_status()
        ids = [c["id"] for c in response.json()]  # newest first
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        response = await _get(client, f"{DATA}/crawl-data/index.html")
        response.raise_for_status()
        ids = sorted(set(re.findall(r"CC-MAIN-\d{4}-\d{2}", response.text)), reverse=True)
    if not ids:
        raise ValueError("no crawl ids found")
    return ids[:count]


# When Common Crawl pushes back (403 "Request blocked" from its CDN, 429, 503), every worker pauses,
# not just the one that was refused: slowing down is what the server is asking for.
_pause_until = 0.0
SLOW_DOWN = (403, 429, 503)
OWN_WORKERS = 128  # default own-fetch lanes; matches app.kb.sitefetch.OWN_CONCURRENCY (that module imports this one)
RETRY = (502, 504)


async def _get(client: httpx.AsyncClient, url: str, headers: dict | None = None, tries: int = 5) -> httpx.Response:
    """GET with back-off: on 403/429/503 all requests pause (30 s, doubling); on 502/504 and timeouts
    this request retries after a short wait."""
    global _pause_until
    loop = asyncio.get_running_loop()
    for attempt in range(tries):
        wait = _pause_until - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            response = await client.get(url, headers=headers)
        except httpx.TimeoutException:
            if attempt == tries - 1:
                raise
            await asyncio.sleep(min(60, 2 ** attempt + random.random()))  # noqa: S311 - jitter, not security
            continue
        if response.status_code in SLOW_DOWN and attempt < tries - 1:
            _pause_until = max(_pause_until, loop.time() + min(300, 30 * 2 ** attempt))
            continue
        if response.status_code in RETRY and attempt < tries - 1:
            await asyncio.sleep(min(60, 2 ** attempt + random.random()))  # noqa: S311 - jitter, not security
            continue
        return response
    return response


def surt_key(domain: str) -> str:
    """Common Crawl's sort key for a site's homepage: www.acme.co.uk/ -> uk,co,acme)/"""
    return ",".join(reversed(domain.lower().strip(".").split("."))) + ")/"


def url_key(url: str) -> str:
    """Common Crawl's sort key for any URL: https://www.acme.com/En/?a=1 -> com,acme)/en/?a=1"""
    parts = urlsplit(url if "://" in url else f"http://{url}")
    host = re.sub(r"^www\d*\.", "", (parts.hostname or "").lower().strip("."))
    key = ",".join(reversed(host.split("."))) + ")" + ((parts.path or "/").lower())
    return key + (f"?{parts.query.lower()}" if parts.query else "")


class ClusterIndex:
    """cluster.idx: one line per block of about 3,000 index lines, giving the first key of the block
    and where the block sits (file, offset, length). Searching it locally tells which block to read."""

    def __init__(self, lines: list[str]):
        self.keys: list[str] = []
        self.blocks: list[tuple[str, int, int]] = []
        for line in lines:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            self.keys.append(parts[0].split(" ")[0])
            self.blocks.append((parts[1], int(parts[2]), int(parts[3])))

    @classmethod
    def from_file(cls, path: Path) -> ClusterIndex:
        with open(path, encoding="utf-8") as f:
            return cls(f.readlines())

    def blocks_for(self, key: str) -> list[tuple[str, int, int]]:
        i = bisect.bisect_left(self.keys, key) - 1  # the block whose first key is before ours
        i = max(i, 0)
        out = [self.blocks[i]]
        j = i + 1  # captures of one URL can run on into the next blocks
        while j < len(self.keys) and self.keys[j] <= key:
            out.append(self.blocks[j])
            j += 1
        return out


async def cluster_index(client: httpx.AsyncClient, crawl: str, data_dir: Path) -> ClusterIndex:
    path = data_dir / "commoncrawl" / crawl / "cluster.idx"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        async with client.stream("GET", f"{DATA}/cc-index/collections/{crawl}/indexes/cluster.idx") as response:
            response.raise_for_status()
            with open(part, "wb") as f:
                async for chunk in response.aiter_bytes(1 << 20):
                    f.write(chunk)
        part.rename(path)
    return ClusterIndex.from_file(path)


class IndexReader:
    """Finds a domain's homepage captures by reading only the index blocks that can hold it."""

    def __init__(self, client: httpx.AsyncClient, crawl: str, index: ClusterIndex, keep_blocks: int = 64):
        self.client, self.crawl, self.index = client, crawl, index
        self.blocks: dict[tuple[str, int, int], asyncio.Future] = {}
        self.keep_blocks = keep_blocks

    async def _block(self, block: tuple[str, int, int]) -> list[str]:
        future = self.blocks.get(block)
        if future is None:  # neighbouring domains share blocks; fetch each once
            future = asyncio.get_running_loop().create_future()
            self.blocks[block] = future
            while len(self.blocks) > self.keep_blocks:
                self.blocks.pop(next(iter(self.blocks)))
            try:
                name, offset, length = block
                response = await _get(self.client, f"{DATA}/cc-index/collections/{self.crawl}/indexes/{name}",
                                      headers={"Range": f"bytes={offset}-{offset + length - 1}"})
                response.raise_for_status()
                lines = await asyncio.to_thread(
                    lambda b: gzip.decompress(b).decode("utf-8", "replace").splitlines(), response.content
                )
                future.set_result(lines)
            except Exception as exc:  # noqa: BLE001 - every waiter gets the same failure
                self.blocks.pop(block, None)  # a later domain tries this block again
                future.set_exception(exc)
        return await future

    async def _records(self, key: str, host_prefix: str) -> tuple[list[dict], list[dict]]:
        """(captures of exactly `key`, captures of other pages on the same host) in the blocks for `key`."""
        exact, same_host = [], []
        for block in self.index.blocks_for(key):
            for line in await self._block(block):
                surt, _, rest = line.partition(" ")
                if surt != key and not surt.startswith(host_prefix):
                    continue
                try:
                    record = json.loads(rest.partition(" ")[2])
                except ValueError:
                    continue
                (exact if surt == key else same_host).append(record)
        return exact, same_host

    @staticmethod
    def _good(record: dict) -> bool:
        mime = record.get("mime-detected") or record.get("mime") or ""
        return (record.get("status") == "200" and "html" in mime
                and int(record.get("length", 0)) <= MAX_RECORD_BYTES)

    @staticmethod
    def _best(records: list[dict]) -> dict:
        return max(records, key=lambda r: (r["url"].startswith("https://"), r.get("timestamp", "")))

    async def lookup(self, domain: str) -> tuple[dict | None, str, str]:
        """(best homepage capture, why none was found, where the homepage redirected to).

        A homepage that redirects (/ -> /en/, or to a new domain) is followed for up to two hops.
        With no usable capture of the homepage itself, the shortest page captured on the same host
        (/index.html, /home) stands in for it."""
        key = surt_key(domain)
        seen_keys = {key}
        redirected_to = ""
        for _hop in range(3):
            host_prefix = key.split(")", 1)[0] + ")"
            exact, same_host = await self._records(key, host_prefix)
            if _hop == 0 and not exact and not same_host and not domain.lower().startswith("www."):
                www_key = surt_key(f"www.{domain}")
                www_prefix = www_key.split(")", 1)[0] + ")"
                exact, same_host = await self._records(www_key, www_prefix)
            good = [r for r in exact if self._good(r)]
            if good:
                return self._best(good), "", redirected_to
            moves = [r for r in exact if str(r.get("status", "")).startswith("3") and r.get("redirect")]
            if moves:
                move = self._best(moves)
                try:
                    target = urljoin(move["url"], move["redirect"])
                    next_key = url_key(target)
                except ValueError:
                    target, next_key = "", ""
                if next_key and next_key not in seen_keys:
                    redirected_to = target
                    seen_keys.add(next_key)
                    key = next_key
                    continue
            stand_in = [r for r in same_host if self._good(r) and urlsplit(r["url"]).path.count("/") <= 1]
            if stand_in:
                return min(stand_in, key=lambda r: len(r["url"])), "", redirected_to
            if not exact and not same_host:
                return None, "no_capture", redirected_to
            errs = [str(r.get("status", "")) for r in exact if str(r.get("status", "")).startswith(("4", "5"))]
            if errs:
                return None, f"error_status_{Counter(errs).most_common(1)[0][0]}", redirected_to
            if any(str(r.get("status", "")).startswith("3") for r in exact):
                return None, "redirect_unfollowed", redirected_to
            if any(r.get("status") == "200" for r in exact):
                return None, "not_html", redirected_to
            statuses = Counter(str(r.get("status", "")) for r in (exact or same_host))
            status_tag = statuses.most_common(1)[0][0] if statuses else "unknown"
            return None, f"error_status_{status_tag}", redirected_to
        return None, "redirect_unfollowed", redirected_to


def parse_warc(data: bytes) -> tuple[dict[str, str], str]:
    """(WARC headers, decoded HTML) of one gzipped WARC response record."""
    raw = gzip.decompress(data)
    warc_head, _, rest = raw.partition(b"\r\n\r\n")
    http_head, _, body = rest.partition(b"\r\n\r\n")
    headers = {}
    for line in warc_head.decode("latin-1").split("\r\n")[1:]:
        key, _, value = line.partition(":")
        headers[key.strip().lower()] = value.strip()
    charset = "utf-8"
    match = re.search(rb"charset=([\w-]+)", http_head, re.I) or re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)",
                                                                         body[:4000], re.I)
    if match:
        charset = match.group(1).decode("ascii", "ignore") or "utf-8"
    try:
        html = body.decode(charset, errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    return headers, html


PARSE_CHARS = 400_000  # title, meta, JSON-LD and the opening text sit well inside this; whole 3 MB pages
# made parsing (structured-data extraction especially) the slowest step


def contacts_from(doc, countries: Sequence[str] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """Role mailboxes, multi-branch postal addresses, and phones (international + local iso2) from a page."""
    emails = [{"email": c.value.lower(), "method": c.method} for c in _emails(doc)
              if ROLE_WORD_RE.search(c.value.split("@")[0].lower())]
    addresses = [{"address": c.value, "method": c.method} for c in _addresses(doc, "address")
                 if c.method in ("jsonld", "html_address", "label")]
    existing_norm = [re.sub(r"\W+", "", a["address"].lower()) for a in addresses]
    for item in addresses_from_text(doc.text):
        norm = re.sub(r"\W+", "", item["address"].lower())
        if not any(norm in ex or ex in norm for ex in existing_norm):
            existing_norm.append(norm)
            addresses.append({"address": item["address"], "method": item["method"]})
    phones = [{"phone": c.value, "method": c.method} for c in _phones(doc)]
    if countries:
        seen_ph = {p["phone"] for p in phones}
        for p in phones_from_text(doc.text, countries=countries):
            if p["phone"] not in seen_ph:
                seen_ph.add(p["phone"])
                phones.append(p)
    return emails, addresses, phones


def extract(domain: str, crawl: str, url: str, fetched_at: str, html: str) -> Homepage:
    doc = parse_page(url, html[:PARSE_CHARS])
    descriptions = _description(doc)
    emails, addresses, phones = contacts_from(doc)
    return Homepage(
        domain=domain, found=True, crawl=crawl, url=url, fetched_at=fetched_at,
        title=doc.title[:500], description=(descriptions[0].value if descriptions else "")[:2000],
        text=doc.text[:TEXT_CHARS], emails=emails, addresses=addresses, phones=phones,
    )


async def read_homepage(client: httpx.AsyncClient, readers: list[IndexReader], domain: str,
                        own_fetch: Callable | None = None, cc_slots: asyncio.Semaphore | None = None) -> Homepage:
    """With `own_fetch` (a DNS check and one polite fetch of the site itself): that first, and
    Common Crawl only for a live site the fetch did not get (refused, timed out, not HTML).
    Without it: the newest crawl first, then older ones, until one has the homepage."""
    slots = cc_slots or asyncio.Semaphore(1)
    if own_fetch is None:
        return await common_crawl_page(client, readers, domain, slots)
    own = await own_fetch(domain)
    if not needs_common_crawl(own):
        return own
    return merge(own, await common_crawl_page(client, readers, domain, slots))


def needs_common_crawl(own: Homepage) -> bool:
    """A dead domain (no DNS) has no website to describe; anything else our fetch missed may
    still be in Common Crawl."""
    return not own.found and own.miss != "dns_dead"


def merge(own: Homepage, cc: Homepage) -> Homepage:
    """Common Crawl's page when it has one; otherwise our row, with both miss reasons."""
    if cc.found:
        return cc
    own.miss = f"{cc.miss or 'cc_error'}+{own.miss}" if own.miss else own.miss  # e.g. no_capture+site_timeout
    own.error = own.error or cc.error
    own.redirected_to = own.redirected_to or cc.redirected_to
    return own


async def common_crawl_page(client: httpx.AsyncClient, readers: list[IndexReader], domain: str,
                            slots: asyncio.Semaphore) -> Homepage:
    page, misses, redirected_to = await _from_common_crawl(client, readers, domain, slots)
    if page is not None:
        return page
    miss = next((m for m in misses if m != "no_capture"), "no_capture")
    return Homepage(domain, found=False, crawl=readers[0].crawl, miss=miss, redirected_to=redirected_to)


async def _from_common_crawl(client: httpx.AsyncClient, readers: list[IndexReader], domain: str,
                             slots: asyncio.Semaphore) -> tuple[Homepage | None, list[str], str]:
    """(the homepage, or an error row, or None; why each crawl lacked it; where it redirected to).
    Holds one of Common Crawl's `slots` for the whole lookup."""
    misses: list[str] = []
    redirected_to = ""
    async with slots:
        for reader in readers:
            try:
                capture, miss, moved = await reader.lookup(domain)
                redirected_to = redirected_to or moved
                if capture is None:
                    misses.append(miss)
                    continue
                start = int(capture["offset"])
                end = start + int(capture["length"]) - 1
                response = await _get(client, f"{DATA}/{capture['filename']}",
                                      headers={"Range": f"bytes={start}-{end}"})
                response.raise_for_status()
                headers, html = await asyncio.to_thread(parse_warc, response.content)
                page = await asyncio.to_thread(extract, domain, reader.crawl, capture["url"],
                                               headers.get("warc-date", capture.get("timestamp", "")), html)
                page.redirected_to = redirected_to
                return page, misses, redirected_to
            except (httpx.HTTPError, OSError, ValueError, KeyError, EOFError) as exc:
                error = f"{type(exc).__name__}: {exc}"[:300]
                return Homepage(domain, found=False, crawl=reader.crawl, error=error), misses, redirected_to
    return None, misses, redirected_to


@dataclass
class Summary:
    domains: int = 0
    found: int = 0
    errors: Counter = field(default_factory=Counter)
    misses: Counter = field(default_factory=Counter)
    by_crawl: Counter = field(default_factory=Counter)
    redirected: int = 0
    with_description: int = 0
    with_text: int = 0
    with_email: int = 0
    with_address: int = 0

    def add(self, page: Homepage) -> None:
        self.domains += 1
        if page.error:
            self.errors[page.error.split(":")[0]] += 1
        if page.miss:
            self.misses[page.miss] += 1
        if not page.found:
            return
        self.found += 1
        self.by_crawl[page.crawl] += 1
        self.redirected += bool(page.redirected_to)
        self.with_description += bool(page.description)
        self.with_text += len(page.text) >= 200
        self.with_email += bool(page.emails)
        self.with_address += bool(page.addresses)

    def report(self) -> str:
        def pct(n: int, of: int) -> str:
            return f"{n:>10,}  {100 * n / of:5.1f}%" if of else f"{n:>10,}"

        lines = [
            f"Domains tried:                {self.domains:>10,}",
            f"Homepage found:               {pct(self.found, self.domains)}",
            f"  with a meta description:    {pct(self.with_description, self.found)}",
            f"  with 200+ chars of text:    {pct(self.with_text, self.found)}",
            f"  with a company mailbox:     {pct(self.with_email, self.found)}",
            f"  with a postal address:      {pct(self.with_address, self.found)}",
        ]
        if self.by_crawl:
            lines += ["Found in (own = our own fetch of the site):"]
            lines += [f"  {c}: {n:,}" for c, n in sorted(self.by_crawl.items(), reverse=True)]
        if self.redirected:
            lines += [f"Found after following a redirect: {self.redirected:,}"]
        if self.misses:
            lines += ["Why the rest were not found:"] + [f"  {k}: {pct(n, self.domains)}"
                                                        for k, n in self.misses.most_common()]
        if self.errors:
            lines += ["Errors:"] + [f"  {k}: {n:,}" for k, n in self.errors.most_common()]
        return "\n".join(lines)


SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS kb;
CREATE TABLE IF NOT EXISTS kb.homepage (
    domain text PRIMARY KEY,
    found boolean NOT NULL,
    crawl text NOT NULL,
    url text,
    fetched_at text,
    title text,
    description text,
    text text,
    emails jsonb NOT NULL DEFAULT '[]',
    addresses jsonb NOT NULL DEFAULT '[]',
    error text,
    collected_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE kb.homepage ADD COLUMN IF NOT EXISTS phones jsonb NOT NULL DEFAULT '[]';
ALTER TABLE kb.homepage ADD COLUMN IF NOT EXISTS miss text;
ALTER TABLE kb.homepage ADD COLUMN IF NOT EXISTS redirected_to text;
"""


def country_map(conn, domains: Sequence[str]) -> dict[str, list[str]]:
    """Ordered ISO-2 country hints per domain from kb.pdl_company using indexed domain lookup."""
    if not domains:
        return {}
    rows = conn.execute(
        "SELECT domain, array_agg(DISTINCT upper(iso2)) FILTER (WHERE iso2 IS NOT NULL) "
        "FROM kb.pdl_company WHERE domain = ANY(%s) GROUP BY domain",
        (list(set(domains)),),
    ).fetchall()
    return {d: (codes or []) for d, codes in rows if codes}


def backfill_phones(conn, limit: int | None = None) -> tuple[int, int]:
    """Backfill international + iso2 local phones on empty kb.homepage and kb.company_page rows."""
    conn.execute(SCHEMA_SQL)
    h_rows = conn.execute(
        "SELECT domain, text FROM kb.homepage "
        "WHERE found AND text IS NOT NULL AND (phones IS NULL OR phones = '[]'::jsonb) "
        "ORDER BY domain LIMIT %s",
        (limit,),
    ).fetchall()
    cp_rows: list[tuple[str, str, str]] = []
    if conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]:
        cp_rows = conn.execute(
            "SELECT domain, url, text FROM kb.company_page "
            "WHERE kind IN ('contact', 'locations') AND text IS NOT NULL "
            "  AND (phones IS NULL OR phones = '[]'::jsonb) "
            "ORDER BY domain, url LIMIT %s",
            (limit * 2 if limit else None,),
        ).fetchall()

    iso_by_domain = country_map(conn, [r[0] for r in h_rows] + [r[0] for r in cp_rows])
    updated = 0
    total_numbers = 0
    hp_batch: list[tuple[str, str]] = []
    for domain, text in h_rows:
        found = phones_from_text(text, countries=iso_by_domain.get(domain))
        if found:
            updated += 1
            total_numbers += len(found)
            hp_batch.append((json.dumps(found), domain))
    for i in range(0, len(hp_batch), 1000):
        with conn.cursor() as cur:
            cur.executemany("UPDATE kb.homepage SET phones = %s WHERE domain = %s", hp_batch[i:i + 1000])

    cp_batch: list[tuple[str, str, str]] = []
    for domain, url, text in cp_rows:
        found = phones_from_text(text, countries=iso_by_domain.get(domain))
        if found:
            updated += 1
            total_numbers += len(found)
            cp_batch.append((json.dumps(found), domain, url))
    for i in range(0, len(cp_batch), 1000):
        with conn.cursor() as cur:
            cur.executemany("UPDATE kb.company_page SET phones = %s WHERE domain = %s AND url = %s",
                            cp_batch[i:i + 1000])
    return updated, total_numbers


def backfill_emails(conn, limit: int | None = None) -> tuple[int, int]:
    """Backfill newly supported role mailboxes from stored homepage and contact-page text."""
    conn.execute(SCHEMA_SQL)
    updated = 0
    total_emails = 0
    h_rows = conn.execute(
        "SELECT domain, text FROM kb.homepage "
        "WHERE found AND text IS NOT NULL AND (emails IS NULL OR emails = '[]'::jsonb) "
        "ORDER BY domain LIMIT %s",
        (limit,),
    ).fetchall()
    hp_batch: list[tuple[str, str]] = []
    for domain, text in h_rows:
        found = emails_from_text(text, domain)
        if found:
            updated += 1
            total_emails += len(found)
            hp_batch.append((json.dumps(found), domain))
    for i in range(0, len(hp_batch), 1000):
        with conn.cursor() as cur:
            cur.executemany("UPDATE kb.homepage SET emails = %s WHERE domain = %s", hp_batch[i:i + 1000])

    if conn.execute("SELECT to_regclass('kb.company_page')").fetchone()[0]:
        cp_rows = conn.execute(
            "SELECT domain, url, text FROM kb.company_page "
            "WHERE kind IN ('contact', 'locations') AND text IS NOT NULL "
            "  AND (emails IS NULL OR emails = '[]'::jsonb) "
            "ORDER BY domain, url LIMIT %s",
            (limit * 2 if limit else None,),
        ).fetchall()
        cp_batch: list[tuple[str, str, str]] = []
        for domain, url, text in cp_rows:
            found = emails_from_text(text, domain)
            if found:
                updated += 1
                total_emails += len(found)
                cp_batch.append((json.dumps(found), domain, url))
        for i in range(0, len(cp_batch), 1000):
            with conn.cursor() as cur:
                cur.executemany("UPDATE kb.company_page SET emails = %s WHERE domain = %s AND url = %s",
                                cp_batch[i:i + 1000])
    return updated, total_emails


def save(conn, page: Homepage) -> None:
    conn.execute(
        """INSERT INTO kb.homepage (domain, found, crawl, url, fetched_at, title, description, text, emails,
                                    addresses, phones, error, collected_at, miss, redirected_to)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (domain) DO UPDATE SET found = EXCLUDED.found, crawl = EXCLUDED.crawl, url = EXCLUDED.url,
               fetched_at = EXCLUDED.fetched_at, title = EXCLUDED.title, description = EXCLUDED.description,
               text = EXCLUDED.text, emails = EXCLUDED.emails, addresses = EXCLUDED.addresses,
               phones = EXCLUDED.phones, error = EXCLUDED.error, collected_at = EXCLUDED.collected_at,
               miss = EXCLUDED.miss, redirected_to = EXCLUDED.redirected_to""",
        (page.domain, page.found, page.crawl, page.url or None, page.fetched_at or None, page.title or None,
         page.description or None, (page.text or None) and page.text.replace("\x00", ""),
         json.dumps(page.emails), json.dumps(page.addresses), json.dumps(page.phones),
         page.error or None, datetime.now(UTC), page.miss or None, page.redirected_to or None),
    )
    if page.found and (page.addresses or page.text):
        from app.kb import branches

        branches.save_homepage(conn, page.domain, page.url, page.addresses, page.phones, page.text, page.emails)


async def collect(domains: list[str], crawls: list[str] | None, on_page: Callable[[Homepage], None],
                  data_dir: Path, concurrency: int = 4, client: httpx.AsyncClient | None = None,
                  user_agent: str = "heimdallr-kb", on_crawl: Callable[[str], None] | None = None,
                  crawl_count: int = 1, own_fetch: Callable | None = None, own_lanes: int | None = None,
                  status: dict | None = None) -> list[str]:
    """Read every domain's homepage, `concurrency` at a time, handing each result to `on_page`.
    With own_fetch, `own_lanes` sites are fetched at a time; status["cc_waiting"]() then tells how
    many sites are queued for Common Crawl.
    Each domain is looked up in the given crawls (or the newest `crawl_count`), newest first."""
    own = client is None
    client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(60, connect=20), headers={"User-Agent": user_agent},
        cookies=NoCookies(), follow_redirects=True,
    )
    try:
        crawls = crawls or await latest_crawls(client, crawl_count)
        readers = []
        for crawl in crawls:
            if on_crawl:
                on_crawl(crawl)
            readers.append(IndexReader(client, crawl, await cluster_index(client, crawl, data_dir)))
        queue: asyncio.Queue[str] = asyncio.Queue()
        for d in sorted(domains, key=surt_key):  # index order: neighbours share index blocks
            queue.put_nowait(d)

        cc_slots = asyncio.Semaphore(concurrency)  # Common Crawl sees at most `concurrency` requests at once
        if own_fetch is None:
            async def worker() -> None:
                while not queue.empty():
                    on_page(await common_crawl_page(client, readers, queue.get_nowait(), cc_slots))

            await asyncio.gather(*(worker() for _ in range(concurrency)))
            return crawls

        # Two lanes, so neither waits on the other: our own fetch of every site (own_lanes at a
        # time), and Common Crawl for the live sites it missed. When Common Crawl asks everyone to
        # slow down (a 30-120 s pause), only its own lane stops; the own fetch carries on.
        fallback: asyncio.Queue[Homepage | None] = asyncio.Queue()
        if status is not None:
            status["cc_waiting"] = fallback.qsize

        def safe_emit(page: Homepage) -> None:
            try:
                on_page(page)
            except Exception as exc:  # noqa: BLE001 - one domain must never abort a batch
                try:
                    on_page(Homepage(page.domain, found=False, crawl=page.crawl,
                                     error=f"{type(exc).__name__}: {exc}"[:300]))
                except Exception:  # noqa: BLE001, S110
                    pass

        async def own_worker() -> None:
            while not queue.empty():
                dom = queue.get_nowait()
                try:
                    page = await own_fetch(dom)
                except Exception as exc:  # noqa: BLE001 - isolate per-domain failure
                    safe_emit(Homepage(dom, found=False, crawl="own", error=f"{type(exc).__name__}: {exc}"[:300]))
                    continue
                if needs_common_crawl(page):
                    fallback.put_nowait(page)
                else:
                    safe_emit(page)

        async def cc_worker() -> None:
            while (own_page := await fallback.get()) is not None:
                try:
                    merged = merge(own_page, await common_crawl_page(client, readers, own_page.domain, cc_slots))
                except Exception as exc:  # noqa: BLE001 - isolate per-domain failure
                    merged = Homepage(own_page.domain, found=False, crawl=own_page.crawl,
                                      error=f"{type(exc).__name__}: {exc}"[:300])
                safe_emit(merged)

        cc_lane = [asyncio.create_task(cc_worker()) for _ in range(concurrency)]
        try:
            await asyncio.gather(*(own_worker() for _ in range(own_lanes or OWN_WORKERS)))
            for _ in cc_lane:
                fallback.put_nowait(None)
            await asyncio.gather(*cc_lane)
        finally:
            for t in cc_lane:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*cc_lane, return_exceptions=True)
        return crawls
    finally:
        if own:
            await client.aclose()
