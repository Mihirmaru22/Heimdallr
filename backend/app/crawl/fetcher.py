"""One polite, bounded, SSRF-checked page fetch, with redirects followed hop by hop."""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import get_settings
from app.crawl.netguard import BLOCKED, BlockedDestination, check_url
from app.crawl.urlnorm import normalize_url

log = logging.getLogger("webdata.fetch")

HTML_TYPES = ("text/html", "application/xhtml+xml")
TEXT_TYPES = HTML_TYPES + ("text/plain", "application/xml", "text/xml")
PDF_TYPES = ("application/pdf",)
# Documents a discovery source reads for proof: many case studies and customer stories are published as PDFs.
DOCUMENT_TYPES = HTML_TYPES + PDF_TYPES
MAX_PDF_PAGES = 40
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
KEENABLE_FETCH_URL = "https://api.keenable.ai/v1/fetch"
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
# Hosts that refused the crawler's own User-Agent with a 403 and are read with the fallback (browser) one from
# then on, for the life of the process: one refused request per host, not one per page.
FALLBACK_HOSTS: set[str] = set()
# Hosts where even the fallback browser User-Agent was refused from our IP and Keenable's fetch.live succeeded.
KEENABLE_HOSTS: set[str] = set()


class FetchError(Exception):
    def __init__(self, kind: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.kind, self.retryable = kind, retryable


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    redirects: list[str] = field(default_factory=list)
    elapsed: float = 0.0
    # Response headers, lower-cased names, kept in memory only (they can carry cookies): never logged or stored.
    headers: list[tuple[str, str]] = field(default_factory=list)
    fetch_mode: str = "http"

    @property
    def text(self) -> str:
        charset = "utf-8"
        if "charset=" in self.content_type:
            charset = self.content_type.split("charset=")[-1].split(";")[0].strip() or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    @property
    def is_html(self) -> bool:
        return self.content_type.split(";")[0].strip().lower() in HTML_TYPES

    @property
    def is_pdf(self) -> bool:
        return self.content_type.split(";")[0].strip().lower() in PDF_TYPES or self.body[:5] == b"%PDF-"

    def html(self) -> str:
        """The page as HTML: a PDF's text becomes one paragraph per line, so it is read like any page."""
        return pdf_html(self.body) if self.is_pdf else self.text


SPACED_LETTERS = re.compile(r"(?<!\S)(?:[A-Za-z] ){2,}[A-Za-z](?!\S)")


def pdf_paragraphs(text: str) -> list[str]:
    """A PDF page's text lines joined back into paragraphs: a PDF breaks lines by width, so one sentence
    ("... announced that Kemwell / BioPharma implemented Veeva Vault QMS") is otherwise split across two
    paragraphs and neither half names both. A line ending a sentence, or a blank line, closes a paragraph."""
    paras: list[str] = []
    cur: list[str] = []
    # A heading set in spaced capitals ("T O P L I N E") comes out one letter at a time and ran into the next words:
    # "T O M L I N E SRAM" was taken for a customer's name (2026-11-27). Its letters are joined back into a word,
    # and the heading ends there.
    lines = SPACED_LETTERS.sub(lambda m: m.group(0).replace(" ", "") + "\n", text).splitlines()
    for raw in lines:
        line = raw.strip()
        if not line:
            if cur:
                paras.append(" ".join(cur))
                cur = []
            continue
        if any(c.isalpha() for c in line) and not any(c.islower() for c in line):
            if cur:  # a heading in capitals stands alone: it is not the start of the next sentence
                paras.append(" ".join(cur))
                cur = []
            paras.append(line)
            continue
        if cur and cur[-1].endswith("-") and line[:1].islower():
            cur[-1] = cur[-1][:-1] + line  # a word hyphenated at the line end
        else:
            cur.append(line)
        if line.endswith((".", "!", "?", ":", "\u201d", '"')) or sum(map(len, cur)) > 1500:  # 1500: tables
            paras.append(" ".join(cur))
            cur = []
    if cur:
        paras.append(" ".join(cur))
    return paras


def pdf_html(body: bytes) -> str:
    """A PDF's text as a minimal HTML page ("" when it has no extractable text, e.g. a scanned image)."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(body))
        title = str((reader.metadata or {}).get("/Title") or "")
        texts = [page.extract_text() or "" for page in reader.pages[:MAX_PDF_PAGES]]
    except Exception as exc:  # noqa: BLE001 - a broken PDF is a page without text, not a crash
        log.info("PDF could not be read: %s", type(exc).__name__)
        return ""
    body_html = "".join(f"<p>{html.escape(para)}</p>" for text in texts for para in pdf_paragraphs(text))
    return f"<html><head><title>{html.escape(title)}</title></head><body>{body_html}</body></html>" if body_html else ""


def _md_inline(text: str) -> str:
    """Escape plain text while turning Markdown [label](https://...) links into HTML anchors."""
    out: list[str] = []
    pos = 0
    for m in _MD_LINK_RE.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        label, href = html.escape(m.group(1)), html.escape(m.group(2), quote=True)
        out.append(f'<a href="{href}">{label}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def markdown_html(title: str, content: str) -> str:
    """Convert Keenable's Markdown output into minimal HTML so downstream extractors and judges read it normally."""
    blocks: list[str] = []
    for raw_block in re.split(r"\n{2,}", content.strip()):
        block = raw_block.strip()
        if not block or block == "---":
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", block)
        if heading:
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_md_inline(heading.group(2).strip())}</h{level}>")
            continue
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if all(line.startswith(("- ", "* ")) for line in lines):
            items = "".join(f"<li>{_md_inline(line[2:].strip())}</li>" for line in lines)
            blocks.append(f"<ul>{items}</ul>")
        else:
            blocks.append(f"<p>{_md_inline(' '.join(lines))}</p>")
    if not blocks:
        return ""
    return f"<html><head><title>{html.escape(title)}</title></head><body>{''.join(blocks)}</body></html>"


class Fetcher:
    def __init__(self, client: httpx.AsyncClient, politeness=None, resolver=None,
                 allowed_types: tuple[str, ...] = HTML_TYPES, use_fallback: bool = True,
                 robots: Any = None, use_keenable: bool = True,
                 max_bytes: int | None = None, truncate: bool = False) -> None:
        self.client = client
        self.use_fallback = use_fallback  # off for the company-database homepage crawl: its own UA only
        self.use_keenable = use_keenable  # off for robots.txt itself so robots fetches never loop
        self.politeness = politeness
        self.resolver = resolver
        self.robots = robots
        self.allowed_types = allowed_types
        self.max_bytes = max_bytes
        self.truncate = truncate
        self.settings = get_settings()

    def _check(self, url: str) -> None:
        if self.resolver is not None:
            check_url(url, resolver=self.resolver)
        else:
            check_url(url)

    async def _keenable_fetch(self, original_url: str, current_url: str, redirects: list[str],
                              start: float) -> FetchResult | None:
        """Free remote-IP fallback via Keenable's fetch.live (100k/mo key quota) when direct fetch is blocked."""
        s = self.settings
        key = s.keenable_api_key.get_secret_value().strip()
        if not (self.use_fallback and self.use_keenable and "text/html" in self.allowed_types
                and s.keenable_enabled and key):
            return None
        if self.robots is not None:
            decision = await self.robots.check(current_url)
            if not decision.allowed:
                raise FetchError("robots", decision.reason, retryable=False)
        try:
            resp = await self.client.get(
                KEENABLE_FETCH_URL,
                params={"url": current_url, "live": "true"},
                headers={"X-API-Key": key},
            )
        except Exception as exc:  # noqa: BLE001 - remote fallback failure falls back to original FetchError
            log.info("keenable fetch.live failed (%s): %s", type(exc).__name__, current_url)
            return None
        if resp.status_code != 200:
            log.info("keenable fetch.live HTTP %s for %s", resp.status_code, current_url)
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("error"):
            return None
        content = str(data.get("content") or "").strip()
        if not content:
            return None
        html_body = markdown_html(str(data.get("title") or ""), content)
        if not html_body:
            return None
        final_url = str(data.get("url") or current_url)
        return FetchResult(
            original_url,
            final_url,
            200,
            "text/html; charset=utf-8",
            html_body.encode("utf-8"),
            redirects,
            time.monotonic() - start,
            fetch_mode="keenable",
        )

    async def _once(self, url: str) -> FetchResult:
        s = self.settings
        start = time.monotonic()
        redirects: list[str] = []
        current = url
        for _hop in range(s.max_redirects + 1):
            try:
                # In a thread: the check resolves the host name (socket.getaddrinfo, which blocks), and a
                # slow name server would otherwise stop every other fetch in the event loop meanwhile.
                await asyncio.to_thread(self._check, current)
            except BlockedDestination as exc:
                raise FetchError("blocked", str(exc), retryable=False) from None
            if self.politeness is not None:
                await self.politeness.wait(current)
            host = urlsplit(current).netloc.lower()
            if self.use_fallback and host in KEENABLE_HOSTS:
                remote = await self._keenable_fetch(url, current, redirects, start)
                if remote is not None:
                    return remote
            fallback = s.fallback_user_agent if self.use_fallback and host in FALLBACK_HOSTS else ""
            headers = {"User-Agent": fallback} if fallback else None
            try:
                async with self.client.stream("GET", current, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        nxt = normalize_url(location, base=current) if location else None
                        if not nxt:
                            raise FetchError("redirect", "redirect without a usable Location", retryable=False)
                        redirects.append(current)
                        current = nxt
                        continue
                    ctype = resp.headers.get("content-type", "")
                    if resp.status_code == 429:
                        remote = await self._keenable_fetch(url, current, redirects, start)
                        if remote is not None:
                            KEENABLE_HOSTS.add(host)
                            log.info("429 from our IP; read %s via keenable fetch.live", host)
                            return remote
                    if resp.status_code in RETRY_STATUSES:
                        retry_after = resp.headers.get("retry-after", "")
                        raise FetchError(f"http_{resp.status_code}", retry_after, retryable=True)
                    if resp.status_code == 403 and self.use_fallback and s.fallback_user_agent and not fallback:
                        # Some sites (CDN bot walls, e.g. Akamai) refuse every bot User-Agent, even on pages their
                        # robots.txt allows. The owner chose (2026-11-25) to read such hosts with a browser one;
                        # robots.txt is still obeyed under the crawler's own name, and politeness is unchanged.
                        FALLBACK_HOSTS.add(host)
                        log.info("403 to the crawler's User-Agent; reading %s with the fallback one", host)
                        continue
                    if resp.status_code == 403:
                        remote = await self._keenable_fetch(url, current, redirects, start)
                        if remote is not None:
                            KEENABLE_HOSTS.add(host)
                            log.info("403 to fallback User-Agent; read %s via keenable fetch.live", host)
                            return remote
                    if resp.status_code >= 400:
                        raise FetchError(f"http_{resp.status_code}", f"HTTP {resp.status_code}", retryable=False)
                    base_type = ctype.split(";")[0].strip().lower()
                    if base_type and base_type not in self.allowed_types:
                        raise FetchError("content_type", f"skipped content type {base_type}", retryable=False)
                    limit = self.max_bytes if self.max_bytes is not None else s.max_page_bytes
                    declared = resp.headers.get("content-length")
                    if not self.truncate and declared and declared.isdigit() and int(declared) > limit:
                        raise FetchError("too_large", f"page is {declared} bytes", retryable=False)
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in resp.aiter_bytes():
                        if self.truncate:
                            take = chunk[:limit - size]
                            if take:
                                chunks.append(take)
                                size += len(take)
                            if size >= limit:
                                break
                        else:
                            size += len(chunk)
                            if size > limit:
                                raise FetchError("too_large", f"page exceeds {limit} bytes",
                                                 retryable=False)
                            chunks.append(chunk)
                    return FetchResult(url, current, resp.status_code, ctype, b"".join(chunks), redirects,
                                       time.monotonic() - start,
                                       [(k.lower(), v) for k, v in resp.headers.multi_items()],
                                       fetch_mode="browser_ua" if fallback else "http")
            except httpx.TimeoutException:
                log.info("fetch timed out: %s", current)
                raise FetchError("timeout", "timed out", retryable=True) from None
            except httpx.TransportError as exc:
                if isinstance(exc.__cause__, BlockedDestination) or str(exc).startswith(BLOCKED) \
                        or "non-public" in str(exc):
                    raise FetchError("blocked", str(exc), retryable=False) from None
                # No HTTP response means no "HTTP Request" log line either: without this, a site that drops
                # the connection leaves no trace at all.
                log.info("fetch failed (%s: %s): %s", type(exc).__name__, str(exc)[:200], current)
                raise FetchError("network", type(exc).__name__, retryable=True) from None
            except FetchError:
                raise
            except Exception as exc:  # noqa: BLE001 - one page's failure is that page's, never the job's
                # Anything else the request could not survive (a header the HTTP library will not encode, a
                # malformed answer) makes this page unreadable; a UnicodeEncodeError on one news page once failed
                # a whole job (2026-10-30).
                log.warning("fetch failed (%s: %s): %s", type(exc).__name__, str(exc)[:200], current)
                raise FetchError("request", type(exc).__name__, retryable=False) from None
        raise FetchError("redirect", "too many redirects", retryable=False)

    async def fetch(self, url: str, attempts: int | None = None) -> FetchResult:
        """Fetch with bounded retries, exponential backoff and jitter."""
        attempts = attempts or self.settings.url_retry_limit
        for attempt in range(1, attempts + 1):
            try:
                return await self._once(url)
            except FetchError as exc:
                if not exc.retryable or attempt == attempts:
                    raise
                delay = min(2 ** attempt, 30) * (0.5 + random.random())
                if exc.kind == "http_429" and str(exc).isdigit():
                    delay = max(delay, min(int(str(exc)), 60))
                await asyncio.sleep(delay if self.settings.env != "test" else 0)
        raise AssertionError("unreachable")
